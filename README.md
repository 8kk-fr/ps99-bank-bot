# PS99 Bank Bot

A Discord bank for Pet Simulator 99 gems. The bot keeps balances in SQLite (`bank.db`), tracks deposits and withdrawals made by PS99 mail, and also includes interest, giveaways, blackjack, mines, chat games and tickets.

This public copy has server-specific IDs, emoji IDs, banner URLs and the trade account name replaced with placeholders (`0`, `TradeAccount`, `https://example.com/banner.png`). Fill in your own values in `bot_2_1.py` and `ps99_sender.py` before running.

## How deposits and withdrawals work

**Deposit**

1. A member runs `/link` with their Roblox username and clicks **Deposit**, which records a pending deposit for that Roblox account.
2. They mail gems in PS99 to the trade account (`TRADE_ACCOUNT`).
3. The bot polls the official read-only PS99 mailbox API (`GET https://ps99.biggamesapi.io/v1/account/mail`) using `PS99_ACCESS_TOKEN`, matches incoming mail by Roblox user ID or display name, credits the balance once per mail UUID, and DMs the member.

**Withdraw**

1. A member opens the withdrawal modal with their Roblox username and amount. The gems are deducted immediately and the request is posted in the admin withdrawals channel.
2. The bot queues a `send_ps99_mail` instruction in `ps99_outbox.jsonl` and marks the withdrawal `awaiting_mail`. Admins can still Confirm/Reject while it is `pending`; once queued for mail only the mailbox confirmation can settle it.
3. `ps99_sender.py` runs as a separate process, tails the outbox, and sends the in-game mail from the trade account with `pyautogui` (mouse and keyboard only, no executor or injection).
4. When the outbound mail appears in the PS99 mailbox, the bot marks the withdrawal `paid` and DMs the member. If the mail is not confirmed within 24 hours, the withdrawal is marked `failed` and the gems are refunded automatically.

If `PS99_ACCESS_TOKEN` is not set (or `AUTO_WITHDRAW = False` in `bot_2_1.py`), mailbox polling stays idle and withdrawals fall back to the old admin-only Confirm/Reject flow.

## Setup

```powershell
pip install -r requirements.txt
```

1. Fill in the placeholder Discord channel IDs, role IDs, emoji IDs, banner URLs and `TRADE_ACCOUNT` in `bot_2_1.py`. Set `expected_from` in `ps99_sender_config.json` (or the default in `ps99_sender.py`) to the same trade account name.
2. Enable **Server Members** and **Message Content** intents in the Discord developer portal for your bot.
3. Set the environment variables:

```powershell
$env:DISCORD_TOKEN = "your-discord-bot-token"
$env:PS99_ACCESS_TOKEN = "your-trade-account-oauth-token"
# optional; must match the sender --outbox path if you change it
$env:PS99_OUTBOX_FILE = "ps99_outbox.jsonl"
python bot_2_1.py
```

`PS99_ACCESS_TOKEN` is an OAuth token for the trade account with scope `player-data:pet-simulator-99:mail:read`. Keep `bank.db` in the working directory and run only one bot instance.

## Withdrawal sender

Run on the machine with Roblox open and the trade account logged in, from the same folder as the bot (or point `--outbox` at the bot's outbox file):

```powershell
python ps99_sender.py --calibrate   # hover each mailbox UI point, press Enter
python ps99_sender.py --dry-run     # show queued instructions, send nothing
python ps99_sender.py               # tail the outbox and send mail
```

Other flags: `--once` (process queued lines and exit), `--status`, and `--resolve-sent <withdrawal_id>` / `--resolve-failed <withdrawal_id>` after a send was interrupted. Recalibrate whenever the Roblox window moves or the UI scale changes.
