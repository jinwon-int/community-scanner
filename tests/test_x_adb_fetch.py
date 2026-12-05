"""Offline tests for the ADB/DevTools X backend — no device, no network."""
import importlib.util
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


class LeftBehindAndLeaseTests(unittest.TestCase):
    """#19: a tool left Chrome in front for 80 min with no lease; the run skipped X and Reddit."""
    BUSY = {"awake": True, "focus": "com.android.chrome", "home": "com.example.launcher"}

    def test_idle_ms_from_last_user_activity(self):
        power = "  mWakefulness=Awake\n mLastUserActivityTime(excludingAttention)=3228823825\n"
        st = x.parse_device_state(power, "", "", "3231196.69 22214862.01\n")
        self.assertEqual(st["idle_ms"], 3231196690 - 3228823825)
        older = x.parse_device_state("mWakefulness=Awake\n  mLastUserActivityTime=1000\n", "", "", "2.5 0\n")
        self.assertEqual(older["idle_ms"], 1500)
        self.assertIsNone(x.parse_device_state("mWakefulness=Awake", "", "", "")["idle_ms"])
        self.assertNotIn("idle_ms", x.parse_device_state("mWakefulness=Awake", "", ""))

    def test_left_behind_needs_the_idle_threshold(self):
        self.assertTrue(x.left_behind({**self.BUSY, "idle_ms": 31 * 60_000}, 30))
        self.assertFalse(x.left_behind({**self.BUSY, "idle_ms": 29 * 60_000}, 30))
        self.assertFalse(x.left_behind({**self.BUSY, "idle_ms": None}, 30), "unknown idle = assume in use")
        self.assertFalse(x.left_behind({**self.BUSY, "idle_ms": 999 * 60_000}, 0), "0 disables")

    def test_lease_holder(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "device-lease.json")
            self.assertEqual(x.lease_holder(path, now=100), "", "no file = no lease")
            with open(path, "w") as fh:
                json.dump({"node": "gongyung", "purpose": "Play 출시", "expires_at_unix": 200}, fh)
            self.assertEqual(x.lease_holder(path, now=100), "gongyung/Play 출시")
            self.assertEqual(x.lease_holder(path, now=300), "", "expired = free")
            with open(path, "w") as fh:
                fh.write("{torn")
            self.assertEqual(x.lease_holder(path, now=100), "unreadable lease file", "fails closed")
            self.assertEqual(x.lease_holder("", now=100), "", "empty path = not checked")

    def test_collect_respects_a_lease_even_when_forced(self):
        free = {"awake": True, "focus": "com.example.launcher", "home": "com.example.launcher", "idle_ms": 0}
        with mock.patch.object(x, "device_state", return_value=free), \
                mock.patch.object(x, "lease_holder", return_value="gongyung/Play 출시"), \
                mock.patch.object(x, "_adb") as adb, mock.patch.object(x, "BUSY_POLICY", "force"):
            with self.assertRaisesRegex(x.XAdbError, "screen lease held"):
                x.collect("https://x.com/search?q=a", 5)
            adb.assert_not_called()

    def test_collect_still_skips_a_recently_touched_app(self):
        with mock.patch.object(x, "device_state", return_value={**self.BUSY, "idle_ms": 5 * 60_000}), \
                mock.patch.object(x, "lease_holder", return_value=""), \
                mock.patch.object(x, "_adb") as adb, mock.patch.object(x, "BUSY_POLICY", "skip"), \
                mock.patch.object(x, "IDLE_MINUTES", 30.0):
            with self.assertRaisesRegex(x.XAdbError, "device in use"):
                x.collect("https://x.com/search?q=a", 5)
            adb.assert_not_called()

    def test_collect_runs_on_a_left_behind_screen_and_hands_it_to_the_launcher(self):
        leftover = {**self.BUSY, "idle_ms": 80 * 60_000}
        after = {"awake": True, "focus": "com.android.chrome", "home": "com.example.launcher"}
        calls = []

        def adb(*args, **kw):
            calls.append(args)
            return "12345" if args[:2] == ("forward", "tcp:0") else ""

        # DevTools never answers: the run fails inside its try, so the finally path
        # (forward removal + giving the screen back) is what this test checks.
        with mock.patch.object(x, "device_state", side_effect=[leftover, after]), \
                mock.patch.object(x, "lease_holder", return_value=""), \
                mock.patch.object(x, "_http_json", side_effect=OSError("refused")), \
                mock.patch.object(x, "_adb", side_effect=adb), mock.patch.object(x, "BUSY_POLICY", "skip"), \
                mock.patch.object(x, "IDLE_MINUTES", 30.0), mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            with self.assertRaisesRegex(x.XAdbError, "DevTools did not answer"):
                x.collect("https://x.com/search?q=a", 5, sleep=lambda s: None)
        self.assertIn("left behind", err.getvalue())
        self.assertIn(("shell", "monkey", "-p", "com.android.chrome", "-c", "android.intent.category.LAUNCHER", "1"), calls)
        self.assertEqual(calls[-1], ("shell", *x.restore_command("KEYCODE_HOME")), "launcher afterwards")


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


class SerialResolutionTests(unittest.TestCase):
    """A bare `adb shell` fails once a second device (e.g. a tablet) is attached."""

    TWO = ("List of devices attached\n100.94.0.9:5555\tdevice product:t model:SM_X\n"
           "127.0.0.1:5555\tdevice product:p model:SM_S\n\n")

    def resolve(self, devices_out, serial="", local="127.0.0.1:5555"):
        ran = []

        def run(cmd, **kw):
            ran.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout=devices_out if cmd[1:] == ["devices"] else "ok", stderr="")

        with mock.patch.object(x, "ADB_SERIAL", serial), mock.patch.object(x, "LOCAL_SERIAL", local), \
                mock.patch.object(x, "_resolved_serial", None), mock.patch.object(x.subprocess, "run", side_effect=run):
            x._adb("shell", "true")
            x._adb("shell", "true")
        return ran

    def test_parse_skips_header_daemon_and_offline_rows(self):
        text = ("* daemon started successfully\nList of devices attached\n"
                "a:5555\tdevice\nb:5555\toffline\nc\tunauthorized\n")
        self.assertEqual(x.parse_adb_devices(text), ["a:5555"])

    def test_single_device_keeps_bare_adb(self):
        ran = self.resolve("List of devices attached\n127.0.0.1:5555\tdevice\n")
        self.assertEqual(ran[1], ["adb", "shell", "true"])

    def test_several_devices_pick_local_self_loop_and_resolve_once(self):
        ran = self.resolve(self.TWO)
        self.assertEqual([c for c in ran if c[1:] == ["devices"]], [["adb", "devices"]])
        self.assertEqual(ran[1:], [["adb", "-s", "127.0.0.1:5555", "shell", "true"]] * 2)

    def test_explicit_serial_wins_without_listing(self):
        ran = self.resolve(self.TWO, serial="100.94.0.9:5555")
        self.assertEqual(ran, [["adb", "-s", "100.94.0.9:5555", "shell", "true"]] * 2)

    def test_several_devices_without_local_self_loop_name_them(self):
        with self.assertRaises(x.XAdbError) as cm:
            self.resolve(self.TWO, local="127.0.0.1:5556")
        self.assertIn("set X_ADB_SERIAL", str(cm.exception))
        self.assertIn("100.94.0.9:5555", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
