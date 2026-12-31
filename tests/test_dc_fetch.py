"""dc_fetch.request_text: HTTP/2 through curl, challenge reporting, redirects and retries. No network."""
import io
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import dc_fetch  # noqa: E402

URL = "https://m.dcinside.com/board/dcbest"


class FakeProc:
    def __init__(self, stdout=b"", stderr=b"", returncode=0):
        self.stdout, self.stderr, self.returncode = io.BytesIO(stdout), io.BytesIO(stderr), returncode
        self.killed = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def kill(self):
        self.killed = True


class CurlGetTest(unittest.TestCase):
    def test_asks_for_http2_and_parses_the_trailer(self):
        proc = FakeProc("본문".encode(), b"\n403\tchallenge\t")
        with mock.patch.object(dc_fetch.subprocess, "Popen", return_value=proc) as popen:
            self.assertEqual(dc_fetch._curl_get(URL, 5), (403, "challenge", "", "본문".encode()))
        cmd = popen.call_args[0][0]
        self.assertEqual(cmd[:2], ["curl", "-q"])  # -q only counts as the first option
        self.assertIn("--http2", cmd)
        self.assertEqual(cmd[-2:], ["--url", URL])
        self.assertIn("%{stderr}\\n%{http_code}\\t%header{cf-mitigated}\\t%{redirect_url}", cmd)

    def test_curl_failure_keeps_its_message(self):
        proc = FakeProc(b"", b"curl: (28) timed out\n\n000\t\t", returncode=28)
        with mock.patch.object(dc_fetch.subprocess, "Popen", return_value=proc):
            with self.assertRaisesRegex(dc_fetch._CurlError, "timed out"):
                dc_fetch._curl_get(URL, 5)

    def test_missing_curl_and_oversized_body_are_fetch_errors(self):
        with mock.patch.object(dc_fetch.subprocess, "Popen", side_effect=FileNotFoundError):
            with self.assertRaisesRegex(dc_fetch.DCFetchError, "curl is not installed"):
                dc_fetch._curl_get(URL, 5)
        proc = FakeProc(b"x")
        with mock.patch.object(dc_fetch.subprocess, "Popen", return_value=proc), \
                mock.patch.object(dc_fetch, "_read_capped", side_effect=dc_fetch.DCFetchError("too big")):
            with self.assertRaisesRegex(dc_fetch.DCFetchError, "too big"):
                dc_fetch._curl_get(URL, 5)
        self.assertTrue(proc.killed)


class RequestTextTest(unittest.TestCase):
    def run_with(self, *results):
        with mock.patch.object(dc_fetch, "_curl_get", side_effect=list(results)) as get, \
                mock.patch.object(dc_fetch.time, "sleep"):
            try:
                return dc_fetch.request_text(URL), get
            except dc_fetch.DCFetchError as exc:
                return exc, get

    def test_success(self):
        self.assertEqual(self.run_with((200, "", "", "글".encode()))[0], "글")

    def test_challenge_is_named_and_not_retried(self):
        exc, get = self.run_with((403, "challenge", "", b"<html>Just a moment...</html>"))
        self.assertIn("DC 봇 확인에 막힘", str(exc))
        self.assertNotIn("<html", str(exc))
        self.assertEqual(get.call_count, 1)

    def test_plain_403_is_not_called_a_challenge(self):
        self.assertEqual(str(self.run_with((403, "", "", b""))[0]), f"HTTP 403 for {URL}")

    def test_server_and_network_errors_are_retried(self):
        out, get = self.run_with((503, "", "", b""), dc_fetch._CurlError("reset"), (200, "", "", b"ok"))
        self.assertEqual((out, get.call_count), ("ok", 3))
        exc, get = self.run_with(*[dc_fetch._CurlError("reset")] * 3)
        self.assertIn("Network error", str(exc))
        self.assertEqual(get.call_count, 3)

    def test_redirects_stay_on_dcinside(self):
        mini = "https://m.dcinside.com/mini/dcbest"
        out, get = self.run_with((302, "", mini, b""), (200, "", "", b"ok"))
        self.assertEqual((out, get.call_args[0][0]), ("ok", mini))
        for bad in ("https://127.0.0.1/", "http://m.dcinside.com/", "https://dcinside.com.evil.example/"):
            exc, get = self.run_with((302, "", bad, b""))
            self.assertIn("Refused redirect", str(exc), bad)
            self.assertEqual(get.call_count, 1)
        self.assertIn("Refused redirect", str(self.run_with(*[(302, "", mini, b"")] * 6)[0]))

    def test_other_hosts_are_refused(self):
        with self.assertRaisesRegex(dc_fetch.DCFetchError, "Not a DC Inside URL"):
            dc_fetch.request_text("https://example.com/")


if __name__ == "__main__":
    unittest.main()
