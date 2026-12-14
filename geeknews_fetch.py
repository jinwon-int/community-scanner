#!/usr/bin/env python3
"""GeekNews (news.hada.io) front-page collector — public page, no login or API key.

The front page is ranked by GeekNews points; the Atom feed (/rss/news) is
newest-first without points, so the page is used to get "popular now" like the
other collectors (HN top, DC best, Reddit hot).

    python3 geeknews_fetch.py top --limit 20
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import urllib.error
import urllib.request
from html.parser import HTMLParser
from typing import Any, Dict, List

BASE_URL = "https://news.hada.io"
USER_AGENT = os.environ.get("COMMUNITY_SCANNER_UA", "community-scanner-geeknews/0.1")
DEFAULT_TIMEOUT = 20
# Upper bound for one HTTP response body (same rule as the other fetchers, #10 F5).
MAX_RESPONSE_BYTES = 4 * 1024 * 1024

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_ROW_SPLIT_RE = re.compile(r"<div class=['\"]topic_row['\"]")
_ID_RE = re.compile(r"data-topic-state-id=['\"](\d+)['\"]")
_LINK_RE = re.compile(r"<a href=['\"]([^'\"]+)['\"][^>]*class=['\"]topic-title-link['\"]")
_HEADING_RE = re.compile(r"<h[1-6][^>]*class=['\"]topic-title-heading['\"][^>]*>(.*?)</h[1-6]>", re.S)
_DESC_RE = re.compile(r"<div class=['\"]topicdesc['\"]>(.*?)</div>", re.S)
_POINTS_RE = re.compile(r"id=['\"]tp\d+['\"]>(\d+)<")
_AUTHOR_RE = re.compile(r"points by <a href=['\"]/@[^'\"]*['\"]>(.*?)</a>", re.S)
_TIME_RE = re.compile(r"<time[^>]*datetime=['\"]([^'\"]+)['\"]")
_COMMENTS_RE = re.compile(r"data-topic-comment-count=['\"](\d+)['\"]")


class GeekNewsFetchError(RuntimeError):
    pass


class _TextOnly(HTMLParser):
    """Collect text nodes only; script/style content is dropped (no regex tag stripping)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: List[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def _text(fragment: str) -> str:
    p = _TextOnly()
    p.feed(fragment or "")
    p.close()
    return " ".join("".join(p.parts).split())


def _clean_line(value) -> str:
    return _CONTROL_CHARS_RE.sub(" ", str(value))


def _read_capped(resp, limit: int = MAX_RESPONSE_BYTES) -> bytes:
    data = resp.read(limit + 1)
    if len(data) > limit:
        raise GeekNewsFetchError(f"response body exceeds {limit} bytes")
    return data


def request_text(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "ko,en;q=0.8"})
    try:
        with urllib.request.urlopen(req, timeout=DEFAULT_TIMEOUT) as resp:
            return _read_capped(resp).decode(resp.headers.get_content_charset() or "utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raise GeekNewsFetchError(f"HTTP {exc.code} for {url}") from exc
    except urllib.error.URLError as exc:
        raise GeekNewsFetchError(f"Network error for {url}: {exc.reason}") from exc


def _int(m) -> int:
    return int(m.group(1)) if m else 0


def parse_front_page(page: str) -> List[Dict[str, Any]]:
    """Return front-page topics in page (rank) order."""
    items: List[Dict[str, Any]] = []
    for rank, row in enumerate(_ROW_SPLIT_RE.split(page)[1:], 1):
        topic_id = _ID_RE.search(row)
        heading = _HEADING_RE.search(row)
        if not topic_id or not heading:
            continue
        tid = topic_id.group(1)
        link = _LINK_RE.search(row)
        href = html.unescape(link.group(1)) if link else ""
        topic_url = f"{BASE_URL}/topic?id={tid}"
        if not href.startswith(("http://", "https://")):
            href = topic_url  # Ask/Show GN posts link to the topic itself
        desc = _DESC_RE.search(row)
        author = _AUTHOR_RE.search(row)
        published = _TIME_RE.search(row)
        items.append({
            "id": tid,
            "rank": rank,
            "title": _text(heading.group(1)),
            "url": topic_url,
            "link": href,
            "points": _int(_POINTS_RE.search(row)),
            "comments": _int(_COMMENTS_RE.search(row)),
            "author": _text(author.group(1)) if author else "",
            "published": published.group(1) if published else "",
            "summary": _text(desc.group(1)) if desc else "",
        })
    return items


def fetch_top(limit: int) -> Dict[str, Any]:
    items = parse_front_page(request_text(BASE_URL + "/"))
    if not items:
        raise GeekNewsFetchError("no topics parsed from the front page (layout change?)")
    return {"source": "geeknews", "items": items[:max(1, limit)]}


def emit_text(payload: Dict[str, Any]) -> str:
    lines = []
    for it in payload.get("items", []):
        lines.append(_clean_line(f"{it['rank']:>2}. [{it['points']}p {it['comments']}c] {it['title']}"))
        lines.append(_clean_line(f"    {it['url']}"))
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Fetch the GeekNews (news.hada.io) front page.")
    sub = parser.add_subparsers(dest="command", required=True)
    top = sub.add_parser("top", help="Front-page topics in rank order")
    top.add_argument("--limit", type=int, default=20)
    top.add_argument("--format", choices=("json", "text"), default="json")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    try:
        payload = fetch_top(args.limit)
    except GeekNewsFetchError as exc:
        print(json.dumps({"source": "geeknews", "items": [], "error": str(exc)}, ensure_ascii=False))
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    if args.format == "text":
        print(emit_text(payload))
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
