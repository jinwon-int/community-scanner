#!/usr/bin/env python3
"""Hugging Face Daily Papers collector — public JSON API, no token.

Returns the papers from the latest N daily batches (HF does not post on
weekends, so "latest batches" is used instead of a fixed hour window), sorted
by upvotes.

    python3 hf_papers_fetch.py daily --limit 20 --batches 2
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import date
from typing import Any, Dict, List, Optional

API_URL = "https://huggingface.co/api/daily_papers"
PAPER_URL = "https://huggingface.co/papers/"
USER_AGENT = os.environ.get("COMMUNITY_SCANNER_UA", "community-scanner-hfpapers/0.1")
DEFAULT_TIMEOUT = 20
# Upper bound for one HTTP response body (same rule as the other fetchers, #10 F5).
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
SUMMARY_CHARS = 1500

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


class HFPapersFetchError(RuntimeError):
    pass


def _clean_line(value) -> str:
    return _CONTROL_CHARS_RE.sub(" ", str(value))


def _read_capped(resp, limit: int = MAX_RESPONSE_BYTES) -> bytes:
    data = resp.read(limit + 1)
    if len(data) > limit:
        raise HFPapersFetchError(f"response body exceeds {limit} bytes")
    return data


def request_json(url: str) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=DEFAULT_TIMEOUT) as resp:
            return json.loads(_read_capped(resp).decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise HFPapersFetchError(f"HTTP {exc.code} for {url}") from exc
    except urllib.error.URLError as exc:
        raise HFPapersFetchError(f"Network error for {url}: {exc.reason}") from exc
    except ValueError as exc:
        raise HFPapersFetchError(f"invalid JSON from {url}") from exc


def _as_int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def normalize(rows: Any, batches: int = 2) -> List[Dict[str, Any]]:
    """Keep the latest `batches` daily batches, sorted by upvotes (desc)."""
    if not isinstance(rows, list):
        raise HFPapersFetchError("unexpected payload shape (expected a list)")
    items: List[Dict[str, Any]] = []
    for row in rows:
        paper = row.get("paper") if isinstance(row, dict) else None
        if not isinstance(paper, dict) or not paper.get("id"):
            continue
        pid = str(paper["id"])
        authors = [a.get("name", "") for a in (paper.get("authors") or []) if isinstance(a, dict)]
        items.append({
            "id": pid,
            "title": " ".join(str(paper.get("title") or row.get("title") or "").split()),
            "url": PAPER_URL + urllib.parse.quote(pid, safe=".-_"),
            "upvotes": _as_int(paper.get("upvotes")),
            "comments": _as_int(row.get("numComments")),
            "authors": ", ".join(a for a in authors[:3] if a) + (" et al." if len(authors) > 3 else ""),
            "batch": str(paper.get("submittedOnDailyAt") or row.get("publishedAt") or "")[:10],
            "published": str(paper.get("publishedAt") or ""),
            "summary": " ".join(str(paper.get("summary") or row.get("summary") or "").split())[:SUMMARY_CHARS],
        })
    keep = set(sorted({i["batch"] for i in items if i["batch"]}, reverse=True)[:max(1, batches)])
    items = [i for i in items if i["batch"] in keep]
    items.sort(key=lambda i: (-i["upvotes"], -i["comments"]))
    return items


def fetch_daily(limit: int, batches: int, day: Optional[str] = None) -> Dict[str, Any]:
    url = API_URL
    if day:
        date.fromisoformat(day)  # ValueError -> argparse-style failure below
        url += "?" + urllib.parse.urlencode({"date": day})
    items = normalize(request_json(url), batches)
    return {"source": "hfpapers", "items": items[:max(1, limit)]}


def emit_text(payload: Dict[str, Any]) -> str:
    lines = []
    for it in payload.get("items", []):
        lines.append(_clean_line(f"[{it['upvotes']}▲ {it['comments']}c {it['batch']}] {it['title']}"))
        lines.append(_clean_line(f"    {it['url']}"))
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Fetch Hugging Face Daily Papers.")
    sub = parser.add_subparsers(dest="command", required=True)
    daily = sub.add_parser("daily", help="Latest daily papers sorted by upvotes")
    daily.add_argument("--limit", type=int, default=20)
    daily.add_argument("--batches", type=int, default=2, help="How many latest daily batches to keep")
    daily.add_argument("--date", help="A specific day (YYYY-MM-DD) instead of the latest list")
    daily.add_argument("--format", choices=("json", "text"), default="json")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        payload = fetch_daily(args.limit, args.batches, args.date)
    except ValueError:
        parser.error("--date must be YYYY-MM-DD")
    except HFPapersFetchError as exc:
        print(json.dumps({"source": "hfpapers", "items": [], "error": str(exc)}, ensure_ascii=False))
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    if args.format == "text":
        print(emit_text(payload))
    else:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
