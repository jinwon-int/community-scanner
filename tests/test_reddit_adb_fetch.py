"""Offline tests for the ADB/DevTools Reddit backend — no device, no network."""
import contextlib
import importlib.util
import inspect
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


rad = load("reddit_adb_fetch")
rf = rad.rf

SUBMISSION_KEYS = set(rf.normalize_submission({}))
COMMENT_KEYS = set(rf.flatten_comments([{"kind": "t1", "data": {}}])[0])

# Attribute values as observed on <shreddit-post> in a subreddit feed (2026-11).
LISTING_ROW = {
    "kind": "post", "id": "t3_1abcdef", "title": "Example title", "subreddit": "LocalLLaMA",
    "author": "example_user", "score": "857", "comments": "220",
    "created": "2026-11-30T19:08:42.334000+0000",
    "permalink": "/r/LocalLLaMA/comments/1abcdef/example_title/",
    "url": "https://example.test/article", "selftext": "Body text\n\nmore",
    "nsfw": None, "spoiler": None, "stickied": None,
}
# Shape produced by SEARCH_JS from a search result unit's tracking JSON.
SEARCH_ROW = {
    "kind": "post", "id": "t3_1y3q68f", "title": "Search hit", "subreddit": "LocalLLaMA",
    "author": "someone", "score": "1755", "comments": "86", "created": "2026-11-23T18:34:29.542000+0000",
    "permalink": "/r/LocalLLaMA/comments/1y3q68f/search_hit/", "url": "", "selftext": "",
    "nsfw": False, "spoiler": False, "stickied": None,
}
COMMENT_ROW = {
    "kind": "comment", "id": "t1_19tbd696t8dcx", "author": "commenter", "score": "1516", "depth": "1",
    "created": "2026-11-28T11:35:07.713000+0000",
    "permalink": "/r/LocalLLaMA/comments/1y7k1gb/comment/19tbd696t8dcx/", "body": "A reply",
}


class NormalizeTests(unittest.TestCase):
    def test_listing_row_has_exact_http_backend_keys(self):
        item = rad.normalize_post(LISTING_ROW)
        self.assertEqual(set(item), SUBMISSION_KEYS)
        self.assertEqual((item["id"], item["fullname"]), ("1abcdef", "t3_1abcdef"))
        self.assertEqual((item["score"], item["num_comments"]), (857, 220))
        self.assertEqual(item["created_utc"], 1796065722.0)
        self.assertEqual(item["created_iso"], "2026-11-30T19:08:42+00:00")
        self.assertEqual(item["selftext_excerpt"], "Body text more")
        self.assertEqual(item["url"], "https://example.test/article")
        # Flags the feed does not expose stay None instead of a guessed False.
        self.assertEqual((item["over_18"], item["spoiler"], item["stickied"]), (None, None, None))

    def test_search_row_keeps_known_flags_and_missing_url_is_none(self):
        item = rad.normalize_post(SEARCH_ROW)
        self.assertEqual((item["over_18"], item["spoiler"]), (False, False))
        self.assertIsNone(item["url"])
        self.assertEqual(item["score"], 1755)

    def test_id_falls_back_to_permalink_and_hidden_scores_are_none(self):
        item = rad.normalize_post(dict(SEARCH_ROW, id="", score="•", comments=None))
        self.assertEqual((item["id"], item["fullname"]), ("1y3q68f", "t3_1y3q68f"))
        self.assertIsNone(item["score"])
        self.assertIsNone(item["num_comments"])

    def test_only_site_relative_permalinks_are_kept(self):
        for bad in ("javascript:alert(1)", "//evil.example/r/x", "https://evil.example/r/x"):
            with self.subTest(permalink=bad):
                self.assertEqual(rad.normalize_post(dict(LISTING_ROW, permalink=bad))["permalink"], "")
                self.assertEqual(rad.normalize_comment(dict(COMMENT_ROW, permalink=bad))["permalink"], "")

    def test_comment_row_has_flatten_comments_keys(self):
        item = rad.normalize_comment(COMMENT_ROW)
        self.assertEqual(set(item), COMMENT_KEYS)
        self.assertEqual((item["id"], item["fullname"], item["depth"], item["score"]),
                         ("19tbd696t8dcx", "t1_19tbd696t8dcx", 1, 1516))
        self.assertEqual(item["created_iso"], "2026-11-28T11:35:07+00:00")

    def test_row_dispatch_and_block_marker(self):
        self.assertEqual(rad.normalize_row({"id": "__blocked__", "kind": "blocked"}), {"_blocked": True})
        self.assertEqual(rad.normalize_row(COMMENT_ROW)["_kind"], "comment")
        self.assertEqual(rad.normalize_row(LISTING_ROW)["_kind"], "post")

    def test_parse_timestamp_variants(self):
        self.assertEqual(rad.parse_timestamp("2026-11-30T19:08:42+0000"), 1796065722.0)
        self.assertEqual(rad.parse_timestamp("2026-11-30T19:08:42Z"), 1796065722.0)
        self.assertEqual(rad.parse_timestamp("2026-11-30T20:08:42.5+01:00"), 1796065722.5)
        self.assertEqual(rad.parse_timestamp("2026-11-30T19:08:42"), 1796065722.0)  # no zone -> UTC
        for bad in ("", None, "3 hours ago", "2026-13-40T00:00:00Z"):
            self.assertIsNone(rad.parse_timestamp(bad))


class UrlTests(unittest.TestCase):
    def test_listing_urls(self):
        self.assertEqual(rad.listing_url("LocalLLaMA", "hot", "day"), "https://www.reddit.com/r/LocalLLaMA/hot/")
        self.assertEqual(rad.listing_url("r/python", "top", "week"), "https://www.reddit.com/r/python/top/?t=week")
        self.assertEqual(rad.listing_url("a_b+cd", "controversial", "all"),
                         "https://www.reddit.com/r/a_b+cd/controversial/?t=all")
        for bad in ("../x", "a/b", "x", "a?b=c"):
            with self.subTest(name=bad), self.assertRaises(rf.RedditFetchError):
                rad.listing_url(bad, "hot", "day")
        with self.assertRaises(rf.RedditFetchError):
            rad.listing_url("python", "best", "day")

    def test_search_urls(self):
        self.assertEqual(rad.search_url("a b&c", None, "new", "week"),
                         "https://www.reddit.com/search/?q=a+b%26c&type=posts&sort=new&t=week")
        self.assertEqual(rad.search_url("qwen", "LocalLLaMA", "top", "day"),
                         "https://www.reddit.com/r/LocalLLaMA/search/?q=qwen&type=posts&sort=top&t=day&restrict_sr=1")
        with self.assertRaises(rf.RedditFetchError):
            rad.search_url("q", None, "rising", "day")

    def test_post_urls(self):
        self.assertEqual(rad.post_url("1abcdef"), "https://www.reddit.com/comments/1abcdef/")
        self.assertEqual(rad.post_url("https://www.reddit.com/r/x/comments/1abcdef/title/", "new"),
                         "https://www.reddit.com/comments/1abcdef/?sort=new")
        with self.assertRaises(rf.RedditFetchError):
            rad.post_url("1abcdef", "best")
        with self.assertRaises(rf.RedditFetchError):
            rad.post_url("not a post")


class CollectionTests(unittest.TestCase):
    def test_listing_uses_shared_x_collect_with_reddit_hooks(self):
        rows = [rad.normalize_row(LISTING_ROW), rad.normalize_row(dict(LISTING_ROW, id="t3_2abcdef"))]
        with mock.patch.object(rad.xadb, "collect", return_value=rows) as collect:
            payload = rad.fetch_listing("LocalLLaMA", "new", 1, "day")
        url, limit = collect.call_args.args
        kwargs = collect.call_args.kwargs
        self.assertEqual((url, limit), ("https://www.reddit.com/r/LocalLLaMA/new/", 1))
        self.assertIsNone(kwargs["prepare_js"])  # nothing is clicked on Reddit
        self.assertIs(kwargs["normalize_row"], rad.normalize_row)
        self.assertEqual(kwargs["scroll_js"], rad.SCROLL_JS)
        self.assertIn("shreddit-post", kwargs["extract_js"])
        self.assertEqual(payload["count"], 1)
        self.assertEqual(set(payload["items"][0]), SUBMISSION_KEYS)
        self.assertEqual({k for k in payload if k != "items"},
                         {"mode", "subreddit", "sort", "time", "count", "fetched_at"})

    def test_search_items_carry_search_fields(self):
        with mock.patch.object(rad.xadb, "collect", return_value=[rad.normalize_row(SEARCH_ROW)]):
            payload = rad.fetch_search("qwen", None, "relevance", 5, "week")
        self.assertEqual(payload["mode"], "search")
        self.assertEqual(set(payload["items"][0]), SUBMISSION_KEYS | {"search_summary", "search_updated"})

    def test_comments_split_post_and_comments(self):
        rows = [rad.normalize_row(LISTING_ROW)] + [rad.normalize_row(dict(COMMENT_ROW, id=f"t1_c{i}"))
                                                   for i in range(4)]
        with mock.patch.object(rad.xadb, "collect", return_value=rows) as collect:
            payload = rad.fetch_comments("1abcdef", "top", 3)
        self.assertEqual(collect.call_args.args[1], 4)  # post row + 3 comments
        self.assertEqual(payload["post"]["id"], "1abcdef")
        self.assertEqual([c["id"] for c in payload["items"]], ["c0", "c1", "c2"])
        self.assertNotIn("_kind", payload["post"])

    def test_block_page_is_an_error_not_an_empty_result(self):
        with mock.patch.object(rad.xadb, "collect", return_value=[{"_blocked": True}]):
            with self.assertRaises(rad.XAdbError):
                rad.fetch_listing("LocalLLaMA", "hot", 5, "day")

    def test_busy_device_gives_json_error_without_touching_devtools(self):
        busy = {"awake": True, "focus": "com.example.app", "home": "com.example.launcher"}
        out = io.StringIO()
        with mock.patch.object(rad.xadb, "device_state", return_value=busy), \
                mock.patch.object(rad.xadb, "_adb") as adb, mock.patch.object(rad.xadb, "BUSY_POLICY", "skip"), \
                contextlib.redirect_stdout(out):
            rc = rad.main(["subreddit", "LocalLLaMA"])
        adb.assert_not_called()
        self.assertEqual(rc, 1)
        data = json.loads(out.getvalue())
        self.assertIn("device in use", data["error"])
        self.assertEqual((data["backend"], data["items"]), ("adb", []))

    def test_unsupported_command_is_a_clear_error(self):
        with self.assertRaises(rf.RedditFetchError) as ctx:
            rad.run(mock.Mock(command="wiki"))
        self.assertIn("not supported by the adb backend", str(ctx.exception))

    def test_x_collect_defaults_still_read_x(self):
        params = inspect.signature(rad.xadb.collect).parameters
        self.assertIs(params["extract_js"].default, rad.xadb.EXTRACT_JS)
        self.assertIs(params["prepare_js"].default, rad.xadb.SHOW_ORIGINAL_JS)
        self.assertIs(params["normalize_row"].default, rad.xadb.normalize)


class BackendDispatchTests(unittest.TestCase):
    STUB = ("import json\n"
            "def main(argv):\n"
            "    print(json.dumps({'items': [{'id': '1', 'argv': argv}], 'backend': 'adb'}))\n"
            "    return 0\n")

    def run_reddit_fetch(self, env_backend, *args):
        with tempfile.TemporaryDirectory() as d:
            shutil.copyfile(ROOT / "reddit_fetch.py", Path(d) / "reddit_fetch.py")
            (Path(d) / "reddit_adb_fetch.py").write_text(self.STUB)
            env = dict(os.environ)
            if env_backend is None:
                env.pop("REDDIT_BACKEND", None)
            else:
                env["REDDIT_BACKEND"] = env_backend
            return subprocess.run([sys.executable, str(Path(d) / "reddit_fetch.py"), *args],
                                  capture_output=True, text=True, timeout=10, env=env, cwd=d)

    def test_default_backend_is_adb(self):
        result = self.run_reddit_fetch(None, "subreddit", "python", "--limit", "3")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["items"][0]["argv"], ["subreddit", "python", "--limit", "3"])

    def test_http_backend_keeps_old_path(self):
        # An invalid ref fails before any request, so this stays offline.
        result = self.run_reddit_fetch("http", "post", "not a post")
        self.assertEqual(result.returncode, 2)
        self.assertIn("Could not extract Reddit post id", result.stderr)
        self.assertNotIn("argv", result.stdout)


class AggregateTests(unittest.TestCase):
    def test_hot_reddit_consumes_adb_payload(self):
        payload = {"mode": "subreddit", "count": 1, "backend": "adb",
                   "items": [rad.normalize_post(LISTING_ROW)]}
        stub = f"import json\nprint(json.dumps({payload!r}))\n"
        with tempfile.TemporaryDirectory() as d:
            shutil.copyfile(ROOT / "community_aggregate.py", Path(d) / "community_aggregate.py")
            (Path(d) / "reddit_fetch.py").write_text(stub)
            result = subprocess.run([sys.executable, str(Path(d) / "community_aggregate.py"), "hot",
                                     "--sources", "reddit", "--format", "json"],
                                    capture_output=True, text=True, timeout=20, cwd=d)
        self.assertEqual(result.returncode, 0, result.stderr)
        items = [i for i in json.loads(result.stdout).get("items", []) if i.get("source") == "reddit"]
        self.assertEqual(len(items), 1)
        self.assertEqual((items[0]["score"], items[0]["comments"]), (857, 220))
        self.assertEqual(items[0]["extra"].get("subreddit"), "LocalLLaMA")


if __name__ == "__main__":
    unittest.main()
