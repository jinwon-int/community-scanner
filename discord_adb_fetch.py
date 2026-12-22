#!/usr/bin/env python3
"""Discord channel collector that reads the Discord app on an Android device (ADB + UI dump).

``discord_fetch.py`` needs a bot that the server's admins have invited. This backend
reads one channel the phone's logged-in account can already open:

    am start <channel link> -> uiautomator dump -> scroll back to --since -> close the app

Read-only by design: the only input it sends is a vertical scroll. It never taps, types,
reacts or replies. The channel title is checked on every screen it reads, so another
screen of the app (direct messages, another channel) is never parsed.

Two side effects, both the app's own: opening a channel marks it as read for the
account, and the app is closed before a run (so it opens at the newest messages) and
after it.

Items are ``id, author, bot, created_at, text, reply_to, images``, oldest first.
``id`` is a hash (the app shows no message ids), times are the phone's local time to the
minute. The app must be in Korean: other languages write the time differently, and the
run then fails instead of guessing.

Device handling — screen lease, busy skip, wake/sleep, giving the screen back — is
``x_adb_fetch``'s, with its ``X_ADB_*`` settings (not the Chrome and page-timeout ones).
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple


def _load_sibling(name: str):
    """Load a collector that sits next to this file, whatever the cwd/sys.path (like x_fetch.py)."""
    path = Path(__file__).resolve().with_name(f"{name}.py")
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None or not path.exists():
        raise ImportError(f"{name}.py not found next to discord_adb_fetch.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


xadb = _load_sibling("x_adb_fetch")
XAdbError = xadb.XAdbError
_clean_line = xadb._clean_line

PACKAGE = "com.discord"
DUMP_FILE = "/data/local/tmp/community-scanner-ui.xml"
OPEN_TIMEOUT = 45.0  # seconds until the channel must be in front
SETTLE = 8.0         # cached messages show first; the newer ones arrive within a few seconds

_LINK_RE = re.compile(r"(?:https://discord\.com/channels/)?(\d{15,22})/(\d{15,22})/?")

# ---------------------------------------------------------------- reading one screen

# "오전 7:37" (today), "어제 오전 10:52", "2026.12.17. 오전 5:31"
_WHEN = r"(?:(?P<y>\d{4})\. ?(?P<m>\d{1,2})\. ?(?P<d>\d{1,2})\. |(?P<yesterday>어제) )?(?P<half>오전|오후) (?P<h>\d{1,2}):(?P<min>\d\d)"
_LABEL_RE = re.compile(rf"(?P<author>.+?)(?P<bot>, 앱)?, {_WHEN}(?:, (?P<reply>.+) 님에게 답장하는 중)?", re.S)
_INVISIBLE_RE = re.compile("[\u200b\u200e\u200f\u2060\u2066-\u2069\ufeff]")
_NOT_TEXT = {"reaction_emoji", "reaction_count_1", "reaction_count_2", "label", "emoji", "welcome_reply_text"}
_IMAGE_IDS = {"image", "inline_media_image_preview"}

Row = Dict[str, Any]


def _rid(node: ET.Element) -> str:
    return node.get("resource-id", "").rsplit("/", 1)[-1]


def _box(node: ET.Element) -> Tuple[int, int, int, int]:
    left, top, right, bottom = (int(n) for n in re.findall(r"-?\d+", node.get("bounds", ""))[:4])
    return left, top, right, bottom


def _text(node: ET.Element) -> str:
    return _INVISIBLE_RE.sub("", node.get("text", "")).strip()


def parse_label(label: str, now: datetime) -> Optional[Dict[str, Any]]:
    """'name, 앱, 어제 오전 3:36, @x 님에게 답장하는 중' -> author, bot, when (local), reply_to."""
    m = _LABEL_RE.fullmatch(label)
    if not m:
        return None
    hour = int(m["h"]) % 12 + (12 if m["half"] == "오후" else 0)
    try:
        day = datetime(int(m["y"]), int(m["m"]), int(m["d"])) if m["y"] else datetime(now.year, now.month, now.day)
        when = day.replace(hour=hour, minute=int(m["min"]))
    except ValueError:
        return None
    if m["yesterday"]:
        when -= timedelta(days=1)
    # Never later than now: a display name can look like a date, and a caller that
    # remembers the newest time would then skip everything until that date.
    return {"author": m["author"], "bot": bool(m["bot"]), "when": min(when, now), "reply_to": (m["reply"] or "").lstrip("@")}


def message_list(root: ET.Element, channel: str) -> Optional[ET.Element]:
    """The message list, only when ``channel`` is the title above it."""
    lists = [n for n in root.iter("node") if n.get("class", "").endswith("RecyclerView") and not _rid(n)
             and n.get("package") == PACKAGE]
    if not lists:
        return None
    found = max(lists, key=lambda n: _box(n)[3] - _box(n)[1])
    top = _box(found)[1]
    titled = any(n.get("class") == "android.view.View" and _text(n) == channel and _box(n)[3] <= top
                 for n in root.iter("node"))
    return found if titled else None


def read_rows(messages: ET.Element, now: datetime) -> List[Row]:
    """Messages on this screen, top to bottom. Join/boost notices and date lines are not messages."""
    rows = []
    for node in messages:
        label = _text(node)
        if not node.get("class", "").endswith("RelativeLayout") or not label:
            continue
        body = next((n for n in node.iter("node") if _rid(n) == "accessories_view"), None)
        inside = list(body.iter("node")) if body is not None else []
        row: Row = {"label": label, "author": "", "bot": False, "when": None, "reply_to": "",
                    "parts": [t for t in (_text(n) for n in inside if _rid(n) not in _NOT_TEXT) if t],
                    "images": sum(_rid(n) in _IMAGE_IDS for n in inside)}
        row.update(parse_label(label, now) or {})
        rows.append(row)
    return rows


# ------------------------------------------------------------------ joining screens

def _same_name(a: str, b: str) -> bool:
    """A name grows when the server nickname loads after the message: 'Kim' -> 'Kim ~TAG~'."""
    return a == b or (bool(a and b) and (a.startswith(b) or b.startswith(a)))


def _same(a: Row, b: Row) -> bool:
    """One message seen on two screens; each may show only some of its parts."""
    if a["when"]:
        return a["when"] == b["when"] and _same_name(a["author"], b["author"]) and _same_name(a["reply_to"], b["reply_to"])
    return a["label"] == b["label"] and bool(not a["parts"] or not b["parts"] or set(a["parts"]) & set(b["parts"]))


def _merge(upper: Row, lower: Row) -> Row:
    return {**upper, "parts": upper["parts"] + [p for p in lower["parts"] if p not in upper["parts"]],
            "images": max(upper["images"], lower["images"])}


def join_screens(upper: List[Row], lower: List[Row]) -> Tuple[List[Row], bool]:
    """Older rows + newer rows, shared ones once -> (rows, whether the two overlapped)."""
    for start in range(len(upper)):
        shared = upper[start:]
        if len(shared) <= len(lower) and all(_same(a, b) for a, b in zip(shared, lower)):
            return upper[:start] + [_merge(a, b) for a, b in zip(shared, lower)] + lower[len(shared):], True
    return upper + lower, not (upper and lower)


def to_items(rows: List[Row]) -> List[Dict[str, Any]]:
    """Rows -> items. A follow-up message shows no time or display name: it takes those of the message above."""
    items, head = [], None
    for row in rows:
        if row["when"]:
            head = row
        elif head is None:
            continue  # its first message is above what was read
        created = head["when"].astimezone().isoformat(timespec="minutes")
        text = "\n".join(row["parts"])
        key = f"{head['author']}|{created}|{text[:100] or row['images']}"  # the end can change: link previews load late
        items.append({"id": hashlib.sha256(key.encode()).hexdigest()[:16], "author": head["author"], "bot": head["bot"],
                      "created_at": created, "text": text, "reply_to": row["reply_to"], "images": row["images"]})
    return items


# ------------------------------------------------------------------------- session

def dump_ui() -> ET.Element:
    """The front window (`uiautomator dump`); the file on the device is removed at once."""
    for _ in range(3):  # it fails while the screen keeps changing
        out = xadb._adb("shell", f"uiautomator dump {DUMP_FILE} >/dev/null 2>&1; cat {DUMP_FILE} 2>/dev/null; rm -f {DUMP_FILE}",
                        timeout=40)
        start, end = out.find("<hierarchy"), out.rfind("</hierarchy>")
        if 0 <= start < end:
            return ET.fromstring(out[start:end + len("</hierarchy>")])
    raise XAdbError("could not read the screen (uiautomator dump)")


def _why_closed(root: ET.Element) -> str:
    if any("permissioncontroller" in n.get("package", "") for n in root.iter("node")):
        return "a permission dialog is in front"
    if {_text(n) for n in root.iter("node")} & {"로그인", "Log In"}:
        return "the app is logged out"
    return "the channel did not open"


def _screen(channel: str) -> ET.Element:
    root = dump_ui()
    messages = message_list(root, channel)
    if messages is None:
        raise XAdbError(f"#{channel}: {_why_closed(root)}")
    return messages


def _wait_open(channel: str, sleep: Callable[[float], None]) -> None:
    deadline = time.monotonic() + OPEN_TIMEOUT
    while True:
        try:
            _screen(channel)
            return
        except XAdbError:
            if time.monotonic() >= deadline:
                raise
            sleep(1)


def _scroll(messages: ET.Element, older: bool, sleep: Callable[[float], None]) -> None:
    """Move about half a screen, slowly enough that the list does not run on past the overlap."""
    left, top, right, bottom = _box(messages)
    x = left + (right - left) * 8 // 10
    high, low = top + (bottom - top) * 35 // 100, bottom - (bottom - top) // 10
    start, end = (high, low) if older else (low, high)
    xadb._adb("shell", "input", "swipe", str(x), str(start), str(x), str(end), "900")
    sleep(0.8)


def _position(messages: ET.Element) -> List[Tuple[str, str]]:
    return [(n.get("text", ""), n.get("bounds", "")) for n in messages]


def _follow(channel: str, messages: ET.Element, rows: List[Row], older: bool, done: Callable[[List[Row]], bool],
            now: datetime, budget: int, sleep: Callable[[float], None]) -> Tuple[ET.Element, List[Row], int, int]:
    """Scroll one way and add what comes into view, until ``done``, the end of the list or ``budget`` screens."""
    gaps = still = 0
    while budget > 0 and still < 2 and not done(rows):
        before = _position(messages)
        _scroll(messages, older, sleep)
        messages = _screen(channel)
        budget -= 1
        if _position(messages) == before:
            still += 1  # look twice: older messages load while the list waits at its top
            continue
        still = 0
        page = read_rows(messages, now)
        rows, joined = join_screens(page, rows) if older else join_screens(rows, page)
        gaps += not joined
    return messages, rows, gaps, budget


def read_channel(guild: str, channel_id: str, channel: str, since: Optional[datetime] = None, limit: int = 50,
                 max_screens: int = 40, sleep: Callable[[float], None] = time.sleep) -> Dict[str, Any]:
    """Messages at or after ``since`` (local time, to the minute), else the newest ones; at most ``limit``.

    ``gaps`` counts neighbouring screens without a common message (something may be missing
    there); ``complete`` is False when ``limit`` or ``max_screens`` cut off older messages.
    """
    def reached(rows: List[Row]) -> bool:
        oldest = next((r["when"] for r in rows if r["when"]), None)
        return len(rows) > limit or bool(since and oldest and oldest < since)

    state = xadb.claim_screen()
    try:
        if not state.get("awake"):
            xadb._adb("shell", "input", "keyevent", "KEYCODE_WAKEUP")
            sleep(1)
        xadb._adb("shell", "am", "force-stop", PACKAGE)
        xadb._adb("shell", "am", "start", "-a", "android.intent.action.VIEW",
                  "-d", f"https://discord.com/channels/{guild}/{channel_id}", "-p", PACKAGE)
        _wait_open(channel, sleep)
        sleep(SETTLE)
        now = datetime.now()
        messages = _screen(channel)
        rows = read_rows(messages, now)
        # With unread messages the list can open above the newest one: go down first, then back up.
        messages, rows, gaps_down, budget = _follow(channel, messages, rows, False, lambda _: False, now, max_screens, sleep)
        messages, rows, gaps_up, budget = _follow(channel, messages, rows, True, reached, now, budget, sleep)
    finally:
        try:
            xadb._adb("shell", "am", "force-stop", PACKAGE)
        except XAdbError:
            pass
        xadb.give_screen_back(state, PACKAGE, sleep)
    if rows and not any(r["when"] for r in rows):
        raise XAdbError("no message time could be read (is the app in Korean?)")
    items = to_items(rows)
    if since is not None:
        items = [i for i in items if datetime.fromisoformat(i["created_at"]).replace(tzinfo=None) >= since]
    return {"items": items[-limit:], "gaps": gaps_down + gaps_up,
            "complete": len(items) <= limit and (budget > 0 or reached(rows))}


# ----------------------------------------------------------------------------- cli

def parse_link(value: str) -> Tuple[str, str]:
    m = _LINK_RE.fullmatch(value.strip())
    if not m:
        raise XAdbError("expected https://discord.com/channels/<server id>/<channel id>")
    return m.group(1), m.group(2)


def parse_since(value: str) -> datetime:
    """ISO time -> local time to the minute."""
    when = datetime.fromisoformat(value)
    return (when.astimezone().replace(tzinfo=None) if when.tzinfo else when).replace(second=0, microsecond=0)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Read one Discord channel in the logged-in app on Android (ADB)")
    parser.add_argument("link", help="channel link (long-press the channel in the app, then copy link)")
    parser.add_argument("name", help="channel name as the app shows it, without '#'")
    parser.add_argument("--since", help="only messages at or after this ISO time")
    parser.add_argument("--limit", type=int, default=50, help="at most this many of the newest messages")
    parser.add_argument("--format", choices=("json", "text"), default="json")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    payload: Dict[str, Any] = {"command": "channel", "channel": args.name, "backend": "adb", "items": []}
    try:
        guild, channel_id = parse_link(args.link)
        payload.update(read_channel(guild, channel_id, args.name, parse_since(args.since) if args.since else None,
                                    max(1, args.limit)))
    except (XAdbError, OSError, ValueError, ET.ParseError) as exc:
        payload["error"] = f"discord-adb: {exc}"
    payload["fetched_at"] = datetime.now(timezone.utc).isoformat()
    if args.format == "json":
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for item in payload["items"]:
            print(_clean_line(f"[{item['created_at']}] {item['author']}: {item['text'][:300]}"))
        if payload.get("error"):
            print(_clean_line(f"[ERROR] {payload['error']}"))
    return 1 if payload.get("error") else 0


if __name__ == "__main__":
    sys.exit(main())
