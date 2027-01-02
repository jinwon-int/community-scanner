#!/usr/bin/env python3
"""Clien (clien.net) board collector — public board list, no login.

Reads the newest pages of one board (default `news` = 새로운소식), keeps the
posts from the last N KST days and sorts them by views, so "popular recently"
is comparable to the other collectors. `--sort likes` reads the site's own
공감순 list instead, for boards too busy for the newest pages (`park` = 모두의공원).

    python3 clien_fetch.py board news --pages 2 --days 2 --limit 20
    python3 clien_fetch.py board park --sort likes --pages 1 --days 2 --limit 20
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

BASE_URL = "https://www.clien.net"
USER_AGENT = os.environ.get(
    "COMMUNITY_SCANNER_UA",
    "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Mobile Safari/537.36",
)
DEFAULT_TIMEOUT = 20
# Upper bound for one HTTP response body (same rule as the other fetchers, #10 F5).
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_PAGES = 5
# --sort value -> the site's list order (T31 = 등록일순, T33 = 공감순)
SORT_ORDERS = {"views": "T31", "likes": "T33"}
KST = timezone(timedelta(hours=9))

_BOARD_RE = re.compile(r"^[a-z][a-z0-9_]{1,30}$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_TITLE_RE = re.compile(r'data-role="list-title-text"[^>]*title="([^"]*)"')
_COMMENTS_RE = re.compile(r"data-comment-count=\"?(\d+)")
_TIME_RE = re.compile(r'class="list_time">\s*<span>\s*([^<]+?)\s*</span>')
_HIT_RE = re.compile(r'class="list_hit">\s*<span>\s*([^<]+?)\s*</span>')
_SYMPH_RE = re.compile(r'class="list_symph[^"]*"[^>]*>\s*<span>\s*(\d+)\s*</span>')
_NICK_RE = re.compile(r'class="nickname">\s*([^<]*?)\s*</span>|class="nickimg"><img[^>]*alt="([^"]*)"')
_HHMM_RE = re.compile(r"^\d{1,2}:\d{2}$")
_YMD_RE = re.compile(r"^(\d{2}|\d{4})-(\d{2})-(\d{2})$")


class ClienFetchError(RuntimeError):
    pass


def _clean_line(value) -> str:
    return _CONTROL_CHARS_RE.sub(" ", str(value))


def _read_capped(resp, limit: int = MAX_RESPONSE_BYTES) -> bytes:
    data = resp.read(limit + 1)
    if len(data) > limit:
        raise ClienFetchError(f"response body exceeds {limit} bytes")
    return data


def validate_board(board: str) -> str:
    if not _BOARD_RE.match(board or ""):
        raise ClienFetchError(f"invalid board name: {board!r}")
    return board


def request_text(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "ko,en;q=0.8"})
    try:
        with urllib.request.urlopen(req, timeout=DEFAULT_TIMEOUT) as resp:
            return _read_capped(resp).decode(resp.headers.get_content_charset() or "utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raise ClienFetchError(f"HTTP {exc.code} for {url}") from exc
    except urllib.error.URLError as exc:
        raise ClienFetchError(f"Network error for {url}: {exc.reason}") from exc


def parse_views(text: str) -> int:
    """'384' -> 384, '11.2 k' -> 11200, '1,234' -> 1234."""
    t = (text or "").strip().lower().replace(",", "").replace(" ", "")
    try:
        if t.endswith("k"):
            return int(round(float(t[:-1]) * 1000))
        return int(t)
    except ValueError:
        return 0


def parse_post_date(text: str, today: date) -> Optional[date]:
    """List time is 'HH:MM' for today's posts, 'yy-mm-dd' for older ones."""
    t = (text or "").strip()
    if _HHMM_RE.match(t):
        return today
    m = _YMD_RE.match(t)
    if not m:
        return None
    year = int(m.group(1))
    if year < 100:
        year += 2000
    try:
        return date(year, int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def parse_board(page: str, board: str, today: date) -> List[Dict[str, Any]]:
    """Regular posts of `board` on one list page (notices and other boards are skipped)."""
    marker = f'<a href="/service/board/{board}/'
    items: List[Dict[str, Any]] = []
    for chunk in page.split(marker)[1:]:
        post_id = re.match(r"(\d+)", chunk)
        head = chunk.split(">", 1)[0]
        if not post_id or "list_item" not in head or "notice" in head:
            continue
        row = chunk[:8000]  # chunks end at the next row; the cap only bounds the last one
        title = _TITLE_RE.search(row)
        if not title:
            continue
        when = _TIME_RE.search(row)
        hits = _HIT_RE.search(row)
        symph = _SYMPH_RE.search(row)
        comments = _COMMENTS_RE.search(head)
        nick = _NICK_RE.search(row)
        posted = parse_post_date(when.group(1), today) if when else None
        items.append({
            "id": post_id.group(1),
            "title": " ".join(html.unescape(title.group(1)).split()),
            "url": f"{BASE_URL}/service/board/{board}/{post_id.group(1)}",
            "views": parse_views(hits.group(1)) if hits else 0,
            "comments": int(comments.group(1)) if comments else 0,
            "likes": int(symph.group(1)) if symph else 0,
            "author": html.unescape((nick.group(1) or nick.group(2) or "").strip()) if nick else "",
            "date": posted.isoformat() if posted else "",
            "time": when.group(1) if when else "",
        })
    return items


def fetch_board(board: str, pages: int, days: int, limit: int, now: Optional[datetime] = None,
                sort: str = "views") -> Dict[str, Any]:
    board = validate_board(board)
    if sort not in SORT_ORDERS:
        raise ClienFetchError(f"invalid sort: {sort!r}")
    today = (now or datetime.now(KST)).astimezone(KST).date()
    cutoff = today - timedelta(days=max(1, days) - 1)
    seen, items = set(), []
    for po in range(min(max(1, pages), MAX_PAGES)):
        query = urllib.parse.urlencode({"od": SORT_ORDERS[sort], "po": po})
        for it in parse_board(request_text(f"{BASE_URL}/service/board/{board}?{query}"), board, today):
            if it["id"] not in seen:
                seen.add(it["id"])
                items.append(it)
    if not items:
        raise ClienFetchError(f"no posts parsed from board {board!r} (layout change?)")
    recent = [i for i in items if i["date"] and date.fromisoformat(i["date"]) >= cutoff]
    recent.sort(key=lambda i: (-i[sort], -i["views"], -i["comments"]))
    return {"source": "clien", "board": board, "sort": sort, "items": recent[:max(1, limit)]}


def emit_text(payload: Dict[str, Any]) -> str:
    lines = []
    for it in payload.get("items", []):
        lines.append(_clean_line(f"[{it['views']}v {it['likes']}l {it['comments']}c {it['date']}] {it['title']}"))
        lines.append(_clean_line(f"    {it['url']}"))
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Fetch a Clien board (default: 새로운소식).")
    sub = parser.add_subparsers(dest="command", required=True)
    b = sub.add_parser("board", help="Recent posts of one board sorted by views or likes")
    b.add_argument("board", nargs="?", default="news")
    b.add_argument("--pages", type=int, default=2, help=f"List pages to read (max {MAX_PAGES})")
    b.add_argument("--days", type=int, default=2, help="Keep posts from the last N KST days")
    b.add_argument("--sort", choices=sorted(SORT_ORDERS), default="views",
                   help="views: newest pages ranked by views; likes: the site's 공감순 list")
    b.add_argument("--limit", type=int, default=20)
    b.add_argument("--format", choices=("json", "text"), default="json")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        payload = fetch_board(args.board, args.pages, args.days, args.limit, sort=args.sort)
    except ClienFetchError as exc:
        print(json.dumps({"source": "clien", "items": [], "error": str(exc)}, ensure_ascii=False))
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    if args.format == "text":
        print(emit_text(payload))
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
