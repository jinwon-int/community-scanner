#!/usr/bin/env python3
"""Reddit collector entry point for community scanner.

Reddit is read only through Chrome on an Android device via ADB + DevTools
(``reddit_adb_fetch.py``). The direct ``.json``/``.rss`` HTTP backend was
removed: Reddit answers it with HTTP 403 (and plain page requests with a
JavaScript bot check). This module keeps the shared CLI, output contract and
normalizers that the ADB backend reuses.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

BASE = "https://www.reddit.com"
VALID_LIST_SORTS = {"hot", "new", "top", "rising", "controversial"}
VALID_SEARCH_SORTS = {"relevance", "hot", "top", "new", "comments"}
VALID_COMMENT_SORTS = {"confidence", "top", "new", "controversial", "old", "qa"}
VALID_TIME = {"hour", "day", "week", "month", "year", "all"}


class RedditFetchError(RuntimeError):
    pass


# Text mode only: C0/C1 controls (newline, CR, ESC, ...) in scraped fields could
# forge extra rows or ANSI sequences. JSON output is unaffected (#10 F4).
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _clean_line(value) -> str:
    return _CONTROL_CHARS_RE.sub(" ", str(value))


def utc_iso(ts: Optional[float]) -> Optional[str]:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def excerpt(text: Optional[str], limit: int = 220) -> str:
    if not text:
        return ""
    clean = re.sub(r"\s+", " ", text).strip()
    if len(clean) <= limit:
        return clean
    return clean[: limit - 3].rstrip() + "..."


def normalize_submission(post: Dict[str, Any]) -> Dict[str, Any]:
    permalink = post.get("permalink") or ""
    return {
        "id": post.get("id"),
        "fullname": post.get("name"),
        "title": post.get("title"),
        "subreddit": post.get("subreddit"),
        "author": post.get("author"),
        "score": post.get("score"),
        "num_comments": post.get("num_comments"),
        "created_utc": post.get("created_utc"),
        "created_iso": utc_iso(post.get("created_utc")),
        "permalink": permalink,
        "url": post.get("url"),
        "selftext": post.get("selftext") or "",
        "selftext_excerpt": excerpt(post.get("selftext")),
        "over_18": post.get("over_18"),
        "spoiler": post.get("spoiler"),
        "stickied": post.get("stickied"),
    }


def flatten_comments(children: Iterable[Dict[str, Any]], *, limit: Optional[int] = None, depth: int = 0) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for child in children:
        if child.get("kind") != "t1":
            continue
        data = child.get("data", {})
        permalink = data.get("permalink") or ""
        item = {
            "id": data.get("id"),
            "fullname": data.get("name"),
            "author": data.get("author"),
            "score": data.get("score"),
            "created_utc": data.get("created_utc"),
            "created_iso": utc_iso(data.get("created_utc")),
            "body": data.get("body") or "",
            "body_excerpt": excerpt(data.get("body")),
            "depth": depth,
            "permalink": permalink,
        }
        out.append(item)
        if limit is not None and len(out) >= limit:
            return out[:limit]
        replies = data.get("replies")
        if isinstance(replies, dict):
            nested = flatten_comments(replies.get("data", {}).get("children", []), limit=None if limit is None else max(limit - len(out), 0), depth=depth + 1)
            out.extend(nested)
            if limit is not None and len(out) >= limit:
                return out[:limit]
    return out


def extract_post_id(value: str) -> str:
    value = value.strip()
    if re.fullmatch(r"[A-Za-z0-9]{5,8}", value):
        return value
    match = re.search(r"/comments/([A-Za-z0-9]+)/", value)
    if match:
        return match.group(1)
    match = re.search(r"comments/([A-Za-z0-9]+)", value)
    if match:
        return match.group(1)
    raise RedditFetchError(f"Could not extract Reddit post id from: {value}")


def render_submission_text(post: Dict[str, Any]) -> str:
    lines = [
        f"- r/{post.get('subreddit')} | {post.get('title')}",
        f"  id: {post.get('id')} | author: u/{post.get('author')} | score: {post.get('score')} | comments: {post.get('num_comments')}",
        f"  created: {post.get('created_iso')}",
        f"  url: {post.get('url')}",
        f"  permalink: https://www.reddit.com{post.get('permalink') or ''}",
    ]
    if post.get("selftext_excerpt"):
        lines.append(f"  text: {post['selftext_excerpt']}")
    return "\n".join(_clean_line(line) for line in lines)


def render_comment_text(comment: Dict[str, Any]) -> str:
    indent = "  " * int(comment.get("depth") or 0)
    return (
        f"- depth={comment.get('depth')} | u/{comment.get('author')} | score={comment.get('score')} | {comment.get('created_iso')}\n"
        f"  {indent}{comment.get('body_excerpt')}\n"
        f"  link: https://www.reddit.com{comment.get('permalink') or ''}"
    )


def emit_text(payload: Dict[str, Any]) -> str:
    mode = payload.get("mode")
    if mode == "subreddit":
        header = f"subreddit=r/{payload.get('subreddit')} sort={payload.get('sort')} time={payload.get('time')} count={payload.get('count')}"
        body = "\n\n".join(render_submission_text(item) for item in payload.get("items", [])) or "(no posts)"
        return f"{header}\n\n{body}"
    if mode == "search":
        scope = f"r/{payload['subreddit']}" if payload.get("subreddit") else "all"
        header = f"search query={payload.get('query')!r} scope={scope} sort={payload.get('sort')} time={payload.get('time')} count={payload.get('count')}"
        body = "\n\n".join(render_submission_text(item) for item in payload.get("items", [])) or "(no posts)"
        return f"{header}\n\n{body}"
    if mode == "post":
        return render_submission_text(payload.get("post", {}))
    if mode == "comments":
        header = render_submission_text(payload.get("post", {}))
        body = "\n\n".join(render_comment_text(item) for item in payload.get("items", [])) or "(no comments)"
        return f"{header}\n\ncomments sort={payload.get('sort')} count={payload.get('count')}\n\n{body}"
    return json.dumps(payload, ensure_ascii=False, indent=2)


def add_format_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--format", choices=("json", "text"), default=None, help="Output format")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Fetch public Reddit data from the CLI for agent use "
                                                 "(phone Chrome via ADB).")
    parser.add_argument("--format", choices=("json", "text"), default="json", help="Output format")
    sub = parser.add_subparsers(dest="command", required=True)

    subreddit = sub.add_parser("subreddit", help="Fetch a subreddit listing")
    add_format_arg(subreddit)
    subreddit.add_argument("name", help="Subreddit name, without r/")
    subreddit.add_argument("--sort", default="hot", choices=sorted(VALID_LIST_SORTS))
    subreddit.add_argument("--time", default="day", choices=sorted(VALID_TIME))
    subreddit.add_argument("--limit", type=int, default=10)

    search = sub.add_parser("search", help="Search Reddit posts")
    add_format_arg(search)
    search.add_argument("query", help="Search query")
    search.add_argument("--subreddit", help="Restrict search to a subreddit")
    search.add_argument("--sort", default="relevance", choices=sorted(VALID_SEARCH_SORTS))
    search.add_argument("--time", default="week", choices=sorted(VALID_TIME))
    search.add_argument("--limit", type=int, default=10)

    post = sub.add_parser("post", help="Fetch one Reddit post by URL or id")
    add_format_arg(post)
    post.add_argument("ref", help="Reddit post URL or base36 id")

    comments = sub.add_parser("comments", help="Fetch comments for a Reddit post by URL or id")
    add_format_arg(comments)
    comments.add_argument("ref", help="Reddit post URL or base36 id")
    comments.add_argument("--sort", default="top", choices=sorted(VALID_COMMENT_SORTS))
    comments.add_argument("--limit", type=int, default=20)

    return parser


def _adb_main(argv: List[str]) -> int:
    """Delegate to the sibling reddit_adb_fetch.py (same CLI and output contract)."""
    import importlib.util
    from pathlib import Path
    path = Path(__file__).resolve().with_name("reddit_adb_fetch.py")
    spec = importlib.util.spec_from_file_location("reddit_adb_fetch", path)
    if spec is None or spec.loader is None or not path.exists():
        print(json.dumps({"error": "reddit_adb_fetch.py not found next to reddit_fetch.py"}, ensure_ascii=False))
        return 1
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.main(argv)


def main(argv: Optional[List[str]] = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    return _adb_main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
