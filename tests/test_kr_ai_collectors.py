"""Offline tests for geeknews_fetch, hf_papers_fetch and clien_fetch (no network)."""
import os
import sys
import unittest
from datetime import date, datetime, timezone
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import clien_fetch  # noqa: E402
import geeknews_fetch  # noqa: E402
import hf_papers_fetch  # noqa: E402

GN_PAGE = """<html><body>
<div class='topic_row' data-topic-state-id='101' data-topic-voteable='1'><div class=votenum>1</div>
<div class=topictitle><a href='https://example.com/a?x=1&amp;y=2' rel='nofollow' id='tr1' class='topic-title-link'>
<h2 class='topic-title-heading'>Tools &amp; Tips <b>2</b></h2></a></div>
<div class='topicdesc'><a href='topic?id=101' class='c99 breakall'>요약 본문<script>alert(1)</script></a></div>
<div class='topicinfo'><span id='tp101'>12</span> points by <a href='/@tester1'>tester1</a>
<time class="js-relative-time" datetime="2026-01-02T03:04:05+09:00">1시간전</time> |
<a href='topic?id=101&go=comments' data-topic-comment-count='4'>댓글 4개</a></div></div>
<div class='topic_row' data-topic-state-id='102' data-topic-voteable='1'><div class=votenum>2</div>
<div class=topictitle><a href='topic?id=102' id='tr2' class='topic-title-link'>
<h2 class='topic-title-heading'>Ask GN: 질문</h2></a></div>
<div class='topicinfo'><span id='tp102'>3</span> points by <a href='/@tester2'>tester2</a></div></div>
<div class='topic_row' data-topic-state-id='103'><div class=topictitle>no heading here</div></div>
</body></html>"""


class GeekNewsParseTests(unittest.TestCase):
    def test_rows_in_rank_order_with_counts(self):
        items = geeknews_fetch.parse_front_page(GN_PAGE)
        self.assertEqual([i["id"] for i in items], ["101", "102"])
        first = items[0]
        self.assertEqual(first["title"], "Tools & Tips 2")
        self.assertEqual(first["url"], "https://news.hada.io/topic?id=101")
        self.assertEqual(first["link"], "https://example.com/a?x=1&y=2")
        self.assertEqual((first["points"], first["comments"]), (12, 4))
        self.assertEqual(first["author"], "tester1")
        self.assertEqual(first["published"], "2026-01-02T03:04:05+09:00")
        self.assertEqual(first["summary"], "요약 본문")  # script text dropped

    def test_ask_post_links_to_topic_and_missing_counts_are_zero(self):
        second = geeknews_fetch.parse_front_page(GN_PAGE)[1]
        self.assertEqual(second["link"], "https://news.hada.io/topic?id=102")
        self.assertEqual((second["points"], second["comments"]), (3, 0))

    def test_empty_page_is_an_error(self):
        with mock.patch.object(geeknews_fetch, "request_text", return_value="<html></html>"):
            with self.assertRaises(geeknews_fetch.GeekNewsFetchError):
                geeknews_fetch.fetch_top(5)


def _hf_row(pid, upvotes, batch, comments=0, authors=1):
    return {"numComments": comments, "paper": {
        "id": pid, "title": f" Paper  {pid} ", "upvotes": upvotes, "summary": "abstract " * 3,
        "submittedOnDailyAt": f"{batch}T01:00:00.000Z", "publishedAt": f"{batch}T00:00:00.000Z",
        "authors": [{"name": f"Author {n}"} for n in range(authors)]}}


class HFPapersTests(unittest.TestCase):
    def test_latest_batches_sorted_by_upvotes(self):
        rows = [_hf_row("2601.00001", 5, "2026-01-09"), _hf_row("2601.00002", 50, "2026-01-07"),
                _hf_row("2601.00003", 20, "2026-01-08"), _hf_row("2601.00004", 20, "2026-01-09", comments=3),
                "junk", {"paper": {}}]
        items = hf_papers_fetch.normalize(rows, batches=2)
        self.assertEqual([i["id"] for i in items], ["2601.00004", "2601.00003", "2601.00001"])
        self.assertEqual(items[0]["url"], "https://huggingface.co/papers/2601.00004")
        self.assertEqual(items[0]["title"], "Paper 2601.00004")

    def test_author_list_is_capped(self):
        item = hf_papers_fetch.normalize([_hf_row("2601.00009", 1, "2026-01-09", authors=5)])[0]
        self.assertEqual(item["authors"], "Author 0, Author 1, Author 2 et al.")

    def test_id_is_url_quoted(self):
        item = hf_papers_fetch.normalize([_hf_row("a/../b?c", 1, "2026-01-09")])[0]
        self.assertEqual(item["url"], "https://huggingface.co/papers/a%2F..%2Fb%3Fc")

    def test_non_list_payload_is_an_error(self):
        with self.assertRaises(hf_papers_fetch.HFPapersFetchError):
            hf_papers_fetch.normalize({"error": "x"})


def _clien_row(post_id, title, when, hits, comments=0, symph=None, board="news", nick="tester1"):
    symph_html = f'<div class="list_symph" data-role="list-like-count"><span>{symph}</span></div>' if symph else ""
    return (f'<a href="/service/board/{board}/{post_id}?od=T31&amp;po=0" class="list_item symph_row" '
            f'data-role="list-row" data-author-id=x data-board-sn={post_id} data-comment-count={comments}>'
            f'<div class="list_title"><div class="list_subject" data-role="cut-string">{symph_html}'
            f'<span data-role="list-title-text" title="{title}">{title}</span></div></div>'
            f'<div class="list_infomation"><div class="list_number"><div class="list_time"> <span>{when}</span> </div>'
            f'<div class="list_hit"><span>{hits}</span></div></div>'
            f'<div class="list_author" data-role="list-author"><span class="nickname">{nick}</span></div></div></a>\n')


CLIEN_NOTICE = ('<a href="/service/board/annonce/1" class="list_item notice"><div class="list_title">'
                '<div class="list_subject" data-role="cut-string">공지</div></div></a>\n')


class ClienTests(unittest.TestCase):
    TODAY = date(2026, 1, 10)

    def test_parse_views(self):
        for raw, want in (("384", 384), ("11.2 k", 11200), ("1,234", 1234), ("17.6k", 17600), ("?", 0)):
            self.assertEqual(clien_fetch.parse_views(raw), want, raw)

    def test_parse_post_date(self):
        self.assertEqual(clien_fetch.parse_post_date("12:21", self.TODAY), self.TODAY)
        self.assertEqual(clien_fetch.parse_post_date("26-01-09", self.TODAY), date(2026, 1, 9))
        self.assertEqual(clien_fetch.parse_post_date("2025-12-31", self.TODAY), date(2025, 12, 31))
        self.assertIsNone(clien_fetch.parse_post_date("26-02-30", self.TODAY))
        self.assertIsNone(clien_fetch.parse_post_date("", self.TODAY))

    def test_parse_board_skips_notices_and_other_boards(self):
        page = (CLIEN_NOTICE + _clien_row(11, "A &amp; B", "12:00", "1,000", comments=2, symph=3)
                + _clien_row(12, "other", "12:00", "9", board="park"))
        items = clien_fetch.parse_board(page, "news", self.TODAY)
        self.assertEqual(len(items), 1)
        it = items[0]
        self.assertEqual((it["id"], it["title"], it["views"], it["comments"], it["likes"]), ("11", "A & B", 1000, 2, 3))
        self.assertEqual(it["url"], "https://www.clien.net/service/board/news/11")
        self.assertEqual((it["author"], it["date"]), ("tester1", "2026-01-10"))

    def test_fetch_board_window_dedup_and_sort(self):
        pages = [_clien_row(21, "today low", "11:00", "100") + _clien_row(22, "today high", "10:00", "2.5 k"),
                 _clien_row(22, "today high", "10:00", "2.5 k") + _clien_row(23, "yesterday", "26-01-09", "900")
                 + _clien_row(24, "old", "26-01-07", "50 k")]
        now = datetime(2026, 1, 10, 3, 0, tzinfo=timezone.utc)  # 12:00 KST
        with mock.patch.object(clien_fetch, "request_text", side_effect=pages) as req:
            out = clien_fetch.fetch_board("news", pages=2, days=2, limit=10, now=now)
        self.assertEqual(req.call_count, 2)
        self.assertEqual([i["id"] for i in out["items"]], ["22", "23", "21"])

    def test_likes_sort_reads_the_likes_list(self):
        page = (_clien_row(31, "few likes", "11:00", "9 k", symph=4, board="park")
                + _clien_row(32, "many likes", "26-01-09", "100", symph=30, board="park")
                + _clien_row(33, "old", "26-01-07", "50 k", symph=99, board="park"))
        now = datetime(2026, 1, 10, 3, 0, tzinfo=timezone.utc)
        for sort, order, want in (("likes", "od=T33", ["32", "31"]), ("views", "od=T31", ["31", "32"])):
            with mock.patch.object(clien_fetch, "request_text", return_value=page) as req:
                out = clien_fetch.fetch_board("park", pages=1, days=2, limit=10, now=now, sort=sort)
            self.assertIn(order, req.call_args.args[0])
            self.assertEqual([i["id"] for i in out["items"]], want)

    def test_invalid_sort_rejected_before_network(self):
        with mock.patch.object(clien_fetch, "request_text") as req:
            with self.assertRaises(clien_fetch.ClienFetchError):
                clien_fetch.fetch_board("park", 1, 1, 1, sort="date")
        req.assert_not_called()

    def test_invalid_board_rejected_before_network(self):
        with mock.patch.object(clien_fetch, "request_text") as req:
            for bad in ("../x", "News", "", "a/b", "x" * 40):
                with self.assertRaises(clien_fetch.ClienFetchError, msg=bad):
                    clien_fetch.fetch_board(bad, 1, 1, 1)
        req.assert_not_called()


if __name__ == "__main__":
    unittest.main()
