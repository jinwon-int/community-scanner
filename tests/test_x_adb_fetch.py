"""Offline tests for the ADB/DevTools X backend — no device, no network."""
import importlib.util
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


x = load("x_adb_fetch")


class MetricsTests(unittest.TestCase):
    def test_korean_label_with_trailing_honorifics(self):
        self.assertEqual(
            x.parse_metrics("7 답글, 22 재게시, 124 마음에 들어요, 25 북마크, 8902 조회수 님 님 님 님"),
            {"replies": 7, "retweets": 22, "quotes": 0, "likes": 124, "bookmarks": 25, "impressions": 8902})

    def test_english_label_keeps_thousands_separators(self):
        self.assertEqual(
            x.parse_metrics("3 replies, 1,204 reposts, 9 likes, 12,345 views"),
            {"replies": 3, "retweets": 1204, "quotes": 0, "likes": 9, "bookmarks": 0, "impressions": 12345})

    def test_partial_and_empty_labels(self):
        self.assertEqual(x.parse_metrics("1 reply, 1 view")["impressions"], 1)
        self.assertEqual(x.parse_metrics("2 조회수")["impressions"], 2)
        self.assertEqual(set(x.parse_metrics("").values()), {0})


class NormalizeTests(unittest.TestCase):
    RAW = {"id": "1234567890", "path": "/example_user/status/1234567890", "username": "example_user",
           "author": "Example", "created_at": "2026-01-01T00:00:00.000Z", "text": "hello",
           "lang": "en", "translated": False, "metrics_label": "1 reply, 2 reposts, 3 likes, 40 views",
           "social": ""}

    def test_contract_matches_api_backend_fields(self):
        item = x.normalize(self.RAW)
        for key in ("id", "text", "url", "author", "username", "created_at",
                    "likes", "retweets", "replies", "quotes", "impressions"):
            self.assertIn(key, item)
        self.assertEqual(item["url"], "https://x.com/example_user/status/1234567890")
        self.assertEqual((item["likes"], item["retweets"], item["replies"], item["impressions"]), (3, 2, 1, 40))
        self.assertEqual(item["backend"], "adb")

    def test_non_relative_path_gives_no_url(self):
        self.assertEqual(x.normalize(dict(self.RAW, path="javascript:alert(1)"))["url"], "")


class DeviceStateTests(unittest.TestCase):
    POWER_ON = "  mWakefulness=Awake\n"
    POWER_OFF = "  mWakefulness=Asleep\n"
    HOME = "priority=0 preferredOrder=0 match=0x108000\ncom.example.launcher/.Launcher\n"

    def window(self, pkg):
        return f"  mCurrentFocus=Window{{abc123 u0 {pkg}/{pkg}.Main}}\n"

    def test_busy_when_screen_on_and_other_app_in_front(self):
        st = x.parse_device_state(self.POWER_ON, self.window("com.example.app"), self.HOME)
        self.assertEqual(st, {"awake": True, "focus": "com.example.app", "home": "com.example.launcher"})
        self.assertTrue(x.is_busy(st))

    def test_idle_on_launcher_or_screen_off(self):
        self.assertFalse(x.is_busy(x.parse_device_state(self.POWER_ON, self.window("com.example.launcher"), self.HOME)))
        self.assertFalse(x.is_busy(x.parse_device_state(self.POWER_OFF, self.window("com.example.app"), self.HOME)))

    def test_collect_refuses_when_busy_without_touching_devtools(self):
        busy = {"awake": True, "focus": "com.example.app", "home": "com.example.launcher"}
        with mock.patch.object(x, "device_state", return_value=busy), \
                mock.patch.object(x, "_adb") as adb, mock.patch.object(x, "BUSY_POLICY", "skip"):
            with self.assertRaises(x.XAdbError):
                x.collect("https://x.com/search?q=a", 5)
            adb.assert_not_called()


class RestoreKeysTests(unittest.TestCase):
    H, C = "com.example.launcher", "com.android.chrome"

    def st(self, awake, focus):
        return {"awake": awake, "focus": focus, "home": self.H}

    def test_screen_off_start_goes_home_and_back_to_sleep(self):
        self.assertEqual(x.restore_keys(self.st(False, "NotificationShade"), {"focus": self.C}, self.C),
                         ["KEYCODE_HOME", "KEYCODE_SLEEP"])
        self.assertEqual(x.restore_keys(self.st(False, ""), {"focus": "NotificationShade"}, self.C),
                         ["KEYCODE_HOME", "KEYCODE_SLEEP"])

    def test_launcher_start_goes_home_only(self):
        self.assertEqual(x.restore_keys(self.st(True, self.H), {"focus": self.C}, self.C), ["KEYCODE_HOME"])

    def test_never_undo_when_someone_took_over_or_chrome_was_in_use(self):
        self.assertEqual(x.restore_keys(self.st(False, ""), {"focus": "com.example.app"}, self.C), [])
        self.assertEqual(x.restore_keys(self.st(True, self.H), {"focus": "com.example.app"}, self.C), [])
        self.assertEqual(x.restore_keys(self.st(True, self.C), {"focus": self.C}, self.C), [])

    def test_home_is_restored_with_the_home_intent_not_the_key(self):
        # KEYCODE_HOME hides Samsung pop-up windows (a phone may keep Termux in one for CPU cores)
        self.assertEqual(x.restore_command("KEYCODE_HOME"),
                         ["am", "start", "-a", "android.intent.action.MAIN",
                          "-c", "android.intent.category.HOME"])
        self.assertEqual(x.restore_command("KEYCODE_SLEEP"), ["input", "keyevent", "KEYCODE_SLEEP"])


class FakeSock:
    def __init__(self, data):
        self.data, self.sent = data, b""

    def recv(self, n):
        out, self.data = self.data[:n], self.data[n:]
        return out

    def sendall(self, b):
        self.sent += b


class WebSocketFrameTests(unittest.TestCase):
    def ws_with(self, data):
        ws = x.WebSocket.__new__(x.WebSocket)
        ws.sock, ws.buf = FakeSock(data), b""
        return ws

    def unmasked(self, payload, opcode=0x1, fin=True):
        n = len(payload)
        head = bytes([(0x80 if fin else 0) | opcode])
        head += bytes([n]) if n < 126 else (bytes([126]) + n.to_bytes(2, "big"))
        return head + payload

    def test_client_frames_are_masked_and_lengths_encoded(self):
        frame = x.WebSocket.encode_frame(b"abc", mask=b"\x01\x02\x03\x04")
        self.assertEqual(frame[:2], b"\x81\x83")
        self.assertEqual(bytes(b ^ frame[2:6][i % 4] for i, b in enumerate(frame[6:])), b"abc")
        self.assertEqual(x.WebSocket.encode_frame(b"a" * 300, mask=b"\0\0\0\0")[1:4], b"\xfe\x01\x2c")

    def test_recv_handles_ping_fragments_and_extended_length(self):
        big = b"y" * 200
        ws = self.ws_with(self.unmasked(b"p", 0x9) + self.unmasked(b"he", 0x1, fin=False)
                          + self.unmasked(b"llo", 0x0) + self.unmasked(big))
        self.assertEqual(ws.recv(), "hello")
        self.assertTrue(ws.sock.sent.startswith(b"\x8a"))  # pong sent back
        self.assertEqual(ws.recv(), big.decode())

    def test_only_loopback_endpoints(self):
        with self.assertRaises(x.XAdbError):
            x.WebSocket("ws://192.0.2.1:9222/devtools/browser")


class UrlTests(unittest.TestCase):
    def test_builders_and_validation(self):
        self.assertEqual(x.search_url("a b", "live"), "https://x.com/search?q=a%20b&src=typed_query&f=live")
        self.assertNotIn("f=live", x.search_url("a", "top"))
        self.assertEqual(x.user_url("example_user"), "https://x.com/example_user")
        self.assertEqual(x.tweet_url("123"), "https://x.com/i/status/123")
        for bad in ("../x", "a/b", "toolongusername_1234"):
            with self.assertRaises(x.XAdbError):
                x.user_url(bad)
        with self.assertRaises(x.XAdbError):
            x.tweet_url("12a")

    def test_cli_wraps_errors_as_items(self):
        args = x.build_parser().parse_args(["user", "../bad"])
        self.assertEqual(x.run(args), [{"error": "x-adb: invalid username"}])


class BackendDispatchTests(unittest.TestCase):
    def run_x_fetch(self, env_backend, adb_stub):
        with tempfile.TemporaryDirectory() as d:
            shutil.copyfile(ROOT / "x_fetch.py", Path(d) / "x_fetch.py")
            (Path(d) / "x_adb_fetch.py").write_text(adb_stub)
            env = {k: v for k, v in os.environ.items() if not k.endswith("BEARER_TOKEN")}
            env["HOME"] = d
            if env_backend is not None:
                env["X_BACKEND"] = env_backend
            else:
                env.pop("X_BACKEND", None)
            return subprocess.run([sys.executable, str(Path(d) / "x_fetch.py"), "search", "q"],
                                  capture_output=True, text=True, timeout=10, env=env, cwd=d)

    STUB = ("import json\n"
            "def main(argv):\n"
            "    print(json.dumps({'items': [{'id': '1', 'argv': argv}], 'backend': 'adb'}))\n"
            "    return 0\n")

    def test_default_backend_is_adb(self):
        result = self.run_x_fetch(None, self.STUB)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["items"][0]["argv"], ["search", "q"])

    def test_api_backend_keeps_token_requirement(self):
        result = self.run_x_fetch("api", self.STUB)
        self.assertEqual(result.returncode, 1)
        self.assertIn("TWITTER_BEARER_TOKEN", result.stdout)


class AggregateHotPathTests(unittest.TestCase):
    def test_hot_query_uses_top_search_on_adb_backend(self):
        stub = ("import json, sys\n"
                "print(json.dumps({'items': [{'id': '9', 'text': 'popular post', 'url': 'https://x.com/u/status/9',"
                " 'username': 'u', 'created_at': '2026-01-01T00:00:00Z', 'likes': 5, 'replies': 1,"
                " 'retweets': 2, 'impressions': 100, 'argv': sys.argv[1:]}]}))\n")
        with tempfile.TemporaryDirectory() as d:
            shutil.copyfile(ROOT / "community_aggregate.py", Path(d) / "community_aggregate.py")
            (Path(d) / "x_fetch.py").write_text(stub)
            env = dict(os.environ, X_BACKEND="adb", X_HOT_QUERY="min_faves:10")
            result = subprocess.run([sys.executable, str(Path(d) / "community_aggregate.py"), "hot",
                                     "--sources", "x", "--format", "json"],
                                    capture_output=True, text=True, timeout=10, env=env, cwd=d)
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        items = [i for i in data.get("items", []) if i.get("source") == "x"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["extra"].get("impressions"), 100)


if __name__ == "__main__":
    unittest.main()
