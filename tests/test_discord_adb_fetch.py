"""Offline tests for the Discord app backend — no device, no network, invented messages only."""
import contextlib
import importlib.util
import io
import json
from datetime import datetime
from pathlib import Path
import unittest
from unittest import mock
import xml.etree.ElementTree as ET
from xml.sax.saxutils import quoteattr

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("discord_adb_fetch", ROOT / "discord_adb_fetch.py")
d = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(d)

NOW = datetime(2026, 12, 22, 16, 40)
LINK = "https://discord.com/channels/100000000000000001/100000000000000002"
FREE = {"awake": True, "focus": "launcher", "home": "launcher", "idle_ms": 0}


def node(cls, text="", rid="", box=(0, 0, 10, 10), kids="", package=d.PACKAGE):
    return (f'<node class="android.{cls}" text={quoteattr(text)} resource-id="{rid}" package="{package}" '
            f'bounds="[{box[0]},{box[1]}][{box[2]},{box[3]}]">{kids}</node>')


def message(label, *parts, images=0, top=300):
    inside = "".join(node("widget.TextView", p) for p in parts) + node("widget.ImageView", rid="x:id/image") * images
    inside += node("widget.TextView", "\u200b", "x:id/reaction_emoji") + node("widget.TextView", "3", "x:id/reaction_count_1")
    body = node("widget.RecyclerView", rid="x:id/accessories_view", kids=inside)
    return node("widget.RelativeLayout", label, box=(0, top, 1080, top + 100), kids=body)


def screen(*rows, title="cars", package=d.PACKAGE):
    return "<hierarchy>" + node("view.View", title, box=(200, 140, 870, 200), package=package) + node(
        "widget.RecyclerView", box=(0, 250, 1080, 2100), kids="".join(rows), package=package) + "</hierarchy>"


def rows_of(xml, channel="cars"):
    return d.read_rows(d.message_list(ET.fromstring(xml), channel), NOW)


class LabelTests(unittest.TestCase):
    def when(self, label):
        return d.parse_label(label, NOW)["when"]

    def test_today_yesterday_and_dated(self):
        self.assertEqual(self.when("ann, 오전 7:37"), datetime(2026, 12, 22, 7, 37))
        self.assertEqual(self.when("ann, 어제 오후 11:59"), datetime(2026, 12, 21, 23, 59))
        self.assertEqual(self.when("ann, 2026.12.17. 오전 5:31"), datetime(2026, 12, 17, 5, 31))

    def test_twelve_oclock(self):
        self.assertEqual(self.when("ann, 오전 12:05").hour, 0)
        self.assertEqual(self.when("ann, 오후 12:05").hour, 12)

    def test_bot_reply_and_comma_in_the_name(self):
        got = d.parse_label("Bo, the 2nd (22 EV), 앱, 2026.12.17. 오전 5:31, @ann 님에게 답장하는 중", NOW)
        self.assertEqual((got["author"], got["bot"], got["reply_to"]), ("Bo, the 2nd (22 EV)", True, "ann"))

    def test_a_name_that_looks_like_a_date_cannot_move_time_into_the_future(self):
        self.assertEqual(self.when("x, 2030.01.01. 오전 1:00, 오후 3:00"), datetime(2026, 12, 22, 15, 0))
        self.assertEqual(self.when("x, 2030.01.01. 오전 1:00"), NOW)

    def test_follow_up_and_other_languages_have_no_time(self):
        for label in ("ann01", "bot, 앱", "ann, Today at 7:37 AM", "ann, 2026.13.40. 오전 1:00"):
            self.assertIsNone(d.parse_label(label, NOW), label)


class ScreenTests(unittest.TestCase):
    def test_only_the_named_channel_is_read(self):
        self.assertIsNone(d.message_list(ET.fromstring(screen(message("ann, 오전 1:00", "hi"), title="friend")), "cars"))
        self.assertIsNone(d.message_list(ET.fromstring(screen(package="other.app")), "cars"))
        self.assertIsNotNone(d.message_list(ET.fromstring(screen()), "cars"))

    def test_rows_keep_text_and_images_and_drop_notices(self):
        notice = node("view.ViewGroup", "ann, 오전 1:00", kids=node("widget.TextView", "ann 님이 등장하셨어요!"))
        rows = rows_of(screen(notice, message("ann, 오전 1:01", "\u2068@bo\u2069 hi", "more", images=2)))
        self.assertEqual([(r["parts"], r["images"]) for r in rows], [(["@bo hi", "more"], 2)])

    def test_follow_up_takes_author_and_time_from_the_message_above(self):
        items = d.to_items(rows_of(screen(message("cut off"), message("ann, 앱, 오전 1:01", "one"), message("ann01", "two"))))
        self.assertEqual([(i["author"], i["bot"], i["text"]) for i in items], [("ann", True, "one"), ("ann", True, "two")])
        self.assertEqual(items[0]["created_at"], items[1]["created_at"])
        self.assertNotEqual(items[0]["id"], items[1]["id"])

    def test_id_survives_a_late_link_preview(self):
        one, two = (d.to_items(rows_of(screen(message("ann, 오전 1:01", "x" * 120, *extra))))[0] for extra in ((), ("preview",)))
        self.assertEqual(one["id"], two["id"])


class JoinTests(unittest.TestCase):
    def test_overlap_is_kept_once_and_a_long_message_is_put_together(self):
        upper = rows_of(screen(message("ann, 오전 1:00", "q"), message("bot, 앱, 오전 1:01", "start", "middle")))
        lower = rows_of(screen(message("bot, 앱, 오전 1:01", "middle", "end"), message("ann01", "thanks")))
        rows, joined = d.join_screens(upper, lower)
        self.assertTrue(joined)
        self.assertEqual([r["parts"] for r in rows], [["q"], ["start", "middle", "end"], ["thanks"]])

    def test_same_follow_up_label_with_other_text_is_not_an_overlap(self):
        rows, joined = d.join_screens(rows_of(screen(message("ann01", "a"))), rows_of(screen(message("ann01", "b"))))
        self.assertEqual((len(rows), joined), (2, False))

    def test_a_nickname_that_loads_late_is_still_the_same_message(self):
        for late, early in (("ann, 오전 1:00, @bob ~TAG~ 님에게 답장하는 중", "ann, 오전 1:00, @bob 님에게 답장하는 중"),
                            ("ann ~TAG~, 오전 1:00", "ann, 오전 1:00")):
            for first, second in ((late, early), (early, late)):
                rows, joined = d.join_screens(rows_of(screen(message(first, images=1))), rows_of(screen(message(second, images=1))))
                self.assertEqual((len(rows), joined), (1, True), (first, second))

    def test_another_name_time_or_reply_is_another_message(self):
        for other in ("bob, 오전 1:00", "ann, 오전 1:01", "ann, 오전 1:00, @bob 님에게 답장하는 중"):
            for first, second in (("ann, 오전 1:00", other), (other, "ann, 오전 1:00")):
                rows, joined = d.join_screens(rows_of(screen(message(first, "hi"))), rows_of(screen(message(second, "hi"))))
                self.assertEqual((len(rows), joined), (2, False), (first, second))

    def test_an_empty_side_is_not_a_gap(self):
        self.assertEqual(d.join_screens([], rows_of(screen(message("ann, 오전 1:00", "q"))))[1], True)


class FakePhone:
    """A list of screens, oldest first; a scroll moves by one. Records every adb command."""

    def __init__(self, screens, at=-1):
        self.screens, self.at, self.calls = screens, at % len(screens), []

    def adb(self, *args, timeout=20):
        self.calls.append(args)
        if "uiautomator" in args[1]:
            return "UI dumped\n" + self.screens[self.at]
        if args[1:3] == ("input", "swipe"):
            self.at = max(0, min(len(self.screens) - 1, self.at + (-1 if int(args[4]) < int(args[6]) else 1)))
        return ""


class ReadChannelTests(unittest.TestCase):
    A, B, C, D = (message(f"ann, 2026.12.{day}. 오전 1:00", f"m{day}", top=300 + day) for day in (10, 11, 12, 13))
    SCREENS = [screen(A, B), screen(B, C), screen(C, D)]

    def run_on(self, phone, state=FREE, **kwargs):
        with mock.patch.object(d.xadb, "_adb", side_effect=phone.adb), \
                mock.patch.object(d.xadb, "device_state", return_value=state), \
                mock.patch.object(d.xadb, "lease_holder", return_value=""), \
                mock.patch.object(d.xadb, "BUSY_POLICY", "skip"), mock.patch.object(d, "OPEN_TIMEOUT", 0):
            return d.read_channel("1", "2", "cars", sleep=lambda _: None, **kwargs)

    def test_reads_back_to_since_and_stops_there(self):
        got = self.run_on(FakePhone(self.SCREENS), since=datetime(2026, 12, 12, 1, 0))
        self.assertEqual([i["text"] for i in got["items"]], ["m12", "m13"])
        self.assertEqual((got["gaps"], got["complete"]), (0, True))

    def test_goes_down_first_when_the_list_opens_at_older_unread_messages(self):
        got = self.run_on(FakePhone(self.SCREENS, at=0), since=datetime(2026, 12, 11, 1, 0))
        self.assertEqual([i["text"] for i in got["items"]], ["m11", "m12", "m13"])

    def test_limit_and_screen_budget_are_reported(self):
        got = self.run_on(FakePhone(self.SCREENS), limit=2)
        self.assertEqual(([i["text"] for i in got["items"]], got["complete"]), (["m12", "m13"], False))
        self.assertFalse(self.run_on(FakePhone(self.SCREENS), since=datetime(2026, 1, 1), max_screens=3)["complete"])

    def test_a_jump_past_the_overlap_is_counted(self):
        got = self.run_on(FakePhone([self.SCREENS[0], screen(self.D)]), since=datetime(2026, 12, 11, 1, 0))
        self.assertEqual(got["gaps"], 1)

    def test_only_scrolls_and_closes_the_app_even_on_failure(self):
        for screens, error in ((self.SCREENS, None), ([screen(title="friend")], "did not open"),
                               ([screen(package="com.android.permissioncontroller")], "permission dialog"),
                               (["<hierarchy>" + node("widget.Button", "로그인") + "</hierarchy>"], "logged out")):
            phone = FakePhone(screens)
            with contextlib.nullcontext() if error is None else self.assertRaisesRegex(d.XAdbError, error):
                self.run_on(phone)
            sent = [c[1:3] for c in phone.calls if "uiautomator" not in c[1]]
            self.assertLessEqual(set(sent), {("am", "force-stop"), ("am", "start"), ("input", "swipe")})
            self.assertEqual(sent[-2:], [("am", "force-stop"), ("am", "start")])  # closed, then the launcher

    def test_a_phone_in_use_is_left_alone(self):
        phone = FakePhone(self.SCREENS)
        with self.assertRaisesRegex(d.XAdbError, "device in use"):
            self.run_on(phone, state={**FREE, "focus": "some.app"})
        self.assertEqual(phone.calls, [])

    def test_unreadable_times_fail_instead_of_reporting_nothing_new(self):
        with self.assertRaisesRegex(d.XAdbError, "no message time"):
            self.run_on(FakePhone([screen(message("ann, Today at 7:37 AM", "hi"))]))


class CliTests(unittest.TestCase):
    def run_main(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            return d.main(list(argv)), out.getvalue()

    def test_since_is_local_to_the_minute(self):
        self.assertEqual(d.parse_since("2026-12-17T05:31:45"), datetime(2026, 12, 17, 5, 31))
        aware = datetime(2026, 12, 17, 5, 31).astimezone()
        self.assertEqual(d.parse_since(aware.isoformat()), datetime(2026, 12, 17, 5, 31))

    def test_errors_become_payload_and_exit_code(self):
        rc, out = self.run_main("https://example.com/1/2", "cars")
        self.assertEqual((rc, json.loads(out)["items"]), (1, []))
        self.assertIn("expected https://discord.com", json.loads(out)["error"])

    def test_text_output_strips_control_characters(self):
        item = {"created_at": "t", "author": "ann", "text": "a\n\x1b[31mb"}
        with mock.patch.object(d, "read_channel", return_value={"items": [item], "gaps": 0, "complete": True}):
            rc, out = self.run_main(LINK, "cars", "--format", "text")
        self.assertEqual((rc, out), (0, "[t] ann: a  [31mb\n"))


if __name__ == "__main__":
    unittest.main()
