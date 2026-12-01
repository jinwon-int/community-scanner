#!/usr/bin/env python3
"""Reddit collector that reads reddit.com in Chrome on an Android device (ADB + DevTools).

Reddit answers direct ``.json``/``.rss`` requests with HTTP 403 ("blocked by
network security"), even from the phone's own browser, so this is the only
Reddit backend (the direct HTTP one was removed). The normal
web pages still render there without login, so this backend reads the rendered
DOM instead (``shreddit-post``, ``shreddit-comment`` and the search result units).

All device handling is shared with the X backend: ``x_adb_fetch.collect`` does the
busy skip, wake/sleep, Chrome to front, one dedicated tab, cleanup and giving the
screen back. This module only supplies Reddit URLs, extraction JS and row
normalization. Read-only: it never votes, posts, joins or types.

CLI and output contract are those of ``reddit_fetch.py`` (same parser, same
payload keys, items through ``reddit_fetch.normalize_submission``), plus a
top-level ``"backend": "adb"``. Fields the page does not show are ``None``.

Environment: the ``X_ADB_*`` settings (``X_ADB_SERIAL``, ``X_ADB_BIN``,
``X_ADB_BUSY_POLICY``, ``X_ADB_PAGE_TIMEOUT``, ``X_ADB_CHROME_PACKAGE``) apply
here too, because the phone, Chrome and busy policy are the same.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional


def _load_sibling(name: str):
    """Load a collector that sits next to this file, whatever the cwd/sys.path (like x_fetch.py)."""
    path = Path(__file__).resolve().with_name(f"{name}.py")
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None or not path.exists():
        raise ImportError(f"{name}.py not found next to reddit_adb_fetch.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


xadb = _load_sibling("x_adb_fetch")
rf = _load_sibling("reddit_fetch")

BASE = rf.BASE
XAdbError = xadb.XAdbError
_clean_line = rf._clean_line

_SUBREDDIT_RE = re.compile(r"[A-Za-z0-9_]{2,21}(?:\+[A-Za-z0-9_]{2,21})*")
_BLOCKED_RE = r"/blocked by network security|whoa there, pardner/i"

# ------------------------------------------------------------------ extraction

# Rows for feed cards and the post page header (<shreddit-post> attributes).
POSTS_JS = r"""[...document.querySelectorAll('shreddit-post')].map(e => { const a = n => e.getAttribute(n);
  return { kind: 'post', id: a('id') || '', title: a('post-title') || '',
    subreddit: a('subreddit-name') || (a('subreddit-prefixed-name') || '').replace(/^r\//, ''),
    author: a('author') || '', score: a('score'), comments: a('comment-count'),
    created: a('created-timestamp') || '', permalink: a('permalink') || '', url: a('content-href') || '',
    selftext: e.querySelector('[slot="text-body"]')?.innerText || '',
    nsfw: e.hasAttribute('nsfw') || null, spoiler: e.hasAttribute('spoiler') || null,
    stickied: e.hasAttribute('stickied') || null }; })"""

COMMENTS_JS = r"""[...document.querySelectorAll('shreddit-comment')].map(e => { const a = n => e.getAttribute(n);
  const body = e.querySelector(':scope > [slot="comment"]') || e.querySelector('[slot="comment"]');
  return { kind: 'comment', id: a('thingid') || '', author: a('author') || '', score: a('score'),
    depth: a('depth'), created: a('created') || '', permalink: a('permalink') || '',
    body: body?.innerText || '' }; })"""

# Search result units carry the post id/title/author/subreddit/flags in their tracking JSON;
# vote and comment counts are the two <faceplate-number>s of the counter row.
SEARCH_JS = r"""[...document.querySelectorAll('[data-testid="search-post-unit"]')].map(u => {
  let ctx = {}; try { ctx = JSON.parse(u.querySelector('search-telemetry-tracker')
    ?.getAttribute('data-faceplate-tracking-context') || '{}'); } catch (_) {}
  const link = u.querySelector('a[data-testid="post-title"]');
  const nums = [...(u.querySelector('[data-testid="search-counter-row"]') || u)
    .querySelectorAll('faceplate-number')].map(n => n.getAttribute('number'));
  return { kind: 'post', id: ctx.post?.id || '', title: ctx.post?.title || link?.getAttribute('aria-label') || '',
    subreddit: ctx.subreddit?.name || '', author: ctx.profile?.name || '',
    score: nums.length > 1 ? nums[0] : null, comments: nums.length > 1 ? nums[1] : null,
    created: u.querySelector('faceplate-timeago')?.getAttribute('ts') || '',
    permalink: link?.getAttribute('href') || '', url: '', selftext: '',
    nsfw: ctx.post?.nsfw ?? null, spoiler: ctx.post?.spoiler ?? null, stickied: null }; })"""


def _extract_js(rows_js: str) -> str:
    """Wrap row JS; an otherwise empty page that is Reddit's block page yields a marker row."""
    return (f"(() => {{ const rows = {rows_js}; if (rows.length) return rows;"
            f" return {_BLOCKED_RE}.test(document.body?.innerText || '') ? [{{id: '__blocked__', kind: 'blocked'}}] : []; }})()")


def _ready_js(selector_js: str) -> str:
    return f"(() => !!({selector_js}) || {_BLOCKED_RE}.test(document.body?.innerText || ''))()"


READY_POSTS = _ready_js("document.querySelector('shreddit-post')")
READY_SEARCH = _ready_js("document.querySelector('[data-testid=\"search-post-unit\"]')")
# Post page: wait for comments, or for a post that has none.
READY_COMMENTS = _ready_js("document.querySelector('shreddit-comment') || "
                           "document.querySelector('shreddit-post[comment-count=\"0\"]')")
SCROLL_JS = "window.scrollTo(0, document.body.scrollHeight)"  # feeds load the next page at the bottom


# --------------------------------------------------------------- normalization

def _to_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    text = str(value or "").strip()
    return int(text) if re.fullmatch(r"-?\d+", text) else None


def parse_timestamp(value: Any) -> Optional[float]:
    """'2026-11-30T20:39:55.334000+0000' (Reddit DOM) -> epoch seconds, None if unparseable."""
    m = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:?\d\d)?", str(value or "").strip())
    if not m:
        return None
    tz = m.group(3) or "+00:00"
    if tz == "Z":
        tz = "+00:00"
    elif ":" not in tz:
        tz = tz[:3] + ":" + tz[3:]
    frac = ((m.group(2) or "") + "000000")[:6]
    try:
        return datetime.fromisoformat(f"{m.group(1)}.{frac}{tz}").timestamp()
    except ValueError:
        return None


def _bare_id(fullname: str, prefix: str) -> str:
    return fullname[len(prefix):] if fullname.startswith(prefix) else fullname


def _site_path(value: Any) -> str:
    """Only site-relative paths ('/r/...') are kept as permalinks."""
    text = str(value or "")
    return text if text.startswith("/") and not text.startswith("//") else ""


def _optional_flag(value: Any) -> Optional[bool]:
    return value if isinstance(value, bool) else None


def normalize_post(raw: Dict[str, Any]) -> Dict[str, Any]:
    """DOM row -> the exact item shape of ``reddit_fetch.normalize_submission``."""
    fullname = str(raw.get("id") or "")
    permalink = _site_path(raw.get("permalink"))
    if not fullname.startswith("t3_"):
        m = re.search(r"/comments/([A-Za-z0-9]+)", permalink)
        fullname = f"t3_{m.group(1)}" if m else fullname
    created = parse_timestamp(raw.get("created"))
    return rf.normalize_submission({
        "id": _bare_id(fullname, "t3_") or None,
        "name": fullname or None,
        "title": raw.get("title") or None,
        "subreddit": raw.get("subreddit") or None,
        "author": raw.get("author") or None,
        "score": _to_int(raw.get("score")),
        "num_comments": _to_int(raw.get("comments")),
        "created_utc": float(int(created)) if created is not None else None,
        "permalink": permalink,
        "url": raw.get("url") or None,
        "selftext": raw.get("selftext") or "",
        "over_18": _optional_flag(raw.get("nsfw")),
        "spoiler": _optional_flag(raw.get("spoiler")),
        "stickied": _optional_flag(raw.get("stickied")),
    })


def normalize_comment(raw: Dict[str, Any]) -> Dict[str, Any]:
    """DOM row -> the item shape of ``reddit_fetch.flatten_comments``."""
    fullname = str(raw.get("id") or "")
    created = parse_timestamp(raw.get("created"))
    created_utc = float(int(created)) if created is not None else None
    body = raw.get("body") or ""
    return {
        "id": _bare_id(fullname, "t1_") or None,
        "fullname": fullname or None,
        "author": raw.get("author") or None,
        "score": _to_int(raw.get("score")),
        "created_utc": created_utc,
        "created_iso": rf.utc_iso(created_utc),
        "body": body,
        "body_excerpt": rf.excerpt(body),
        "depth": _to_int(raw.get("depth")) or 0,
        "permalink": _site_path(raw.get("permalink")),
    }


def normalize_row(raw: Dict[str, Any]) -> Dict[str, Any]:
    kind = raw.get("kind")
    if kind == "blocked":
        return {"_blocked": True}
    if kind == "comment":
        return dict(normalize_comment(raw), _kind="comment")
    return dict(normalize_post(raw), _kind="post")


# ------------------------------------------------------------------------ urls

def _subreddit(name: str) -> str:
    name = re.sub(r"^/?r/", "", name.strip())
    if not _SUBREDDIT_RE.fullmatch(name):
        raise rf.RedditFetchError(f"invalid subreddit: {name[:40]}")
    return name


def listing_url(subreddit: str, sort: str, time_filter: str) -> str:
    if sort not in rf.VALID_LIST_SORTS:
        raise rf.RedditFetchError(f"Invalid sort: {sort}")
    if time_filter not in rf.VALID_TIME:
        raise rf.RedditFetchError(f"Invalid time filter: {time_filter}")
    url = f"{BASE}/r/{_subreddit(subreddit)}/{sort}/"
    return url + (f"?t={time_filter}" if sort in {"top", "controversial"} else "")


def search_url(query: str, subreddit: Optional[str], sort: str, time_filter: str) -> str:
    if sort not in rf.VALID_SEARCH_SORTS:
        raise rf.RedditFetchError(f"Invalid search sort: {sort}")
    if time_filter not in rf.VALID_TIME:
        raise rf.RedditFetchError(f"Invalid time filter: {time_filter}")
    params = {"q": query, "type": "posts", "sort": sort, "t": time_filter}
    if subreddit:
        params["restrict_sr"] = "1"
        return f"{BASE}/r/{_subreddit(subreddit)}/search/?{urllib.parse.urlencode(params)}"
    return f"{BASE}/search/?{urllib.parse.urlencode(params)}"


def post_url(ref: str, comment_sort: Optional[str] = None) -> str:
    if comment_sort is not None and comment_sort not in rf.VALID_COMMENT_SORTS:
        raise rf.RedditFetchError(f"Invalid comment sort: {comment_sort}")
    url = f"{BASE}/comments/{rf.extract_post_id(ref)}/"
    return url + (f"?sort={comment_sort}" if comment_sort else "")


# ---------------------------------------------------------------- collection

def _collect(url: str, limit: int, rows_js: str, ready_js: str, max_scrolls: int = 6) -> List[Dict[str, Any]]:
    rows = xadb.collect(url, max(1, limit), max_scrolls=max_scrolls, ready_js=ready_js,
                        extract_js=_extract_js(rows_js), normalize_row=normalize_row,
                        prepare_js=None, scroll_js=SCROLL_JS)
    if any(r.get("_blocked") for r in rows):
        raise XAdbError("Reddit returned its 'blocked by network security' page")
    return rows


def _strip(rows: List[Dict[str, Any]], kind: str) -> List[Dict[str, Any]]:
    return [{k: v for k, v in r.items() if k != "_kind"} for r in rows if r.get("_kind") == kind]


def _now() -> Optional[str]:
    return rf.utc_iso(time.time())


def fetch_listing(subreddit: str, sort: str, limit: int, time_filter: str) -> Dict[str, Any]:
    url = listing_url(subreddit, sort, time_filter)
    posts = _strip(_collect(url, limit, POSTS_JS, READY_POSTS), "post")[:limit]
    return {"mode": "subreddit", "subreddit": subreddit, "sort": sort, "time": time_filter,
            "count": len(posts), "items": posts, "fetched_at": _now()}


def fetch_search(query: str, subreddit: Optional[str], sort: str, limit: int, time_filter: str) -> Dict[str, Any]:
    url = search_url(query, subreddit, sort, time_filter)
    items = []
    for post in _strip(_collect(url, limit, SEARCH_JS, READY_SEARCH), "post")[:limit]:
        post["search_summary"] = ""  # the HTTP backend's RSS summary/updated have no DOM equivalent
        post["search_updated"] = ""
        items.append(post)
    return {"mode": "search", "query": query, "subreddit": subreddit, "sort": sort, "time": time_filter,
            "count": len(items), "items": items, "fetched_at": _now()}


def fetch_post(ref: str) -> Dict[str, Any]:
    url = post_url(ref)
    posts = _strip(_collect(url, 1, POSTS_JS, READY_POSTS, max_scrolls=0), "post")
    if not posts:
        raise rf.RedditFetchError(f"post not found: {ref}")
    return {"mode": "post", "post": posts[0], "fetched_at": _now()}


def fetch_comments(ref: str, sort: str, limit: int) -> Dict[str, Any]:
    url = post_url(ref, sort)
    rows = _collect(url, limit + 1, f"[...{POSTS_JS}, ...{COMMENTS_JS}]", READY_COMMENTS)
    posts = _strip(rows, "post")
    if not posts:
        raise rf.RedditFetchError(f"post not found: {ref}")
    comments = _strip(rows, "comment")[:limit]
    return {"mode": "comments", "sort": sort, "count": len(comments), "post": posts[0],
            "items": comments, "fetched_at": _now()}


# ----------------------------------------------------------------------- cli

def run(args) -> Dict[str, Any]:
    if args.command == "subreddit":
        return fetch_listing(args.name, args.sort, args.limit, args.time)
    if args.command == "search":
        return fetch_search(args.query, args.subreddit, args.sort, args.limit, args.time)
    if args.command == "post":
        return fetch_post(args.ref)
    if args.command == "comments":
        return fetch_comments(args.ref, args.sort, args.limit)
    raise rf.RedditFetchError(f"command not supported by the adb backend: {args.command}")


def main(argv: Optional[List[str]] = None) -> int:
    args = rf.build_parser().parse_args(argv)
    output_format = getattr(args, "format", None) or "json"
    try:
        payload = run(args)
    except (XAdbError, rf.RedditFetchError, OSError, ValueError) as exc:
        message = f"reddit-adb: {exc}"
        if output_format == "text":
            print(_clean_line(f"ERROR: {message}"), file=sys.stderr)
        else:
            print(json.dumps({"mode": args.command, "error": message, "count": 0, "items": [],
                              "backend": "adb", "fetched_at": _now()}, ensure_ascii=False, indent=2))
        return 1
    payload["backend"] = "adb"
    if output_format == "text":
        print(rf.emit_text(payload))
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
