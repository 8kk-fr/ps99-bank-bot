

import asyncio
import json
import os
import time
import urllib.error
import urllib.request

MAIL_API_URL = "https://ps99.biggamesapi.io/v1/account/mail"
USERS_API_URL = "https://users.roblox.com/v1/usernames/users"
OUTBOX_FILE = os.environ.get("PS99_OUTBOX_FILE", "ps99_outbox.jsonl")
REQUEST_TIMEOUT = 20


class MailboxError(Exception):
    def __init__(self, message, status=None, retry_after=None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


def _request(url, *, data=None, headers=None, timeout=REQUEST_TIMEOUT):
    req = urllib.request.Request(
        url,
        data=data,
        headers=headers or {},
        method="POST" if data is not None else "GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        retry_after = None
        if exc.headers:
            value = exc.headers.get("Retry-After")
            try:
                retry_after = float(value) if value is not None else None
            except ValueError:
                retry_after = None
        body = exc.read().decode("utf-8", "replace")[:300]
        raise MailboxError(f"HTTP {exc.code}: {body}", exc.code, retry_after) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise MailboxError(f"Request failed: {exc}") from exc
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise MailboxError(f"Invalid JSON from {url}: {raw[:200]}") from exc


def fetch_mailbox(token, timeout=REQUEST_TIMEOUT):
    """Blocking GET of the authenticated account's mail log. Returns the MailEntry list."""
    if not token:
        raise MailboxError("PS99_ACCESS_TOKEN is not set")
    body = _request(
        MAIL_API_URL,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        timeout=timeout,
    )
    if not isinstance(body, dict) or body.get("status") != "ok":
        error = body.get("error") if isinstance(body, dict) else body
        raise MailboxError(f"API error: {error}")
    entries = (body.get("data") or {}).get("entries")
    return entries if isinstance(entries, list) else []


async def get_mailbox(token, timeout=REQUEST_TIMEOUT):
    """Async wrapper so the bot's event loop is not blocked by urllib."""
    return await asyncio.to_thread(fetch_mailbox, token, timeout)


def resolve_roblox_ids(usernames, timeout=REQUEST_TIMEOUT):
    """Map lowercase Roblox usernames to user IDs via Roblox's public lookup.

    Names that do not resolve are simply absent from the result.
    """
    names = sorted({str(n).strip() for n in usernames if n and str(n).strip()})
    if not names:
        return {}
    payload = json.dumps({"usernames": names, "excludeBannedUsers": False}).encode("utf-8")
    body = _request(
        USERS_API_URL,
        data=payload,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        timeout=timeout,
    )
    result = {}
    for row in body.get("data", []) if isinstance(body, dict) else []:
        requested = str(row.get("requestedUsername") or row.get("name") or "").lower()
        uid = row.get("id")
        if requested and isinstance(uid, int):
            result[requested] = uid
    return result


def enqueue_instruction(entry, path=None):
    """Append one withdrawal mail instruction to the outbox. Returns the stored record."""
    path = path or os.environ.get("PS99_OUTBOX_FILE", OUTBOX_FILE)
    record = dict(entry)
    record.setdefault("created_at", int(time.time()))
    line = json.dumps(record, separators=(",", ":")) + "\n"
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())
    return record
