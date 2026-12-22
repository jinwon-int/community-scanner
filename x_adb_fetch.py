#!/usr/bin/env python3
"""X/Twitter collector that reads x.com in Chrome on an Android device (ADB + DevTools).

The official X API needs a paid bearer token. This backend instead drives one
dedicated tab of a Chrome that is already logged in to X on an Android phone:

    adb forward tcp:<free port> localabstract:chrome_devtools_remote
    browser endpoint -> Target.createTarget (own tab) -> navigate -> read DOM
    -> Target.closeTarget -> adb forward --remove

Read-only by design: it never posts, likes, follows or types. It only creates,
reads and closes its own tab, and never reads other tabs.

Output contract matches ``x_fetch.py`` (``{"command", "items", "fetched_at"}``,
items with ``id, text, url, author, username, created_at, likes, retweets,
replies, quotes, impressions``) plus ``bookmarks``, ``translated`` and
``backend: "adb"``.

Environment (all optional):
  X_ADB_BIN           adb binary (default: adb)
  X_ADB_SERIAL        device serial for ``adb -s`` (default: the only device; with several
                      attached, X_ADB_LOCAL_SERIAL if it is one of them)
  X_ADB_LOCAL_SERIAL  this phone's own adb self-loop (default: 127.0.0.1:5555)
  X_ADB_BUSY_POLICY   skip (default) | force. With ``skip`` the run is refused
                      while someone is using the phone (screen on and an app
                      other than the home launcher in front), because Chrome
                      brings the collector tab to the foreground.
  X_ADB_PAGE_TIMEOUT  seconds to wait for posts to render (default: 30)
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import socket
import struct
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

ADB_BIN = os.environ.get("X_ADB_BIN", "adb")
ADB_SERIAL = os.environ.get("X_ADB_SERIAL", "")
# The phone's own adb self-loop. A node that also drives another device (a tablet over
# wireless adb) has several entries in `adb devices`, and a bare `adb shell` then fails
# with "more than one device/emulator"; with X_ADB_SERIAL unset we pick this one.
LOCAL_SERIAL = os.environ.get("X_ADB_LOCAL_SERIAL", "127.0.0.1:5555")
BUSY_POLICY = os.environ.get("X_ADB_BUSY_POLICY", "skip")
# A shared phone's screen lease (ccc-node scripts/device_lease.py, the device's own
# ~/.ccc-node/device-lease.json): a live lease held by anyone means "in use" even with
# BUSY_POLICY=force. Empty = do not look (a host without the file just sees no lease).
LEASE_FILE = os.environ.get("X_ADB_LEASE_FILE", "~/.ccc-node/device-lease.json")
# No lease and no touch/key input for this long with an app still in front = a tool
# left the screen behind (#19): collect anyway and give the screen to the launcher.
# 0 turns the check off (the old "app in front = in use" rule).
IDLE_MINUTES = float(os.environ.get("X_ADB_IDLE_MINUTES", "30"))
PAGE_TIMEOUT = float(os.environ.get("X_ADB_PAGE_TIMEOUT", "30"))
DEVTOOLS_SOCKET = "chrome_devtools_remote"
CHROME_PACKAGE = os.environ.get("X_ADB_CHROME_PACKAGE", "com.android.chrome")
MAX_MESSAGE_BYTES = 16 * 1024 * 1024
X_BASE = "https://x.com"

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _clean_line(value) -> str:
    return _CONTROL_CHARS_RE.sub(" ", str(value))


class XAdbError(RuntimeError):
    pass


# --------------------------------------------------------------------------- adb

def parse_adb_devices(text: str) -> List[str]:
    """Serials in the ``device`` state from ``adb devices`` output."""
    serials = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device" and line[:1] not in ("*", " "):
            serials.append(parts[0])
    return serials


_resolved_serial: Optional[str] = None


def _serial() -> str:
    """X_ADB_SERIAL, else "" for zero/one device, else LOCAL_SERIAL when attached."""
    global _resolved_serial
    if ADB_SERIAL:
        return ADB_SERIAL
    if _resolved_serial is None:
        try:
            out = subprocess.run([ADB_BIN, "devices"], capture_output=True, text=True, timeout=10).stdout
        except (OSError, subprocess.TimeoutExpired):
            out = ""  # leave it to the real call to report the adb problem
        serials = parse_adb_devices(out)
        if len(serials) <= 1:
            _resolved_serial = ""
        elif LOCAL_SERIAL in serials:
            _resolved_serial = LOCAL_SERIAL
        else:
            raise XAdbError(f"several adb devices ({', '.join(serials)}) and none is "
                            f"{LOCAL_SERIAL}; set X_ADB_SERIAL")
    return _resolved_serial


def _adb(*args: str, timeout: float = 20) -> str:
    serial = _serial()
    cmd = [ADB_BIN] + (["-s", serial] if serial else []) + list(args)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as exc:
        raise XAdbError(f"adb not found ({ADB_BIN})") from exc
    except subprocess.TimeoutExpired as exc:
        raise XAdbError(f"adb timed out: {' '.join(args[:2])}") from exc
    if proc.returncode != 0:
        raise XAdbError(f"adb {' '.join(args[:2])} failed: {(proc.stderr or proc.stdout).strip()[:200]}")
    return proc.stdout


def parse_device_state(power: str, window: str, home: str, uptime: Optional[str] = None) -> Dict[str, Any]:
    """Return {awake, focus, home} from ``dumpsys power``/``dumpsys window``/home resolver text.

    With ``uptime`` (``/proc/uptime``) also ``idle_ms``: milliseconds since the last
    touch/key input (``mLastUserActivityTime``, uptime-based; None when unreadable).
    """
    awake = bool(re.search(r"mWakefulness=Awake", power))
    m = re.search(r"mCurrentFocus=Window\{\S+ \S+ ([A-Za-z0-9_.]+)", window)
    focus = m.group(1) if m else ""
    hm = re.search(r"([A-Za-z0-9_.]+)/[A-Za-z0-9_.$]+", home)
    state: Dict[str, Any] = {"awake": awake, "focus": focus, "home": hm.group(1) if hm else ""}
    if uptime is not None:
        last = re.search(r"mLastUserActivityTime(?:\(excludingAttention\))?=(\d+)", power)
        up = re.match(r"\s*(\d+(?:\.\d+)?)", uptime)
        state["idle_ms"] = max(0, int(float(up.group(1)) * 1000) - int(last.group(1))) if last and up else None
    return state


def is_busy(state: Dict[str, Any]) -> bool:
    """Someone is using the phone: screen on and a non-launcher app in front."""
    return bool(state.get("awake")) and bool(state.get("focus")) and state.get("focus") != state.get("home")


def left_behind(state: Dict[str, Any], idle_minutes: Optional[float] = None) -> bool:
    """A busy-looking screen nobody has touched for ``idle_minutes`` (#19): a tool's leftover.

    A person reading without touching for that long is indistinguishable — the
    threshold is the trade-off (30 min = the fleet's posting rule for this phone).
    """
    limit = IDLE_MINUTES if idle_minutes is None else idle_minutes
    idle = state.get("idle_ms")
    return limit > 0 and idle is not None and idle >= limit * 60_000


def lease_holder(path: Optional[str] = None, now: Optional[float] = None) -> str:
    """Who holds a live screen lease ('' = nobody). An unreadable file counts as held."""
    path = os.path.expanduser(LEASE_FILE if path is None else path)
    if not path:
        return ""
    try:
        with open(path, encoding="utf-8") as fh:
            rec = json.load(fh)
    except FileNotFoundError:
        return ""
    except (OSError, ValueError):
        return "unreadable lease file"
    if not isinstance(rec, dict):
        return "unreadable lease file"
    if int(rec.get("expires_at_unix", 0) or 0) <= (time.time() if now is None else now):
        return ""
    return f"{_clean_line(rec.get('node', ''))}/{_clean_line(rec.get('purpose', ''))}"[:120]


# Windows that may be in front when the device is idle (lock screen / always-on display).
_IDLE_WINDOWS = ("NotificationShade", "StatusBar", "Keyguard")


def restore_keys(start: Dict[str, Any], now: Dict[str, Any], chrome_package: str) -> List[str]:
    """Key events that put the phone back the way the run found it.

    Only undo our own foreground switch: if the person picked up the phone during
    the run and opened another app, leave everything as it is.
    """
    front = now.get("focus", "")
    if front and front not in (chrome_package, start.get("home"), *_IDLE_WINDOWS):
        return []
    started_asleep = not start.get("awake")
    keys: List[str] = []
    if started_asleep or (start.get("focus") and start.get("focus") == start.get("home")):
        keys.append("KEYCODE_HOME")
    if started_asleep:
        keys.append("KEYCODE_SLEEP")  # no-op if the screen is still off
    return keys


# KEYCODE_HOME also hides Samsung pop-up (freeform) windows. A phone may keep Termux in one
# on purpose: One UI 8 then schedules Termux on all CPU cores (cpuset /foreground-boost)
# instead of the little cores only (/moderate). Launching the home activity returns to the
# launcher the same way but leaves pop-ups visible (checked on a One UI 8 phone, 2026-12).
HOME_INTENT = ("am", "start", "-a", "android.intent.action.MAIN", "-c", "android.intent.category.HOME")


def restore_command(key: str) -> List[str]:
    """adb shell argv that performs one restore_keys() step."""
    if key == "KEYCODE_HOME":
        return list(HOME_INTENT)
    return ["input", "keyevent", key]


def device_state() -> Dict[str, Any]:
    return parse_device_state(
        _adb("shell", "dumpsys", "power"),
        _adb("shell", "dumpsys", "window"),
        _adb("shell", "cmd", "package", "resolve-activity", "--brief",
             "-a", "android.intent.action.MAIN", "-c", "android.intent.category.HOME"),
        _adb("shell", "cat", "/proc/uptime"),
    )


def claim_screen() -> Dict[str, Any]:
    """The device state to start a run from; raises XAdbError when the screen is not free."""
    state = device_state()
    holder = lease_holder()
    if holder:
        # Another node reserved the screen (a release step, a device check): never
        # interrupt it, whatever BUSY_POLICY says.
        raise XAdbError(f"screen lease held ({holder}) — skipped")
    if BUSY_POLICY != "force" and is_busy(state):
        if not left_behind(state):
            raise XAdbError(f"device in use ({state['focus']} in front) — skipped; set X_ADB_BUSY_POLICY=force to override")
        # #19: no lease and nobody has touched the phone for IDLE_MINUTES — a tool left
        # this app in front. Collect, then hand the screen to the launcher as if the
        # run had started there, so the next busy check reads the phone as free.
        print(f"x_adb: {state['focus']} in front, no input for {state['idle_ms'] // 60_000} min and no "
              f"screen lease — treating it as left behind", file=sys.stderr)
        state = {**state, "focus": state.get("home", "")}
    return state


def give_screen_back(state: Dict[str, Any], package: str, sleep: Callable[[float], None] = time.sleep) -> None:
    """Undo a run's foreground switch to ``package`` (see restore_keys); never raises for adb trouble."""
    try:
        keys = restore_keys(state, device_state(), package)
        for key in keys:
            _adb("shell", *restore_command(key))  # give the screen back
            sleep(1)  # a SLEEP sent right after HOME is dropped on some devices
        if "KEYCODE_SLEEP" in keys and device_state().get("awake"):
            _adb("shell", "input", "keyevent", "KEYCODE_SLEEP")
    except XAdbError:
        pass


# --------------------------------------------------------------------- websocket

class WebSocket:
    """Minimal RFC 6455 client (text frames, client masking, ping/pong, fragments)."""

    def __init__(self, url: str, timeout: float = 30):
        u = urllib.parse.urlparse(url)
        if u.scheme != "ws" or u.hostname not in ("127.0.0.1", "localhost"):
            raise XAdbError("only loopback ws:// DevTools endpoints are allowed")
        self.sock = socket.create_connection((u.hostname, u.port or 80), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        path = u.path + (("?" + u.query) if u.query else "")
        self.sock.sendall((f"GET {path} HTTP/1.1\r\nHost: {u.hostname}:{u.port}\r\nUpgrade: websocket\r\n"
                           f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise XAdbError("websocket handshake failed")
            head += chunk
        status = head.split(b"\r\n", 1)[0]
        if b" 101 " not in status:
            raise XAdbError(f"websocket handshake rejected: {status[:80]!r}")
        self.buf = head.split(b"\r\n\r\n", 1)[1]

    def _read(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise XAdbError("websocket closed")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    @staticmethod
    def encode_frame(payload: bytes, opcode: int = 0x1, mask: Optional[bytes] = None) -> bytes:
        mask = mask if mask is not None else os.urandom(4)
        n = len(payload)
        head = bytes([0x80 | opcode])
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", n)
        return head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload))

    def send(self, text: str) -> None:
        self.sock.sendall(self.encode_frame(text.encode()))

    def recv(self) -> str:
        parts: List[bytes] = []
        while True:
            b1, b2 = self._read(2)
            fin, opcode, n = b1 & 0x80, b1 & 0x0F, b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            if n > MAX_MESSAGE_BYTES:
                raise XAdbError("websocket message too large")
            mask = self._read(4) if b2 & 0x80 else b""
            data = self._read(n)
            if mask:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            if opcode == 0x9:  # ping
                self.sock.sendall(self.encode_frame(data, 0xA))
                continue
            if opcode == 0x8:
                raise XAdbError("websocket closed by peer")
            if opcode in (0x1, 0x2, 0x0):
                parts.append(data)
                if fin:
                    return b"".join(parts).decode("utf-8", "replace")

    def close(self) -> None:
        try:
            self.sock.sendall(self.encode_frame(b"", 0x8))
        except OSError:
            pass
        self.sock.close()


class Cdp:
    def __init__(self, ws_url: str):
        self.ws = WebSocket(ws_url)
        self.seq = 0

    def call(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        self.seq += 1
        mid = self.seq
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == mid:
                if "error" in msg:
                    raise XAdbError(f"{method}: {msg['error'].get('message', msg['error'])}")
                return msg.get("result", {})

    def evaluate(self, expression: str) -> Any:
        res = self.call("Runtime.evaluate", {"expression": expression, "returnByValue": True, "awaitPromise": True})
        return res.get("result", {}).get("value")

    def close(self) -> None:
        self.ws.close()


# ------------------------------------------------------------------ extraction

# Clicks "show original" on auto-translated posts first, so text is the original.
SHOW_ORIGINAL_JS = r"""(() => { let n = 0;
  for (const el of document.querySelectorAll('article[data-testid="tweet"] [role="button"], article[data-testid="tweet"] button')) {
    if (/^(원본 보기|Show original|Show original post)$/.test((el.innerText || '').trim())) { el.click(); n++; }
  } return n; })()"""

EXTRACT_JS = r"""(() => [...document.querySelectorAll('article[data-testid="tweet"]')].map(a => {
  const t = a.querySelector('time'); const link = t?.closest('a')?.getAttribute('href') || '';
  const m = link.match(/^\/([^/]+)\/status\/(\d+)/);
  const parts = (a.querySelector('[data-testid="User-Name"]')?.innerText || '').split('\n');
  const body = a.querySelector('[data-testid="tweetText"]');
  return { id: m ? m[2] : '', path: m ? '/' + m[1] + '/status/' + m[2] : '',
    username: m ? m[1] : ((parts.find(p => p.startsWith('@')) || '').slice(1)), author: parts[0] || '',
    created_at: t?.getAttribute('datetime') || '', text: body?.innerText || '',
    lang: body?.getAttribute('lang') || '',
    translated: [...a.querySelectorAll('[role="button"], button')].some(el => /^(원본 보기|Show original|Show original post)$/.test((el.innerText || '').trim())),
    metrics_label: a.querySelector('[role="group"]')?.getAttribute('aria-label') || '',
    social: a.querySelector('[data-testid="socialContext"]')?.innerText || '' };
}))()"""

_METRIC_WORDS = [
    ("replies", ("답글", "reply", "replies")),
    ("retweets", ("재게시", "repost", "reposts", "retweet", "retweets")),
    ("quotes", ("인용", "quote", "quotes")),
    ("likes", ("마음에 들어요", "like", "likes")),
    ("bookmarks", ("북마크", "bookmark", "bookmarks")),
    ("impressions", ("조회수", "view", "views")),
]


def parse_metrics(label: str) -> Dict[str, int]:
    """'7 답글, 22 재게시, 124 마음에 들어요, 25 북마크, 8902 조회수' -> counts (ko/en)."""
    out = {k: 0 for k, _ in _METRIC_WORDS}
    # A metric is "<number> <word>"; entries are separated by ", " only when a digit follows,
    # so thousands separators inside numbers ("1,204 reposts") stay intact.
    for m in re.finditer(r"(\d[\d,.]*)\s*(\D+?)\s*(?:,\s*(?=\d)|$)", (label or "").strip()):
        num = int(re.sub(r"[.,]", "", m.group(1)))
        word = re.sub(r"(\s*님)+\s*$", "", m.group(2)).strip().lower()
        for key, words in _METRIC_WORDS:
            if word in words:
                out[key] = num
                break
    return out


def normalize(raw: Dict[str, Any]) -> Dict[str, Any]:
    metrics = parse_metrics(raw.get("metrics_label", ""))
    path = raw.get("path") or ""
    return {
        "id": raw.get("id", ""),
        "text": raw.get("text", ""),
        "url": (X_BASE + path) if path.startswith("/") else "",
        "author": raw.get("author", ""),
        "username": raw.get("username", ""),
        "created_at": raw.get("created_at", ""),
        **metrics,
        "lang": raw.get("lang", ""),
        "translated": bool(raw.get("translated")),
        "repost_context": raw.get("social", ""),
        "backend": "adb",
    }


def search_url(query: str, mode: str = "live") -> str:
    q = urllib.parse.quote(query)
    return f"{X_BASE}/search?q={q}&src=typed_query" + ("&f=live" if mode == "live" else "")


def user_url(username: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_]{1,15}", username):
        raise XAdbError("invalid username")
    return f"{X_BASE}/{username}"


def tweet_url(tweet_id: str) -> str:
    if not re.fullmatch(r"\d{1,25}", tweet_id):
        raise XAdbError("invalid tweet id")
    return f"{X_BASE}/i/status/{tweet_id}"


# ------------------------------------------------------------------- session

def _http_json(port: int, path: str) -> Any:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=10) as resp:
        return json.loads(resp.read(MAX_MESSAGE_BYTES))


READY_JS = "document.querySelectorAll('article[data-testid=\"tweet\"]').length"
SCROLL_JS = "window.scrollBy(0, window.innerHeight * 1.8)"


def collect(url: str, limit: int, max_scrolls: int = 6,
            sleep: Callable[[float], None] = time.sleep, *,
            ready_js: str = READY_JS, extract_js: str = EXTRACT_JS,
            normalize_row: Callable[[Dict[str, Any]], Dict[str, Any]] = normalize,
            prepare_js: Optional[str] = SHOW_ORIGINAL_JS,
            scroll_js: str = SCROLL_JS) -> List[Dict[str, Any]]:
    """Open own tab at url, gather up to limit rows, close tab. Never touches other tabs.

    Defaults read X posts. Other sites (``reddit_adb_fetch.py``) pass their own
    ``ready_js`` (truthy once content rendered), ``extract_js`` (list of raw rows,
    each with a unique ``id``), ``normalize_row``, optional ``prepare_js`` (run
    before every extraction) and ``scroll_js``; the device handling — busy skip,
    wake, Chrome to front, own tab, cleanup and giving the screen back — is shared.
    """
    state = claim_screen()
    # Android freezes a backgrounded Chrome (its DevTools socket stops answering) and does not
    # render background tabs, so bring Chrome to the front first and keep it there for the run.
    if not state.get("awake"):
        # Chrome barely renders with the screen off (0-3 posts in tests): wake it for the
        # run; restore_keys() turns it off again afterwards.
        _adb("shell", "input", "keyevent", "KEYCODE_WAKEUP")
        sleep(1)
    if state.get("focus") != CHROME_PACKAGE:
        _adb("shell", "monkey", "-p", CHROME_PACKAGE, "-c", "android.intent.category.LAUNCHER", "1")
        sleep(2)
    port_out = _adb("forward", "tcp:0", f"localabstract:{DEVTOOLS_SOCKET}").strip()
    if not port_out.isdigit():
        raise XAdbError(f"unexpected adb forward output: {port_out[:40]}")
    port = int(port_out)
    target_id = ""
    browser = None
    try:
        version: Dict[str, Any] = {}
        for attempt in range(3):
            try:
                version = _http_json(port, "/json/version")
                break
            except OSError:
                if attempt == 2:
                    raise XAdbError("Chrome DevTools did not answer (is Chrome running on the device?)")
                sleep(2)
        bpath = urllib.parse.urlparse(version.get("webSocketDebuggerUrl", "")).path or "/devtools/browser"
        browser = Cdp(f"ws://127.0.0.1:{port}{bpath}")
        target_id = browser.call("Target.createTarget", {"url": "about:blank", "background": True})["targetId"]
        page_ws = ""
        for _ in range(10):
            page_ws = next((t.get("webSocketDebuggerUrl", "") for t in _http_json(port, "/json/list")
                            if t.get("id") == target_id), "")
            if page_ws:
                break
            sleep(0.5)
        if not page_ws:
            raise XAdbError("collector tab not visible to DevTools")
        browser.call("Target.activateTarget", {"targetId": target_id})  # background tabs are not rendered
        sleep(1)
        page = Cdp(f"ws://127.0.0.1:{port}{urllib.parse.urlparse(page_ws).path}")
        try:
            page.call("Page.enable")
            page.call("Page.navigate", {"url": url})
            deadline = time.monotonic() + PAGE_TIMEOUT
            while time.monotonic() < deadline:
                sleep(1)
                if page.evaluate(ready_js) or 0:
                    break
            items: Dict[str, Dict[str, Any]] = {}
            stale = scrolls = 0
            while len(items) < limit and scrolls <= max_scrolls and stale < 2:
                if prepare_js and page.evaluate(prepare_js):
                    sleep(1.2)
                before = len(items)
                for raw in page.evaluate(extract_js) or []:
                    if raw.get("id") and raw["id"] not in items:
                        items[raw["id"]] = normalize_row(raw)
                stale = stale + 1 if len(items) == before else 0
                if len(items) >= limit:
                    break
                page.evaluate(scroll_js)
                scrolls += 1
                sleep(2.2)
            return list(items.values())[:limit]
        finally:
            page.close()
    finally:
        if browser is not None:
            if target_id:
                try:
                    browser.call("Target.closeTarget", {"targetId": target_id})
                except XAdbError:
                    pass
            browser.close()
        try:
            _adb("forward", "--remove", f"tcp:{port}")
        except XAdbError:
            pass
        give_screen_back(state, CHROME_PACKAGE, sleep)


# ----------------------------------------------------------------------- cli

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="X/Twitter collector via logged-in Chrome on Android (ADB + DevTools)")
    parser.add_argument("--format", choices=("json", "text"), default="json")
    sub = parser.add_subparsers(dest="command", required=True, parser_class=argparse.ArgumentParser)
    p = sub.add_parser("search", help="Search posts (latest by default)")
    p.add_argument("query")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--top", action="store_true", help="Top results instead of latest")
    p.add_argument("--format", choices=("json", "text"), default="json")
    p = sub.add_parser("user", help="User timeline")
    p.add_argument("username", help="X username (without @)")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--format", choices=("json", "text"), default="json")
    p = sub.add_parser("tweet", help="Single post")
    p.add_argument("tweet_id")
    p.add_argument("--format", choices=("json", "text"), default="json")
    p = sub.add_parser("conversation", help="Post and visible replies")
    p.add_argument("tweet_id")
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--format", choices=("json", "text"), default="json")
    return parser


def run(args: argparse.Namespace) -> List[Dict[str, Any]]:
    try:
        if args.command == "search":
            return collect(search_url(args.query, "top" if args.top else "live"), args.limit)
        if args.command == "user":
            return collect(user_url(args.username.lstrip("@")), args.limit)
        if args.command == "tweet":
            items = [i for i in collect(tweet_url(args.tweet_id), 5, max_scrolls=0) if i["id"] == args.tweet_id]
            return items[:1] or [{"error": "post not found"}]
        if args.command == "conversation":
            return collect(tweet_url(args.tweet_id), args.limit)
        return [{"error": f"Unknown command: {args.command}"}]
    except (XAdbError, OSError, ValueError) as exc:
        return [{"error": f"x-adb: {exc}"}]


def emit(command: str, result: List[Dict[str, Any]], fmt: str) -> None:
    if fmt == "text":
        for item in result:
            if "error" in item:
                print(_clean_line(f"[ERROR] {item['error']}"))
                continue
            print(_clean_line(f"[{item.get('username', '?')}] {item.get('text', '')[:200]}"))
            print(_clean_line(f"  ♥{item.get('likes', 0)} ⟳{item.get('retweets', 0)} 👁{item.get('impressions', 0)} | {item.get('created_at', '')}"))
            print(_clean_line(f"  {item.get('url', '')}"))
            print()
    else:
        print(json.dumps({"command": command, "items": result, "backend": "adb",
                          "fetched_at": datetime.now(timezone.utc).isoformat()}, ensure_ascii=False, indent=2))


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    result = run(args)
    emit(args.command, result, args.format)
    return 1 if result and all("error" in i for i in result) else 0


if __name__ == "__main__":
    raise SystemExit(main())
