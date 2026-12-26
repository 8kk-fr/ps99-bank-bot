#!/usr/bin/env python3

import argparse
import ctypes
import hashlib
import json
import os
import re
import subprocess
import sys
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(BASE_DIR, "ps99_sender_config.json")
STATE_FILE = os.path.join(BASE_DIR, "ps99_sender_state.json")
LOCK_FILE = os.path.join(BASE_DIR, "ps99_sender.lock")
OUTBOX_FILE = os.path.join(BASE_DIR, "ps99_outbox.jsonl")  # must match bot PS99_OUTBOX_FILE
POLL_SECONDS = 1.0
ROBLOX_NAME_RE = re.compile(r"[A-Za-z0-9_]{3,20}")
MAX_DIAMONDS = 9_999_999_999_999_999

POINT_ORDER = [
    ("open_mailbox", "the in-game PS99 mailbox / send-mail button"),
    ("send_tab", "the 'Send' tab in the mailbox (skip if the mailbox opens on it)"),
    ("recipient_field", "the recipient username text field"),
    ("amount_field", "the gem amount text field"),
    ("send_button", "the Send button that submits the mail"),
    ("confirm_button", "the second confirm button, if one appears (skip if none)"),
    ("close_mailbox", "the mailbox close button (skip if you set close_key)"),
]
REQUIRED_POINTS = ("open_mailbox", "recipient_field", "amount_field", "send_button")
AMBIGUOUS_STAGES = ("sending", "send_clicked", "sent")


class SenderError(Exception):
    pass


# ---------------------------------------------------------------- config / state files
def default_config():
    return {
        "window_title": "Roblox",
        "expected_from": "TradeAccount",
        "points": {name: None for name, _ in POINT_ORDER},
        "delays": {
            "after_focus": 0.4,
            "after_open": 1.5,
            "after_tab": 0.6,
            "after_field": 0.25,
            "after_type": 0.25,
            "after_send": 2.0,
            "after_confirm": 2.5,
            "between_mails": 1.5,
        },
        "pyautogui_pause": 0.05,
        "type_interval": 0.03,
        "amount_format": "plain",
        "use_clipboard": False,
        "clear_method": "ctrl_a",
        "close_key": "",
    }


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return default
    except (OSError, ValueError) as exc:
        raise SenderError(f"cannot read {path}: {exc}") from exc


def save_json_atomic(path, data):
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, sort_keys=True)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _is_point(value):
    return (isinstance(value, (list, tuple)) and len(value) == 2
            and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in value))


def merge_config(raw):
    cfg = default_config()
    if not isinstance(raw, dict):
        return cfg
    for key in ("window_title", "expected_from", "pyautogui_pause", "type_interval",
                "amount_format", "use_clipboard", "clear_method", "close_key"):
        if key in raw:
            cfg[key] = raw[key]
    for section in ("points", "delays"):
        if isinstance(raw.get(section), dict):
            cfg[section].update(raw[section])
    return cfg


def load_config(path):
    raw = load_json(path, None)
    if raw is None:
        raise SenderError(f"config not found: {path}. Run: python ps99_sender.py --calibrate")
    cfg = merge_config(raw)
    for name in REQUIRED_POINTS:
        if not _is_point(cfg["points"].get(name)):
            raise SenderError(f"config point '{name}' is missing or invalid. Run --calibrate.")
    for name, point in cfg["points"].items():
        if point is not None and not _is_point(point):
            raise SenderError(f"config point '{name}' must be [x, y] or null.")
    if not isinstance(cfg["delays"], dict) or not all(
            isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0
            for v in cfg["delays"].values()):
        raise SenderError("config delays must be non-negative numbers.")
    if not isinstance(cfg["window_title"], str) or not cfg["window_title"].strip():
        raise SenderError("config window_title must be a non-empty string.")
    return cfg


def new_state():
    return {"offset": 0, "done": {}, "inflight": None}


def load_state(path):
    raw = load_json(path, None)
    if not isinstance(raw, dict):
        return new_state()
    state = new_state()
    state["offset"] = raw.get("offset", 0) if isinstance(raw.get("offset"), int) else 0
    state["done"] = raw.get("done", {}) if isinstance(raw.get("done"), dict) else {}
    state["inflight"] = raw.get("inflight") if isinstance(raw.get("inflight"), dict) else None
    return state


def save_state(path, state):
    save_json_atomic(path, state)


class SingleInstance:
    """Prevents two senders from clicking the same mailbox at once."""

    def __init__(self, path):
        self.path = path
        self.fh = None

    def __enter__(self):
        self.fh = open(self.path, "a+b")
        if self.fh.tell() == 0:
            self.fh.write(b"x")
            self.fh.flush()
        if os.name == "nt":
            import msvcrt
            try:
                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                self.fh.close()
                raise SenderError("another ps99_sender.py is already running") from exc
        return self

    def __exit__(self, exc_type, exc, tb):
        if os.name == "nt" and self.fh is not None:
            import msvcrt
            try:
                self.fh.seek(0)
                msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        if self.fh is not None:
            self.fh.close()


# ---------------------------------------------------------------- outbox
def next_complete_line(path, offset):
    """Return (raw_bytes_with_newline, new_offset) or (None, offset). Never consumes a partial line."""
    if not os.path.exists(path):
        return None, offset
    size = os.path.getsize(path)
    if size < offset:
        offset = 0  # outbox was truncated or replaced
    with open(path, "rb") as fh:
        fh.seek(offset)
        raw = fh.readline()
    if not raw or not raw.endswith(b"\n"):
        return None, offset
    return raw, offset + len(raw)


def parse_instruction(raw, expected_from=None):
    text = raw.decode("utf-8", "replace").strip()
    if not text:
        return None, "blank line"
    try:
        entry = json.loads(text)
    except ValueError as exc:
        return None, f"invalid JSON: {exc}"
    if not isinstance(entry, dict):
        return None, "line is not a JSON object"
    if entry.get("action") != "send_ps99_mail":
        return None, f"unknown action {entry.get('action')!r}"
    wid = entry.get("withdrawal_id")
    if isinstance(wid, bool) or not isinstance(wid, int) or wid <= 0:
        return None, f"bad withdrawal_id {wid!r}"
    recipient = entry.get("to")
    if not isinstance(recipient, str) or not ROBLOX_NAME_RE.fullmatch(recipient):
        return None, f"bad recipient {recipient!r}"
    diamonds = entry.get("diamonds")
    if isinstance(diamonds, bool) or not isinstance(diamonds, int) or not 0 < diamonds <= MAX_DIAMONDS:
        return None, f"bad diamonds {diamonds!r}"
    sender = entry.get("from")
    if expected_from:
        if not isinstance(sender, str) or sender.casefold() != expected_from.casefold():
            return None, f"from {sender!r} does not match expected {expected_from!r}"
    return {
        "withdrawal_id": wid,
        "to": recipient,
        "diamonds": diamonds,
        "from": sender,
        "note": entry.get("note") or f"Withdrawal #{wid}",
        "line_hash": hashlib.sha256(raw).hexdigest()[:16],
    }, None


# ---------------------------------------------------------------- GUI layer
def _load_pyautogui():
    try:
        import pyautogui
    except ImportError as exc:
        raise SenderError("pyautogui is not installed for this interpreter: pip install pyautogui") from exc
    return pyautogui


def _user32():
    if os.name != "nt":
        raise SenderError("window activation uses Win32 APIs; run ps99_sender.py on Windows")
    user32 = ctypes.windll.user32
    user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
    user32.IsWindowVisible.restype = ctypes.c_bool
    user32.GetWindowTextLengthW.argtypes = [ctypes.c_void_p]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.IsIconic.argtypes = [ctypes.c_void_p]
    user32.IsIconic.restype = ctypes.c_bool
    user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
    user32.GetForegroundWindow.restype = ctypes.c_void_p
    user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
    user32.SetForegroundWindow.restype = ctypes.c_bool
    user32.keybd_event.argtypes = [ctypes.c_ubyte, ctypes.c_ubyte, ctypes.c_uint, ctypes.c_size_t]
    return user32


def focus_window(title):
    """Bring the first visible window whose title contains `title` to the foreground."""
    user32 = _user32()
    matches = []

    def callback(hwnd, _lparam):
        if user32.IsWindowVisible(hwnd):
            length = user32.GetWindowTextLengthW(hwnd)
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                if title.casefold() in buf.value.casefold():
                    matches.append((hwnd, buf.value))
        return 1

    enum_proc = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)(callback)
    user32.EnumWindows(enum_proc, 0)
    if not matches:
        raise SenderError(f"no visible window title contains {title!r}; open Roblox first")
    hwnd, found = matches[0]
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        time.sleep(0.3)
    if user32.GetForegroundWindow() != hwnd:
        user32.keybd_event(0x12, 0, 0, 0)  # tap Alt so Windows allows the foreground switch
        user32.keybd_event(0x12, 0, 2, 0)
        user32.SetForegroundWindow(hwnd)
        time.sleep(0.3)
    if user32.GetForegroundWindow() != hwnd:
        raise SenderError(f"could not focus window {found!r}; click it once manually and retry")
    return found


def _click_named(pyautogui, cfg, name):
    point = cfg["points"].get(name)
    if not _is_point(point):
        raise SenderError(f"config point '{name}' is not calibrated")
    pyautogui.click(point[0], point[1])


def _type_text(pyautogui, text, cfg):
    if cfg.get("use_clipboard"):
        if os.name == "nt":
            subprocess.run(["clip"], input=text.encode("ascii"), check=True)
            pyautogui.hotkey("ctrl", "v")
            time.sleep(0.1)
            return
        print("clipboard typing needs Windows; falling back to pyautogui.write")
    pyautogui.write(text, interval=float(cfg["type_interval"]))


def _fill_field(pyautogui, cfg, name, text):
    _click_named(pyautogui, cfg, name)
    if cfg.get("clear_method") == "triple_click":
        point = cfg["points"][name]
        pyautogui.tripleClick(point[0], point[1])
    else:
        pyautogui.hotkey("ctrl", "a")
        pyautogui.press("backspace")
    _type_text(pyautogui, text, cfg)


def run_mail_macro(cfg, entry, before_send=None):
    """Drive the PS99 mailbox UI for one instruction. `before_send` fires right before the Send click."""
    pyautogui = _load_pyautogui()
    pyautogui.FAILSAFE = True  # slam mouse to top-left to abort
    pyautogui.PAUSE = float(cfg["pyautogui_pause"])
    delays = cfg["delays"]

    focus_window(cfg["window_title"])
    time.sleep(float(delays["after_focus"]))
    _click_named(pyautogui, cfg, "open_mailbox")
    time.sleep(float(delays["after_open"]))
    if _is_point(cfg["points"].get("send_tab")):
        _click_named(pyautogui, cfg, "send_tab")
        time.sleep(float(delays["after_tab"]))

    _fill_field(pyautogui, cfg, "recipient_field", entry["to"])
    time.sleep(float(delays["after_field"]))
    amount = str(entry["diamonds"]) if cfg.get("amount_format") == "plain" else format(entry["diamonds"], ",")
    _fill_field(pyautogui, cfg, "amount_field", amount)
    time.sleep(float(delays["after_type"]))

    if before_send is not None:
        before_send()  # state records 'sending' before the click; crash from here on needs manual resolve
    _click_named(pyautogui, cfg, "send_button")
    if _is_point(cfg["points"].get("confirm_button")):
        time.sleep(float(delays["after_send"]))
        _click_named(pyautogui, cfg, "confirm_button")
        time.sleep(float(delays["after_confirm"]))
    else:
        time.sleep(float(delays["after_send"]))

    if _is_point(cfg["points"].get("close_mailbox")):
        _click_named(pyautogui, cfg, "close_mailbox")
        time.sleep(0.2)
    elif cfg.get("close_key"):
        pyautogui.press(str(cfg["close_key"]))
        time.sleep(0.2)


# ---------------------------------------------------------------- calibration
def calibrate(path):
    try:
        pyautogui = _load_pyautogui()
    except SenderError as exc:
        print(exc)
        return 1
    cfg = merge_config(load_json(path, {}) or {})
    print("PS99 sender calibration")
    print("For each point: get the Roblox window into the right state, hover the mouse over the")
    print("target, then press Enter. Type 'skip' for optional points, 'q' to abort.\n")
    for name, description in POINT_ORDER:
        required = name in REQUIRED_POINTS
        suffix = "" if required else " [optional]"
        while True:
            answer = input(f"{name}{suffix}: hover {description}, then Enter "
                           f"(skip/q): ").strip().lower()
            if answer == "q":
                print("Calibration aborted; nothing saved.")
                return 1
            if answer in ("skip", "s"):
                if required:
                    print(f"  {name} is required and cannot be skipped.")
                    continue
                cfg["points"][name] = None
                break
            if answer == "":
                x, y = pyautogui.position()
                cfg["points"][name] = [int(x), int(y)]
                print(f"  saved {name} = [{int(x)}, {int(y)}]")
                break
            print("  press Enter on the target, or type skip / q.")
    save_json_atomic(path, cfg)
    missing = [name for name in REQUIRED_POINTS if not _is_point(cfg["points"].get(name))]
    if missing:
        print(f"Saved {path}, but required points are still unset: {', '.join(missing)}. Run --calibrate again.")
        return 1
    print(f"Saved {path}. Adjust delays in the JSON if the UI needs more time, then run: python ps99_sender.py")
    return 0


# ---------------------------------------------------------------- processing
def check_inflight(state, state_path):
    inflight = state.get("inflight")
    if not inflight:
        return
    wid = inflight.get("withdrawal_id")
    stage = inflight.get("stage")
    if stage in AMBIGUOUS_STAGES:
        raise SenderError(
            f"unresolved send for withdrawal #{wid} (stage {stage}, started {inflight.get('started_at')}). "
            f"Check {inflight.get('to')} and the PS99 mailbox: if the mail went out run "
            f"--resolve-sent {wid}, otherwise run --resolve-failed {wid}.")
    print(f"[warn] previous attempt for withdrawal #{wid} stopped before the Send click; retrying it.")
    state["inflight"] = None
    save_state(state_path, state)


def process_available(outbox, state_path, cfg, state, dry_run=False):
    handled = 0
    while True:
        raw, new_offset = next_complete_line(outbox, state["offset"])
        if raw is None:
            return handled
        entry, error = parse_instruction(raw, cfg.get("expected_from"))
        if error:
            print(f"[skip] offset {state['offset']}: {error}")
            if not dry_run:
                state["offset"] = new_offset
                save_state(state_path, state)
            else:
                state["offset"] = new_offset
            continue
        wid = entry["withdrawal_id"]
        key = str(wid)
        if key in state["done"]:
            print(f"[skip] withdrawal #{wid} already done at {state['done'][key].get('sent_at')}")
            state["offset"] = new_offset
            if not dry_run:
                save_state(state_path, state)
            continue
        if dry_run:
            print(f"[dry-run] would send {entry['diamonds']} gems from {entry['from']} to {entry['to']} "
                  f"(withdrawal #{wid}); offset -> {new_offset}")
            state["offset"] = new_offset
            handled += 1
            continue

        state["inflight"] = {
            "withdrawal_id": wid,
            "stage": "starting",
            "offset": new_offset,
            "line_hash": entry["line_hash"],
            "to": entry["to"],
            "diamonds": entry["diamonds"],
            "started_at": int(time.time()),
        }
        save_state(state_path, state)

        def before_send():
            state["inflight"]["stage"] = "sending"
            save_state(state_path, state)

        try:
            run_mail_macro(cfg, entry, before_send=before_send)
        except KeyboardInterrupt:
            raise
        except Exception as exc:
            if state["inflight"] and state["inflight"].get("stage") == "starting":
                state["inflight"] = None  # definitely nothing was sent
                save_state(state_path, state)
            print(f"[error] withdrawal #{wid}: {exc}")
            raise SenderError(f"stopped on withdrawal #{wid}: {exc}") from exc

        state["done"][key] = {
            "withdrawal_id": wid,
            "to": entry["to"],
            "diamonds": entry["diamonds"],
            "line_hash": entry["line_hash"],
            "offset": new_offset,
            "sent_at": int(time.time()),
        }
        state["inflight"] = None
        state["offset"] = new_offset
        save_state(state_path, state)
        handled += 1
        print(f"[sent] withdrawal #{wid}: {entry['diamonds']} gems -> {entry['to']}")
        time.sleep(float(cfg["delays"]["between_mails"]))


def resolve_inflight(state, state_path, wid, sent):
    inflight = state.get("inflight")
    if not inflight or inflight.get("withdrawal_id") != wid:
        raise SenderError(f"no in-flight instruction for withdrawal #{wid}")
    if sent:
        state["done"][str(wid)] = {
            "withdrawal_id": wid,
            "to": inflight.get("to"),
            "diamonds": inflight.get("diamonds"),
            "line_hash": inflight.get("line_hash"),
            "offset": inflight.get("offset"),
            "sent_at": int(time.time()),
            "resolved_manually": True,
        }
        state["offset"] = max(state["offset"], inflight.get("offset") or 0)
        state["inflight"] = None
        save_state(state_path, state)
        print(f"Marked withdrawal #{wid} done (manual resolve). Offset is now {state['offset']}.")
    else:
        state["inflight"] = None
        save_state(state_path, state)
        print(f"Cleared in-flight state for withdrawal #{wid}. "
              "It will be retried from the start of that outbox line on the next run.")


def run(args):
    cfg = load_config(args.config)
    with SingleInstance(args.lock):
        state = load_state(args.state)
        check_inflight(state, args.state)
        if args.dry_run:
            seen = process_available(args.outbox, args.state, cfg, state, dry_run=True)
            print(f"[dry-run] {seen} instruction(s) readable; nothing sent, state untouched.")
            return 0
        if args.once:
            handled = process_available(args.outbox, args.state, cfg, state)
            print(f"[done] {handled} instruction(s) sent this pass.")
            return 0
        print(f"ps99_sender watching {args.outbox} (Ctrl+C to stop)")
        while True:
            handled = process_available(args.outbox, args.state, cfg, state)
            if not handled:
                time.sleep(POLL_SECONDS)
    return 0


def build_parser():
    parser = argparse.ArgumentParser(description="PS99 withdrawal mail macro (separate from the bank bot).")
    parser.add_argument("--config", default=CONFIG_FILE, help="sender config JSON (default: %(default)s)")
    parser.add_argument("--outbox", default=OUTBOX_FILE, help="outbox JSONL written by the bot (default: %(default)s)")
    parser.add_argument("--state", default=STATE_FILE, help="sender state JSON (default: %(default)s)")
    parser.add_argument("--lock", default=LOCK_FILE, help="single-instance lock file (default: %(default)s)")
    parser.add_argument("--calibrate", action="store_true", help="click-record the mailbox UI points")
    parser.add_argument("--dry-run", action="store_true", help="print readable instructions, send nothing, write nothing")
    parser.add_argument("--once", action="store_true", help="process what is queued now, then exit")
    parser.add_argument("--status", action="store_true", help="print state summary and exit")
    parser.add_argument("--resolve-sent", type=int, metavar="WID", help="mark an ambiguous in-flight withdrawal as sent")
    parser.add_argument("--resolve-failed", type=int, metavar="WID", help="clear an ambiguous in-flight withdrawal for retry")
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.calibrate:
            return calibrate(args.config)
        if args.status:
            state = load_state(args.state)
            print(json.dumps({
                "offset": state["offset"],
                "done_count": len(state["done"]),
                "done_ids": sorted(state["done"].keys(), key=lambda k: int(k) if k.isdigit() else k),
                "inflight": state["inflight"],
            }, indent=2))
            return 0
        if args.resolve_sent is not None or args.resolve_failed is not None:
            if args.resolve_sent is not None and args.resolve_failed is not None:
                parser.error("use one of --resolve-sent / --resolve-failed at a time")
            with SingleInstance(args.lock):
                state = load_state(args.state)
                if args.resolve_sent is not None:
                    resolve_inflight(state, args.state, args.resolve_sent, sent=True)
                else:
                    resolve_inflight(state, args.state, args.resolve_failed, sent=False)
            return 0
        return run(args)
    except SenderError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nstopped (Ctrl+C); no further lines were touched.")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
