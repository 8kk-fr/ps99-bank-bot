import asyncio
import html
import io
import json
import math
import os
import random
import re
import secrets
import sqlite3
import time

import ps99_mail  # local helper: PS99 mailbox + outbox queue, stdlib only

import discord
from discord import app_commands
from PIL import Image, ImageDraw, ImageFont  # pip install pillow

# Run with discord.py 2.6+ and Pillow. Set DISCORD_TOKEN in the environment.
# Enable Server Members and Message Content intents in the Discord developer portal.
# Keep the existing bank.db in the working directory. Run only one instance.

BANK_CHANNEL_ID = 0
TRADE_ACCOUNT = "TradeAccount"  # the Roblox account people trade their gems to
CALCULATOR_URL = "https://claude.ai/artifact/L4FBh7WaYJU3mh6ngiRcPK"
BANK_IMAGE_FILE = "bank_banner.png"      # saved here the first time, so the link expiring doesn't matter
BANK_IMAGE_URL = "https://example.com/banner.png"
QUESTIONS_URL = "https://discord.com/channels/1/2"
Z99 = "<:Z99:3>"
LINKED_ROLE_ID = 4  # given when someone links their Roblox username
DAILY_INTEREST = 0.0075                # 0.75% per day, paid out hourly
HOURLY_FACTOR = (1 + DAILY_INTEREST) ** (1 / 24)  # 24 hourly payouts add up to exactly 0.75%
GEMS = "<:GEMS:3>"
E57 = "<:E57:5>"
LB_EMOJI = "<:emoji_7:6>"
E32 = "<:E32:7>"
Z996 = "<:Z996:8>"
Z997 = "<:Z997:9>"
GEMS_ID = 0                              # optional: the ID of :Gems:. 0 = find it by name
OLD_GEM_ID = 3         # previous icon, still accepted on giveaways already running
MIN_WITHDRAW = 100_000_000                # smallest withdrawal allowed (100m)
WITHDRAW_CHANNEL_ID = 10  # admin-only channel where withdrawal requests are posted
# ---- PS99 mailbox automation (official account API, read-only)
PS99_ACCESS_TOKEN = os.environ.get("PS99_ACCESS_TOKEN", "")  # TRADE_ACCOUNT OAuth token, scope player-data:pet-simulator-99:mail:read
PS99_OUTBOX_FILE = os.environ.get("PS99_OUTBOX_FILE", "ps99_outbox.jsonl")  # withdrawal mail instructions for the Roblox-side sender
MAILBOX_POLL_SECONDS = 30                 # poll interval; API allows 60 req/min per key
MAILBOX_BACKOFF_MAX = 300                 # cap for exponential backoff on mailbox errors
MAIL_CLOCK_SKEW = 120                     # seconds of slack against mail timestamps
AUTO_WITHDRAW = True                      # False = old admin-only confirmation flow
WITHDRAW_CONFIRM_TIMEOUT = 24 * 3600      # refund + mark failed if outbound mail never shows up
DEPOSIT_PENDING_TTL = 7 * 24 * 3600       # stale pending deposit intents expire after a week
MAIL_LEDGER_KEEP = 30 * 24 * 3600         # prune consumed mail uuids after 30 days
LB_ICONS = [
    "<:E42:11>", "<:E43:12>", "<:E44:13>",  # 1st-3rd
    "<:E32:7>", "<:E32:7>",                                 # 4th-5th
    "6\uFE0F\u20E3", "7\uFE0F\u20E3", "8\uFE0F\u20E3",
    "9\uFE0F\u20E3", "\N{KEYCAP TEN}",                                      # 6th-10th
]
LB_PLACES = ["1ST", "2ND", "3RD", "4TH", "5TH", "6TH", "7TH", "8TH", "9TH", "10TH"]

EMBED_COLOR = discord.Color.from_rgb(88, 101, 242)  # Discord blue, matches the blue button


# ---------------------------------------------------------------- database
db = sqlite3.connect("bank.db")
db.execute("CREATE TABLE IF NOT EXISTS balances (user_id INTEGER PRIMARY KEY, balance INTEGER NOT NULL DEFAULT 0)")
db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
db.execute("""CREATE TABLE IF NOT EXISTS withdrawals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    roblox_name TEXT NOT NULL,
    amount INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    reason TEXT)""")
db.execute("CREATE TABLE IF NOT EXISTS links (user_id INTEGER PRIMARY KEY, roblox_name TEXT NOT NULL)")
db.commit()

ROBLOX_NAME_RE = re.compile(r"[A-Za-z0-9_]{3,20}")


def get_link(user_id: int):
    row = db.execute("SELECT roblox_name FROM links WHERE user_id = ?", (user_id,)).fetchone()
    return row[0] if row else None


def set_link(user_id: int, roblox_name: str):
    db.execute(
        "INSERT INTO links (user_id, roblox_name) VALUES (?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET roblox_name = excluded.roblox_name",
        (user_id, roblox_name),
    )
    db.commit()


def get_balance(user_id: int) -> int:
    row = db.execute("SELECT balance FROM balances WHERE user_id = ?", (user_id,)).fetchone()
    return row[0] if row else 0


def set_balance(user_id: int, balance: int):
    db.execute(
        "INSERT INTO balances (user_id, balance) VALUES (?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET balance = excluded.balance",
        (user_id, balance),
    )
    db.commit()


def deposits_closed() -> bool:
    row = db.execute("SELECT value FROM meta WHERE key = 'deposits_closed'").fetchone()
    return bool(row and row[0] == "1")


def set_deposits_closed(closed: bool):
    db.execute("INSERT INTO meta (key, value) VALUES ('deposits_closed', ?) "
               "ON CONFLICT(key) DO UPDATE SET value = excluded.value", ("1" if closed else "0",))
    db.commit()


CLOSED_TEXT = "**Temporary Closed**"


def apply_interest():
    """Pays interest for every full hour since the last payout (also catches up after downtime)."""
    now = int(time.time())
    row = db.execute("SELECT value FROM meta WHERE key = 'last_interest'").fetchone()
    if row is None:
        db.execute("INSERT INTO meta (key, value) VALUES ('last_interest', ?)", (str(now),))
        db.commit()
        return
    last = int(row[0])
    hours = (now - last) // 3600
    if hours <= 0:
        return
    factor = HOURLY_FACTOR ** hours
    db.execute("UPDATE balances SET balance = CAST(ROUND(balance * ?) AS INTEGER)", (factor,))
    db.execute("UPDATE meta SET value = ? WHERE key = 'last_interest'", (str(last + hours * 3600),))
    db.commit()


# ---------------------------------------------------------------- server rewards
# The server ID is the one in QUESTIONS_URL. Only these six roles are managed.
SERVER_ID = 1
GAME_BAN = 14
CHAT_RATES = {
    15: (75_000, 125_000),
    16: (200_000, 300_000),
    17: (400_000, 500_000),
}
PHOTO_CHANNELS = {16, 17}
# Minimum, Discord role ID, fallback name, optional custom star emoji, fallback emoji
RANKS = [
    (0,             18, "Starter",   "star_01_silver",  "⚪"),
    (48_000_000,    19, "Member",    "star_02_emerald", "🟢"),
    (120_000_000,   20, "Active",    "star_03_azure",   "🔵"),
    (400_000_000,   21, "Elite",     "star_04_violet",  "🟣"),
    (1_200_000_000, 22, "Champion",  "star_06_ruby",    "🔴"),
    (4_000_000_000, 23, "Ascendent", "star_08_gold",    "🌟"),
]
RANK_IDS = {row[1] for row in RANKS}
INVITE_CHANNEL = 24
INVITE_BANNER = "https://example.com/banner.png"
INVITE_PAY = 25_000_000
TEN_BONUS = 250_000_000


def server_emoji(guild, name, fallback):
    if guild:
        for emoji in guild.emojis:
            if emoji.name.casefold() == name.casefold() and emoji.is_usable():
                return str(emoji)
    return fallback


def rank_for(balance):
    return next((row for row in reversed(RANKS) if balance >= row[0]), RANKS[0])


def bank_rank(guild, balance):
    _, rid, fallback, star, icon = rank_for(balance)
    role = guild.get_role(rid) if guild else None
    name = role.name if role else fallback
    if "<:" in name or "<a:" in name:
        return name
    symbol = getattr(role, "unicode_emoji", None) or server_emoji(
        guild, re.sub(r"[^a-zA-Z0-9_]", "", name), server_emoji(guild, star, icon))
    return name if symbol in name else f"{name} {symbol}"


def member_ranks(member):
    return {role.id for role in member.roles if role.id in RANK_IDS}


async def sync_rank(member):
    if member.bot:
        return
    rid = rank_for(get_balance(member.id))[1]
    current = member_ranks(member)
    if current == {rid}:
        return
    target = member.guild.get_role(rid)
    if not target or not target.is_assignable():
        print(f"Cannot assign rank {rid}. Check role IDs and bot hierarchy.")
        return
    # Atomic role endpoints leave all non-rank roles untouched.
    if rid not in current:
        await member.add_roles(target, reason="Gem balance rank")
    for extra in current - {rid}:
        if rank_for(get_balance(member.id))[1] != rid:
            break
        await member.remove_roles(discord.Object(id=extra), reason="Gem balance rank")


_rank_tasks = {}
_rank_dirty = set()
_rank_limit = asyncio.Semaphore(4)


async def rank_worker(uid):
    try:
        while uid in _rank_dirty:
            async with _rank_limit:
                _rank_dirty.discard(uid)
                guild = client.get_guild(SERVER_ID)
                member = guild and guild.get_member(uid)
                if member:
                    try:
                        await sync_rank(member)
                    except discord.HTTPException as exc:
                        print(f"Rank sync failed for {uid}: {exc}")
    finally:
        _rank_tasks.pop(uid, None)


def request_rank(uid):
    _rank_dirty.add(uid)
    if uid not in _rank_tasks:
        _rank_tasks[uid] = asyncio.create_task(rank_worker(uid))


def balance_changed(uid):
    # The bot uses synchronous SQLite transactions without awaits. Schedule work
    # after the transaction so all balance writers, including interest, are covered.
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return  # startup refunds are reconciled at ready
    loop.call_soon(request_rank, uid)


db.create_function("queue_rank", 1, balance_changed)
for event in ("INSERT", "UPDATE"):
    db.execute(f"""CREATE TEMP TRIGGER rank_{event} AFTER {event} ON balances
                   BEGIN SELECT queue_rank(NEW.user_id); END""")
db.executescript("""
    CREATE TABLE IF NOT EXISTS event_seen (user_id INTEGER PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS event_invites (
        joined_id INTEGER PRIMARY KEY, inviter_id INTEGER NOT NULL,
        gems INTEGER NOT NULL, credited_at INTEGER NOT NULL);
    CREATE INDEX IF NOT EXISTS event_by_inviter ON event_invites(inviter_id);
    CREATE TABLE IF NOT EXISTS event_banned (user_id INTEGER PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS paid_posts (message_id INTEGER PRIMARY KEY);
    INSERT OR IGNORE INTO event_seen(user_id) SELECT joined_id FROM event_invites;
    CREATE TABLE IF NOT EXISTS tips (
        interaction_id INTEGER PRIMARY KEY, sender_id INTEGER NOT NULL,
        recipient_id INTEGER NOT NULL, gems INTEGER NOT NULL, sent_at INTEGER NOT NULL);
    CREATE INDEX IF NOT EXISTS links_by_name ON links(roblox_name COLLATE NOCASE);
    CREATE TABLE IF NOT EXISTS chat_rounds (
        trigger_id INTEGER PRIMARY KEY, answer TEXT NOT NULL,
        prize INTEGER NOT NULL, prompt_id INTEGER, expires INTEGER, winner_id INTEGER);
    CREATE INDEX IF NOT EXISTS chat_active ON chat_rounds(trigger_id) WHERE winner_id IS NULL AND expires > 0;
    CREATE TABLE IF NOT EXISTS giveaway_activity (
        user_id INTEGER PRIMARY KEY, chatted_at INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS giveaways (
        id INTEGER PRIMARY KEY, host_id INTEGER, amount INTEGER NOT NULL,
        winner_count INTEGER NOT NULL, ends_at INTEGER NOT NULL,
        message_id INTEGER UNIQUE, result TEXT, announced INTEGER NOT NULL DEFAULT 0);
    CREATE INDEX IF NOT EXISTS giveaways_due ON giveaways(ends_at) WHERE result IS NULL;
    CREATE INDEX IF NOT EXISTS giveaways_unannounced ON giveaways(id)
        WHERE result IS NOT NULL AND announced = 0;
    CREATE TABLE IF NOT EXISTS giveaway_entries (
        giveaway_id INTEGER NOT NULL, user_id INTEGER NOT NULL, weight INTEGER NOT NULL,
        PRIMARY KEY (giveaway_id, user_id));
    CREATE TABLE IF NOT EXISTS giveaway_hosts (
        user_id INTEGER PRIMARY KEY, total INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS deposits (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        roblox_name TEXT NOT NULL,
        amount INTEGER,
        status TEXT NOT NULL DEFAULT 'pending',
        mail_uuid TEXT UNIQUE,
        created_at INTEGER NOT NULL,
        matched_at INTEGER);
    CREATE INDEX IF NOT EXISTS deposits_pending ON deposits(roblox_name COLLATE NOCASE, created_at)
        WHERE status = 'pending';
    CREATE TABLE IF NOT EXISTS mail_ledger (
        mail_uuid TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        user_id INTEGER NOT NULL,
        amount INTEGER NOT NULL,
        ref_id INTEGER,
        processed_at INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS roblox_ids (
        roblox_name TEXT PRIMARY KEY COLLATE NOCASE,
        uid INTEGER NOT NULL);

""")


def _ensure_column(table: str, column: str, decl: str):
    cols = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
    if column not in cols:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


# Extra columns on the existing withdrawals table; old rows keep working untouched.
_ensure_column("withdrawals", "created_at", "INTEGER NOT NULL DEFAULT 0")
_ensure_column("withdrawals", "mail_uuid", "TEXT")
_ensure_column("withdrawals", "instruction_sent_at", "INTEGER")
_ensure_column("withdrawals", "paid_at", "INTEGER")
_ensure_column("withdrawals", "review_message_id", "INTEGER")
db.execute("CREATE INDEX IF NOT EXISTS withdrawals_awaiting ON withdrawals(status) WHERE status = 'awaiting_mail'")
db.commit()


def credit(uid, amount):
    db.execute("INSERT INTO balances(user_id, balance) VALUES (?, ?) "
               "ON CONFLICT(user_id) DO UPDATE SET balance = balance + excluded.balance",
               (uid, amount))


def pay_post(message):
    """Call inside a database transaction. Return True only for a new message."""
    if not db.execute("INSERT OR IGNORE INTO paid_posts VALUES (?)", (message.id,)).rowcount:
        return False
    credit(message.author.id, random.randint(*CHAT_RATES[message.channel.id]))
    return True


def has_photo(attachments):
    return any((a.content_type or "").lower().startswith("image/") and a.width and a.height
               for a in attachments)


async def delete_post(message):
    try:
        await message.delete()
    except discord.NotFound:
        pass
    except discord.HTTPException as exc:
        print(f"Cannot delete message {message.id}: {exc}")


def barred(member):
    return any(role.id == GAME_BAN for role in member.roles)


async def game_allowed(interaction):
    if interaction.guild_id != SERVER_ID or barred(interaction.user):
        await interaction.response.send_message(
            "You cannot play Blackjack or Mines here.", ephemeral=True)
        return False
    return True


# ---------------------------------------------------------------- invite rewards
def invite_totals(uid):
    return db.execute("SELECT COUNT(*), COALESCE(SUM(gems), 0) FROM event_invites "
                      "WHERE inviter_id = ?", (uid,)).fetchone()


def disqualified(uid):
    return bool(db.execute("SELECT 1 FROM event_banned WHERE user_id=?", (uid,)).fetchone())


def first_visit(uid):
    """Persist eligibility before the first network wait. Never reset it on leave."""
    with db:
        return bool(db.execute("INSERT OR IGNORE INTO event_seen VALUES (?)", (uid,)).rowcount)


def record_join(member, inviter):
    """Only called for a newly reserved visit. The ledger also enforces one payout."""
    with db:
        if (member.bot or not inviter or inviter.bot or member.id == inviter.id
                or disqualified(inviter.id) or disqualified(member.id)):
            return
        linked = get_link(member.id)
        if linked and db.execute("SELECT 1 FROM links WHERE user_id != ? "
                                 "AND roblox_name = ? COLLATE NOCASE", (member.id, linked)).fetchone():
            print(f"Skipped possible duplicate linked account for {member.id}")
            return
        count, _ = invite_totals(inviter.id)
        payout = INVITE_PAY + (TEN_BONUS if count == 9 else 0)
        paid = db.execute("INSERT OR IGNORE INTO event_invites VALUES (?, ?, ?, ?)",
                          (member.id, inviter.id, payout, int(time.time()))).rowcount
        if paid:
            credit(inviter.id, payout)


_invite_counts = None
_invite_lock = asyncio.Lock()
_join_batch = []


async def prime_invites(guild):
    global _invite_counts
    async with _invite_lock:
        _invite_counts = None
        try:
            _invite_counts = {i.code: i.uses or 0 for i in await guild.invites()}
        except discord.HTTPException as exc:
            print(f"Invite tracking unavailable (check Manage Server): {exc}")


async def track_join(member):
    # Discord supplies invite counters, not the joining member's invite code.
    # Batch near-simultaneous joins and only credit an unambiguous inviter.
    global _invite_counts
    # Include repeat visits in the invite-counter delta, but never reward them.
    _join_batch.append((member, first_visit(member.id)))
    await asyncio.sleep(1)
    async with _invite_lock:
        if not _join_batch:
            return
        owner = None
        try:
            for attempt in range(2):
                invites = await member.guild.invites()
                changes = [(i, (i.uses or 0) - _invite_counts.get(i.code, 0))
                           for i in invites if _invite_counts is not None
                           and (i.uses or 0) > _invite_counts.get(i.code, 0)]
                if changes or attempt or _invite_counts is None:
                    break
                await asyncio.sleep(1)
            _invite_counts = {i.code: i.uses or 0 for i in invites}
            owners = {i.inviter.id if i.inviter else None for i, _ in changes}
            if len(owners) == 1 and None not in owners and sum(n for _, n in changes) == len(_join_batch):
                owner = member.guild.get_member(changes[0][0].inviter.id)
        except discord.HTTPException as exc:
            _invite_counts = None
            print(f"Invite lookup failed: {exc}")
        batch = _join_batch.copy()
        _join_batch.clear()
        if not owner:
            print("No clear inviter for", [m.id for m, _ in batch])
        for joined, eligible in batch:
            if eligible:
                record_join(joined, owner)


class InviteView(discord.ui.View):
    def __init__(self, guild=None):
        super().__init__(timeout=None)
        self.stats.emoji = server_emoji(guild, "STAT", "📊")

    @discord.ui.button(label="Stats", style=discord.ButtonStyle.primary, custom_id="invites:stats")
    async def stats(self, interaction: discord.Interaction, button: discord.ui.Button):
        count, earned = invite_totals(interaction.user.id)
        stat = server_emoji(interaction.guild, "STAT", "📊")
        dna = server_emoji(interaction.guild, "DNA", "🧬")
        embed = discord.Embed(title=f"STATS INVITES {stat}", color=EMBED_COLOR,
                              description=f"**{dna} Total Invites:** {count:,}\n"
                                          f"**{GEMS} Total Gems Earned:** {earned:,}")
        if disqualified(interaction.user.id):
            embed.set_footer(text="Disqualified from future invite rewards")
        await interaction.response.send_message(embed=embed, ephemeral=True)


async def ensure_invite_panel():
    await client.wait_until_ready()
    use_new_gem_emoji()
    try:
        channel = client.get_channel(INVITE_CHANNEL) or await client.fetch_channel(INVITE_CHANNEL)
        dna = server_emoji(channel.guild, "DNA", "🧬")
        banner = discord.Embed(color=EMBED_COLOR)
        info = discord.Embed(color=EMBED_COLOR, description=(
            f"{dna} **INVITE REWARDS** {dna}\n\n"
            f"Get Paid **25M** {GEMS} Automatically Per New Member\n"
            f"Get A Bonus **250M {GEMS}** At 10 Invites\n\n"
            "Each Discord account counts once. Rejoining never pays again.\n"
            f"Alts/Bots Will Result In Disqualification {E57}"))
        panel = None
        row = db.execute("SELECT value FROM meta WHERE key='invite_panel'").fetchone()
        if row:
            try:
                panel = await channel.fetch_message(int(row[0]))
            except discord.NotFound:
                pass
        if not panel or panel.author != client.user:
            panel = None
            async for msg in channel.history(limit=100):
                if msg.author == client.user and any(
                    getattr(item, "custom_id", None) == "invites:stats"
                    for group in msg.components for item in getattr(group, "children", [])
                ):
                    panel = msg
                    break
        data = await load_cached("invite_banner.png", INVITE_BANNER)
        if not data and panel and panel.attachments:
            data = await panel.attachments[0].read()
        files = []
        if data:
            banner.set_image(url="attachment://invite_banner.png")
            files.append(discord.File(io.BytesIO(data), filename="invite_banner.png"))
        else:
            banner.set_image(url=INVITE_BANNER.split("?")[0].replace("media.discordapp.net", "cdn.discordapp.com"))
            print("Invite banner not downloaded. The link may have expired.")
        view = InviteView(channel.guild)
        if panel:
            await panel.edit(embeds=[banner, info], attachments=files, view=view)
        else:
            panel = await channel.send(embeds=[banner, info], files=files, view=view)
        with db:
            db.execute("INSERT OR REPLACE INTO meta VALUES ('invite_panel', ?)", (str(panel.id),))
    except Exception as exc:
        print(f"Invite panel failed: {exc!r}")


def parse_gems(text: str):
    """'250m' -> 250_000_000, '5b' -> 5_000_000_000. Returns None if invalid."""
    t = text.lower().replace(",", "").replace(" ", "")
    mult = {"k": 10**3, "m": 10**6, "b": 10**9, "t": 10**12}
    m = 1
    if t and t[-1] in mult:
        m, t = mult[t[-1]], t[:-1]
    try:
        value = int(round(float(t) * m))
    except ValueError:
        return None
    return value if value > 0 else None


def format_short(n: int) -> str:
    """6_300_000_000 -> '6.3B', 2_000_000_000_000 -> '2T' (rounds down, never overstates)."""
    for div, suffix in ((10**12, "T"), (10**9, "B"), (10**6, "M"), (10**3, "K")):
        if n >= div:
            value = int(n / div * 10) / 10
            return f"{f'{value:.1f}'.rstrip('0').rstrip('.')}{suffix}"
    return str(n)


def leaderboard_text() -> str:
    rows = db.execute("SELECT user_id, balance FROM balances WHERE balance > 0 ORDER BY balance DESC LIMIT 10").fetchall()
    header = f"{LB_EMOJI} **LEADERBOARD: MOST GEMS** {GEMS}"
    if not rows:
        return f"{header}\n\nNo one is on the leaderboard yet."
    lines = [
        f"{LB_ICONS[i]} **{LB_PLACES[i]}** <@{user_id}> **{format_short(balance)}**"
        for i, (user_id, balance) in enumerate(rows)
    ]
    return header + "\n\n" + "\n".join(lines)


# ---------------------------------------------------------------- bank panel
def unlinked_embed(action: str) -> discord.Embed:
    return discord.Embed(
        description=(
            f"### You Have Not Linked Your Roblox Username Yet {E57}\n"
            f"Run `/link [your Roblox username]` in any channel "
            f"to start {action} {GEMS}"
        ),
        color=EMBED_COLOR,
    )


async def dm_user(client: discord.Client, user_id: int, text: str):
    try:
        user = await client.fetch_user(user_id)
        await user.send(text)
    except discord.HTTPException:
        pass  # their DMs are closed


def get_withdrawal_status(withdrawal_id: int):
    row = db.execute("SELECT status FROM withdrawals WHERE id = ?", (withdrawal_id,)).fetchone()
    return row[0] if row else None


def resolve_withdrawal(withdrawal_id: int, status: str, reason: str = None):
    """Marks a withdrawal confirmed/rejected/failed. Returns (user_id, amount), or None if not allowed.
    Rejections only apply to 'pending' rows: once the mail instruction is queued ('awaiting_mail') the
    sender may already have mailed the gems, so rejecting would refund and still pay out.
    Failures still refund from both 'pending' and 'awaiting_mail' (queue failure / timeout)."""
    if status == "rejected":
        cur = db.execute(
            "UPDATE withdrawals SET status = ?, reason = ? WHERE id = ? AND status = 'pending'",
            (status, reason, withdrawal_id),
        )
    else:
        cur = db.execute(
            "UPDATE withdrawals SET status = ?, reason = ? WHERE id = ? AND status IN ('pending', 'awaiting_mail')",
            (status, reason, withdrawal_id),
        )
    if cur.rowcount == 0:
        db.rollback()
        return None
    user_id, amount = db.execute("SELECT user_id, amount FROM withdrawals WHERE id = ?", (withdrawal_id,)).fetchone()
    if status in ("rejected", "failed"):
        set_balance(user_id, get_balance(user_id) + amount)
    db.commit()
    return user_id, amount


NO_PINGS = discord.AllowedMentions.none()


# ---------------------------------------------------------------- PS99 mailbox automation
def _norm_name(name) -> str:
    return (name or "").strip().lower()


def _cached_uid(roblox_name):
    row = db.execute("SELECT uid FROM roblox_ids WHERE roblox_name = ?", (roblox_name,)).fetchone()
    return row[0] if row else None


def party_matches(entry, side: str, roblox_name: str) -> bool:
    """True if entry[side] is the given Roblox account. UID wins over display name when both known."""
    party = entry.get(side) or {}
    if not party:
        return False
    known_uid = _cached_uid(roblox_name)
    if known_uid is not None and party.get("uid") is not None:
        return party.get("uid") == known_uid
    return _norm_name(party.get("displayName")) == _norm_name(roblox_name)


def names_needing_uid():
    rows = db.execute("SELECT roblox_name FROM links UNION SELECT roblox_name FROM deposits WHERE status='pending' "
                      "UNION SELECT roblox_name FROM withdrawals WHERE status='awaiting_mail'").fetchall()
    names = {row[0] for row in rows if row[0]}
    names.add(TRADE_ACCOUNT)
    return {name for name in names if _cached_uid(name) is None}


def store_roblox_ids(mapping):
    if not mapping:
        return
    with db:
        db.executemany("INSERT INTO roblox_ids (roblox_name, uid) VALUES (?, ?) "
                       "ON CONFLICT(roblox_name) DO UPDATE SET uid = excluded.uid",
                       [(name, uid) for name, uid in mapping.items()])


def create_deposit_intent(user_id: int, roblox_name: str) -> int:
    cur = db.execute("INSERT INTO deposits (user_id, roblox_name, created_at) VALUES (?, ?, ?)",
                     (user_id, roblox_name, int(time.time())))
    db.commit()
    return cur.lastrowid


def _deposit_owner_by_link(entry):
    """Fallback when no pending intent exists: the single linked Discord account for the sender."""
    owners = {}
    for user_id, roblox_name in db.execute("SELECT user_id, roblox_name FROM links").fetchall():
        if party_matches(entry, "sender", roblox_name):
            owners.setdefault(user_id, roblox_name)
    if len(owners) > 1:
        print(f"Deposit mail skipped: sender matches {len(owners)} linked accounts.")
        return None, None
    if not owners:
        return None, None
    user_id, roblox_name = next(iter(owners.items()))
    return user_id, roblox_name


def _match_deposit(entry, mail_uuid: str, amount: int, ts: int, now: int):
    pending = db.execute(
        "SELECT id, user_id, roblox_name, created_at FROM deposits WHERE status = 'pending' "
        "ORDER BY created_at, id").fetchall()
    chosen = None
    for dep_id, user_id, roblox_name, created_at in pending:
        if ts + MAIL_CLOCK_SKEW < created_at:
            continue
        if party_matches(entry, "sender", roblox_name):
            chosen = (dep_id, user_id, roblox_name)
            break
    if chosen is None:
        user_id, roblox_name = _deposit_owner_by_link(entry)
        if user_id is None:
            return None
        chosen = (None, user_id, roblox_name)
    dep_id, user_id, roblox_name = chosen
    with db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM mail_ledger WHERE mail_uuid = ?", (mail_uuid,)).fetchone():
            return None
        if dep_id is None:
            cur = db.execute(
                "INSERT INTO deposits (user_id, roblox_name, amount, status, mail_uuid, created_at, matched_at) "
                "VALUES (?, ?, ?, 'credited', ?, ?, ?)", (user_id, roblox_name, amount, mail_uuid, ts, now))
            dep_id = cur.lastrowid
        else:
            cur = db.execute(
                "UPDATE deposits SET amount = ?, status = 'credited', mail_uuid = ?, matched_at = ? "
                "WHERE id = ? AND status = 'pending'", (amount, mail_uuid, now, dep_id))
            if not cur.rowcount:
                return None
        db.execute("INSERT INTO mail_ledger (mail_uuid, kind, user_id, amount, ref_id, processed_at) "
                   "VALUES (?, 'deposit', ?, ?, ?, ?)", (mail_uuid, user_id, amount, dep_id, now))
        credit(user_id, amount)
    return {"deposit_id": dep_id, "user_id": user_id, "roblox_name": roblox_name,
            "amount": amount, "mail_uuid": mail_uuid}


def _match_withdrawal(entry, mail_uuid: str, amount: int, ts: int, now: int):
    rows = db.execute(
        "SELECT id, user_id, roblox_name, amount, created_at FROM withdrawals "
        "WHERE status = 'awaiting_mail' ORDER BY created_at, id").fetchall()
    for withdrawal_id, user_id, roblox_name, wanted, created_at in rows:
        if wanted != amount or ts + MAIL_CLOCK_SKEW < created_at:
            continue
        if not party_matches(entry, "receiver", roblox_name):
            continue
        with db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM mail_ledger WHERE mail_uuid = ?", (mail_uuid,)).fetchone():
                return None
            cur = db.execute(
                "UPDATE withdrawals SET status = 'paid', mail_uuid = ?, paid_at = ?, reason = 'mail confirmed' "
                "WHERE id = ? AND status = 'awaiting_mail'", (mail_uuid, now, withdrawal_id))
            if not cur.rowcount:
                return None
            db.execute("INSERT INTO mail_ledger (mail_uuid, kind, user_id, amount, ref_id, processed_at) "
                       "VALUES (?, 'withdrawal', ?, ?, ?, ?)", (mail_uuid, user_id, amount, withdrawal_id, now))
        return {"withdrawal_id": withdrawal_id, "user_id": user_id, "roblox_name": roblox_name,
                "amount": amount, "mail_uuid": mail_uuid}
    return None


def process_mail_entries(entries, now=None):
    """Match new mailbox entries against pending deposits and awaiting withdrawals.

    Only positive-gem mail involving TRADE_ACCOUNT is considered. Each mail uuid is
    consumed at most once through mail_ledger, inside the same transaction as the
    balance/withdrawal change. Returns {'deposits': [...], 'withdrawals': [...]}.
    """
    now = int(now if now is not None else time.time())
    results = {"deposits": [], "withdrawals": []}
    ordered = sorted((e for e in entries if isinstance(e, dict)),
                     key=lambda e: (e.get("timestamp") or 0, str(e.get("uuid") or "")))
    for entry in ordered:
        mail_uuid = entry.get("uuid")
        diamonds = entry.get("diamonds")
        if not mail_uuid or isinstance(diamonds, bool) or not isinstance(diamonds, (int, float)):
            continue
        amount = int(diamonds)
        if amount <= 0:
            continue
        try:
            ts = int(entry.get("timestamp") or 0)
        except (TypeError, ValueError):
            ts = 0
        if db.execute("SELECT 1 FROM mail_ledger WHERE mail_uuid = ?", (mail_uuid,)).fetchone():
            continue
        if party_matches(entry, "receiver", TRADE_ACCOUNT):
            matched = _match_deposit(entry, mail_uuid, amount, ts, now)
            if matched:
                results["deposits"].append(matched)
        if party_matches(entry, "sender", TRADE_ACCOUNT):
            matched = _match_withdrawal(entry, mail_uuid, amount, ts, now)
            if matched:
                results["withdrawals"].append(matched)
    return results


def expire_pending(now=None):
    """Expires stale deposit intents, refunds timed-out withdrawals, prunes the ledger."""
    now = int(now if now is not None else time.time())
    timed_out = []
    db.execute("UPDATE deposits SET status = 'expired' WHERE status = 'pending' AND created_at < ?",
               (now - DEPOSIT_PENDING_TTL,))
    db.commit()
    rows = db.execute("SELECT id FROM withdrawals WHERE status = 'awaiting_mail' AND created_at <= ?",
                      (now - WITHDRAW_CONFIRM_TIMEOUT,)).fetchall()
    for (withdrawal_id,) in rows:
        result = resolve_withdrawal(withdrawal_id, "failed", "Mail confirmation timed out; gems refunded")
        if result:
            timed_out.append({"withdrawal_id": withdrawal_id, "user_id": result[0], "amount": result[1]})
    db.execute("DELETE FROM mail_ledger WHERE processed_at < ?", (now - MAIL_LEDGER_KEEP,))
    db.commit()
    return timed_out


def withdrawal_instruction(withdrawal_id: int, roblox_name: str, amount: int):
    return {
        "action": "send_ps99_mail",
        "withdrawal_id": withdrawal_id,
        "from": TRADE_ACCOUNT,
        "to": roblox_name,
        "diamonds": amount,
        "note": f"Withdrawal #{withdrawal_id}",
    }


async def append_outbox_with_retry(record, attempts=3):
    delay = 1
    last_error = None
    for attempt in range(1, attempts + 1):
        try:
            await asyncio.to_thread(ps99_mail.enqueue_instruction, record, PS99_OUTBOX_FILE)
            return True, None
        except OSError as exc:
            last_error = exc
            print(f"Outbox write failed for withdrawal #{record.get('withdrawal_id')} "
                  f"(attempt {attempt}/{attempts}): {exc}")
            if attempt < attempts:
                await asyncio.sleep(delay)
                delay *= 2
    return False, last_error


async def edit_review_message(channel_id: int, message_id, suffix: str, keep_view: bool = False):
    if not message_id:
        return
    try:
        channel = client.get_channel(channel_id) or await client.fetch_channel(channel_id)
        msg = await channel.fetch_message(message_id)
        content = msg.content
        if "**Status:**" not in content:
            content = f"{content}\n{suffix}"
        else:
            content = f"{content.split('**Status:**')[0].rstrip()}\n{suffix}"
        # Keep the admin Confirm/Reject buttons while mail is still awaiting confirmation.
        await msg.edit(content=content, view=WithdrawalReviewView() if keep_view else None,
                       allowed_mentions=NO_PINGS)
    except (discord.HTTPException, AttributeError) as exc:
        print(f"Could not update withdrawal review message {message_id}: {exc}")


async def notify_mail_results(results, timed_out):
    for dep in results["deposits"]:
        balance = get_balance(dep["user_id"])
        await dm_user(
            client, dep["user_id"],
            f"**DEPOSIT CONFIRMED {Z996}**\n\n"
            f"Received **{format_short(dep['amount'])} {GEMS}** from `{dep['roblox_name']}`.\n"
            f"New balance: **{format_short(balance)} {GEMS}**\n"
            f"-# Deposit #{dep['deposit_id']}",
        )
    for paid in results["withdrawals"]:
        await dm_user(
            client, paid["user_id"],
            f"**WITHDRAWAL PAID {Z996}**\n\n"
            f"Your withdrawal of **{format_short(paid['amount'])} {GEMS}** was confirmed in the PS99 mailbox "
            f"and sent to `{paid['roblox_name']}`.\n"
            f"-# Withdrawal #{paid['withdrawal_id']}",
        )
        await edit_review_message(
            WITHDRAW_CHANNEL_ID, _review_message_id(paid["withdrawal_id"]),
            f"**Status:** Paid (mail confirmed, id `{paid['mail_uuid']}`)",
        )
    for failed in timed_out:
        await dm_user(
            client, failed["user_id"],
            f"**WITHDRAWAL FAILED {Z997}**\n\n"
            f"Mail for withdrawal #{failed['withdrawal_id']} was not confirmed in time, so "
            f"**{format_short(failed['amount'])} {GEMS}** was refunded to your balance.",
        )
        await edit_review_message(
            WITHDRAW_CHANNEL_ID, _review_message_id(failed["withdrawal_id"]),
            "**Status:** Timed out waiting for mail, refunded automatically",
        )


def _review_message_id(withdrawal_id: int):
    row = db.execute("SELECT review_message_id FROM withdrawals WHERE id = ?", (withdrawal_id,)).fetchone()
    return row[0] if row else None


# ---------------------------------------------------------------- withdrawals
class WithdrawModal(discord.ui.Modal, title="Withdraw Gems"):
    amount = discord.ui.TextInput(label="How much do you want to withdraw?", placeholder="e.g. 50m or 1b", max_length=20)

    def __init__(self, roblox_name: str):
        super().__init__()
        self.roblox_name = roblox_name

    async def on_submit(self, interaction: discord.Interaction):
        if deposits_closed():
            await interaction.response.send_message(CLOSED_TEXT, ephemeral=True)
            return
        gems = parse_gems(str(self.amount))
        if gems is None:
            await interaction.response.send_message("Invalid amount. Try something like `50m` or `1b`.", ephemeral=True)
            return

        if gems < MIN_WITHDRAW:
            await interaction.response.send_message(
                f"**WITHDRAWAL REJECTED {Z997}**\n\n"
                f"The minimum withdrawal is **{format_short(MIN_WITHDRAW)} {GEMS}**.",
                ephemeral=True,
            )
            return

        balance = get_balance(interaction.user.id)
        if gems > balance:
            await interaction.response.send_message(
                f"**WITHDRAWAL REJECTED {Z997}**\n\n"
                f"You tried to withdraw **{format_short(gems)} {GEMS}** but your balance is only "
                f"**{format_short(balance)} {GEMS}**. Try a smaller amount.",
                ephemeral=True,
            )
            return

        try:
            channel = interaction.client.get_channel(WITHDRAW_CHANNEL_ID) or await interaction.client.fetch_channel(WITHDRAW_CHANNEL_ID)
        except discord.HTTPException:
            channel = None
        if channel is None:
            await interaction.response.send_message("Withdrawals aren't available right now. Please contact staff.", ephemeral=True)
            return

        # A tip or reward could have changed this balance while fetching the channel.
        with db:
            held = db.execute("UPDATE balances SET balance=balance-? WHERE user_id=? AND balance>=?",
                              (gems, interaction.user.id, gems)).rowcount
            if held:
                cur = db.execute(
                    "INSERT INTO withdrawals (user_id, roblox_name, amount) VALUES (?, ?, ?)",
                    (interaction.user.id, self.roblox_name, gems),
                )
        if not held:
            return await interaction.response.send_message(
                "Your balance changed. You no longer have enough gems to withdraw.", ephemeral=True)
        withdrawal_id = cur.lastrowid

        try:
            review = await channel.send(
                "## Withdrawal Request\n"
                f"## User {interaction.user.mention}\n"
                f"## Roblox User: {self.roblox_name}\n"
                f"## Amount: {format_short(gems)} {GEMS}\n"
                f"-# Withdrawal #{withdrawal_id}",
                view=WithdrawalReviewView(),
                allowed_mentions=NO_PINGS,
            )
        except discord.HTTPException:
            set_balance(interaction.user.id, get_balance(interaction.user.id) + gems)
            db.execute("UPDATE withdrawals SET status = 'failed' WHERE id = ?", (withdrawal_id,))
            db.commit()
            await interaction.response.send_message(
                "Couldn't send your withdrawal request, so no gems were taken. Please contact staff.",
                ephemeral=True,
            )
            return

        with db:
            db.execute("UPDATE withdrawals SET review_message_id = ? WHERE id = ?", (review.id, withdrawal_id))

        if not AUTO_WITHDRAW or not PS99_ACCESS_TOKEN:
            await interaction.response.send_message(
                f"**WITHDRAWAL SENT {Z996}**\n\n"
                f"Your withdrawal of **{format_short(gems)} {GEMS}** has went through "
                "please wait for a administrator to go through!",
                ephemeral=True,
            )
            return

        instruction = withdrawal_instruction(withdrawal_id, self.roblox_name, gems)
        sent, error = await append_outbox_with_retry(instruction)
        if not sent:
            resolve_withdrawal(withdrawal_id, "failed", f"Could not queue mail instruction: {error}")
            await edit_review_message(
                WITHDRAW_CHANNEL_ID, review.id,
                "**Status:** Failed to queue the mail instruction, gems refunded automatically",
            )
            await dm_user(
                interaction.client, interaction.user.id,
                f"**WITHDRAWAL FAILED {Z997}**\n\n"
                f"Your withdrawal of **{format_short(gems)} {GEMS}** could not be queued for mail, "
                "so the gems were refunded to your balance.",
            )
            await interaction.response.send_message(
                "Couldn't queue your withdrawal mail, so no gems were taken. Please try again or contact staff.",
                ephemeral=True,
            )
            return

        with db:
            db.execute("UPDATE withdrawals SET status = 'awaiting_mail', instruction_sent_at = ? "
                       "WHERE id = ? AND status = 'pending'", (int(time.time()), withdrawal_id))

        await edit_review_message(
            WITHDRAW_CHANNEL_ID, review.id,
            f"**Status:** Mail instruction queued ({TRADE_ACCOUNT} -> {self.roblox_name}), "
            "waiting for mailbox confirmation",
            keep_view=True,
        )
        await dm_user(
            interaction.client, interaction.user.id,
            f"**WITHDRAWAL PROCESSING {Z996}**\n\n"
            f"Your withdrawal of **{format_short(gems)} {GEMS}** was queued. Mail of "
            f"**{format_short(gems)} {GEMS}** from `{TRADE_ACCOUNT}` to `{self.roblox_name}` "
            "is being sent and will be confirmed automatically when it appears in the PS99 mailbox.",
        )
        await interaction.response.send_message(
            f"**WITHDRAWAL PROCESSING {Z996}**\n\n"
            f"Your withdrawal of **{format_short(gems)} {GEMS}** is queued. "
            f"Waiting for mailbox confirmation to `{self.roblox_name}`.",
            ephemeral=True,
        )


class RejectModal(discord.ui.Modal, title="Reject Withdrawal"):
    reason = discord.ui.TextInput(label="Reason for rejection", style=discord.TextStyle.paragraph, max_length=300)

    def __init__(self, withdrawal_id: int, message: discord.Message):
        super().__init__()
        self.withdrawal_id = withdrawal_id
        self.message = message

    async def on_submit(self, interaction: discord.Interaction):
        # Re-check here: the status can change between opening the modal and submitting it.
        if get_withdrawal_status(self.withdrawal_id) == "awaiting_mail":
            await interaction.response.send_message(
                "This withdrawal is already queued for mail and may have been sent, so rejecting it "
                "would refund the gems and still pay out. Wait for mailbox confirmation or handle it "
                "with the sender first.",
                ephemeral=True,
            )
            return
        result = resolve_withdrawal(self.withdrawal_id, "rejected", str(self.reason))
        if result is None:
            await interaction.response.send_message("That withdrawal was already handled.", ephemeral=True)
            return
        user_id, amount = result

        await interaction.response.send_message("Withdrawal rejected and the gems were refunded.", ephemeral=True)
        await self.message.edit(
            content=f"{self.message.content}\n**Status:** Rejected by {interaction.user.mention}",
            view=None,
            allowed_mentions=NO_PINGS,
        )
        await dm_user(
            interaction.client,
            user_id,
            f"**WITHDRAWAL REJECTED {Z997} **\n\n"
            "Your withdrawal has been rejected and your gems has been refunded\n"
            f"Reason of rejection: {self.reason}",
        )


class WithdrawalReviewView(discord.ui.View):
    """Admin buttons on withdrawal requests. Persistent so they keep working after restarts."""

    def __init__(self):
        super().__init__(timeout=None)

    @staticmethod
    def _withdrawal_id(message: discord.Message):
        match = re.search(r"Withdrawal #(\d+)", message.content)
        return int(match.group(1)) if match else None

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.success, custom_id="withdraw:confirm")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("Only administrators can do this.", ephemeral=True)
            return
        withdrawal_id = self._withdrawal_id(interaction.message)
        if withdrawal_id is None:
            await interaction.response.send_message("Couldn't read this withdrawal.", ephemeral=True)
            return
        # Once the mail instruction is queued only the mailbox poll settles it; a manual confirm would
        # move it out of awaiting_mail, so confirmation would never match and no paid DM would go out.
        if get_withdrawal_status(withdrawal_id) == "awaiting_mail":
            await interaction.response.send_message(
                "This withdrawal is already queued for mail and settles automatically when the PS99 "
                "mailbox shows it sent. No manual confirmation needed.",
                ephemeral=True,
            )
            return
        result = resolve_withdrawal(withdrawal_id, "confirmed")
        if result is None:
            await interaction.response.send_message("That withdrawal was already handled.", ephemeral=True)
            return
        user_id, amount = result

        await interaction.response.edit_message(
            content=f"{interaction.message.content}\n**Status:** Confirmed by {interaction.user.mention}",
            view=None,
            allowed_mentions=NO_PINGS,
        )
        remaining = get_balance(user_id)
        await dm_user(
            interaction.client,
            user_id,
            f"**WITHDRAWAL SENT {Z996}**\n\n"
            f"Your withdrawal of **{format_short(amount)} {GEMS}** has been sent and you currently have "
            f"**{format_short(remaining)} {GEMS}** remaining",
        )

    @discord.ui.button(label="Reject", style=discord.ButtonStyle.danger, custom_id="withdraw:reject")
    async def reject(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("Only administrators can do this.", ephemeral=True)
            return
        withdrawal_id = self._withdrawal_id(interaction.message)
        if withdrawal_id is None:
            await interaction.response.send_message("Couldn't read this withdrawal.", ephemeral=True)
            return
        if get_withdrawal_status(withdrawal_id) == "awaiting_mail":
            await interaction.response.send_message(
                "This withdrawal is already queued for mail and may have been sent, so it can't be rejected. "
                "Wait for mailbox confirmation or handle it with the sender first.",
                ephemeral=True,
            )
            return
        await interaction.response.send_modal(RejectModal(withdrawal_id, interaction.message))


class BankView(discord.ui.View):
    """Persistent view so the buttons keep working after restarts."""

    def __init__(self):
        super().__init__(timeout=None)
        self.balance_button.emoji = discord.PartialEmoji.from_str(Z99)

    # Button 1: gem - balance and rank
    @discord.ui.button(
        emoji=discord.PartialEmoji.from_str(Z99),
        style=discord.ButtonStyle.primary,
        custom_id="bank:balance",
    )
    async def balance_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        balance = get_balance(interaction.user.id)
        shown = bank_rank(interaction.guild, balance)
        # Only the person who clicked can see this message
        await interaction.response.send_message(
            f"**Balance:** {balance:,} {Z99}\n**Rank:** {shown}",
            ephemeral=True,
        )

    # Button 2: trophy - leaderboard
    @discord.ui.button(
        emoji=discord.PartialEmoji.from_str(LB_EMOJI),
        style=discord.ButtonStyle.primary,
        custom_id="bank:leaderboard",
    )
    async def leaderboard_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(leaderboard_text(), ephemeral=True)

    # Button 3: deposit
    @discord.ui.button(label="Deposit", style=discord.ButtonStyle.success, custom_id="bank:deposit")
    async def deposit_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if deposits_closed():
            await interaction.response.send_message(CLOSED_TEXT, ephemeral=True)
            return
        roblox_name = get_link(interaction.user.id)
        if roblox_name is None:
            await interaction.response.send_message(embed=unlinked_embed("depositing"), ephemeral=True)
            return

        create_deposit_intent(interaction.user.id, roblox_name)
        await interaction.response.send_message(
            f"**Deposit Gems {GEMS}**\n"
            "Deposit your gems in PS99 to use our bank\n\n"
            f"{E32} **Mail to:** `{TRADE_ACCOUNT}`\n"
            f"{E32} **Mail from:** `{roblox_name}`\n\n"
            f"{E32} Your balance updates automatically once your mail lands and is confirmed "
            "(usually within a minute).",
            ephemeral=True,
        )

    # Button 4: withdraw
    @discord.ui.button(label="Withdraw", style=discord.ButtonStyle.secondary, custom_id="bank:withdraw")
    async def withdraw_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if deposits_closed():
            await interaction.response.send_message(CLOSED_TEXT, ephemeral=True)
            return
        roblox_name = get_link(interaction.user.id)
        if roblox_name is None:
            await interaction.response.send_message(embed=unlinked_embed("withdrawing"), ephemeral=True)
            return
        await interaction.response.send_modal(WithdrawModal(roblox_name))


# ================================================================ DAILY REWARDS
DAILY_CHANNEL_ID = 25      # the rewards panel is posted here
DAILY_BANNER_URL = "https://example.com/banner.png"
DAILY_BANNER_FILE = "daily_banner.png"      # the banner is saved here the first time, so the link expiring doesn't matter
GEM_EMOJI_ID = 3          # the real GEMS emoji, used inside the spin boxes
GEM_EMOJI_FILE = "gem_emoji.png"            # saved here after the first download
DAILY_COOLDOWN = 24 * 3600                  # time between claims
DAILY_STREAK_WINDOW = 48 * 3600             # miss this long and the streak goes back to the start
DAILY_REQUIRE_LINK = True                   # must have used /link, and one claim per Roblox account per day
DAILY_UNLIMITED_IDS = {26, 27}  # claim as often as they like, no /link needed
E48 = "<:E48:28>"
E28 = "<:E28:29>"
E36 = "<:E36:30>"

# (amount, label, box colour, legend emoji) - best first
TIERS = [
    (100_000_000, "100M", (250, 204, 21), "\N{LARGE YELLOW SQUARE}"),   # yellow = best
    (50_000_000, "50M", (239, 68, 68), "\N{LARGE RED SQUARE}"),
    (25_000_000, "25M", (168, 85, 247), "\N{LARGE PURPLE SQUARE}"),
    (10_000_000, "10M", (59, 130, 246), "\N{LARGE BLUE SQUARE}"),
    (5_000_000, "5M", (34, 197, 94), "\N{LARGE GREEN SQUARE}"),
    (1_000_000, "1M", (130, 137, 150), "\N{WHITE LARGE SQUARE}"),      # grey = common
]
#               100M  50M  25M  10M   5M   1M     (percent chance)
DAY1_ODDS = [1, 3, 5, 10, 25, 56]
DAY10_ODDS = [50, 20, 15, 10, 5, 0]         # the final streak day is the big one. The days between slide from the first line to this one.


def daily_odds(day: int):
    f = (day - 1) / 9
    return [a + (b - a) * f for a, b in zip(DAY1_ODDS, DAY10_ODDS)]


db.execute("CREATE TABLE IF NOT EXISTS daily (user_id INTEGER PRIMARY KEY, last_claim INTEGER NOT NULL, day INTEGER NOT NULL)")
db.commit()

# One-time cleanup: coinflips were removed, so give back any gems still held in open ones
if db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'coinflips'").fetchone():
    for _uid, _amount in db.execute("SELECT creator_id, amount FROM coinflips WHERE status = 'open'").fetchall():
        db.execute("INSERT INTO balances (user_id, balance) VALUES (?, ?) "
                   "ON CONFLICT(user_id) DO UPDATE SET balance = balance + excluded.balance", (_uid, _amount))
    db.execute("UPDATE coinflips SET status = 'cancelled' WHERE status = 'open'")
    db.commit()


# ---- the spinning reward strip (Pillow) -------------------------------------
_BG = (20, 22, 30)
_GOLD_MARK = (255, 226, 110)
BOX2, GAP2 = 240, 24                   # square box + gap, drawn at 2x for smooth edges
PITCH2 = BOX2 + GAP2
GEM_SIZE2 = 205                        # how big the gem is inside its box (box is 240), raise for chunkier
CW, CH = 560, 150                      # output size
_gem_img = None                        # the real GEMS emoji (PIL image), loaded at startup

_GEM_FACETS = [                        # only used if the real emoji can't be downloaded
    ([(4, 12), (11, 4), (21, 4), (28, 12), (16, 29)], (159, 180, 255)),
    ([(4, 12), (11, 4), (16, 12)], (201, 168, 255)),
    ([(11, 4), (21, 4), (16, 12)], (230, 240, 255)),
    ([(21, 4), (28, 12), (16, 12)], (143, 216, 255)),
    ([(4, 12), (16, 12), (16, 29)], (127, 140, 255)),
    ([(28, 12), (16, 12), (16, 29)], (127, 208, 255)),
]


def use_new_gem_emoji():
    """Switches every gem icon to :Gems:. Needs the client to be ready."""
    global GEMS, Z99, GEM_EMOJI_ID, GEM_EMOJI_FILE
    if GEMS_ID:
        emoji = client.get_emoji(GEMS_ID)
    else:
        found = [e for e in client.emojis if e.name.casefold() == "gems" and e.id != OLD_GEM_ID]
        found.sort(key=lambda e: (e.guild_id != SERVER_ID, e.name != "Gems"))
        emoji = found[0] if found else None
    if emoji is None:
        print("WARNING: :Gems: emoji not found, keeping the old icon. Set GEMS_ID at the top of the file.")
        return
    GEMS = Z99 = str(emoji)
    GEM_EMOJI_ID = emoji.id
    GEM_EMOJI_FILE = f"gem_emoji_{emoji.id}.png"


async def load_gem_emoji():
    """Gets the real GEMS emoji picture (256px): saved copy -> Discord's emoji cache -> Discord's CDN."""
    global _gem_img
    cached = None
    if os.path.exists(GEM_EMOJI_FILE):
        try:
            cached = Image.open(GEM_EMOJI_FILE).convert("RGBA")
            if cached.width >= 200:                 # a good saved copy, nothing to download
                _gem_img = cached
                return
        except Exception:
            cached = None
    data = None
    try:
        emoji = client.get_emoji(GEM_EMOJI_ID)
        if emoji is not None:
            try:
                data = await emoji.url.with_size(256).read()
            except Exception:
                data = await emoji.read()
    except Exception as ex:
        print(f"Couldn't read the GEMS emoji from Discord: {ex!r}")
    if data is None:
        try:
            import aiohttp
            async with aiohttp.ClientSession() as session:
                async with session.get(f"https://cdn.discordapp.com/emojis/{GEM_EMOJI_ID}.png?size=256&quality=lossless") as r:
                    if r.status == 200:
                        data = await r.read()
        except Exception as ex:
            print(f"Couldn't download the GEMS emoji: {ex!r}")
    if data:
        try:
            _gem_img = Image.open(io.BytesIO(data)).convert("RGBA")
            with open(GEM_EMOJI_FILE, "wb") as f:
                f.write(data)
            return
        except Exception as ex:
            print(f"The GEMS emoji picture was unreadable: {ex!r}")
    if cached is not None:
        _gem_img = cached
        return
    print("WARNING: using a drawn gem in the spin boxes (couldn't load the real GEMS emoji).")


def _tile(idx: int):
    _, _, col, _ = TIERS[idx]
    rim = tuple(min(255, int(c + (255 - c) * 0.5)) for c in col)
    im = Image.new("RGBA", (BOX2, BOX2), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((0, 0, BOX2 - 1, BOX2 - 1), 34, fill=rim)
    d.rounded_rectangle((8, 8, BOX2 - 9, BOX2 - 9), 28, fill=col)
    if _gem_img is not None:
        k = GEM_SIZE2 / max(_gem_img.size)
        g = _gem_img.resize((max(1, int(_gem_img.width * k)), max(1, int(_gem_img.height * k))), Image.LANCZOS)
        im.alpha_composite(g, ((BOX2 - g.width) // 2, (BOX2 - g.height) // 2))
    else:
        s = GEM_SIZE2 / 26.0
        ox, oy = BOX2 / 2 - 16 * s, BOX2 / 2 - 16.5 * s
        for pts, fill in _GEM_FACETS:
            d.polygon([(ox + x * s, oy + y * s) for x, y in pts], fill=fill)
        outer = [(ox + x * s, oy + y * s) for x, y in _GEM_FACETS[0][0]]
        d.line(outer + [outer[0]], fill=(36, 36, 78), width=6, joint="curve")
    return im


_overlay = None


def _overlay_img():
    global _overlay
    if _overlay is None:
        ov = Image.new("RGBA", (CW, CH), (0, 0, 0, 0))
        px = ov.load()
        for x in range(90):                               # soft fade on both sides
            a = int(255 * (1 - x / 90) ** 1.6)
            for y in range(CH):
                px[x, y] = _BG + (a,)
                px[CW - 1 - x, y] = _BG + (a,)
        d = ImageDraw.Draw(ov)
        cx = CW // 2
        d.rectangle((cx - 2, 8, cx + 2, CH - 8), fill=_GOLD_MARK)
        d.polygon([(cx - 13, 0), (cx + 13, 0), (cx, 15)], fill=_GOLD_MARK)
        d.polygon([(cx - 13, CH), (cx + 13, CH), (cx, CH - 15)], fill=_GOLD_MARK)
        _overlay = ov
    return _overlay


def render_daily(tier: int, day: int):
    """Returns (gif_bytes, png_bytes, seconds): a case-opening strip that lands on TIERS[tier]."""
    rnd = secrets.SystemRandom()
    n_boxes, win_idx, frames_n, frame_ms = 38, 30, 72, 50
    tiles = [_tile(i) for i in range(len(TIERS))]
    floor = [6, 9, 12, 16, 22, 35]                                  # what the boxes around the winner look like
    seq_idx = rnd.choices(range(len(TIERS)), weights=[f + o * 0.3 for f, o in zip(floor, daily_odds(day))], k=n_boxes)
    seq_idx[win_idx] = tier

    sh = CH * 2
    strip = Image.new("RGBA", (n_boxes * PITCH2 + 400, sh), _BG + (255,))
    for i, t in enumerate(seq_idx):
        strip.alpha_composite(tiles[t], (i * PITCH2 + 200, (sh - BOX2) // 2))

    jitter = rnd.randint(-int(BOX2 * 0.28), int(BOX2 * 0.28))
    win_cx = 200 + win_idx * PITCH2 + BOX2 // 2
    left_end = win_cx - CW + jitter                                  # the window is CW*2 wide at 2x
    ov = _overlay_img()

    def window(left):
        crop = strip.crop((int(left), 0, int(left) + CW * 2, sh)).resize((CW, CH), Image.LANCZOS)
        return Image.alpha_composite(crop, ov).convert("RGB")

    imgs = []
    for k in range(frames_n):
        t = k / (frames_n - 1)
        imgs.append(window(left_end * (1 - (1 - t) ** 2.8)))
    final = imgs[-1].copy()
    box_cx, half = CW / 2 - jitter / 2, BOX2 / 4 + 4
    ImageDraw.Draw(final).rounded_rectangle((box_cx - half, CH / 2 - half, box_cx + half, CH / 2 + half),
                                            16, outline=(255, 255, 255), width=3)

    # one shared palette built from every box colour, so nothing flickers between frames
    sample = Image.new("RGBA", (len(TIERS) * PITCH2 + 40, sh), _BG + (255,))
    for i in range(len(TIERS)):
        sample.alpha_composite(tiles[i], (20 + i * PITCH2, (sh - BOX2) // 2))
    sample = sample.resize((sample.width // 2, CH), Image.LANCZOS).convert("RGB")
    sample.paste(Image.new("RGB", (60, 20), _GOLD_MARK), (0, 0))
    master = sample.quantize(colors=250, method=2, dither=0)
    seqp = [im.quantize(palette=master, dither=0) for im in imgs + [final]]
    buf = io.BytesIO()
    seqp[0].save(buf, format="GIF", save_all=True, append_images=seqp[1:],
                 duration=[frame_ms] * len(imgs) + [30000], loop=0, disposal=1)
    png = io.BytesIO()
    final.save(png, format="PNG")
    return buf.getvalue(), png.getvalue(), frames_n * frame_ms / 1000 + 0.3


# ---- claiming -----------------------------------------------------------------
def claim_daily(uid: int):
    now = int(time.time())
    row = db.execute("SELECT last_claim, day FROM daily WHERE user_id = ?", (uid,)).fetchone()
    unlimited = uid in DAILY_UNLIMITED_IDS
    if row and now - row[0] < DAILY_COOLDOWN and not unlimited:
        return {"status": "cooldown", "ready": row[0] + DAILY_COOLDOWN}
    if DAILY_REQUIRE_LINK and not unlimited:
        name = get_link(uid)
        other = db.execute(
            "SELECT 1 FROM daily d JOIN links l ON l.user_id = d.user_id "
            "WHERE l.roblox_name = ? COLLATE NOCASE AND d.user_id != ? AND d.last_claim > ?",
            (name, uid, now - DAILY_COOLDOWN)).fetchone()
        if other:
            return {"status": "alt"}
    day = 1 if (row is None or now - row[0] > DAILY_STREAK_WINDOW or row[1] >= 10) else row[1] + 1
    tier = secrets.SystemRandom().choices(range(len(TIERS)), weights=daily_odds(day))[0]
    amount = TIERS[tier][0]
    db.execute("INSERT INTO balances (user_id, balance) VALUES (?, ?) "
               "ON CONFLICT(user_id) DO UPDATE SET balance = balance + excluded.balance", (uid, amount))
    db.execute("INSERT INTO daily (user_id, last_claim, day) VALUES (?, ?, ?) "
               "ON CONFLICT(user_id) DO UPDATE SET last_claim = excluded.last_claim, day = excluded.day", (uid, now, day))
    db.commit()
    return {"status": "ok", "day": day, "tier": tier, "amount": amount, "next": now + DAILY_COOLDOWN}


async def daily_claim(interaction: discord.Interaction):
    uid = interaction.user.id
    if DAILY_REQUIRE_LINK and uid not in DAILY_UNLIMITED_IDS and get_link(uid) is None:
        await interaction.response.send_message(embed=unlinked_embed("claiming rewards"), ephemeral=True)
        return
    res = claim_daily(uid)
    if res["status"] == "cooldown":
        await interaction.response.send_message(
            f"### {E48} DAILY REWARDS {E28}\n"
            f"You already claimed your free gems today {E48}\n\n"
            f"-# {E36} Come back <t:{res['ready']}:R> for your next reward", ephemeral=True)
        return
    if res["status"] == "alt":
        await interaction.response.send_message(
            f"### {E48} DAILY REWARDS {E28}\n"
            f"This Roblox account already got its free gems today {E48}\n\n"
            f"-# {E36} Only one claim per Roblox account", ephemeral=True)
        return

    tier, amount = res["tier"], res["amount"]
    label = TIERS[tier][1]
    title = f"### {E48} DAILY REWARDS {E28}"
    result = discord.Embed(description=(
        f"{title}\n"
        f"Your free gems have been added to your balance {E48}\n\n"
        f"**Daily Reward:** {label} {GEMS}\n"
        f"**Streak:** Day {res['day']} of 10\n\n"
        f"-# {E36} Come back <t:{res['next']}:R> for an even bigger reward"
    ), color=EMBED_COLOR)
    # thinking=True makes the private reply its own message. Without it, edit_original_response()
    # would overwrite the PUBLIC panel message, which is what used to wreck the panel text.
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        gif, png, secs = await asyncio.to_thread(render_daily, tier, res["day"])
        spin = discord.Embed(description=(
            f"{title}\n"
            f"Opening your free gems... {E48}\n\n"
            f"**Daily Reward:** {GEMS} {GEMS} {GEMS} {GEMS} {GEMS}\n\n"
            f"-# {E28} Good luck!"
        ), color=EMBED_COLOR)
        spin.set_image(url="attachment://daily.gif")
        await interaction.followup.send(embed=spin, file=discord.File(io.BytesIO(gif), filename="daily.gif"), ephemeral=True)
        await asyncio.sleep(secs)
        result.set_image(url="attachment://daily.png")
        await interaction.edit_original_response(embed=result, attachments=[discord.File(io.BytesIO(png), filename="daily.png")])
    except Exception as ex:                                   # the gems are already paid, so always show the result
        print(f"Daily reward animation error: {ex!r}")
        try:
            await interaction.followup.send(embed=result, ephemeral=True)
        except discord.HTTPException:
            pass


class DailyView(discord.ui.View):
    """Persistent so the Claim button keeps working after restarts."""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Claim", style=discord.ButtonStyle.success, custom_id="daily:claim",
                       emoji=discord.PartialEmoji.from_str(E48))
    async def claim(self, interaction: discord.Interaction, button: discord.ui.Button):
        await daily_claim(interaction)


# ---- the panel in the rewards channel -------------------------------------------
async def load_cached(path: str, url: str):
    """Image bytes (PNG) from a saved copy, or downloaded once from `url` and saved (Discord links expire).
    The saved file is tied to the link, so putting in a new link downloads the new picture."""
    import hashlib
    root, ext = os.path.splitext(path)
    path = f"{root}_{hashlib.sha1(url.encode()).hexdigest()[:8]}{ext}"
    if os.path.exists(path):
        with open(path, "rb") as f:
            return f.read()
    try:
        import aiohttp
        async with aiohttp.ClientSession() as session:
            async with session.get(url) as r:
                if r.status == 200:
                    data = await r.read()
                    try:                                              # the links serve webp, so convert to a real PNG
                        out = io.BytesIO()
                        Image.open(io.BytesIO(data)).convert("RGBA").save(out, format="PNG")
                        data = out.getvalue()
                    except Exception:
                        pass
                    with open(path, "wb") as f:
                        f.write(data)
                    return data
                print(f"Couldn't download {path}: HTTP {r.status} (the link may have expired)")
    except Exception as ex:
        print(f"Couldn't download {path}: {ex!r}")
    return None


async def load_banner():
    return await load_cached(DAILY_BANNER_FILE, DAILY_BANNER_URL)


def daily_panel_text() -> str:
    return (
        f"### {E48} DAILY REWARDS {E28}\n"
        f"Get a daily reward of up to **100,000,000** {GEMS} from just logging into the discord every day {E48}\n\n"
        f"**Daily Reward:** {GEMS}\n"
        f"-# {E28} Rewards Vary Depending On Your Rank\n\n"
        f"**Question?** Contact <#{TICKET_CHANNEL_ID}>"
    )


async def ensure_daily_panel():
    """Posts the rewards panel, or re-syncs the existing one (so text changes and repairs apply on every start)."""
    await client.wait_until_ready()
    use_new_gem_emoji()
    await load_gem_emoji()
    try:
        channel = client.get_channel(DAILY_CHANNEL_ID) or await client.fetch_channel(DAILY_CHANNEL_ID)
        banner = await load_banner()
        embed1 = discord.Embed(color=EMBED_COLOR)
        files = []
        if banner:
            embed1.set_image(url="attachment://daily_banner.png")
            files = [discord.File(io.BytesIO(banner), filename="daily_banner.png")]
        else:
            embed1.set_image(url=DAILY_BANNER_URL)
        embed2 = discord.Embed(description=daily_panel_text(), color=EMBED_COLOR)

        async for msg in channel.history(limit=50):
            if msg.author == client.user and msg.embeds:
                await msg.edit(embeds=[embed1, embed2], attachments=files, view=DailyView())
                print("Rewards panel refreshed.")
                return
        await channel.send(embeds=[embed1, embed2], files=files, view=DailyView())
        print("Rewards panel posted.")
    except discord.Forbidden:
        print("ERROR: Missing permissions in the rewards channel (View Channel, Send Messages, Embed Links, Attach Files, Read Message History).")
    except Exception as ex:
        print(f"ERROR posting the rewards panel: {ex!r}")


# ================================================================ TICKETS
TICKET_CHANNEL_ID = 2      # the ticket panel is posted here
TICKET_CATEGORY_ID = 31     # new tickets are created inside this category
TICKET_BANNER_URL = "https://example.com/banner.png"
TICKET_BANNER_FILE = "staff_banner.png"      # saved here the first time, so the link expiring doesn't matter
MAX_OPEN_TICKETS = 1                         # open tickets per member (administrators have no limit)
H11 = "<:H11:32>"
E58 = "<:E58:33>"
F18 = "<:F18:34>"           # used as the "heart"
E19 = "<:emoji_19:35>"
E20 = "<:emoji_20:36>"

# value -> (name shown in the menu, emoji)
TICKET_TYPES = {
    "questions": ("Questions", E58),
    "support": ("Technical Support", E19),
    "suggestions": ("Suggestions", E20),
    "other": ("Other", F18),
}

db.execute("""CREATE TABLE IF NOT EXISTS tickets (
    channel_id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL,
    number INTEGER NOT NULL,
    category TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open')""")
db.commit()


def next_ticket_number() -> int:
    row = db.execute("SELECT value FROM meta WHERE key = 'ticket_counter'").fetchone()
    n = (int(row[0]) if row else 0) + 1
    db.execute("INSERT INTO meta (key, value) VALUES ('ticket_counter', ?) "
               "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (str(n),))
    db.commit()
    return n


def find_open_ticket(guild: discord.Guild, user_id: int):
    """The member's open ticket channel, if it still exists."""
    found = None
    for (cid,) in db.execute("SELECT channel_id FROM tickets WHERE user_id = ? AND status = 'open'", (user_id,)).fetchall():
        channel = guild.get_channel(cid)
        if channel is not None:
            found = channel
        else:  # someone deleted the channel by hand
            db.execute("UPDATE tickets SET status = 'closed' WHERE channel_id = ?", (cid,))
    db.commit()
    return found


def _already_open_text(channel) -> str:
    return f"You already have an open ticket {E58}\n\n**Ticket:** {channel.mention}"


async def create_ticket(interaction: discord.Interaction, kind: str):
    guild, user = interaction.guild, interaction.user
    label, emoji = TICKET_TYPES[kind]
    await interaction.response.defer()                     # edits the private menu message below

    if not user.guild_permissions.administrator:
        existing = find_open_ticket(guild, user.id)
        if existing is not None:
            await interaction.edit_original_response(content=_already_open_text(existing), view=None)
            return

    category = guild.get_channel(TICKET_CATEGORY_ID)
    if not isinstance(category, discord.CategoryChannel):
        await interaction.edit_original_response(content="Tickets aren't set up right now. Please contact staff.", view=None)
        print("TICKET ERROR: category not found (check TICKET_CATEGORY_ID and that the bot can see it).")
        return

    # only the member who opened it, the bot and administrators can see the ticket
    overwrites = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        user: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True,
                                          attach_files=True, embed_links=True),
        guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True,
                                              embed_links=True, attach_files=True, manage_channels=True),
    }
    number = next_ticket_number()
    try:
        channel = await guild.create_text_channel(
            f"\N{SPEECH BALLOON}\u30fbhelp-{number}", category=category, overwrites=overwrites,
            topic=f"Ticket #{number} by {user} ({user.id}) - {label}", reason=f"Ticket opened by {user}")
    except discord.Forbidden:
        await interaction.edit_original_response(content="I can't create tickets right now. Please contact staff.", view=None)
        print("TICKET ERROR: the bot needs Manage Channels and Manage Permissions (or Administrator).")
        return
    except discord.HTTPException as ex:
        await interaction.edit_original_response(content="Couldn't make your ticket. Please try again.", view=None)
        print(f"TICKET ERROR: {ex!r}")
        return

    db.execute("INSERT INTO tickets (channel_id, user_id, number, category) VALUES (?, ?, ?, ?)",
               (channel.id, user.id, number, kind))
    db.commit()
    welcome = discord.Embed(description=(
        f"**Thank you for contacting support! {F18}**\n\n"
        f"Please describe your issue or question and wait for a response. "
        f"Be mindful that staff are often busy, and replies may take a few hours!\n\n"
        f"**Category:** {label} {emoji}"
    ), color=EMBED_COLOR)
    await channel.send(content=user.mention, embed=welcome, view=TicketControlView(),
                       allowed_mentions=discord.AllowedMentions(users=True))
    await interaction.edit_original_response(content=f"Made ticket {channel.mention}", view=None)


TRANSCRIPT_CHANNEL_ID = 37  # every closed/resolved ticket gets its transcript posted here


def _tx(text: str) -> str:
    """Escapes text for the transcript page and turns custom emoji tags into :name:."""
    text = re.sub(r"<a?:(\w+):\d+>", r":\1:", text or "")
    return html.escape(text).replace("\n", "<br>")


def build_transcript_html(messages, number: int, label: str, how: str) -> str:
    rows = []
    for m in messages:
        stamp = m.created_at.strftime("%Y-%m-%d %H:%M:%S UTC")
        tag = '<span class="tag">BOT</span>' if m.author.bot else ""
        parts = []
        if m.clean_content:
            parts.append(f'<div class="text">{_tx(m.clean_content)}</div>')
        for a in m.attachments:
            url = html.escape(a.url)
            if (a.content_type or "").startswith("image/"):
                parts.append(f'<a href="{url}"><img class="att" src="{url}" alt="{html.escape(a.filename)}"></a>')
            else:
                parts.append(f'<div><a class="file" href="{url}">\N{PAPERCLIP} {html.escape(a.filename)}</a></div>')
        for e in m.embeds:
            inner = []
            if e.title:
                inner.append(f'<div class="etitle">{_tx(e.title)}</div>')
            if e.description:
                inner.append(f'<div class="text">{_tx(e.description)}</div>')
            for f in e.fields:
                inner.append(f'<div class="text"><b>{_tx(f.name)}</b><br>{_tx(f.value)}</div>')
            if inner:
                parts.append(f'<div class="embed">{"".join(inner)}</div>')
        if not parts:
            continue
        rows.append(
            f'<div class="msg"><img class="av" src="{html.escape(m.author.display_avatar.replace(size=64).url)}">'
            f'<div class="body"><div class="head"><span class="name">{html.escape(m.author.display_name)}</span>{tag}'
            f'<span class="time">{stamp}</span></div>{"".join(parts)}</div></div>'
        )
    generated = discord.utils.utcnow().strftime("%Y-%m-%d %H:%M UTC")
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Ticket #{number} transcript</title>
<style>
body{{background:#1e1f22;color:#dbdee1;font-family:'Segoe UI',Helvetica,Arial,sans-serif;margin:0;padding:24px}}
.wrap{{max-width:860px;margin:0 auto}}
h1{{font-size:22px;margin:0 0 4px}} .sub{{color:#949ba4;font-size:13px;margin-bottom:20px}}
.msg{{display:flex;gap:14px;padding:8px 0}} .av{{width:40px;height:40px;border-radius:50%;flex:none}}
.head{{margin-bottom:2px}} .name{{font-weight:600;color:#fff}} .time{{color:#949ba4;font-size:12px;margin-left:8px}}
.tag{{background:#5865f2;color:#fff;font-size:10px;border-radius:4px;padding:1px 5px;margin-left:6px;vertical-align:middle}}
.text{{line-height:1.45;word-break:break-word}} .att{{max-width:420px;max-height:320px;border-radius:8px;margin-top:6px}}
.file{{color:#00a8fc}} .embed{{border-left:4px solid #5865f2;background:#2b2d31;border-radius:4px;padding:8px 12px;margin-top:6px}}
.etitle{{font-weight:700;margin-bottom:4px}}
</style></head><body><div class="wrap">
<h1>Ticket #{number} &middot; {html.escape(label)}</h1>
<div class="sub">{html.escape(how.capitalize())} &middot; {len(messages)} messages &middot; saved {generated}</div>
{"".join(rows)}
</div></body></html>"""


async def save_transcript(channel: discord.TextChannel, row, how: str, closed_by) -> bool:
    """Posts the ticket's transcript to the transcript channel. Returns False if it couldn't be saved."""
    user_id, number, kind = row if row else (None, 0, "other")
    label = TICKET_TYPES.get(kind, ("Other", ""))[0]
    try:
        messages = [m async for m in channel.history(limit=None, oldest_first=True)]
        page = build_transcript_html(messages, number, label, how)
        target = client.get_channel(TRANSCRIPT_CHANNEL_ID) or await client.fetch_channel(TRANSCRIPT_CHANNEL_ID)
        embed = discord.Embed(title=f"Ticket #{number} Transcript", color=EMBED_COLOR)
        embed.add_field(name="Opened By", value=f"<@{user_id}>" if user_id else "Unknown", inline=True)
        embed.add_field(name="Category", value=label, inline=True)
        embed.add_field(name="Status", value=how.capitalize(), inline=True)
        embed.add_field(name=f"{how.capitalize()} By", value=closed_by.mention, inline=True)
        embed.add_field(name="Opened", value=f"<t:{int(channel.created_at.timestamp())}:f>", inline=True)
        embed.add_field(name="Messages", value=str(len(messages)), inline=True)
        await target.send(embed=embed, file=discord.File(io.BytesIO(page.encode("utf-8")), filename=f"ticket-{number}.html"),
                          allowed_mentions=NO_PINGS)
        return True
    except Exception as ex:
        print(f"TRANSCRIPT ERROR: {ex!r} (check TRANSCRIPT_CHANNEL_ID, that the bot can post there, and that "
              f"Message Content Intent is on).")
        return False


async def finish_ticket(interaction: discord.Interaction, how: str):
    row = db.execute("SELECT user_id, number, category FROM tickets WHERE channel_id = ?", (interaction.channel.id,)).fetchone()
    is_admin = interaction.user.guild_permissions.administrator
    is_owner = row is not None and row[0] == interaction.user.id
    if how == "resolved" and not is_admin:
        await interaction.response.send_message("Only administrators can resolve tickets.", ephemeral=True)
        return
    if how == "closed" and not (is_admin or is_owner):
        await interaction.response.send_message("Only the ticket owner or an administrator can close this ticket.", ephemeral=True)
        return

    await interaction.response.defer()                     # building the transcript can take a few seconds
    if not await save_transcript(interaction.channel, row, how, interaction.user):
        await interaction.followup.send(
            "I couldn't save the transcript, so this ticket was **not** closed. Please tell an administrator.")
        return
    db.execute("UPDATE tickets SET status = ? WHERE channel_id = ?", (how, interaction.channel.id))
    db.commit()
    title = "Ticket Resolved! \N{WHITE HEAVY CHECK MARK}" if how == "resolved" else "Ticket Closed! \N{LOCK}"
    await interaction.followup.send(f"**{title}**\n\nTranscript saved. Deleting channel in **5 seconds** \N{BOMB}")
    await asyncio.sleep(5)
    try:
        await interaction.channel.delete(reason=f"Ticket {how} by {interaction.user}")
    except discord.HTTPException:
        pass


class TicketControlView(discord.ui.View):
    """Buttons inside every ticket. Persistent so they keep working after restarts."""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Close Ticket", style=discord.ButtonStyle.danger, custom_id="ticket:close")
    async def close(self, interaction: discord.Interaction, button: discord.ui.Button):
        await finish_ticket(interaction, "closed")

    @discord.ui.button(label="Resolve", style=discord.ButtonStyle.primary, custom_id="ticket:resolve")
    async def resolve(self, interaction: discord.Interaction, button: discord.ui.Button):
        await finish_ticket(interaction, "resolved")


class TicketCategorySelect(discord.ui.Select):
    def __init__(self):
        options = [discord.SelectOption(label=label, value=value, emoji=discord.PartialEmoji.from_str(emoji))
                   for value, (label, emoji) in TICKET_TYPES.items()]
        super().__init__(placeholder="Select a category...", options=options, min_values=1, max_values=1)

    async def callback(self, interaction: discord.Interaction):
        await create_ticket(interaction, self.values[0])


class TicketSelectView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)
        self.add_item(TicketCategorySelect())


class TicketPanelView(discord.ui.View):
    """The green Help button on the panel. Persistent so it keeps working after restarts."""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Help", style=discord.ButtonStyle.success, custom_id="ticket:help",
                       emoji=discord.PartialEmoji.from_str(E58))
    async def help(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.guild is None:
            return
        if not interaction.user.guild_permissions.administrator:
            existing = find_open_ticket(interaction.guild, interaction.user.id)
            if existing is not None:
                await interaction.response.send_message(_already_open_text(existing), ephemeral=True)
                return
        await interaction.response.send_message(
            f"**What do you need help with? {E58}**", view=TicketSelectView(), ephemeral=True)


def ticket_panel_text() -> str:
    return (
        f"**Create A Ticket {H11}**\n\n"
        f"If you need assistance create a ticket and our support team will answer you instantly {E58}\n\n"
        f"**We accept all requests {F18}**"
    )


async def ensure_ticket_panel():
    """Posts the ticket panel, or re-syncs the existing one (so text changes apply on every start)."""
    await client.wait_until_ready()
    use_new_gem_emoji()
    try:
        channel = client.get_channel(TICKET_CHANNEL_ID) or await client.fetch_channel(TICKET_CHANNEL_ID)
        banner = await load_cached(TICKET_BANNER_FILE, TICKET_BANNER_URL)
        embed1 = discord.Embed(color=EMBED_COLOR)
        files = []
        if banner:
            embed1.set_image(url="attachment://staff_banner.png")
            files = [discord.File(io.BytesIO(banner), filename="staff_banner.png")]
        else:
            embed1.set_image(url=TICKET_BANNER_URL)
        embed2 = discord.Embed(description=ticket_panel_text(), color=EMBED_COLOR)

        async for msg in channel.history(limit=50):
            if msg.author == client.user and msg.embeds:
                await msg.edit(embeds=[embed1, embed2], attachments=files, view=TicketPanelView())
                print("Ticket panel refreshed.")
                return
        await channel.send(embeds=[embed1, embed2], files=files, view=TicketPanelView())
        print("Ticket panel posted.")
    except discord.Forbidden:
        print("ERROR: Missing permissions in the ticket channel (View Channel, Send Messages, Embed Links, Attach Files, Read Message History).")
    except Exception as ex:
        print(f"ERROR posting the ticket panel: {ex!r}")


# ================================================================ BOT
class BankBot(discord.Client):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        for path, link in ((BANK_IMAGE_FILE, BANK_IMAGE_URL), ("invite_banner.png", INVITE_BANNER),
                           (DAILY_BANNER_FILE, DAILY_BANNER_URL), (TICKET_BANNER_FILE, TICKET_BANNER_URL),
                           (GIVEAWAY_BANNER_FILE, GIVEAWAY_BANNER_URL)):
            await load_cached(path, link)
        self.add_view(BankView())
        self.add_view(InviteView())
        asyncio.create_task(ensure_invite_panel())
        self.add_view(WithdrawalReviewView())
        await asyncio.to_thread(ensure_bj_font)  # Fredoka font for the blackjack table
        await self.tree.sync()
        asyncio.create_task(self.interest_loop())
        asyncio.create_task(giveaway_loop())
        asyncio.create_task(self.mailbox_loop())
        self.add_view(DailyView())
        self.add_view(TicketPanelView())
        self.add_view(TicketControlView())
        asyncio.create_task(ensure_daily_panel())  # posts the rewards panel once
        asyncio.create_task(ensure_ticket_panel())  # posts the ticket panel once

    async def interest_loop(self):
        while True:
            apply_interest()
            await asyncio.sleep(60)  # checks every minute, pays out once per full hour

    async def refresh_roblox_ids(self):
        """Resolve linked names / TRADE_ACCOUNT to Roblox UIDs so mail matching survives display names."""
        missing = await asyncio.to_thread(names_needing_uid)
        if not missing:
            return
        try:
            mapping = await asyncio.to_thread(ps99_mail.resolve_roblox_ids, missing)
        except ps99_mail.MailboxError as exc:
            print(f"Roblox username lookup failed (will retry, name fallback active): {exc}")
            return
        await asyncio.to_thread(store_roblox_ids, mapping)

    async def mailbox_loop(self):
        backoff = MAILBOX_POLL_SECONDS
        warned_no_token = False
        while True:
            delay = MAILBOX_POLL_SECONDS
            try:
                # Timeouts and stale intents are handled even when the mailbox API is unavailable.
                timed_out = await asyncio.to_thread(expire_pending)
                if timed_out:
                    await notify_mail_results({"deposits": [], "withdrawals": []}, timed_out)
                if not PS99_ACCESS_TOKEN:
                    if not warned_no_token:
                        print("PS99 mailbox polling idle: PS99_ACCESS_TOKEN is not set; "
                              "deposits stay pending and withdrawals use the admin flow.")
                        warned_no_token = True
                    delay = MAILBOX_POLL_SECONDS * 4
                else:
                    await self.refresh_roblox_ids()
                    entries = await ps99_mail.get_mailbox(PS99_ACCESS_TOKEN)
                    results = await asyncio.to_thread(process_mail_entries, entries)
                    if results["deposits"] or results["withdrawals"]:
                        await notify_mail_results(results, [])
                    backoff = MAILBOX_POLL_SECONDS
            except ps99_mail.MailboxError as exc:
                if exc.status in (401, 403):
                    print(f"PS99 mailbox auth failed (HTTP {exc.status}). Re-authorize TRADE_ACCOUNT and "
                          "update PS99_ACCESS_TOKEN; retrying in 5 minutes.")
                    delay = 300
                else:
                    delay = exc.retry_after if exc.retry_after else min(backoff * 2, MAILBOX_BACKOFF_MAX)
                    backoff = min(max(backoff, MAILBOX_POLL_SECONDS) * 2, MAILBOX_BACKOFF_MAX)
                    print(f"PS99 mailbox poll failed ({exc}); retrying in {delay:.0f}s.")
            except Exception as exc:
                delay = min(backoff * 2, MAILBOX_BACKOFF_MAX)
                backoff = delay
                print(f"Mailbox loop error: {exc!r}; retrying in {delay}s.")
            await asyncio.sleep(delay)


intents = discord.Intents.default()
intents.members = True
intents.message_content = True  # needed so ticket transcripts can read what people wrote
client = BankBot(intents=intents)


# ---------------------------------------------------------------- commands
@client.tree.command(name="link", description="Link your Roblox username so you can deposit")
@app_commands.describe(username="Your Roblox username")
async def link(interaction: discord.Interaction, username: str):
    username = username.strip()
    if not ROBLOX_NAME_RE.fullmatch(username):
        await interaction.response.send_message(
            "That doesn't look like a Roblox username (3-20 letters, numbers or underscores).",
            ephemeral=True,
        )
        return

    set_link(interaction.user.id, username)

    role = interaction.guild.get_role(LINKED_ROLE_ID) if interaction.guild else None
    if role:
        try:
            await interaction.user.add_roles(role, reason="Linked Roblox username")
        except discord.HTTPException:
            print("ERROR: couldn't give the linked role (bot needs Manage Roles and its role must be above it).")

    await interaction.response.send_message(
        f"Linked your Roblox username as **{username}**. You can now click Deposit.",
        ephemeral=True,
    )


# ---------------------------------------------------------------- member transfers and deposit lookup
MIN_TIP = 1_000_000
MAX_BALANCE = 2**63 - 1


def tip_amount(text):
    """Parse exact whole gems, including 1,000,000 or 1.25m, without float rounding."""
    match = re.fullmatch(r"(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?\s*([kmbt]?)",
                         text.strip().lower(), re.ASCII)
    if not match:
        return None
    whole, fraction, unit = match.groups()
    places = {"": 0, "k": 3, "m": 6, "b": 9, "t": 12}[unit]
    fraction = (fraction or "").rstrip("0")
    digits = whole.replace(",", "").lstrip("0") + fraction.ljust(places, "0")
    if len(fraction) > places or len(digits) > 19:
        return None
    value = int(digits or "0")
    return value if MIN_TIP <= value <= MAX_BALANCE else None


def transfer_tip(txid, sender, recipient, gems):
    # No awaits or intermediate commits. A duplicate interaction cannot pay twice.
    if sender == recipient or not MIN_TIP <= gems <= MAX_BALANCE:
        return "Invalid tip."
    with db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM tips WHERE interaction_id=?", (txid,)).fetchone():
            return "This tip was already sent."
        if get_balance(recipient) > MAX_BALANCE - gems:
            return "That tip would exceed the recipient's balance limit."
        if not db.execute("UPDATE balances SET balance=balance-? WHERE user_id=? AND balance>=?",
                          (gems, sender, gems)).rowcount:
            return "You don't have enough gems for this tip."
        credit(recipient, gems)
        db.execute("INSERT INTO tips VALUES (?, ?, ?, ?, ?)",
                   (txid, sender, recipient, gems, int(time.time())))
    return None


@client.tree.command(name="tip", description="Send at least 1M gems to another server member")
@app_commands.guild_only()
@app_commands.describe(amount="Gems to send, e.g. 1m or 2.5m", user="Who should receive the gems?")
async def tip(interaction: discord.Interaction, amount: str, user: discord.Member):
    sender = interaction.user
    gems = tip_amount(amount)
    if interaction.guild_id != SERVER_ID or user.guild.id != SERVER_ID or sender.bot:
        error = "Tips are only available in the bank server."
    elif user.id == sender.id or user.bot:
        error = "Choose another member. You can't tip yourself or a bot."
    elif gems is None:
        error = "The minimum tip is **1M** gems. Try `1m`, `2.5m` or `1,000,000`."
    else:
        error = transfer_tip(interaction.id, sender.id, user.id, gems)
    if error:
        return await interaction.response.send_message(error, ephemeral=True)
    await interaction.response.send_message(
        f"{sender.mention} tipped {user.mention} **{gems:,}** {GEMS}!",
        allowed_mentions=discord.AllowedMentions(users=[user]))


@client.tree.command(name="search", description="Find a depositor by their linked Roblox username")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.describe(user="Exact Roblox username from the deposit, not the display name")
async def search_depositor(interaction: discord.Interaction, user: str):
    if interaction.guild_id != SERVER_ID or not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("Server admins only.", ephemeral=True)
    name = user.strip().removeprefix("@")
    if not ROBLOX_NAME_RE.fullmatch(name):
        return await interaction.response.send_message("Enter a Roblox username, e.g. `Player_123`.", ephemeral=True)
    matches = db.execute("SELECT user_id, roblox_name FROM links WHERE roblox_name=? COLLATE NOCASE "
                         "ORDER BY user_id LIMIT 11", (name,)).fetchall()
    if not matches:
        return await interaction.response.send_message(
            f"No Discord account has linked `{name}`. Ask the depositor to use `/link`.", ephemeral=True)
    lines = [f"**Roblox username:** `{matches[0][1]}`"]
    if len(matches) > 1:
        lines.append("⚠️ **Multiple accounts claim this name. Verify ownership before crediting anyone.**")
    for uid, _ in matches[:10]:
        member = interaction.guild.get_member(uid)
        label = discord.utils.escape_markdown(member.name) if member else "Not found in server"
        lines.append(f"**Discord:** <@{uid}> ({label}) · ID `{uid}`")
    if len(matches) > 10:
        lines.append("Only the first 10 matches are shown.")
    lines.append("Members enter their own links. Confirm the sender against the deposit before using `/addgems`.")
    await interaction.response.send_message("\n".join(lines), ephemeral=True, allowed_mentions=NO_PINGS)


@client.tree.command(name="serach", description="Find a depositor by Roblox username (alias for /search)")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.describe(user="Exact linked Roblox username")
async def serach(interaction: discord.Interaction, user: str):
    await search_depositor.callback(interaction, user)


def admin_add_gems(user_id: int, gems: int):
    """Atomically credits gems, refusing overflow past MAX_BALANCE. Returns the new balance or None."""
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT balance FROM balances WHERE user_id = ?", (user_id,)).fetchone()
        current = row[0] if row else 0
        if current > MAX_BALANCE - gems:
            return None
        credit(user_id, gems)
        return current + gems


@client.tree.command(name="addgems", description="Add gems to a member's balance (admin only)")
@app_commands.describe(user="Member to give gems to", amount="Amount, e.g. 250m or 5b")
@app_commands.default_permissions(administrator=True)
async def addgems(interaction: discord.Interaction, user: discord.Member, amount: str):
    if not interaction.user.guild_permissions.administrator:
        await interaction.response.send_message("Only administrators can use this command.", ephemeral=True)
        return
    gems = parse_gems(amount)
    if gems is None:
        await interaction.response.send_message("Invalid amount. Try something like `250m` or `5b`.", ephemeral=True)
        return
    if gems > MAX_BALANCE:
        await interaction.response.send_message("That amount is too large.", ephemeral=True)
        return

    new_balance = admin_add_gems(user.id, gems)
    if new_balance is None:
        await interaction.response.send_message(
            f"Adding that many gems would exceed the balance limit for {user.mention}.", ephemeral=True)
        return
    await interaction.response.send_message(
        f"Added **{gems:,}** {Z99} to {user.mention}.\nNew balance: **{new_balance:,}** {Z99}",
        ephemeral=True,
    )


@client.tree.command(name="removegems", description="Remove gems from a member's balance (admin only)")
@app_commands.describe(user="Member to remove gems from", amount="Amount, e.g. 250m or 5b")
@app_commands.default_permissions(administrator=True)
async def removegems(interaction: discord.Interaction, user: discord.Member, amount: str):
    if not interaction.user.guild_permissions.administrator:
        await interaction.response.send_message("Only administrators can use this command.", ephemeral=True)
        return
    gems = parse_gems(amount)
    if gems is None:
        await interaction.response.send_message("Invalid amount. Try something like `250m` or `5b`.", ephemeral=True)
        return

    current = get_balance(user.id)
    new_balance = max(0, current - gems)  # never goes below 0
    set_balance(user.id, new_balance)
    await interaction.response.send_message(
        f"Removed **{current - new_balance:,}** {Z99} from {user.mention}.\nNew balance: **{new_balance:,}** {Z99}",
        ephemeral=True,
    )


@client.tree.command(name="turnofdeposits", description="Close or reopen deposits and withdrawals (admin only)")
@app_commands.default_permissions(administrator=True)
async def turnofdeposits(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.administrator:
        await interaction.response.send_message("Only administrators can use this command.", ephemeral=True)
        return
    closed = not deposits_closed()
    set_deposits_closed(closed)
    await interaction.response.send_message(
        "Deposits and withdrawals are now **CLOSED**. Members will see \"Temporary Closed\". Run `/turnofdeposits` again to reopen."
        if closed else "Deposits and withdrawals are now **OPEN** again.",
        ephemeral=True,
    )


# ================================================================ BLACKJACK

BJ_MAX_BET = 50_000_000_000           # 50b
BJ_EPHEMERAL = False                  # True = only the player sees their game
BJ_DEALER_HITS_SOFT_17 = False        # False = dealer stands on every 17
BJ_FONT_FILE = "Fredoka.ttf"          # downloaded automatically on first start
BJ_W, BJ_H = 860, 1280
CARD_W, CARD_H = 180, 252
BJ_RANKS = ["A", "2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K"]
BJ_SUITS = "SHDC"
ACTIVE_BJ = {}                        # user_id -> game, one game per person
ACTIVE_MINES = {}                     # same for mines (you can't run both at once)

db.execute("CREATE TABLE IF NOT EXISTS bj_active (user_id INTEGER PRIMARY KEY, held INTEGER NOT NULL)")
db.commit()
# If the bot restarted mid-game, give back whatever was still on the table
for _uid, _held in db.execute("SELECT user_id, held FROM bj_active").fetchall():
    db.execute("INSERT INTO balances (user_id, balance) VALUES (?, ?) "
               "ON CONFLICT(user_id) DO UPDATE SET balance = balance + excluded.balance", (_uid, _held))
db.execute("DELETE FROM bj_active")
db.commit()


# ---------------------------------------------------------------- drawing
from PIL import ImageChops, ImageFilter

BJ_FONT_URL = "https://raw.githubusercontent.com/google/fonts/main/ofl/fredoka/Fredoka%5Bwdth%2Cwght%5D.ttf"
_bj_fonts = {}
K = 2                                   # everything below is designed on a 430x640 grid and drawn at 2x


def ensure_bj_font():
    """Downloads the Fredoka font once (saved next to the bot as Fredoka.ttf). Safe to call every start."""
    if os.path.exists(BJ_FONT_FILE):
        return
    try:
        import urllib.request
        urllib.request.urlretrieve(BJ_FONT_URL, BJ_FONT_FILE)
        _bj_fonts.clear()
        print("Downloaded the Fredoka font for blackjack.")
    except Exception as ex:
        print(f"Couldn't download the Fredoka font ({ex!r}). Put Fredoka.ttf next to the bot, or blackjack uses a plain font.")


def _bj_font(size: int):
    f = _bj_fonts.get(size)
    if f is not None:
        return f
    for name in (BJ_FONT_FILE, "arialbd.ttf", "Arial Bold.ttf", "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
                 "DejaVuSans-Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "LiberationSans-Bold.ttf"):
        try:
            f = ImageFont.truetype(name, size)
        except OSError:
            f = None
            continue
        try:                                                     # Fredoka is a variable font: pick the bold weight
            vals = []
            for a in f.get_variation_axes():
                n = a["name"].decode() if isinstance(a["name"], bytes) else str(a["name"])
                vals.append(min(a["maximum"], max(a["minimum"], 700)) if "eight" in n else a["default"])
            f.set_variation_by_axes(vals)
        except Exception:
            pass
        break
    if f is None:
        try:
            f = ImageFont.load_default(size)
        except TypeError:
            f = ImageFont.load_default()
    _bj_fonts[size] = f
    return f


# colours (muted slate, to match the layout)
_BG_TOP, _BG_BOT = (19, 27, 40), (14, 20, 30)
_BAND, _TAIL, _FOLD = (34, 46, 64), (26, 36, 50), (18, 25, 36)
_TEXT, _TEXT2 = (180, 192, 216), (150, 164, 192)
_PILL = (34, 46, 64)


def _bj_suit(d, suit, cx, cy, s, col):
    """Draws a suit symbol centred on (cx, cy), roughly s pixels tall."""
    if suit == "D":
        d.polygon([(cx, cy - s * .5), (cx + s * .38, cy), (cx, cy + s * .5), (cx - s * .38, cy)], fill=col)
    elif suit == "H":
        r, top = s * .24, cy - s * .5
        d.ellipse((cx - 2 * r, top, cx, top + 2 * r), fill=col)
        d.ellipse((cx, top, cx + 2 * r, top + 2 * r), fill=col)
        d.polygon([(cx - 1.98 * r, top + 1.2 * r), (cx + 1.98 * r, top + 1.2 * r), (cx, cy + s * .5)], fill=col)
    elif suit == "S":
        r, ly = s * .24, cy + s * .08
        d.ellipse((cx - 2 * r, ly - r, cx, ly + r), fill=col)
        d.ellipse((cx, ly - r, cx + 2 * r, ly + r), fill=col)
        d.polygon([(cx, cy - s * .5), (cx - 1.98 * r, ly - .2 * r), (cx + 1.98 * r, ly - .2 * r)], fill=col)
        d.polygon([(cx, cy + s * .1), (cx - s * .16, cy + s * .5), (cx + s * .16, cy + s * .5)], fill=col)
    else:  # clubs
        r = s * .2
        for ox, oy in ((0, -.26), (-.25, .1), (.25, .1), (0, 0)):
            d.ellipse((cx + ox * s - r, cy + oy * s - r, cx + ox * s + r, cy + oy * s + r), fill=col)
        d.polygon([(cx, cy), (cx - s * .14, cy + s * .5), (cx + s * .14, cy + s * .5)], fill=col)


_bj_cards = {}


def _bj_face(rank: str, suit: str):
    """Clean white card. The big rank + suit sit top-left so they stay readable when the next card overlaps."""
    key = (rank, suit)
    if key in _bj_cards:
        return _bj_cards[key]
    S = 2
    W, H = CARD_W * S, CARD_H * S
    im = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((0, 0, W - 1, H - 1), 44, fill=(250, 251, 253), outline=(200, 207, 220), width=4)
    col = (222, 48, 72) if suit in "HD" else (28, 33, 48)
    d.text((62, 84), rank, font=_bj_font(118 if len(rank) == 1 else 98), fill=col, anchor="mm")
    _bj_suit(d, suit, 62, 176, 58, col)
    if rank in ("J", "Q", "K"):
        d.text((W // 2 + 26, H // 2 + 54), rank, font=_bj_font(220), fill=col, anchor="mm")
    else:
        _bj_suit(d, suit, W // 2 + 28, H // 2 + 78, 170, col)
    _bj_cards[key] = im.resize((CARD_W, CARD_H), Image.LANCZOS)
    return _bj_cards[key]


def _bj_back(w: int, h: int):
    """Plain slate card back with a faint lattice and a gem in the middle."""
    key = ("back", w, h)
    if key in _bj_cards:
        return _bj_cards[key]
    S = 2
    W, H = w * S, h * S
    im = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((0, 0, W - 1, H - 1), 44, fill=(52, 72, 112), outline=(200, 207, 220), width=4)
    lattice = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    ld = ImageDraw.Draw(lattice)
    for i in range(-H, W, 50):
        ld.line((i, 0, i + H, H), fill=(255, 255, 255, 22), width=3)
        ld.line((i + H, 0, i, H), fill=(255, 255, 255, 22), width=3)
    mask = Image.new("L", (W, H), 0)
    ImageDraw.Draw(mask).rounded_rectangle((16, 16, W - 17, H - 17), 32, fill=255)
    im.paste(lattice, (0, 0), ImageChops.multiply(lattice.getchannel("A"), mask))
    d.rounded_rectangle((16, 16, W - 17, H - 17), 32, outline=(255, 255, 255, 120), width=3)
    g = _bj_gem(int(W * .5))
    im.alpha_composite(g, ((W - g.width) // 2, (H - g.height) // 2))
    _bj_cards[key] = im.resize((w, h), Image.LANCZOS)
    return _bj_cards[key]


def _bj_shadow():
    """Soft shadow, strongest on the left so a card visibly sits on top of the one before it."""
    if "shadow" not in _bj_cards:
        pad = 22
        im = Image.new("RGBA", (CARD_W + pad * 2, CARD_H + pad * 2), (0, 0, 0, 0))
        ImageDraw.Draw(im).rounded_rectangle((pad, pad, pad + CARD_W, pad + CARD_H), 24, fill=(0, 0, 0, 150))
        _bj_cards["shadow"] = im.filter(ImageFilter.GaussianBlur(9))
    return _bj_cards["shadow"]


_bj_bg_cache = None


def _bj_bg():
    global _bj_bg_cache
    if _bj_bg_cache is None:
        W, H = BJ_W, BJ_H
        bg = Image.new("RGB", (W, H))
        d = ImageDraw.Draw(bg)
        for y in range(H):
            t = y / (H - 1)
            d.line((0, y, W, y), fill=tuple(int(_BG_TOP[i] + (_BG_BOT[i] - _BG_TOP[i]) * t) for i in range(3)))
        _bj_bg_cache = bg
    return _bj_bg_cache


_bj_ribbon_cache = {}


def _bj_ribbon(line1="BLACKJACK PAYS 3 TO 2", line2="INSURANCE PAYS 2 TO 1"):
    """The banner: a muted band with folded, notched tails. The second line sits just under it."""
    key = (line1, line2)
    if key not in _bj_ribbon_cache:
        S = 2                                                   # supersample on top of the 2x grid
        W, H = BJ_W, 150 * K
        im = Image.new("RGBA", (W * S, H * S), (0, 0, 0, 0))
        d = ImageDraw.Draw(im)
        k = lambda *v: tuple(int(x * K * S) for x in v)         # grid units -> pixels
        # tails (drawn first, a little lower than the band), with a notch cut into the outer end
        d.polygon([k(30, 18), k(92, 18), k(92, 68), k(30, 68), k(48, 43)], fill=_TAIL)
        d.polygon([k(400, 18), k(338, 18), k(338, 68), k(400, 68), k(382, 43)], fill=_TAIL)
        d.polygon([k(82, 58), k(98, 58), k(82, 68)], fill=_FOLD)                    # folds under the band
        d.polygon([k(348, 58), k(332, 58), k(348, 68)], fill=_FOLD)
        d.rounded_rectangle(k(82, 8, 348, 58), 5 * K * S, fill=_BAND)
        d.text(k(215, 33), line1, font=_bj_font(17 * K * S), fill=_TEXT, anchor="mm")
        d.text(k(215, 94), line2, font=_bj_font(15 * K * S), fill=_TEXT2, anchor="mm")
        _bj_ribbon_cache[key] = im.resize((W, H), Image.LANCZOS)
    return _bj_ribbon_cache[key]


def _bj_gem(size: int):
    """The real GEMS emoji (loaded at startup by the daily rewards code), or a drawn gem as backup."""
    if _gem_img is not None:
        k = size / max(_gem_img.size)
        return _gem_img.resize((max(1, int(_gem_img.width * k)), max(1, int(_gem_img.height * k))), Image.LANCZOS)
    im = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    s = size / 32
    for pts, fill in _GEM_FACETS:
        d.polygon([(x * s, y * s) for x, y in pts], fill=fill)
    return im


def _bj_pill(img, cx, cy, text, size, fill, fg=(214, 222, 240), icon=0, draw=True):
    """Flat rounded label drawn at 2x so the edges are smooth. With draw=False it only measures and returns the width."""
    S, pad, gap = 2, 30, 12
    f2 = _bj_font(size * S)
    meter = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    w = int(meter.textlength(text, font=f2) / S + pad * 2 + ((icon + gap) if icon else 0))
    h = int(size * 1.9)
    if draw:
        layer = Image.new("RGBA", (w * S, h * S), (0, 0, 0, 0))
        ld = ImageDraw.Draw(layer)
        ld.rounded_rectangle((0, 0, w * S - 1, h * S - 1), h * S // 2, fill=fill)
        tx = pad * S
        if icon:
            g = _bj_gem(icon * S)
            layer.alpha_composite(g, (tx, (h * S - g.height) // 2))
            tx += (icon + gap) * S
        ld.text((tx, h * S // 2 + 2), text, font=f2, fill=fg, anchor="lm")
        pill = layer.resize((w, h), Image.LANCZOS)
        img.paste(pill, (cx - w // 2, cy - h // 2), pill)
    return w


def _bj_xs(n: int):
    """Left edges of the cards: each card sits on top of the last one, shifted right so its corner stays readable."""
    step = min(80, (BJ_W - 80 - CARD_W) // (n - 1)) if n > 1 else 0
    left = (BJ_W - (CARD_W + step * (n - 1))) // 2
    return [left + i * step for i in range(n)]


def render_blackjack(player, dealer, bet, hide_dealer, insurance=0, result=None):
    """Returns PNG bytes of the table. result = (text, (r, g, b)) once the hand is over."""
    W, H = BJ_W, BJ_H
    img = _bj_bg().copy()
    rib = _bj_ribbon()
    img.paste(rib, (0, 296 * K - 8 * K), rib)

    def hand(cards, y, hide_second):
        sh = _bj_shadow()
        for i, (x, c) in enumerate(zip(_bj_xs(len(cards)), cards)):
            img.paste(sh, (x - 22 - 5, y - 22 + 8), sh)
            face = _bj_back(CARD_W, CARD_H) if (hide_second and i == 1) else _bj_face(*c)
            img.paste(face, (x, y), face)

    hand(dealer, 124 * K, hide_dealer)
    hand(player, 444 * K, False)

    red, gold = (176, 52, 66), (250, 204, 21)
    pv = bj_value(player)[0]
    if hide_dealer:
        _bj_pill(img, W // 2, 96 * K, "DEALER  ?", 30, _PILL)
    else:
        dv = bj_value(dealer)[0]
        _bj_pill(img, W // 2, 96 * K, f"DEALER  {dv}", 30, red if dv > 21 else _PILL, fg=(255, 255, 255) if dv > 21 else (214, 222, 240))
    py = 420 * K
    if pv > 21:
        _bj_pill(img, W // 2, py, f"YOU  {pv}", 30, red, fg=(255, 255, 255))
    elif pv == 21:
        _bj_pill(img, W // 2, py, f"YOU  {pv}", 30, gold, fg=(40, 30, 0))
    else:
        _bj_pill(img, W // 2, py, f"YOU  {pv}", 30, _PILL)

    bet_text = f"BET {format_short(bet)}" + (f" + INS {format_short(insurance)}" if insurance else "")
    y = H - 36 * K
    wb = _bj_pill(img, 0, y, bet_text, 32, _PILL, icon=40, draw=False)
    if result:
        wr = _bj_pill(img, 0, y, result[0], 32, result[1], draw=False)
        left = (W - (wb + wr + 24)) // 2
        _bj_pill(img, left + wb // 2, y, bet_text, 32, _PILL, icon=40)
        fg = (40, 30, 0) if tuple(result[1]) == gold else (255, 255, 255)
        _bj_pill(img, left + wb + 24 + wr // 2, y, result[0], 32, result[1], fg=fg)
    else:
        _bj_pill(img, W // 2, y, bet_text, 32, _PILL, icon=40)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# ---------------------------------------------------------------- game logic
def bj_value(hand):
    """(best total, is_soft). Aces count 11 unless that would bust."""
    total, aces = 0, 0
    for rank, _ in hand:
        if rank == "A":
            total += 1
            aces += 1
        elif rank in ("J", "Q", "K"):
            total += 10
        else:
            total += int(rank)
    if aces and total + 10 <= 21:
        return total + 10, True
    return total, False


def bj_is_natural(hand) -> bool:
    return len(hand) == 2 and bj_value(hand)[0] == 21


class BlackjackGame(discord.ui.View):
    def __init__(self, interaction: discord.Interaction, bet: int):
        super().__init__(timeout=120)
        self.interaction = interaction
        self.user_id = interaction.user.id
        self.bet = bet
        self.insurance = 0
        self.finished = False
        self.result = None
        self.note = ""
        self.stage = "play"
        ACTIVE_BJ[self.user_id] = self
        self._take(bet)                                  # the bet leaves the balance straight away

        rnd = secrets.SystemRandom()
        self.shoe = [(r, s) for _ in range(6) for r in BJ_RANKS for s in BJ_SUITS]
        rnd.shuffle(self.shoe)
        self.player = [self.draw(), self.draw()]
        self.dealer = [self.draw(), self.draw()]

        upcard = self.dealer[0][0]
        if bj_is_natural(self.player):
            self.settle()
        elif upcard == "A":
            self.stage = "insurance"
        elif upcard in ("10", "J", "Q", "K") and bj_is_natural(self.dealer):
            self.note = "Dealer has blackjack."
            self.settle()
        self.build_buttons()

    # -- money
    def _take(self, amount: int):
        """Takes gems off the balance and records what's on the table (so a restart can refund it)."""
        db.execute("UPDATE balances SET balance = balance - ? WHERE user_id = ?", (amount, self.user_id))
        db.execute("INSERT INTO bj_active (user_id, held) VALUES (?, ?) "
                   "ON CONFLICT(user_id) DO UPDATE SET held = excluded.held", (self.user_id, self.bet + self.insurance))
        db.commit()

    def abort(self):
        """Something broke before the player saw the table: give everything back."""
        if self.finished:
            return
        self.finished = True
        db.execute("UPDATE balances SET balance = balance + ? WHERE user_id = ?", (self.bet + self.insurance, self.user_id))
        db.execute("DELETE FROM bj_active WHERE user_id = ?", (self.user_id,))
        db.commit()
        ACTIVE_BJ.pop(self.user_id, None)
        self.stop()

    # -- cards
    def draw(self):
        return self.shoe.pop()

    def dealer_play(self):
        while True:
            value, soft = bj_value(self.dealer)
            if value < 17 or (BJ_DEALER_HITS_SOFT_17 and value == 17 and soft):
                self.dealer.append(self.draw())
            else:
                break

    def settle(self):
        p, d = bj_value(self.player)[0], bj_value(self.dealer)[0]
        p_nat, d_nat = bj_is_natural(self.player), bj_is_natural(self.dealer)
        payout, kind = 0, "lose"
        if p > 21:
            kind = "bust"
        elif p_nat and not d_nat:
            payout, kind = self.bet + self.bet * 3 // 2, "blackjack"      # pays 3 to 2
        elif p_nat and d_nat:
            payout, kind = self.bet, "push"
        elif d_nat:
            kind = "lose"
        elif d > 21 or p > d:
            payout, kind = self.bet * 2, "win"
        elif p == d:
            payout, kind = self.bet, "push"
        if self.insurance and d_nat:
            payout += self.insurance * 3                                   # pays 2 to 1 (stake back + 2x)
        staked = self.bet + self.insurance
        net = payout - staked

        self.finished = True
        db.execute("UPDATE balances SET balance = balance + ? WHERE user_id = ?", (payout, self.user_id))
        db.execute("DELETE FROM bj_active WHERE user_id = ?", (self.user_id,))
        db.commit()
        ACTIVE_BJ.pop(self.user_id, None)
        self.stop()

        if kind == "blackjack":
            self.result = (f"BLACKJACK  +{format_short(net)}", (250, 204, 21))
        elif net > 0:
            self.result = (f"YOU WIN  +{format_short(net)}", (34, 160, 80))
        elif net < 0:
            self.result = (("BUST" if kind == "bust" else "YOU LOSE") + f"  -{format_short(-net)}", (200, 40, 56))
        else:
            self.result = ("PUSH", (110, 118, 134))

    # -- discord side
    def build_buttons(self):
        self.clear_items()
        if self.finished:
            return
        balance = get_balance(self.user_id)
        if self.stage == "insurance":
            cost = self.bet // 2
            self._button(f"Insurance ({format_short(cost)})", discord.ButtonStyle.success, self.on_insure,
                         disabled=cost <= 0 or balance < cost)
            self._button("No Insurance", discord.ButtonStyle.secondary, self.on_no_insure)
        else:
            self._button("Hit", discord.ButtonStyle.primary, self.on_hit)
            self._button("Stand", discord.ButtonStyle.danger, self.on_stand)
            self._button("Double Down", discord.ButtonStyle.success, self.on_double,
                         disabled=not (len(self.player) == 2 and balance >= self.bet))

    def _button(self, label, style, callback, disabled=False):
        b = discord.ui.Button(label=label, style=style, disabled=disabled)
        b.callback = callback
        self.add_item(b)

    def text(self) -> str:
        lines = [f"**BLACKJACK {GEMS}**", f"**Bet:** {format_short(self.bet)} {GEMS}"]
        if self.note:
            lines.append(self.note)
        if self.finished:
            lines.append(f"**Balance:** {format_short(get_balance(self.user_id))} {GEMS}")
        elif self.stage == "insurance":
            lines.append("Dealer shows an Ace. Take insurance for half your bet? It pays 2 to 1.")
        return "\n".join(lines)

    async def payload(self):
        png = await asyncio.to_thread(render_blackjack, list(self.player), list(self.dealer), self.bet,
                                      not self.finished, self.insurance, self.result)
        embed = discord.Embed(description=self.text(), color=EMBED_COLOR)
        embed.set_image(url="attachment://blackjack.png")
        return embed, discord.File(io.BytesIO(png), filename="blackjack.png")

    async def show(self, interaction: discord.Interaction):
        self.build_buttons()
        embed, file = await self.payload()
        await interaction.response.edit_message(embed=embed, attachments=[file], view=None if self.finished else self)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not await game_allowed(interaction):
            return False
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This isn't your game. Start your own with `/blackjack`.", ephemeral=True)
            return False
        if self.finished:
            await interaction.response.send_message("This game is already over.", ephemeral=True)
            return False
        return True

    async def on_hit(self, interaction: discord.Interaction):
        self.note = ""
        self.player.append(self.draw())
        value = bj_value(self.player)[0]
        if value > 21:
            self.settle()
        elif value == 21:                                  # 21 stands automatically
            self.dealer_play()
            self.settle()
        await self.show(interaction)

    async def on_stand(self, interaction: discord.Interaction):
        self.note = ""
        self.dealer_play()
        self.settle()
        await self.show(interaction)

    async def on_double(self, interaction: discord.Interaction):
        if len(self.player) != 2 or get_balance(self.user_id) < self.bet:
            await interaction.response.send_message("You can't double down right now.", ephemeral=True)
            return
        self.note = ""
        extra = self.bet
        self.bet *= 2
        self._take(extra)
        self.player.append(self.draw())                    # one card only, then the dealer plays
        if bj_value(self.player)[0] <= 21:
            self.dealer_play()
        self.settle()
        await self.show(interaction)

    async def on_insure(self, interaction: discord.Interaction):
        cost = self.bet // 2
        if get_balance(self.user_id) < cost:
            await interaction.response.send_message("You don't have enough gems for insurance.", ephemeral=True)
            return
        self.insurance = cost
        self._take(cost)
        await self.after_insurance(interaction)

    async def on_no_insure(self, interaction: discord.Interaction):
        await self.after_insurance(interaction)

    async def after_insurance(self, interaction: discord.Interaction):
        # the dealer now checks the hole card
        if bj_is_natural(self.dealer):
            self.note = "Dealer has blackjack." + (" Insurance pays 2 to 1." if self.insurance else "")
            self.settle()
        else:
            self.stage = "play"
            self.note = "Dealer doesn't have blackjack." + (" Insurance lost." if self.insurance else "")
        await self.show(interaction)

    async def on_timeout(self):
        if self.finished:
            return
        self.dealer_play()                                 # no answer = you stand
        self.settle()
        self.note = "Timed out, so you stood automatically."
        try:
            embed, file = await self.payload()
            await self.interaction.edit_original_response(embed=embed, attachments=[file], view=None)
        except Exception as ex:
            print(f"Blackjack timeout update failed: {ex!r}")


# ---------------------------------------------------------------- /blackjack
@client.tree.command(name="blackjack", description="Bet your gems on a hand of blackjack")
@app_commands.describe(amount="Your bet, e.g. 50m or 5b (max 50b)")
async def blackjack(interaction: discord.Interaction, amount: str):
    if not await game_allowed(interaction):
        return
    uid = interaction.user.id
    if uid in ACTIVE_BJ or uid in ACTIVE_MINES:
        await interaction.response.send_message("You already have a game running. Finish it first.", ephemeral=True)
        return
    balance = get_balance(uid)
    bet = min(balance, BJ_MAX_BET) if amount.strip().lower() in ("all", "max") else parse_gems(amount)
    if bet is None:
        await interaction.response.send_message("Invalid amount. Try something like `50m` or `5b`.", ephemeral=True)
        return
    if bet <= 0 or balance <= 0:
        await interaction.response.send_message(f"You don't have any gems to bet {GEMS}", ephemeral=True)
        return
    if bet > BJ_MAX_BET:
        await interaction.response.send_message(f"The max bet is **{format_short(BJ_MAX_BET)} {GEMS}**.", ephemeral=True)
        return
    if bet > balance:
        await interaction.response.send_message(
            f"**NOT ENOUGH GEMS {Z997}**\n\nYou tried to bet **{format_short(bet)} {GEMS}** but your balance is only "
            f"**{format_short(balance)} {GEMS}**.", ephemeral=True)
        return

    game = BlackjackGame(interaction, bet)                 # takes the bet and deals
    try:
        await interaction.response.defer(ephemeral=BJ_EPHEMERAL)
        embed, file = await game.payload()
        kwargs = {} if game.finished else {"view": game}
        await interaction.followup.send(embed=embed, file=file, ephemeral=BJ_EPHEMERAL, **kwargs)
    except Exception as ex:
        print(f"Blackjack start error: {ex!r}")
        game.abort()                                        # no-op if the hand already paid out
        try:
            await interaction.followup.send("Something went wrong starting your game. Your gems were returned.", ephemeral=True)
        except discord.HTTPException:
            pass


# ================================================================ MINES
MINES_MAX_BET = BJ_MAX_BET             # 50b
MINES_HOUSE_EDGE = 0.05                # 5%: every payout is 95% of the fair multiplier
MINES_TILES = 25                       # 5x5 grid = the 25 buttons Discord allows on one message
MINES_H = 560


def mines_mult(n_mines: int, found: int) -> float:
    """Payout multiplier after `found` safe tiles with `n_mines` mines on the board (house edge included)."""
    if found <= 0:
        return 1.0
    fair = 1.0
    for i in range(found):
        fair *= (MINES_TILES - i) / (MINES_TILES - n_mines - i)
    return fair * (1 - MINES_HOUSE_EDGE)


def fmt_mult(m: float) -> str:
    return f"x{m:.2f}" if m < 1000 else f"x{m:,.0f}"


def render_mines(bet, n_mines, found, total, mult, nxt, cashout, result=None):
    """Status picture above the grid. result = (text, (r, g, b)) once the game is over."""
    W, H = BJ_W, MINES_H
    img = _bj_bg().crop((0, 0, W, H))
    rib = _bj_ribbon("MINES", "TAP A GEM AGAIN TO CASH OUT")
    img.paste(rib, (0, 20), rib)
    gold, light = (250, 204, 21), (214, 222, 240)

    def row(y, items):
        widths = [_bj_pill(img, 0, 0, t, s, f, fg=fg, icon=ic, draw=False) for (t, s, f, fg, ic) in items]
        gap = 20
        x = (W - (sum(widths) + gap * (len(items) - 1))) // 2
        for (t, s, f, fg, ic), w in zip(items, widths):
            _bj_pill(img, x + w // 2, y, t, s, f, fg=fg, icon=ic)
            x += w + gap

    live = found > 0 and result is None
    row(296, [(f"MINES  {n_mines}", 28, _PILL, light, 0),
              (f"GEMS  {found}/{total}", 28, _PILL, light, 0),
              (fmt_mult(mult), 28, gold if live else _PILL, (40, 30, 0) if live else light, 0)])
    if found > 0:
        row(392, [(f"CASH OUT  {format_short(cashout)}", 36, _PILL, (255, 255, 255), 44)])
    else:
        row(392, [("PICK A TILE TO START", 34, _PILL, (255, 255, 255), 0)])
    bottom = [(f"BET {format_short(bet)}", 30, _PILL, light, 38)]
    if result:
        fg = (40, 30, 0) if tuple(result[1]) == gold else (255, 255, 255)
        bottom.append((result[0], 30, result[1], fg, 0))
    elif found < total:
        bottom.append((f"NEXT  {fmt_mult(nxt)}", 30, _PILL, light, 0))
    row(492, bottom)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class MinesGame(discord.ui.View):
    """25 grey tiles. Tap one to reveal it. Tap a revealed gem again to cash out."""

    def __init__(self, interaction: discord.Interaction, bet: int, n_mines: int):
        super().__init__(timeout=180)
        self.interaction = interaction
        self.user_id = interaction.user.id
        self.bet = bet
        self.n = n_mines
        self.total = MINES_TILES - n_mines
        self.mines = set(secrets.SystemRandom().sample(range(MINES_TILES), n_mines))
        self.revealed = []
        self.finished = False
        self.result = None
        self.hit = None
        self.note = ""
        ACTIVE_MINES[self.user_id] = self
        db.execute("UPDATE balances SET balance = balance - ? WHERE user_id = ?", (bet, self.user_id))
        db.execute("INSERT INTO bj_active (user_id, held) VALUES (?, ?) "
                   "ON CONFLICT(user_id) DO UPDATE SET held = excluded.held", (self.user_id, bet))
        db.commit()
        self.build_buttons()

    @property
    def mult(self) -> float:
        return mines_mult(self.n, len(self.revealed))

    @property
    def cashout(self) -> int:
        return int(self.bet * self.mult)                    # rounds down, never overpays

    def abort(self):
        """Something broke before the player saw the board: give the bet back."""
        if self.finished:
            return
        self.finished = True
        db.execute("UPDATE balances SET balance = balance + ? WHERE user_id = ?", (self.bet, self.user_id))
        db.execute("DELETE FROM bj_active WHERE user_id = ?", (self.user_id,))
        db.commit()
        ACTIVE_MINES.pop(self.user_id, None)
        self.stop()

    def finish(self, payout: int, hit=None):
        self.finished = True
        self.hit = hit
        db.execute("UPDATE balances SET balance = balance + ? WHERE user_id = ?", (payout, self.user_id))
        db.execute("DELETE FROM bj_active WHERE user_id = ?", (self.user_id,))
        db.commit()
        ACTIVE_MINES.pop(self.user_id, None)
        self.stop()
        net = payout - self.bet
        if hit is not None:
            self.result = (f"BOOM  -{format_short(self.bet)}", (200, 40, 56))
        elif not self.revealed:
            self.result = ("REFUNDED", (110, 118, 134))
        elif net >= 0:
            self.result = (f"CASHED OUT  +{format_short(net)}", (34, 160, 80))
        else:
            self.result = (f"CASHED OUT  -{format_short(-net)}", (200, 40, 56))

    # -- discord side
    def build_buttons(self):
        self.clear_items()
        gem = discord.PartialEmoji.from_str(GEMS)
        won = self.finished and self.hit is None and self.revealed
        for i in range(MINES_TILES):
            label, emoji, style = "\u200b", None, discord.ButtonStyle.secondary
            if i in self.revealed:
                label, emoji = None, gem
                if won:
                    style = discord.ButtonStyle.success
            elif self.finished and i in self.mines:
                label, emoji = None, "\N{COLLISION SYMBOL}" if i == self.hit else "\N{BOMB}"
                if i == self.hit:
                    style = discord.ButtonStyle.danger
            button = discord.ui.Button(label=label, emoji=emoji, style=style, row=i // 5, disabled=self.finished)
            button.callback = self._tile_callback(i)
            self.add_item(button)

    def _tile_callback(self, idx: int):
        async def callback(interaction: discord.Interaction):
            await self.on_tile(interaction, idx)
        return callback

    def text(self) -> str:
        lines = [f"**MINES {GEMS}**",
                 f"**Bet:** {format_short(self.bet)} {GEMS}",
                 f"**Mines:** {self.n}  \N{BULLET}  **Gems:** {len(self.revealed)}/{self.total}"]
        if self.note:
            lines.append(self.note)
        if self.finished:
            lines.append(f"**Balance:** {format_short(get_balance(self.user_id))} {GEMS}")
        elif self.revealed:
            lines.append("Tap a gem again to cash out.")
        return "\n".join(lines)

    async def payload(self):
        found = len(self.revealed)
        nxt = mines_mult(self.n, found + 1) if found < self.total else self.mult
        png = await asyncio.to_thread(render_mines, self.bet, self.n, found, self.total, self.mult, nxt,
                                      self.cashout, self.result)
        embed = discord.Embed(description=self.text(), color=EMBED_COLOR)
        embed.set_image(url="attachment://mines.png")
        return embed, discord.File(io.BytesIO(png), filename="mines.png")

    async def show(self, interaction: discord.Interaction):
        self.build_buttons()
        embed, file = await self.payload()
        await interaction.response.edit_message(embed=embed, attachments=[file], view=self)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not await game_allowed(interaction):
            return False
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This isn't your game. Start your own with `/mines`.", ephemeral=True)
            return False
        if self.finished:
            await interaction.response.send_message("This game is already over.", ephemeral=True)
            return False
        return True

    async def on_tile(self, interaction: discord.Interaction, idx: int):
        self.note = ""
        if idx in self.revealed:                            # second tap on a gem = cash out
            self.finish(self.cashout)
        elif idx in self.mines:
            self.finish(0, hit=idx)
        else:
            self.revealed.append(idx)
            if len(self.revealed) == self.total:            # every gem found
                self.note = "You found every gem!"
                self.finish(self.cashout)
        await self.show(interaction)

    async def on_timeout(self):
        if self.finished:
            return
        self.finish(self.cashout if self.revealed else self.bet)      # no answer = cash out (or refund if untouched)
        self.note = "Timed out, so you were cashed out automatically."
        self.build_buttons()
        try:
            embed, file = await self.payload()
            await self.interaction.edit_original_response(embed=embed, attachments=[file], view=self)
        except Exception as ex:
            print(f"Mines timeout update failed: {ex!r}")


def parse_bet(amount: str, balance: int, max_bet: int):
    """Returns (bet, error_text). error_text is None when the bet is fine."""
    bet = min(balance, max_bet) if amount.strip().lower() in ("all", "max") else parse_gems(amount)
    if bet is None:
        return None, "Invalid amount. Try something like `50m` or `5b`."
    if bet <= 0 or balance <= 0:
        return None, f"You don't have any gems to bet {GEMS}"
    if bet > max_bet:
        return None, f"The max bet is **{format_short(max_bet)} {GEMS}**."
    if bet > balance:
        return None, (f"**NOT ENOUGH GEMS {Z997}**\n\nYou tried to bet **{format_short(bet)} {GEMS}** but your balance is only "
                      f"**{format_short(balance)} {GEMS}**.")
    return bet, None


@client.tree.command(name="mines", description="Find gems, dodge the mines, cash out whenever you like")
@app_commands.describe(amount="Your bet, e.g. 50m or 5b (max 50b)", mines="How many mines are hidden (1-24)")
async def mines_command(interaction: discord.Interaction, amount: str, mines: app_commands.Range[int, 1, 24] = 3):
    if not await game_allowed(interaction):
        return
    uid = interaction.user.id
    if uid in ACTIVE_MINES or uid in ACTIVE_BJ:
        await interaction.response.send_message("You already have a game running. Finish it first.", ephemeral=True)
        return
    bet, error = parse_bet(amount, get_balance(uid), MINES_MAX_BET)
    if error:
        await interaction.response.send_message(error, ephemeral=True)
        return

    game = MinesGame(interaction, bet, mines)              # takes the bet and hides the mines
    try:
        await interaction.response.defer(ephemeral=BJ_EPHEMERAL)
        embed, file = await game.payload()
        await interaction.followup.send(embed=embed, file=file, view=game, ephemeral=BJ_EPHEMERAL)
    except Exception as ex:
        print(f"Mines start error: {ex!r}")
        game.abort()
        try:
            await interaction.followup.send("Something went wrong starting your game. Your gems were returned.", ephemeral=True)
        except discord.HTTPException:
            pass


# ================================================================ COINFLIP (just for fun, no gems)
COIN_SIDES = {"gold": ((250, 204, 21), (180, 135, 8), (255, 236, 140)),
              "silver": ((196, 204, 216), (120, 130, 148), (240, 244, 250))}


def _coin_face(side: str):
    fill, rim, shine = COIN_SIDES[side]
    im = Image.new("RGBA", (400, 400), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.ellipse((0, 0, 399, 399), fill=rim)
    d.ellipse((22, 22, 377, 377), fill=fill)
    d.ellipse((52, 52, 347, 347), outline=shine, width=10)
    d.text((200, 200), side.upper(), font=_bj_font(78), fill=rim, anchor="mm")
    return im


def render_coinflip(side: str):
    """Returns (gif_bytes, png_bytes, seconds) for a coin landing on `side`."""
    W, H, frames_n, frame_ms = 420, 420, 45, 50
    faces = {name: _coin_face(name) for name in COIN_SIDES}
    half_turns = 12 if side == "gold" else 13                 # even = gold up, odd = silver up

    def frame(t):
        angle = (1 - (1 - t) ** 2) * half_turns * math.pi
        cos = math.cos(angle)
        up = "gold" if cos >= 0 else "silver"
        img = Image.new("RGBA", (W, H), _BG + (255,))
        d = ImageDraw.Draw(img)
        lift = math.sin(math.pi * t)
        spread = int(90 - 40 * lift)
        d.ellipse((W // 2 - spread, 375, W // 2 + spread, 395), fill=(8, 9, 14))
        height = max(12, int(200 * abs(cos)))
        cy = int(265 - 140 * lift)
        coin = faces[up].resize((200, height), Image.LANCZOS)
        edge = Image.new("RGBA", coin.size, COIN_SIDES[up][1] + (255,))
        img.paste(edge, ((W - 200) // 2, cy - height // 2 + 10), coin)
        img.alpha_composite(coin, ((W - 200) // 2, cy - height // 2))
        return img.convert("RGB")

    imgs = [frame(k / (frames_n - 1)) for k in range(frames_n)]
    sample = Image.new("RGB", (800, 400), _BG)                # one palette, so colours don't flicker
    for i, face in enumerate(faces.values()):
        sample.paste(face, (i * 400, 0), face)
    master = sample.quantize(colors=200, method=2, dither=0)
    seq = [im.quantize(palette=master, dither=0) for im in imgs]
    gif, png = io.BytesIO(), io.BytesIO()
    seq[0].save(gif, format="GIF", save_all=True, append_images=seq[1:],
                duration=[frame_ms] * (frames_n - 1) + [30000], loop=0, disposal=1)
    imgs[-1].save(png, format="PNG")
    return gif.getvalue(), png.getvalue(), frames_n * frame_ms / 1000 + 0.3


@client.tree.command(name="coinflip", description="Flip a gold and silver coin, just for fun")
@app_commands.describe(pick="Optional: call a side before it lands")
@app_commands.choices(pick=[app_commands.Choice(name="Gold", value="gold"),
                            app_commands.Choice(name="Silver", value="silver")])
async def coinflip(interaction: discord.Interaction, pick: app_commands.Choice[str] = None):
    side = secrets.choice(tuple(COIN_SIDES))
    await interaction.response.defer(thinking=True)
    gif, png, secs = await asyncio.to_thread(render_coinflip, side)
    title = "**COINFLIP**" + (f"\nYou called **{pick.name}**" if pick else "")
    embed = discord.Embed(description=f"{title}\nFlipping...", color=EMBED_COLOR)
    embed.set_image(url="attachment://coin.gif")
    await interaction.followup.send(embed=embed, file=discord.File(io.BytesIO(gif), filename="coin.gif"))
    await asyncio.sleep(secs)
    text = f"{title}\nIt landed on **{side.title()}**!"
    if pick:
        text += " You called it!" if pick.value == side else " Not this time."
    embed = discord.Embed(description=text, color=EMBED_COLOR)
    embed.set_image(url="attachment://coin.png")
    await interaction.edit_original_response(
        embed=embed, attachments=[discord.File(io.BytesIO(png), filename="coin.png")])


# ---------------------------------------------------------------- events
@client.tree.command(name="inviteban", description="Block or restore future invite rewards for a member")
@app_commands.default_permissions(administrator=True)
@app_commands.describe(user="Member to disqualify or restore", banned="True to block, False to restore")
async def inviteban(interaction: discord.Interaction, user: discord.Member, banned: bool):
    if interaction.guild_id != SERVER_ID or not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("Server admins only.", ephemeral=True)
    with db:
        if banned:
            db.execute("INSERT OR IGNORE INTO event_banned VALUES (?)", (user.id,))
        else:
            db.execute("DELETE FROM event_banned WHERE user_id=?", (user.id,))
    state = "blocked" if banned else "restored"
    await interaction.response.send_message(
        f"Future invite rewards {state} for {user.mention}. Past payouts are unchanged.", ephemeral=True)


@client.event
async def on_member_join(member):
    if member.guild.id == SERVER_ID:
        if not member.bot:
            request_rank(member.id)
        await track_join(member)


@client.event
async def on_member_remove(member):
    if member.guild.id == SERVER_ID:
        first_visit(member.id)  # also covers members who left during startup


@client.event
async def on_member_update(before, after):
    if after.guild.id != SERVER_ID or after.bot:
        return
    if barred(after) and not barred(before):
        for games in (ACTIVE_BJ, ACTIVE_MINES):
            game = games.get(after.id)
            if game:
                game.abort()  # refund outstanding stake
                try:
                    await game.interaction.edit_original_response(
                        content="Game cancelled. Your stake was refunded.", embed=None, attachments=[], view=None)
                except discord.HTTPException:
                    pass
    if member_ranks(before) != member_ranks(after):
        request_rank(after.id)


# ---------------------------------------------------------------- automatic chat games
CHAT_GAME_CHANNEL = 15
ROUND_SECONDS = 120
GUESS_PRIZE = 25_000_000
COLORS = ("Red", "Orange", "Yellow", "Green", "Blue", "Purple")
COLOR_ICONS = ("🔴", "🟠", "🟡", "🟢", "🔵", "🟣")
_chat_lock = asyncio.Lock()
_round_timer = None


def color_icon(guild, index):
    return server_emoji(guild, f"GM{index + 1}", COLOR_ICONS[index])


def make_question(mode):
    if mode == "Number":
        answer = str(secrets.randbelow(10) + 1)
        prompt = "Guess the correct **Number** (1–10)"
    else:
        answer = secrets.choice(COLORS)
        prompt = "Guess the correct **Color**"
    return answer, f"{prompt}\n**Prize:** {format_short(GUESS_PRIZE)} {GEMS}"


def chat_matches(answer, message):
    guess = message.content.strip().casefold()
    if answer.isdecimal():
        return guess == answer
    index = COLORS.index(answer)
    icon = color_icon(message.guild, index)
    return guess in {answer.casefold(), icon.casefold(), COLOR_ICONS[index]}


def open_round():
    return db.execute("SELECT trigger_id, answer, prize, prompt_id, expires FROM chat_rounds "
                      "WHERE winner_id IS NULL AND expires > 0 ORDER BY trigger_id DESC LIMIT 1").fetchone()


def finish_round(row, uid=None):
    # Claim and balance credit commit together. A timeout or second guess cannot pay again.
    with db:
        claimed = db.execute("UPDATE chat_rounds SET winner_id=?, expires=0 "
                             "WHERE trigger_id=? AND winner_id IS NULL AND expires>0",
                             (uid, row[0])).rowcount
        if claimed and uid is not None:
            credit(uid, row[2])
    return bool(claimed)


async def announce_round(channel, row, uid=None):
    _, answer, prize, prompt_id, _ = row
    mode = "number" if answer.isdecimal() else "color"
    text = f"The correct {mode} was **{answer}**"
    if uid is None:
        text += "\nTime's up! Nobody won this round."
    else:
        text += f"\n**Winner:** <@{uid}>\n**Prize:** {format_short(prize)} {GEMS}"
    try:
        await channel.send(text, allowed_mentions=NO_PINGS)
    except discord.HTTPException as exc:
        print(f"Could not announce game {prompt_id}: {exc}")


async def expire_round(channel, row):
    await asyncio.sleep(max(0, row[4] - time.time()))
    async with _chat_lock:
        if finish_round(row):
            await announce_round(channel, row)


def schedule_expiry(channel, row):
    global _round_timer
    if _round_timer and not _round_timer.done():
        _round_timer.cancel()
    _round_timer = asyncio.create_task(expire_round(channel, row))


async def start_round(message):
    next_mode = db.execute("SELECT value FROM meta WHERE key='chat_next_mode'").fetchone()
    mode = next_mode[0] if next_mode else "Color"
    answer, text = make_question(mode)
    try:
        prompt = await message.channel.send(text, allowed_mentions=NO_PINGS)
    except discord.HTTPException as exc:
        print(f"Could not post chat game, will retry on next message: {exc}")
        return
    row = (message.id, answer, GUESS_PRIZE, prompt.id, int(time.time()) + ROUND_SECONDS)
    with db:
        db.execute("INSERT INTO chat_rounds(trigger_id,answer,prize,prompt_id,expires) "
                   "VALUES (?, ?, ?, ?, ?)", row)
        db.execute("INSERT OR REPLACE INTO meta VALUES ('chat_until_game', ?)",
                   (str(random.randint(50, 100)),))
        db.execute("INSERT OR REPLACE INTO meta VALUES ('chat_next_mode', ?)",
                   ("Color" if mode == "Number" else "Number",))
    schedule_expiry(message.channel, row)


async def handle_chat(message):
    # The countdown and open round survive restarts in the same DB as balances.
    async with _chat_lock:
        with db:
            if not pay_post(message):
                return
            counter = db.execute("SELECT value FROM meta WHERE key='chat_until_game'").fetchone()
            remaining = max(0, (int(counter[0]) if counter else random.randint(50, 100)) - 1)
            db.execute("INSERT OR REPLACE INTO meta VALUES ('chat_until_game', ?)", (str(remaining),))
            db.execute("INSERT INTO giveaway_activity VALUES (?, ?) "
                       "ON CONFLICT(user_id) DO UPDATE SET chatted_at=MAX(chatted_at, excluded.chatted_at)",
                       (message.author.id, int(message.created_at.timestamp())))
            counter = db.execute("SELECT value FROM meta WHERE key='chat_until_giveaway'").fetchone()
            giveaway_remaining = max(0, (int(counter[0]) if counter else random.randint(150, 200)) - 1)
            db.execute("INSERT OR REPLACE INTO meta VALUES ('chat_until_giveaway', ?)",
                       (str(giveaway_remaining),))
        row = open_round()
        if row:
            uid = None
            if (message.id > row[3] and time.time() < row[4]
                    and chat_matches(row[1], message)):
                uid = message.author.id
            # On a very busy channel the next prompt also closes an unanswered round.
            if uid is not None or not remaining or time.time() >= row[4]:
                if finish_round(row, uid):
                    await announce_round(message.channel, row, uid)
        if not remaining:
            await start_round(message)
        if not giveaway_remaining:
            amount = GIVEAWAY_RANDOM.choices(AUTO_AMOUNTS, weights=AUTO_AMOUNT_ODDS)[0]
            winners = GIVEAWAY_RANDOM.choices(AUTO_WINNERS, weights=AUTO_WINNER_ODDS)[0]
            try:
                await post_giveaway(message.channel, message.id, amount, winners)
            except discord.HTTPException as exc:
                print(f"Could not post automatic giveaway: {exc}")


# ---------------------------------------------------------------- chat giveaways
GIVEAWAY_BANNER_URL = "https://example.com/banner.png"
GIVEAWAY_BANNER_FILE = "giveaway_banner.png"
GIVEAWAY_SECONDS = 5 * 60
RECENT_CHAT_SECONDS = 10 * 60
TOP_HOST_ROLE_ID = 38
GIVEAWAY_RANDOM = secrets.SystemRandom()
AUTO_AMOUNTS = (10_000_000, 25_000_000, 50_000_000, 100_000_000, 250_000_000)
AUTO_AMOUNT_ODDS = (50, 25, 20, 4, 1)
AUTO_WINNERS = (1, 2, 3, 4)
AUTO_WINNER_ODDS = (50, 25, 20, 5)
RANK_ENTRY_WEIGHTS = {rank[1]: weight for weight, rank in enumerate(RANKS, 1)}


def get_giveaway(giveaway_id):
    cursor = db.cursor()
    cursor.row_factory = sqlite3.Row
    return cursor.execute("SELECT * FROM giveaways WHERE id=?", (giveaway_id,)).fetchone()


def giveaway_embed(giveaway):
    host = giveaway["host_id"]
    amount = giveaway["amount"]
    amount_label = millions(amount) if amount % 1_000_000 else format_short(amount)
    text = (f"**Amount:** {amount_label} {GEMS}\n"
            f"**Winners:** {giveaway['winner_count']}\n")
    text += f"**Hosted by:** {client.user.mention if host is None else f'<@{host}>'}\n"
    result = giveaway["result"]
    if result is None:
        text += (f"\nEnter by reacting to the message {H11} {GEMS}\n\n"
                 f"Higher Rank More Entries {E20}")
        if host is None:                                    # hosted giveaways are open to everyone
            text += f"\nRecent chatters only {E28}"
        return discord.Embed(title="Giveaway", description=text, color=EMBED_COLOR)

    payouts = json.loads(result)
    if payouts is None:
        text += "\nThis giveaway was cancelled."
    elif not payouts:
        text += "\nNo eligible entries."
    else:
        winners = "\n".join(f"<@{uid}> — {millions(gems)} {GEMS}" for uid, gems in payouts)
        text += f"\n**Results**\n{winners}"
    if not payouts and host is not None:
        text += "\nThe prize pool was refunded."
    return discord.Embed(title="Giveaway ended", description=text, color=EMBED_COLOR)


async def giveaway_message(giveaway):
    """The banner embed, the info embed, and the banner file to attach."""
    banner = discord.Embed(color=EMBED_COLOR)
    files = []
    data = await load_cached(GIVEAWAY_BANNER_FILE, GIVEAWAY_BANNER_URL)
    if data:
        banner.set_image(url="attachment://giveaway_banner.png")
        files.append(discord.File(io.BytesIO(data), filename="giveaway_banner.png"))
    else:
        banner.set_image(url=GIVEAWAY_BANNER_URL)
    return [banner, giveaway_embed(giveaway)], files


def finish_giveaway(giveaway_id, guild=None, *, cancel=False):
    with db:
        giveaway = get_giveaway(giveaway_id)
        if giveaway["result"] is not None:
            return
        host, amount = giveaway["host_id"], giveaway["amount"]
        payouts = None if cancel or giveaway["message_id"] is None else []
        if payouts is not None:
            entries = db.execute("SELECT user_id, weight FROM giveaway_entries WHERE giveaway_id=?",
                                 (giveaway_id,)).fetchall()
            eligible = {uid: weight for uid, weight in entries if guild.get_member(uid) is not None}
            winners = []
            while eligible and len(winners) < giveaway["winner_count"]:
                uid = GIVEAWAY_RANDOM.choices(list(eligible), weights=list(eligible.values()))[0]
                winners.append(uid)
                del eligible[uid]
            if winners:
                share, remainder = divmod(amount, len(winners))
                payouts = [(uid, share + (index < remainder)) for index, uid in enumerate(winners)]
                for uid, gems in payouts:
                    credit(uid, gems)
                if host is not None:
                    db.execute("INSERT INTO giveaway_hosts VALUES (?, ?) ON CONFLICT(user_id) "
                               "DO UPDATE SET total=total + excluded.total", (host, amount))
        if not payouts and host is not None:
            credit(host, amount)
        db.execute("UPDATE giveaways SET result=?, announced=(message_id IS NULL) WHERE id=?",
                   (json.dumps(payouts), giveaway_id))
        db.execute("DELETE FROM giveaway_entries WHERE giveaway_id=?", (giveaway_id,))


async def post_giveaway(channel, giveaway_id, amount, winners, host=None):
    # Reserve the prize pool before awaiting Discord. Settlement pays or refunds it once.
    with db:
        created = db.execute(
            "INSERT OR IGNORE INTO giveaways(id,host_id,amount,winner_count,ends_at) VALUES (?,?,?,?,?)",
            (giveaway_id, host, amount, winners, int(time.time()) + GIVEAWAY_SECONDS)).rowcount
        if not created:
            return None
        if host is not None and not db.execute(
                "UPDATE balances SET balance=balance-? WHERE user_id=? AND balance>=?",
                (amount, host, amount)).rowcount:
            db.execute("DELETE FROM giveaways WHERE id=?", (giveaway_id,))
            return None

    try:
        embeds, files = await giveaway_message(get_giveaway(giveaway_id))
        message = await channel.send(embeds=embeds, files=files, allowed_mentions=NO_PINGS)
        with db:
            active = db.execute("UPDATE giveaways SET message_id=? WHERE id=? AND result IS NULL",
                                (message.id, giveaway_id)).rowcount
            if not active:
                db.execute("UPDATE giveaways SET message_id=?, announced=0 WHERE id=?",
                           (message.id, giveaway_id))
                return None
            if host is None:
                db.execute("UPDATE meta SET value=? WHERE key='chat_until_giveaway'",
                           (str(random.randint(150, 200)),))
        await message.add_reaction(discord.PartialEmoji.from_str(GEMS))
        return message
    except discord.HTTPException:
        finish_giveaway(giveaway_id, cancel=True)
        raise


@client.event
async def on_raw_reaction_add(payload):
    member = payload.member
    if (payload.channel_id != CHAT_GAME_CHANNEL or payload.guild_id != SERVER_ID
            or payload.emoji.id not in (GEM_EMOJI_ID, OLD_GEM_ID) or member is None or member.bot):
        return
    now = int(time.time())
    weight = max((RANK_ENTRY_WEIGHTS.get(role.id, 1) for role in member.roles), default=1)
    with db:
        # Bot giveaways need a recent chat message. Member-hosted ones don't.
        db.execute("""INSERT OR IGNORE INTO giveaway_entries
            SELECT id, ?, ? FROM giveaways
            WHERE message_id=? AND result IS NULL AND ends_at>?
              AND (host_id!=? OR (host_id IS NULL AND EXISTS (
                  SELECT 1 FROM giveaway_activity WHERE user_id=? AND chatted_at>=?)))""",
                   (member.id, weight, payload.message_id, now, member.id,
                    member.id, now - RECENT_CHAT_SECONDS))


def remove_giveaway_entries(payload, user_id=None):
    if payload.channel_id != CHAT_GAME_CHANNEL or payload.guild_id != SERVER_ID:
        return
    emoji = getattr(payload, "emoji", None)
    if emoji is not None and emoji.id not in (GEM_EMOJI_ID, OLD_GEM_ID):
        return
    with db:
        db.execute("""DELETE FROM giveaway_entries WHERE giveaway_id IN (
            SELECT id FROM giveaways WHERE message_id=? AND result IS NULL AND ends_at>?)
            AND (? IS NULL OR user_id=?)""", (payload.message_id, int(time.time()), user_id, user_id))


@client.event
async def on_raw_reaction_remove(payload):
    remove_giveaway_entries(payload, payload.user_id)


@client.event
async def on_raw_reaction_clear(payload):
    remove_giveaway_entries(payload)


@client.event
async def on_raw_reaction_clear_emoji(payload):
    remove_giveaway_entries(payload)


def cancel_deleted_giveaways(payload, message_ids):
    if payload.guild_id == SERVER_ID and payload.channel_id == CHAT_GAME_CHANNEL:
        for message_id in message_ids:
            row = db.execute("SELECT id FROM giveaways WHERE message_id=? AND result IS NULL",
                             (message_id,)).fetchone()
            if row:
                finish_giveaway(row[0], cancel=True)


@client.event
async def on_raw_message_delete(payload):
    cancel_deleted_giveaways(payload, (payload.message_id,))


@client.event
async def on_raw_bulk_message_delete(payload):
    cancel_deleted_giveaways(payload, payload.message_ids)


async def sync_top_host_role(guild):
    role = guild.get_role(TOP_HOST_ROLE_ID)
    if role is None or not role.is_assignable():
        return
    eligible = []
    for (uid,) in db.execute("SELECT user_id FROM giveaway_hosts ORDER BY total DESC, user_id"):
        member = guild.get_member(uid)
        if member is not None:
            eligible.append(member)
            if len(eligible) == 3:
                break
    recipients = {member.id for member in eligible}
    holders = {member.id for member in role.members}
    for member in role.members:
        if member.id not in recipients:
            await member.remove_roles(role, reason="Top giveaway hosts")
    for member in eligible:
        if member.id not in holders:
            await member.add_roles(role, reason="Top giveaway hosts")


async def giveaway_loop():
    next_role_sync = 0
    while not client.is_closed():
        await client.wait_until_ready()
        guild = client.get_guild(SERVER_ID)
        if guild is not None:
            due = db.execute("SELECT id, host_id FROM giveaways WHERE result IS NULL AND ends_at<=?",
                             (int(time.time()),)).fetchall()
            for giveaway_id, host in due:
                finish_giveaway(giveaway_id, guild)
                if host is not None:
                    next_role_sync = 0

            channel = client.get_partial_messageable(CHAT_GAME_CHANNEL, guild_id=SERVER_ID)
            pending = db.execute("SELECT id, message_id FROM giveaways "
                                 "WHERE result IS NOT NULL AND announced=0").fetchall()
            for giveaway_id, message_id in pending:
                try:
                    embeds, files = await giveaway_message(get_giveaway(giveaway_id))
                    await channel.get_partial_message(message_id).edit(
                        embeds=embeds, attachments=files, allowed_mentions=NO_PINGS)
                except discord.NotFound:
                    pass  # The giveaway message was deleted.
                except discord.HTTPException as exc:
                    print(f"Could not update giveaway {giveaway_id}: {exc}")
                    continue
                with db:
                    db.execute("UPDATE giveaways SET announced=1 WHERE id=?", (giveaway_id,))

            if time.monotonic() >= next_role_sync:
                next_role_sync = time.monotonic() + 60
                try:
                    await sync_top_host_role(guild)
                except discord.HTTPException as exc:
                    print(f"Could not sync top giveaway hosts: {exc}")
        await asyncio.sleep(5)


giveaway_commands = app_commands.Group(name="giveaway", description="Run a gem giveaway", guild_only=True)


@giveaway_commands.command(name="host", description="Fund a giveaway prize pool from your gem balance")
@app_commands.describe(amount="Total prize pool between 10M and 1B, e.g. 25m", winners="Number of winners (1–5)")
async def host_giveaway(interaction: discord.Interaction, amount: str, winners: app_commands.Range[int, 1, 5]):
    if interaction.guild_id != SERVER_ID:
        await interaction.response.send_message("Giveaways are available in the bank server.", ephemeral=True)
        return
    gems = tip_amount(amount)
    if gems is None or not 10_000_000 <= gems <= 1_000_000_000:
        await interaction.response.send_message("Enter a prize pool between 10M and 1B gems.", ephemeral=True)
        return
    channel = interaction.guild.get_channel(CHAT_GAME_CHANNEL)
    if channel is None:
        await interaction.response.send_message("The giveaway channel is unavailable.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        message = await post_giveaway(channel, interaction.id, gems, winners, interaction.user.id)
    except discord.HTTPException as exc:
        print(f"Could not post hosted giveaway: {exc}")
        await interaction.followup.send("The giveaway could not be posted. Your prize pool was refunded.",
                                        ephemeral=True)
        return
    if message is None:
        await interaction.followup.send("Could not start this giveaway. Check your gem balance.", ephemeral=True)
        return
    await interaction.followup.send(f"Your giveaway is live: {message.jump_url}", ephemeral=True)


client.tree.add_command(giveaway_commands)


def millions(gems):
    whole, remainder = divmod(gems, 1_000_000)
    fraction = f".{remainder:06d}".rstrip("0") if remainder else ""
    return f"{whole}{fraction}M"


@client.tree.command(name="top-hosts", description="See the top five gem giveaway hosts and your total")
@app_commands.guild_only()
async def top_hosts(interaction: discord.Interaction):
    if interaction.guild_id != SERVER_ID:
        await interaction.response.send_message("Giveaways are available in the bank server.", ephemeral=True)
        return
    rows = db.execute("SELECT user_id, total FROM giveaway_hosts ORDER BY total DESC, user_id LIMIT 5").fetchall()
    lines = [f"{index}. <@{uid}> **{millions(total)} {GEMS}**"
             for index, (uid, total) in enumerate(rows, 1)]
    own = db.execute("SELECT total FROM giveaway_hosts WHERE user_id=?", (interaction.user.id,)).fetchone()
    board = "\n".join(lines) if lines else "No hosted giveaways have paid out yet."
    await interaction.response.send_message(f"{board}\n\n**YOU:** {millions(own[0] if own else 0)} {GEMS}",
                                            allowed_mentions=NO_PINGS, ephemeral=True)


@client.event
async def on_message(message: discord.Message):
    if message.author.bot or message.webhook_id:
        return
    cid = message.channel.id
    if cid == BANK_CHANNEL_ID:
        await asyncio.sleep(0.1)
        await delete_post(message)
    elif cid in CHAT_RATES and not message.is_system():
        if cid in PHOTO_CHANNELS and not has_photo(message.attachments):
            await delete_post(message)
            return
        if cid == CHAT_GAME_CHANNEL:
            await handle_chat(message)
        else:
            with db:
                pay_post(message)


@client.event
async def on_raw_message_edit(payload):
    # Removing the only picture cannot leave a text post. Never pay for edits.
    if payload.channel_id not in PHOTO_CHANNELS or "attachments" not in payload.data:
        return
    channel = client.get_channel(payload.channel_id)
    if not channel:
        return
    try:
        msg = await channel.fetch_message(payload.message_id)
    except discord.HTTPException:
        return
    if not msg.author.bot and not msg.webhook_id and not has_photo(msg.attachments):
        await delete_post(msg)


async def find_panel(channel):
    """Finds the bank panel message already posted, so it isn't reposted every restart."""
    async for msg in channel.history(limit=50):
        if msg.author == client.user and msg.embeds:
            return msg
    return None


@client.event
async def on_ready():
    print(f"Logged in as {client.user}")
    use_new_gem_emoji()
    guild = client.get_guild(SERVER_ID)
    if guild:
        with db:
            db.executemany("INSERT OR IGNORE INTO event_seen VALUES (?)",
                           ((m.id,) for m in guild.members))
        async with _chat_lock:
            active = open_round()
            chat = guild.get_channel(CHAT_GAME_CHANNEL)
            if active and chat:
                schedule_expiry(chat, active)
        await prime_invites(guild)
        for member in guild.members:
            if not member.bot and member_ranks(member) != {rank_for(get_balance(member.id))[1]}:
                request_rank(member.id)
    else:
        print("Server not found. Check SERVER_ID.")
    try:
        channel = client.get_channel(BANK_CHANNEL_ID) or await client.fetch_channel(BANK_CHANNEL_ID)

        # Embed 1: the BANK image (saved locally so the link expiring doesn't matter)
        banner = await load_cached(BANK_IMAGE_FILE, BANK_IMAGE_URL)
        embed1 = discord.Embed(color=EMBED_COLOR)
        files = []
        if banner:
            embed1.set_image(url="attachment://bank_banner.png")
            files = [discord.File(io.BytesIO(banner), filename="bank_banner.png")]
        else:
            embed1.set_image(url=BANK_IMAGE_URL)

        # Embed 2: info text
        embed2 = discord.Embed(
            description=(
                "Deposit, withdraw, and earn gems through giveaways and chatting. "
                f"Withdraw anytime for PS99 {Z99}\n\n"
                "**Daily Interest:** 0.75%\n"
                f"[**Interest Calculator**]({CALCULATOR_URL})\n\n"
                f"**Question?** Contact {QUESTIONS_URL}"
            ),
            color=EMBED_COLOR,
        )

        panel = await find_panel(channel)
        if panel:
            await panel.edit(embeds=[embed1, embed2], attachments=files, view=BankView())
            print("Bank panel refreshed.")
            return
        await channel.send(embeds=[embed1, embed2], files=files, view=BankView())
        print("Bank embeds posted.")
    except discord.Forbidden:
        print("ERROR: Missing permissions in the bank channel (View Channel, Send Messages, Embed Links, Attach Files, Read Message History).")
    except Exception as e:
        print(f"ERROR: {e!r}")


if __name__ == "__main__":
    if not os.environ.get("DISCORD_TOKEN", "").strip():
        raise SystemExit("Set DISCORD_TOKEN in the environment before starting.")
    client.run(os.environ["DISCORD_TOKEN"].strip())
