"""Tests for bubble_watch.py (LIMRA checks, spreads, weak borrowers, Oracle prepayments, stores). Run with: python3 -m unittest test_bubble_watch"""
import io
import json
import os
import re
import tempfile
import unittest
import urllib.error
import urllib.parse
from contextlib import ExitStack
from datetime import date, datetime, timedelta, timezone
from unittest import mock

import bubble_watch as b

b.LAST_GOOD = tempfile.mkdtemp()  # saved copies from tests stay out of data/
b.FRED_API_KEY = ""  # the owner's key is never used here; the tests of the API set a made-up one
KEY = "abcd" * 8     # has the form of a FRED API key

TEXT = ("WINDSOR, Conn., June 11, 2026 — Total U.S. annuity sales were $107.4 billion in the first "
        "quarter of 2026, a 1% increase from the same period in 2025, according to results from "
        "LIMRA's U.S. Individual Annuity Sales Survey. Fixed indexed annuity (FIA) sales slipped 4% "
        "year over year to $26.6 billion in the first quarter of 2026.")
EVIDENCE = ("Total U.S. annuity sales were $107.4 billion in the first quarter of 2026, a 1% increase "
            "from the same period in 2025, according to results from LIMRA's U.S. Individual Annuity "
            "Sales Survey.")
REL = date(2026, 6, 11)


def model_line(quarter="2026-Q1", total="107.4", change="1% increase", evidence=EVIDENCE, prefix="QUARTER "):
    return f"{prefix}{quarter} | TOTAL ${total} billion | CHANGE {change} | EVIDENCE {evidence}"


def fred_answer(rows, count=None):
    """The FRED API's answer for a series whose values are `rows` of (date, value as text)."""
    return json.dumps({"observation_start": "1600-01-01", "observation_end": "9999-12-31", "units": "lin", "limit": 100000,
                       "count": len(rows) if count is None else count, "offset": 0,
                       "observations": [{"realtime_start": "2026-12-20", "realtime_end": "2026-12-20", "date": str(d), "value": v}
                                        for d, v in rows]}).encode()


def fred_page(series_id, rows, more=(), ends=None):
    """The table page of a FRED series, as fred.stlouisfed.org/data/<series> sends it: rows of
    (date, value as text) in the table, `more` rows in the string the page keeps past its first
    1,000, and the date the page says the series ends on (by default its last row's)."""
    rows, more = [(str(d), v) for d, v in rows], [(str(d), v) for d, v in more]
    ends = ends or (rows + more)[-1][0]
    table = "".join(f'<tr>\n<th scope="row" class="pe-5">{d}</th>\n<td class="pe-5">{v}</td>\n</tr>\n' for d, v in rows)
    return (f'<!DOCTYPE html><title>Table Data - A series | FRED | St. Louis Fed</title>\n<table><tbody>\n'
            f'<tr><th scope="row">Series ID</th>\n<td>{series_id}</td></tr>\n'
            f'<tr><th scope="row">Date Range</th>\n<td>{rows[0][0]} to {ends}</td></tr>\n</tbody></table>\n'
            f'<table id="data-table-observations"><tbody>\n{table}</tbody></table>\n<div id="extra-rows">\n'
            + "".join(f"#{d}| {v}\n    " for d, v in more) + "</div>\n").encode()


class ParseChange(unittest.TestCase):
    def test_directions(self):
        cases = {"1% increase": 1, "2% below": -2, "down 12%": -12, "fell 13% year over year": -13,
                 "jumped 21%": 21, "level with": 0}
        for change, want in cases.items():
            self.assertEqual(b.parse_change(change, f"sales {change} the prior year"), want, change)

    def test_rejects_ambiguous_or_unquoted(self):
        self.assertIsNone(b.parse_change("up 26% from the first quarter and down 2%", "up 26% from the first quarter and down 2%"))
        self.assertIsNone(b.parse_change("5% increase", "sales rose"))  # not in the sentence
        self.assertIsNone(b.parse_change("NONE", "anything"))
        self.assertIsNone(b.parse_change("14%", "14%"))  # no direction


class VerifyQuarter(unittest.TestCase):
    def test_accepts_exact_quote(self):
        q = b.verify_quarter(model_line(), TEXT, REL)
        self.assertEqual((q["quarter"], q["total"], q["yoy"]), ("2026-Q1", 107.4, 1.0))

    def test_accepts_missing_prefix(self):
        self.assertIsNotNone(b.verify_quarter(model_line(prefix=""), TEXT, REL))

    def test_rejects_wrong_total(self):
        self.assertIsNone(b.verify_quarter(model_line(total="104.6"), TEXT, REL))

    def test_rejects_paraphrase(self):
        para = "Total annuity sales were $107.4 billion in the first quarter of 2026, up 1%."
        self.assertIsNone(b.verify_quarter(model_line(evidence=para), TEXT, REL))

    def test_rejects_wrong_quarter(self):
        self.assertIsNone(b.verify_quarter(model_line(quarter="2026-Q2"), TEXT, REL))

    def test_rejects_product_line(self):
        fia = "Fixed indexed annuity (FIA) sales slipped 4% year over year to $26.6 billion in the first quarter of 2026."
        self.assertIsNone(b.verify_quarter(model_line(total="26.6", change="slipped 4%", evidence=fia), TEXT, REL))

    def test_rejects_implausible_year(self):
        self.assertIsNone(b.verify_quarter(model_line(quarter="2024-Q1"), TEXT, REL))


class Quarters(unittest.TestCase):
    def test_next_and_end(self):
        self.assertEqual(b.next_quarter("2025-Q4"), "2026-Q1")
        self.assertEqual(b.next_quarter("2026-Q1"), "2026-Q2")
        self.assertEqual(b.quarter_end("2025-Q4"), date(2025, 12, 31))
        self.assertEqual(b.quarter_end("2026-Q1"), date(2026, 3, 31))


class LimraChecks(unittest.TestCase):
    Q2 = ("Fixed-rate deferred (FRD) annuity sales were $44.7 billion in the second quarter, up 26% from the "
          "first quarter and down 2% from the second quarter of 2025.")

    def test_quarter_on_quarter_is_not_year_over_year(self):
        self.assertIsNone(b.parse_change("up 26%", self.Q2, 2026, 2))
        self.assertEqual(b.parse_change("down 2%", self.Q2, 2026, 2), -2)
        ev = "Total U.S. annuity sales rose 2% year over year to $121.2 billion in the second quarter of 2026."
        self.assertEqual(b.parse_change("rose 2%", ev, 2026, 2), 2)

    def test_multi_sentence_evidence_is_rejected(self):
        two = EVIDENCE + " Fixed indexed annuity (FIA) sales slipped 4% year over year to $26.6 billion in the first quarter of 2026."
        self.assertIsNone(b.verify_quarter(model_line(evidence=two), TEXT + " " + two, REL))

    def test_half_year_total_is_rejected(self):
        ev = "Total annuity sales were $228.7 billion in the first half of 2026, 1% higher than the second quarter of 2025."
        self.assertIsNone(b.verify_quarter(model_line(quarter="2026-Q2", total="228.7", change="1% higher", evidence=ev), ev, REL))

    def test_expected_quarter(self):
        self.assertEqual(b.expected_limra_quarter(date(2026, 10, 20)), "2026-Q2")  # Q3 results not due yet
        self.assertEqual(b.expected_limra_quarter(date(2026, 11, 20)), "2026-Q3")
        self.assertEqual(b.expected_limra_quarter(date(2027, 1, 15)), "2026-Q3")
        self.assertEqual(b.expected_limra_quarter(date(2027, 2, 15)), "2026-Q4")

    def test_change_formatting(self):
        self.assertEqual(b.fmt_change(-0.4), "0%")
        self.assertEqual(b.fmt_change(1.7), "+2%")
        self.assertEqual(b.fmt_change(-2.0), "-2%")


class LeadSentence(unittest.TestCase):
    def test_total_in_the_opening_lines_counts_without_the_words_annuity_sales(self):
        text = ("WINDSOR, Conn., March 23, 2026— Total U.S. annuity sales increased 7% to $464.1 billion in 2025. "
                "Fourth quarter sales jumped 14% to $117.2 billion, representing the ninth consecutive quarter. "
                + "x" * 900 + " Fixed indexed annuity sales were $70.9 billion in the fourth quarter of 2025.")
        ev = "Fourth quarter sales jumped 14% to $117.2 billion, representing the ninth consecutive quarter."
        q = b.verify_quarter(model_line(quarter="2025-Q4", total="117.2", change="jumped 14%", evidence=ev), text, date(2026, 3, 23))
        self.assertEqual((q["quarter"], q["total"], q["yoy"]), ("2025-Q4", 117.2, None))  # no year-ago words: computed later
        late = "Fixed indexed annuity sales were $70.9 billion in the fourth quarter of 2025."
        self.assertIsNone(b.verify_quarter(model_line(quarter="2025-Q4", total="70.9", change="NONE", evidence=late), text, date(2026, 3, 23)))


class CdsHeadlines(unittest.TestCase):
    def test_bounds_are_not_levels(self):
        self.assertTrue(b.is_bound("CoreWeave CDS spreads exceeded 1,000 bps - CNBC", "1,000"))
        self.assertTrue(b.is_bound("CoreWeave CDS Spreads Top 1,000bp", "1,000"))
        self.assertFalse(b.is_bound("CNBC reports Oracle CDS at 295 basis points", "295"))

    def test_a_level_is_found_as_the_headline_writes_it(self):
        self.assertEqual(b.written_number("Oracle's CDS widen to a record 384.87 basis points", 384.87), "384.87")
        self.assertEqual(b.written_number("CoreWeave Spread Falls to 1,041.4 Basis Points", 1041.4), "1,041.4")
        self.assertEqual(b.written_number("CoreWeave CDS closes at 1038bp, CNBC says", 1038.0), "1038")
        self.assertEqual(b.written_number("CoreWeave CDS as low as 4.52 percentage points", 4.52 * 100), "4.52")
        self.assertEqual(b.written_number("Oracle's 5-year CDS hits 500bp", 500.0), "500")
        self.assertIsNone(b.written_number("Oracle CDS at 295 basis points", 300.0))

    def test_stored_levels_keep_decimals_and_leave_out_thresholds(self):
        stored = lambda title, bp: dict(ticker="ORCL", date="2026-12-04", title=title, url="https://n.test", bp=bp)
        store = {"a": stored("Oracle’s five-year credit default swaps widen to a record 384.87 basis points - Crypto "
                             "Briefing", 384.87),
                 "b": stored("Oracle CDS Hits 371bp on AI Debt Load - FinanceFeeds", 371.0),
                 "c": stored("Oracle CDS Spreads Top 1,000bp - TradingNEWS", 1000.0),
                 "d": stored("Oracle CDS widens, analysts say - Outlet", 250.0),   # the number isn't in the headline
                 "e": stored("Oracle CDS unchanged - Outlet", None)}
        with mock.patch.object(b, "CACHED", True), mock.patch.object(b, "load_json_store", return_value=store):
            levels = b.cds_news_levels()
        self.assertEqual([(r["bp"], r["source"]) for r in levels["ORCL"]], [(384.87, "Crypto Briefing"), (371.0, "FinanceFeeds")])
        self.assertEqual(levels["CRWV"], [])


class FredTable(unittest.TestCase):
    """fred_rows reads a series from its table page on FRED."""

    def test_reads_the_rows_and_skips_days_without_a_value(self):
        page = fred_page("BAMLH0A0HYM2", [("2026-12-23", "3.10"), ("2026-12-24", "3.12"), ("2026-12-25", "."), ("2026-12-28", "3.09")])
        self.assertEqual(b.fred_rows("BAMLH0A0HYM2", page), [("2026-12-23", 3.1), ("2026-12-24", 3.12), ("2026-12-28", 3.09)])

    def test_reads_the_rows_past_the_first_thousand(self):
        page = fred_page("DGS10", [("2026-12-15", "4.90")], more=[("2026-12-16", "."), ("2026-12-17", "4.99")])
        self.assertEqual(b.fred_rows("DGS10", page), [("2026-12-15", 4.9), ("2026-12-17", 4.99)])

    def test_scales_the_values(self):
        page = fred_page("GDP", [("2026-04-01", "32563.030"), ("2026-07-01", "33056.203")])
        with mock.patch.object(b, "_download", return_value=page), mock.patch.object(b, "CACHED", True):
            self.assertEqual(b.fred_series("GDP", scale=1), [("2026-04-01", 32563.03), ("2026-07-01", 33056.203)])
            self.assertEqual(b.fred_series("GDP")[-1], ("2026-07-01", 3305620.3))

    def test_refuses_a_page_that_is_not_the_series(self):
        other = fred_page("GDPC1", [("2026-07-01", "24000.1")])
        denied = b"<HTML><HEAD>\n<TITLE>Access Denied</TITLE>\n</HEAD><BODY>\n<H1>Access Denied</H1></BODY></HTML>"
        for page, words in ((other, "without the table for GDP"), (denied, "Access Denied"), (b"", "without the table for GDP")):
            with self.assertRaises(RuntimeError) as raised:
                b.fred_rows("GDP", page)
            self.assertIn(words, str(raised.exception))

    def test_refuses_a_table_that_stops_before_the_series_ends(self):
        page = fred_page("BAMLH0A0HYM2", [("2026-12-16", "3.89"), ("2026-12-17", "3.71")], ends="2026-12-18")
        with self.assertRaises(RuntimeError) as raised:
            b.fred_rows("BAMLH0A0HYM2", page)
        self.assertIn("stops at 2026-12-17", str(raised.exception))

    def test_refuses_a_table_with_no_values_or_a_value_that_is_not_a_number(self):
        with self.assertRaises(RuntimeError):
            b.fred_rows("GDP", fred_page("GDP", [("2026-07-01", ".")]))
        with self.assertRaises(ValueError):
            b.fred_rows("GDP", fred_page("GDP", [("2026-07-01", "n/a")]))


class FredApi(unittest.TestCase):
    """With a key fred_series reads FRED's API first and the table page when the API fails."""
    API, PAGE = b.fred_api_url("BAMLH0A0HYM2"), b.fred_url("BAMLH0A0HYM2")
    DENIED = urllib.error.HTTPError(API, 400, "Bad Request", {}, None)

    def series(self, answers, key=KEY, now=datetime(2026, 12, 21, 3, 0, tzinfo=timezone.utc)):
        """(rows, addresses asked for, what the log got) for fred_series, with each address answered from `answers`."""
        asked, log = [], io.StringIO()
        def download(url, ua, tries):
            asked.append(url)
            if isinstance(answers.get(url), bytes):
                return answers[url]
            raise answers.get(url) or RuntimeError("no answer")
        with mock.patch.object(b, "_download", side_effect=download), mock.patch.object(b, "FRED_API_KEY", key), \
                mock.patch.object(b, "CACHED", False), mock.patch.object(b, "NOW", now), mock.patch("sys.stderr", log):
            return b.fred_series("BAMLH0A0HYM2"), asked, log.getvalue()

    def test_reads_the_values_and_skips_days_without_one(self):
        answer = fred_answer([("2026-12-24", "3.12"), ("2026-12-23", "3.10"), ("2026-12-25", "."), ("2026-12-28", "3.09")])
        self.assertEqual(b.fred_api_rows("BAMLH0A0HYM2", answer), [("2026-12-23", 3.1), ("2026-12-24", 3.12), ("2026-12-28", 3.09)])

    def test_refuses_an_answer_that_is_not_a_full_list_of_values(self):
        cut_short = fred_answer([("2026-12-17", "3.71")], count=794)
        refused = b'{"error_code":400,"error_message":"Bad Request.  The value for variable api_key is not registered."}'
        for answer in (cut_short, refused, b"<title>Site Maintenance</title>", b"", fred_answer([("Dec 17", "3.71")]),
                       fred_answer([("2026-12-25", ".")]), fred_page("BAMLH0A0HYM2", [("2026-12-17", "3.71")])):
            with self.assertRaises(RuntimeError, msg=answer[:40]):
                b.fred_api_rows("BAMLH0A0HYM2", answer)
        with self.assertRaises(ValueError):
            b.fred_api_rows("BAMLH0A0HYM2", fred_answer([("2026-12-17", "n/a")]))

    def test_the_api_is_read_first_and_the_table_page_is_left_alone(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(b, "LAST_GOOD", tmp), mock.patch.object(b, "FALLBACKS", []):
            rows, asked, log = self.series({self.API: fred_answer([("2026-12-16", "3.89"), ("2026-12-17", "3.71")])})
            self.assertEqual((rows, asked, log, b.FALLBACKS), ([("2026-12-16", 389.0), ("2026-12-17", 371.0)], [self.API], "", []))

    def test_without_a_key_only_the_table_page_is_read(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(b, "LAST_GOOD", tmp):
            rows, asked, _ = self.series({self.PAGE: fred_page("BAMLH0A0HYM2", [("2026-12-17", "3.71")])}, key="")
            self.assertEqual((rows, asked), ([("2026-12-17", 371.0)], [self.PAGE]))

    def test_the_table_page_is_read_when_the_api_fails(self):
        page = fred_page("BAMLH0A0HYM2", [("2026-12-17", "3.71")])
        for failure in (self.DENIED, fred_answer([("2026-12-17", "3.71")], count=5), TimeoutError("The read operation timed out")):
            with tempfile.TemporaryDirectory() as tmp, mock.patch.object(b, "LAST_GOOD", tmp), \
                    mock.patch.object(b, "FALLBACKS", []), mock.patch.object(b, "WARNINGS", []):
                rows, asked, log = self.series({self.API: failure, self.PAGE: page})
                self.assertEqual((rows, asked), ([("2026-12-17", 371.0)], [self.API, self.PAGE]))
                self.assertEqual((b.FALLBACKS, b.WARNINGS), ([], []))  # today's figures, so nothing for the page to say
                self.assertIn("NOTE: The download from api.stlouisfed.org (BAMLH0A0HYM2) failed", log)
                self.assertIn("so fred.stlouisfed.org (BAMLH0A0HYM2) was read instead", log)
                self.assertEqual(b.saved_copy(self.PAGE)[0], page)
                self.assertIsNone(b.saved_copy(self.API))  # a failed answer is never kept

    def test_the_newest_saved_copy_is_used_when_both_fail(self):
        early, late = (datetime(2026, 12, d, 3, 0, tzinfo=timezone.utc) for d in (20, 21))
        page, answer = fred_page("BAMLH0A0HYM2", [("2026-12-17", "3.71")]), fred_answer([("2026-12-18", "3.80")])
        both_fail = {self.API: self.DENIED, self.PAGE: b"<title>Access Denied</title>"}
        for first, second, want in ((({self.PAGE: page}, ""), ({self.API: answer}, KEY), ("2026-12-18", 380.0)),
                                    (({self.API: answer}, KEY), ({self.API: self.DENIED, self.PAGE: page}, KEY), ("2026-12-17", 371.0))):
            with tempfile.TemporaryDirectory() as tmp, mock.patch.object(b, "LAST_GOOD", tmp), \
                    mock.patch.object(b, "FALLBACKS", []), mock.patch.object(b, "WARNINGS", []):
                self.series(first[0], key=first[1], now=early)
                self.series(second[0], key=second[1], now=late)
                rows, asked, _ = self.series(both_fail)
                self.assertEqual((rows[-1], asked), (want, [self.API, self.PAGE]))
                self.assertEqual(b.FALLBACKS, [
                    "Today's download from api.stlouisfed.org (BAMLH0A0HYM2) failed (HTTP Error 400: Bad Request) and so did the "
                    "one from fred.stlouisfed.org (BAMLH0A0HYM2) (fred.stlouisfed.org sent a page without the table for "
                    "BAMLH0A0HYM2 (Access Denied)), so this uses the copy saved at 2026-12-21 03:00 UTC."])
                self.assertEqual(b.WARNINGS, b.FALLBACKS)

    def test_both_failing_with_nothing_saved_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(b, "LAST_GOOD", tmp):
            with self.assertRaises(RuntimeError) as raised:
                self.series({self.API: self.DENIED, self.PAGE: b"<title>Access Denied</title>"})
            self.assertIn("Access Denied", str(raised.exception))

    def test_the_key_must_have_the_form_of_one(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(b, "FRED_KEY_FILE", os.path.join(tmp, "key")), \
                mock.patch("sys.stderr", io.StringIO()) as log:
            for env, file, want in ((KEY, None, KEY), (f" {KEY}\n", None, KEY), ("", f"{KEY}\n", KEY), ("", None, ""), ("", "", ""),
                                    (KEY.upper(), None, ""), (KEY[:-1], None, ""), ("", f"{KEY}\n{KEY}\n", ""), (KEY + "&x=1", None, "")):
                if os.path.exists(b.FRED_KEY_FILE):
                    os.remove(b.FRED_KEY_FILE)
                if file is not None:
                    with open(b.FRED_KEY_FILE, "w") as f:
                        f.write(file)
                with mock.patch.dict(os.environ, {"FRED_API_KEY": env}):
                    self.assertEqual(b.fred_api_key(), want, (env, file))
            self.assertNotIn(KEY[:8], log.getvalue().lower())  # a key that isn't used isn't printed either


class FredKeyStaysPrivate(unittest.TestCase):
    """_download sends the key to FRED's API and to no one else, and keeps it out of everything it leaves behind."""
    API = b.fred_api_url("GDP")

    def download(self, url, response, tries=1):
        """(body or the error raised, addresses requested, every byte left in the two folders of saved responses)."""
        sent = []
        def urlopen(req, timeout):
            sent.append(req.full_url)
            if isinstance(response, Exception) or callable(response):
                raise response(req.full_url) if callable(response) else response
            return io.BytesIO(response)
        with tempfile.TemporaryDirectory() as cache, tempfile.TemporaryDirectory() as good, mock.patch.object(b, "HTTP_CACHE", cache), \
                mock.patch.object(b, "LAST_GOOD", good), mock.patch.object(b, "CACHED", False), mock.patch.object(b, "SAVED", set()), \
                mock.patch.object(b, "FRED_API_KEY", KEY), mock.patch.object(b.time, "sleep"), \
                mock.patch.object(b.urllib.request, "urlopen", side_effect=urlopen):
            try:
                out = b.fetch_any([(url, None, tries, None)])[1]
            except Exception as e:
                out = e
            left = b""
            for folder in (cache, good):
                for name in sorted(os.listdir(folder)):
                    with open(os.path.join(folder, name), "rb") as f:
                        left += name.encode() + f.read()
        return out, sent, left

    def test_the_key_goes_only_to_the_api(self):
        body, sent, left = self.download(self.API, b"{}")
        self.assertEqual((body, sent), (b"{}", [self.API + "&api_key=" + KEY]))
        self.assertIn(self.API.encode(), left)  # the note beside the saved copy names the address
        self.assertNotIn(KEY.encode(), left)
        for url in (b.fred_url("GDP"), "https://example.com/fred/series/observations?series_id=GDP"):
            self.assertEqual(self.download(url, b"x")[1], [url])

    def test_an_error_does_not_carry_the_key(self):
        refused = lambda sent_to: urllib.error.HTTPError(sent_to, 400, "Bad Request", {}, None)
        odd = lambda sent_to: ValueError(f"can't open {sent_to}")
        unreachable = lambda sent_to: urllib.error.URLError(f"no route to {sent_to}")
        for response, kind in ((refused, urllib.error.HTTPError), (odd, RuntimeError), (unreachable, RuntimeError)):
            error, sent, left = self.download(self.API, response)
            self.assertIsInstance(error, kind)
            self.assertIn(KEY, sent[0])
            for text in (str(error), repr(error), str(getattr(error, "url", "")), str(getattr(error, "filename", "")),
                         b.short_error(error), b.describe(self.API)):
                self.assertNotIn(KEY, text)
            self.assertNotIn(KEY.encode(), left)
        self.assertEqual(self.download(self.API, refused)[0].code, 400)

    def test_a_shortened_error_never_shows_the_key(self):
        with mock.patch.object(b, "FRED_API_KEY", KEY):
            self.assertEqual(b.short_error(RuntimeError(f"bad address ?api_key={KEY}")), "bad address ?api_key=[redacted]")


class Spreads(unittest.TestCase):
    def test_threshold_is_exact(self):
        page = fred_page("BAMLC0A4CBBB", [(date(2025, 1, 1) + timedelta(days=i), "1.15" if i >= 500 else "0.85") for i in range(520)])
        with mock.patch.object(b, "_download", return_value=page):
            rows = b.fred_series("BAMLC0A4CBBB")
        self.assertEqual(rows[-1][1] - min(v for _, v in rows[-366:]), 30)
        first, episodes = b.spread_episodes(rows, 30)
        self.assertEqual(len(episodes), 1)

    def test_one_series_down_is_checked_by_hand(self):
        good = fred_page("BAMLC0A4CBBB", [(date(2025, 1, 1) + timedelta(days=i), "0.85") for i in range(520)])
        def download(url, ua, tries):
            if url.endswith("BAMLC0A4CBBB"):
                return good
            return b"<!doctype html><title>Site Maintenance | St. Louis Fed</title>"
        with mock.patch.object(b, "_download", side_effect=download):
            page = b.block_spreads()
        self.assertIn("checking by hand today", page)
        self.assertIn("Site Maintenance", page)
        self.assertIn("not available today", page)


class WeakBorrowers(unittest.TestCase):
    def test_falling_together_while_market_holds_up_warns(self):
        def closes(ticker, span="1y"):
            start = 100.0
            end = 99.0 if ticker in ("QQQ", "ORCL") else 70.0
            return [(str(date(2026, 1, 1) + timedelta(days=i)), start if i < 60 else end) for i in range(80)]
        with mock.patch.object(b, "yahoo_closes", side_effect=closes):
            self.assertIn("a warning today", b.block_share_prices())
        def calm(ticker, span="1y"):
            return [(str(date(2026, 1, 1) + timedelta(days=i)), 100.0) for i in range(80)]
        with mock.patch.object(b, "yahoo_closes", side_effect=calm):
            self.assertEqual(b.block_share_prices().count("no warning today"), 4)


class OraclePrepayments(unittest.TestCase):
    def test_quarters_from_year_to_date_figures(self):
        store = {"a": {"period": "2026-08-31", "form": "10-Q", "facts": [["2026-06-01", "2026-08-31", 11363e6]]},
                 "b": {"period": "2026-05-31", "form": "10-K", "facts": [["2025-06-01", "2026-05-31", 4592e6]]},
                 "c": {"period": "2026-02-28", "form": "10-Q", "facts": []}}
        empty = {"filings": {"recent": {"form": [], "accessionNumber": [], "reportDate": []}}}
        with mock.patch.object(b, "load_json_store", return_value=store), \
                mock.patch.object(b, "save_json_store"), mock.patch.object(b, "fetch_json", return_value=empty):
            q = b.oracle_prepayments()
        self.assertEqual(q["2026-08-31"], (11363e6, "2026-06-01"))
        self.assertEqual(q["2026-05-31"], (4592e6, "2025-06-01"))  # nothing earlier: covers the whole year

    def test_remainder_starts_after_the_latest_earlier_figure(self):
        store = {"q1": {"period": "2025-08-31", "form": "10-Q", "facts": [["2025-06-01", "2025-08-31", 0.0]]},
                 "q2": {"period": "2026-11-30", "form": "10-Q", "facts": [["2025-06-01", "2025-11-30", 1e9]]},
                 "k": {"period": "2026-05-31", "form": "10-K", "facts": [["2025-06-01", "2026-05-31", 4592e6]]}}
        empty = {"filings": {"recent": {"form": [], "accessionNumber": [], "reportDate": []}}}
        with mock.patch.object(b, "load_json_store", return_value=store), \
                mock.patch.object(b, "save_json_store"), mock.patch.object(b, "fetch_json", return_value=empty):
            q = b.oracle_prepayments()
        self.assertEqual(q["2025-11-30"], (1e9, "2025-09-01"))
        self.assertEqual(q["2026-05-31"], (3592e6, "2025-12-01"))  # the first half is taken out


class Quarterly(unittest.TestCase):
    def test_consecutive(self):
        self.assertTrue(b.consecutive(["2025-09-30", "2025-12-31", "2026-03-31"]))
        self.assertFalse(b.consecutive(["2025-09-30", "2026-03-31", "2026-06-30"]))

    def test_nvidia_with_a_missing_quarter_is_checked_by_hand(self):
        facts = [{"start": s, "end": e, "val": v, "filed": "2026-08-01"} for s, e, v in
                 [("2025-07-01", "2025-09-30", 50e9), ("2026-01-01", "2026-03-31", 40e9)]]
        ar = [{"end": "2026-03-31", "val": 20e9, "filed": "2026-08-01"}]
        with mock.patch.object(b, "sec_concept",
                               side_effect=lambda cik, c: ar if c == "AccountsReceivableNetCurrent" else facts):
            page = b.block_nvidia()
        self.assertIn("checking by hand today", page)
        self.assertNotIn("a warning today", page)


def quarter_ends(n, last="2026-06-30"):
    """n consecutive calendar quarter ends up to last."""
    y, m = int(last[:4]), int(last[5:7])
    out = []
    for _ in range(n):
        out.append(date(y, m, 30 if m in (6, 9) else 31).isoformat())
        y, m = (y, m - 3) if m > 3 else (y - 1, 12)
    return out[::-1]


class Receivables(unittest.TestCase):
    def series(self, latest_ar, n=14):
        ends = quarter_ends(n)
        rev = {e: 90e9 for e in ends}
        ar = {e: 45e9 for e in ends}  # about 45 days of sales
        ar[ends[-1]] = latest_ar
        return rev, ar

    def test_three_year_high_warns(self):
        page = b.receivables_line(*self.series(60e9))
        self.assertIn("a warning today", page)
        self.assertIn("60.7 days of sales on Jun 30, 2026", page)

    def test_below_the_high_does_not(self):
        rev, ar = self.series(44e9)
        ar[quarter_ends(14)[5]] = 55e9  # an earlier high inside the three years
        page = b.receivables_line(rev, ar)
        self.assertIn("no warning today", page)
        self.assertIn("previous three-year high was 55.6", page)

    def test_missing_receivables_is_checked_by_hand(self):
        rev, ar = self.series(60e9)
        del ar[quarter_ends(14)[-1]]
        self.assertIn("checking by hand today", b.receivables_line(rev, ar))
        self.assertIn("checking by hand today", b.receivables_line(rev, {}, "sec.gov down"))

    def test_too_little_history_is_checked_by_hand(self):
        self.assertIn("checking by hand today", b.receivables_line(*self.series(60e9, n=6)))


class HeadlineCap(unittest.TestCase):
    def test_small_feeds_keep_everything(self):
        q = b.feed_quotas({"A": 18, "B": 62, "C": 670, "D": 321, "E": 2, "F": 16}, 499)
        self.assertEqual((q["A"], q["B"], q["E"], q["F"]), (18, 62, 2, 16))
        self.assertEqual(sum(q.values()), 499)
        self.assertLessEqual(abs(q["C"] - q["D"]), 1)

    def test_under_the_cap_nothing_is_dropped(self):
        self.assertEqual(b.feed_quotas({"A": 1, "B": 8}, 10), {"A": 1, "B": 8})

    def test_capped_feed_with_nothing_flagged_is_not_clear(self):
        story = {"headlines": [{"date": "2026-10-19", "link": "#", "title": "t", "when": None}],
                 "verdict": "ok", "reason": "", "new": False}
        feeds = {"B": {"stories": [story], "error": None, "capped": True, "available": 62}}
        with mock.patch.object(b, "headlines", return_value=(feeds, "")):
            _, crossed, detail = b.feed_block("B")
        self.assertIsNone(crossed)
        self.assertIn("1 of 62", detail)
        feeds["B"]["capped"] = False
        with mock.patch.object(b, "headlines", return_value=(feeds, "")):
            self.assertIs(b.feed_block("B")[1], False)

    def test_only_flagged_stories_with_a_link_count(self):
        story = {"headlines": [{"date": "2026-10-19", "link": "#", "title": "t", "when": None}],
                 "verdict": "alert", "reason": "r", "new": False}
        feeds = {"C": {"stories": [story], "error": None, "capped": False, "available": 1}}
        with mock.patch.object(b, "headlines", return_value=(feeds, "")):
            self.assertIsNone(b.feed_block("C")[1])
        story["headlines"][0]["link"] = "https://example.com/a"
        with mock.patch.object(b, "headlines", return_value=(feeds, "")):
            self.assertIs(b.feed_block("C")[1], True)


class CarriedOver(unittest.TestCase):
    def rec(self, days_ago, feed="A"):
        return {"feed": feed, "title": "T - Outlet", "link": "https://example.com/t",
                "when": (b.NOW - timedelta(days=days_ago)).isoformat()}

    def test_recent_headline_missing_from_today_is_kept(self):
        known = {"recent": self.rec(5), "old": self.rec(40), "other feed": self.rec(5, "B"),
                 "found today": self.rec(5), "no date": {"feed": "A", "first_seen": "2026-10-01"}}
        taken = {"found today"}
        kept = b.carried_over(known, "A", taken)
        self.assertEqual([h["key"] for h in kept], ["recent"])
        self.assertTrue(kept[0]["carried"])
        self.assertIn("recent", taken)

    def test_feed_says_how_many_were_kept(self):
        story = {"headlines": [{"date": "2026-10-19", "link": "https://example.com/a", "title": "t",
                                "when": None}], "verdict": "alert", "reason": "r", "new": False}
        feeds = {"A": {"stories": [story], "error": None, "capped": False, "available": 1, "carried": 1}}
        with mock.patch.object(b, "headlines", return_value=(feeds, "")):
            html, crossed, _ = b.feed_block("A")
        self.assertIn("1 of these was missing from today's search", html)
        self.assertIs(crossed, True)


class Stores(unittest.TestCase):
    def test_cached_runs_never_write(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(b, "CACHED", True):
            path = os.path.join(tmp, "x.json")
            b.save_json_store(path, {"a": 1})
            self.assertFalse(os.path.exists(path))

    def test_corrupt_store_is_set_aside(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(b, "CACHED", False):
            path = os.path.join(tmp, "x.json")
            with open(path, "w") as f:
                f.write("{not json")
            self.assertEqual(b.load_json_store(path), {})
            self.assertTrue(any(n.startswith("x.json.corrupt-") for n in os.listdir(tmp)))
            self.assertTrue(b.WARNINGS)


def quarters(n=8, start=date(2024, 4, 1), val=lambda i: 10e9 + i * 1e9):
    """Synthetic three-month XBRL flow facts for n consecutive calendar quarters."""
    out, s = [], start
    for i in range(n):
        after = date(s.year + (s.month + 2) // 12, (s.month + 2) % 12 + 1, 1)  # first day after the quarter
        e = after - timedelta(days=1)
        out.append({"start": s.isoformat(), "end": e.isoformat(), "val": val(i), "filed": "2026-08-01"})
        s = e + timedelta(days=1)
    return out


class OneSourceDown(unittest.TestCase):
    """One company, ticker or series that can't be read leaves the others, and no verdict says No warning."""

    def test_hyperscalers(self):
        def concept(cik, name):
            if cik == 1652044:
                raise RuntimeError("SEC 503")
            return quarters(val=(lambda i: 30e9 + i * 1e9) if name.startswith("NetCash") else (lambda i: 10e9 + i * 1e9))
        with mock.patch.object(b, "sec_concept", side_effect=concept), \
                mock.patch.object(b, "sec_concept_or_empty", return_value=[]), \
                mock.patch.object(b, "oracle_prepayments", return_value={}), mock.patch.object(b, "TODAY", date(2026, 5, 1)):
            page = b.block_hyperscalers()
        self.assertIn("not available today (SEC 503)", page)
        self.assertIn("<h5>Microsoft (MSFT)</h5>", page)
        self.assertEqual(page.count("checking by hand today"), 2)
        self.assertNotIn("no warning today", page)

    def test_weak_borrowers(self):
        def closes(ticker, span="1y"):
            if ticker == "IREN":
                raise RuntimeError("Yahoo timeout")
            return [(str(date(2026, 1, 1) + timedelta(days=i)), 100.0) for i in range(80)]
        with mock.patch.object(b, "yahoo_closes", side_effect=closes):
            page = b.block_share_prices()
        self.assertIn("checking by hand today", page)
        self.assertIn("Yahoo timeout", page)
        self.assertIn("<td>CoreWeave (CRWV)</td>", page)

    def test_gpu_prices(self):
        weeks = [((b.GPU_START + timedelta(weeks=i)).isoformat(), 2.0, 10) for i in range(30)]
        def gpu(slug, billing="ON_DEMAND", months=""):
            if slug == "nvidia-b200":
                raise RuntimeError("no on-demand rows for nvidia-b200")
            return weeks if billing == "ON_DEMAND" else []
        with mock.patch.object(b, "gpu_weekly", side_effect=gpu):
            page = b.block_gpu_prices()
        self.assertIn("checking by hand today", page)
        self.assertIn("H100", page)

    def test_every_source_down_fails_the_signal(self):
        with mock.patch.object(b, "yahoo_closes", side_effect=RuntimeError("down")):
            with self.assertRaises(RuntimeError):
                b.block_share_prices()

    def test_web_page_instead_of_json(self):
        with mock.patch.object(b, "_download", return_value=b"<html><title>Site Maintenance</title></html>"):
            with self.assertRaisesRegex(RuntimeError, "data.sec.gov sent a web page instead of data .Site Maintenance."):
                b.sec_concept(1, "X")


class RateLimit(unittest.TestCase):
    NEWS = "https://news.google.com/rss/search?q=x"

    def download(self, urls, responses):
        """_download of each URL with urlopen answering from responses; returns the seconds it slept."""
        def urlopen(req, timeout):
            r = responses.pop(0)
            if isinstance(r, Exception):
                raise r
            return io.BytesIO(r)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(b, "HTTP_CACHE", tmp), \
                mock.patch.object(b, "CACHED", False), mock.patch.object(b.time, "sleep") as sleep, \
                mock.patch.object(b.time, "monotonic", return_value=1000.0), \
                mock.patch.object(b.urllib.request, "urlopen", side_effect=urlopen):
            b._last_request.clear()
            for url in urls:
                b._download(url, None, 3)
        return [c.args[0] for c in sleep.call_args_list if c.args[0]]

    def too_many(self, after=None):
        return urllib.error.HTTPError("u", 429, "Too Many Requests", {"Retry-After": after} if after else {}, None)

    def test_waits_as_long_as_asked(self):
        self.assertEqual(self.download(["https://example.com/a"], [self.too_many("7"), b"ok"]), [7])

    def test_waits_a_minute_when_not_told(self):
        self.assertEqual(self.download(["https://example.com/a"], [self.too_many(), b"ok"]), [b.RATE_LIMIT_WAIT])

    def test_never_waits_too_long(self):
        self.assertEqual(self.download(["https://example.com/a"], [self.too_many("86400"), b"ok"]), [b.RATE_LIMIT_MAX])

    def test_google_news_requests_are_spaced(self):
        self.assertEqual(self.download([self.NEWS, self.NEWS], [b"one", b"two"]), [b.NEWS_PAUSE])
        self.assertEqual(self.download(["https://example.com/a", "https://example.com/b"], [b"1", b"2"]), [])

    def test_fred_requests_are_spaced_on_their_own_clock(self):
        urls = [b.fred_url("GDP"), self.NEWS, b.fred_url("BAMLH0A0HYM2")]
        self.assertEqual(self.download(urls, [b"1", b"2", b"3"]), [b.FRED_PAUSE])


class OldSavedResponses(unittest.TestCase):
    """tidy_caches deletes only the saved responses that no later run can read."""
    NOW = datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc)
    SLICE = ("https://news.google.com/rss/search?q="
             + urllib.parse.quote("OpenAI (funding OR revenue) after:2026-11-28 before:2026-12-03") + "&hl=en-US&gl=US&ceid=US:en")
    ROLLING = "https://news.google.com/rss/search?q=" + urllib.parse.quote("OpenAI (funding OR revenue) when:30d")
    FRED = "https://fred.stlouisfed.org/data/BAMLH0A0HYM2"

    def tidy(self, cached=False, saved=("this-run",), remove=None):
        """What is left in (HTTP_CACHE, LAST_GOOD) after tidy_caches, in a run that saved the files named."""
        with ExitStack() as stack:
            cache, good = (stack.enter_context(tempfile.TemporaryDirectory()) for _ in range(2))
            for name, value in dict(HTTP_CACHE=cache, LAST_GOOD=good, FETCHED_AT=os.path.join(cache, "fetched_at"),
                                    CACHED=cached, NOW=self.NOW, TODAY=self.NOW.date(),
                                    SAVED={os.path.join(cache, n) for n in saved}).items():
                stack.enter_context(mock.patch.object(b, name, value))
            if remove:
                stack.enter_context(mock.patch.object(b.os, "remove", side_effect=remove))

            def put(folder, name, text="x", minutes=-60):  # written an hour before this run began, unless said
                path = os.path.join(folder, name)
                with open(path, "w") as f:
                    f.write(text)
                when = self.NOW.timestamp() + minutes * 60
                os.utime(path, (when, when))

            def copy(name, url, saved, **kw):
                put(good, name, **kw)
                put(good, name + ".json", b.json.dumps(dict(url=url, saved=saved)), **kw)

            for name in ("fetched_at", "this-run", "earlier-run", "earlier-run.tmp"):
                put(cache, name)
            put(cache, "another-run", minutes=1)  # a run that overlaps this one is writing it
            os.mkdir(os.path.join(cache, "folder"))
            copy("slice-yesterday", self.SLICE, "2026-12-06 23:59")
            copy("slice-today", self.SLICE, "2026-12-07 03:00")
            copy("rolling-search", self.ROLLING, "2026-10-30 15:00")
            copy("fred", self.FRED, "2026-10-30 15:00")
            copy("no-date", self.SLICE, "")
            put(good, "unreadable-note")
            put(good, "unreadable-note.json", "{")
            put(good, "slice-without-its-copy.json", b.json.dumps(dict(url=self.SLICE, saved="2026-12-01 15:00")))
            b.tidy_caches()
            return sorted(os.listdir(cache)), sorted(n for n in os.listdir(good) if not n.endswith(".json")), \
                sorted(n for n in os.listdir(good) if n.endswith(".json"))

    EVERYTHING = (["another-run", "earlier-run", "earlier-run.tmp", "fetched_at", "folder", "this-run"],
                  ["fred", "no-date", "rolling-search", "slice-today", "slice-yesterday", "unreadable-note"],
                  ["fred.json", "no-date.json", "rolling-search.json", "slice-today.json",
                   "slice-without-its-copy.json", "slice-yesterday.json", "unreadable-note.json"])

    def test_a_full_run_deletes_what_no_later_run_can_read(self):
        cache, copies, notes = self.tidy()
        self.assertEqual(cache, ["another-run", "fetched_at", "folder", "this-run"])
        self.assertEqual(copies, ["fred", "no-date", "rolling-search", "slice-today", "unreadable-note"])
        self.assertEqual(notes, ["fred.json", "no-date.json", "rolling-search.json", "slice-today.json",
                                 "unreadable-note.json"])

    def test_a_cached_run_deletes_nothing(self):
        self.assertEqual(self.tidy(cached=True), self.EVERYTHING)

    def test_a_run_that_saved_nothing_deletes_nothing(self):
        self.assertEqual(self.tidy(saved=()), self.EVERYTHING)

    def test_a_failure_is_logged_and_the_run_goes_on(self):
        with mock.patch("sys.stderr", io.StringIO()) as err:
            self.assertEqual(self.tidy(remove=PermissionError("no")), self.EVERYTHING)
        self.assertIn("ERROR while deleting old saved responses", err.getvalue())

    def test_a_download_is_recorded_as_saved_by_this_run(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(b, "HTTP_CACHE", tmp), \
                mock.patch.object(b, "CACHED", False), mock.patch.object(b, "SAVED", set()), \
                mock.patch.object(b.urllib.request, "urlopen", return_value=io.BytesIO(b"body")):
            b._download(self.FRED, None, 1)
            self.assertEqual(b.SAVED, {b._cache_path(self.FRED)})
            self.assertEqual(os.listdir(tmp), [os.path.basename(b._cache_path(self.FRED))])


class LastGood(unittest.TestCase):
    URL = "https://fred.stlouisfed.org/data/BAMLH0A0HYM2"
    GOOD = fred_page("BAMLH0A0HYM2", [("2026-10-19", "2.80"), ("2026-10-20", "2.85")])

    def test_saved_copy_is_used_and_said_so(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(b, "LAST_GOOD", tmp), \
                mock.patch.object(b, "FALLBACKS", []), mock.patch.object(b, "CACHED", False):
            with mock.patch.object(b, "_download", return_value=self.GOOD):
                b.fred_series("BAMLH0A0HYM2")
            with mock.patch.object(b, "_download", return_value=b"<title>Site Maintenance</title>"):
                rows = b.fred_series("BAMLH0A0HYM2")
            self.assertEqual(rows[-1], ("2026-10-20", 285.0))
            self.assertEqual(len(b.FALLBACKS), 1)
            self.assertIn("fred.stlouisfed.org (BAMLH0A0HYM2)", b.FALLBACKS[0])
            self.assertIn("uses the copy saved", b.FALLBACKS[0])

    def test_bad_response_never_replaces_the_saved_copy(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(b, "LAST_GOOD", tmp), \
                mock.patch.object(b, "FALLBACKS", []), mock.patch.object(b, "CACHED", False):
            with mock.patch.object(b, "_download", return_value=b"<title>Site Maintenance</title>"):
                with self.assertRaises(RuntimeError):  # nothing saved yet
                    b.fred_series("BAMLH0A0HYM2")
            self.assertEqual(os.listdir(tmp), [])

    def test_not_found_is_an_answer(self):
        err = b.urllib.error.HTTPError(self.URL, 404, "Not Found", {}, None)
        with mock.patch.object(b, "_download", side_effect=err), mock.patch.object(b, "CACHED", False):
            self.assertEqual(b.sec_concept_or_empty(1, "X"), [])

    def test_stale_ticker_is_not_averaged(self):
        def closes(ticker, span="1y"):
            n = 79 if ticker == "IREN" else 80  # IREN from an older saved copy
            return [(str(date(2026, 1, 1) + timedelta(days=i)), 100.0 if i < 60 else 70.0) for i in range(n)]
        page = None
        with mock.patch.object(b, "yahoo_closes", side_effect=closes):
            page = b.block_share_prices()
        self.assertIn("close of 2026-03-20", page)
        self.assertIn("checking by hand today", page)


def gpu_weeks(prices, sellers=10):
    """Weekly GPU rows from GPU_START on, one per price."""
    return [((b.GPU_START + timedelta(weeks=i)).isoformat(), p, sellers) for i, p in enumerate(prices)]


class SpotPrices(unittest.TestCase):
    def page(self, spot, sellers=10):
        def gpu(slug, billing="ON_DEMAND", months=""):
            return {"ON_DEMAND": gpu_weeks([4.0] * 30), "SPOT": gpu_weeks(spot, sellers)}.get(billing, [])
        with mock.patch.object(b, "gpu_weekly", side_effect=gpu):
            return b.block_gpu_prices()

    def test_change_compares_four_week_averages(self):
        weeks = gpu_weeks([2.0] * 17 + [1.0] * 4)
        last = date.fromisoformat(weeks[-1][0])
        self.assertEqual(b.gpu_change(weeks, last, 13), -50)
        self.assertIsNone(b.gpu_change(weeks[1:], last, 17))  # the earlier stretch has a week missing
        self.assertIsNone(b.gpu_change(weeks, last, 13, min_sellers=11))

    def test_falling_spot_price_warns_while_on_demand_is_flat(self):
        page = self.page([3.0] * 17 + [2.0] * 13)
        self.assertEqual(page.count("no warning today"), 1)  # on-demand
        self.assertEqual(page.count("a warning today"), 1)     # spot
        self.assertIn("The spot price fell 20% or more over 13 weeks for H100, H200, B200 and B300", page)

    def test_steady_spot_price_does_not(self):
        self.assertEqual(self.page([3.0] * 30).count("no warning today"), 2)

    def test_too_few_sellers_is_checked_by_hand(self):
        page = self.page([3.0] * 17 + [2.0] * 13, sellers=2)
        self.assertIn("isn't shown for H100, H200, B200 and B300, which had fewer than 5 spot sellers", page)
        self.assertNotIn("a warning today", page)


def fred_quarters(values, first=1990):
    """[(quarter start, value)] for consecutive quarters from the first quarter of `first`."""
    return [(date(first + i // 4, i % 4 * 3 + 1, 1).isoformat(), v) for i, v in enumerate(values)]


class Buildout(unittest.TestCase):
    def page(self, tech):
        n = len(tech)
        series = {"GDP": fred_quarters([1000.0] * n), "A679RC1Q027SBEA": fred_quarters(tech),
                  "B935RC1Q027SBEA": fred_quarters([10.0] * n)}
        today = date(1990 + n // 4, 1, 1)
        with mock.patch.object(b, "fred_series", side_effect=lambda sid, scale=100: series[sid]), \
                mock.patch.object(b, "TODAY", today):
            return b.block_buildout()

    def test_episodes(self):
        pts = fred_quarters([4.0] * 10 + [3.9, 3.7, 3.6, 4.2, 4.2])
        self.assertEqual([(a, z, round(x, 2)) for a, z, x in b.drop_episodes(pts, 0.25)],
                         [("1992-10-01", "1993-01-01", 0.4)])

    def test_fall_from_the_two_year_high_warns(self):
        page = self.page([40.0] * 20 + [45.0, 50.0, 47.0])  # 5.0% of GDP, then 4.7%
        self.assertIn("a warning today", page)
        self.assertIn("0.30 points below its two-year high of 5.00% in Q2 1995", page)
        self.assertIn("That hasn't happened since 1992.", page)

    def test_at_the_high_does_not(self):
        page = self.page([40.0] * 20 + [45.0, 50.0])
        self.assertIn("no warning today", page)
        self.assertIn("its highest in two years", page)

    def test_narrow_series_down_leaves_the_line(self):
        def fred(sid, scale=100):
            if sid.startswith("B935"):
                raise RuntimeError("FRED down")
            return fred_quarters([1000.0] * 22) if sid == "GDP" else fred_quarters([40.0] * 20 + [45.0, 50.0])
        with mock.patch.object(b, "fred_series", side_effect=fred), mock.patch.object(b, "TODAY", date(1995, 7, 1)):
            page = b.block_buildout()
        self.assertIn("no warning today", page)
        self.assertIn("not available today (FRED down)", page)


def xlsx(sheets):
    """A minimal .xlsx with inline strings: {sheet name: [[cell, ...], ...]}."""
    import io, zipfile
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("xl/workbook.xml", f'<workbook {ns} xmlns:r="{rel}"><sheets>' + "".join(
            f'<sheet name="{name}" sheetId="{i}" r:id="rId{i}"/>' for i, name in enumerate(sheets, 1)) + "</sheets></workbook>")
        z.writestr("xl/_rels/workbook.xml.rels",
                   '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">' + "".join(
                       f'<Relationship Type="{rel}/worksheet" Target="/xl/worksheets/sheet{i}.xml" Id="rId{i}"/>'
                       for i in range(1, len(sheets) + 1)) + "</Relationships>")
        for i, rows in enumerate(sheets.values(), 1):
            cells = "".join(
                f'<row r="{r}">' + "".join(
                    f'<c r="{chr(64 + c)}{r}" t="inlineStr"><is><t>{v}</t></is></c>' for c, v in enumerate(row, 1) if v != "")
                + "</row>" for r, row in enumerate(rows, 1))
            z.writestr(f"xl/worksheets/sheet{i}.xml", f"<worksheet {ns}><sheetData>{cells}</sheetData></worksheet>")
    return buf.getvalue()


class Adoption(unittest.TestCase):
    USE = "In the last two weeks, did this business use Artificial Intelligence (AI) in any of its business functions? (Examples)"
    NEXT = "During the next six months, do you think this business will be using Artificial Intelligence (AI)?"
    JOBS = "In the last six months, how did this business’s use of Artificial Intelligence affect the number of employees (total headcount) at this business?"

    def book(self, shares):
        surveys = [f"2026{i + 1:02d}" for i in range(len(shares))]
        head = ["Question ID", "Question", "Answer ID", "Answer"] + surveys[::-1]  # newest first, as published
        rows = [head,
                ["7", self.USE, "1", "Yes"] + [f"{v}%" for v in shares[::-1]],
                ["7", self.USE, "2", "No"] + [f"{100 - v}%" for v in shares[::-1]],
                ["8", "In the last two weeks, did this business’s employees use Generative Artificial Intelligence?", "1", "Yes"]
                + ["99.0%"] * len(shares),
                ["28", self.NEXT, "1", "Yes"] + [f"{v + 3}%" for v in shares[::-1]],
                ["9", self.JOBS, "1", "Increased"] + ["6.6%"] + ["."] * (len(shares) - 1),
                ["9", self.JOBS, "2", "Decreased"] + ["2.5%"] + ["."] * (len(shares) - 1)]
        first = (date(2026, 1, 4) - date(1899, 12, 30)).days  # Excel's day number
        dates = [["Sample Year", "Cycle", "Panel", "Smpdt", "Collection Start", "Col End"]] + [
            ["", "1", "1", s, str(first + 14 * i - 13), str(first + 14 * i)] for i, s in enumerate(surveys)]
        return xlsx({"Response Estimates": rows, "Collection and Reference Dates": dates})

    def page(self, shares, today=None):
        last = date(2026, 1, 4) + timedelta(days=14 * (len(shares) - 1))
        with mock.patch.object(b, "_download", return_value=self.book(shares)), \
                mock.patch.object(b, "TODAY", today or last + timedelta(days=14)):
            return b.block_adoption()

    def test_reads_the_right_question_and_dates(self):
        with mock.patch.object(b, "_download", return_value=self.book([20.0, 21.0, 22.5])):
            answers, ends = b.btos()
        question, use = b.btos_series(answers, ends, b.BTOS_USE)
        self.assertEqual(question, self.USE)
        self.assertEqual(use, [("2026-01-04", 20.0), ("2026-01-18", 21.0), ("2026-02-01", 22.5)])
        self.assertEqual(b.btos_series(answers, ends, b.BTOS_NEXT)[1][-1], ("2026-02-01", 25.5))

    def test_rising_use_is_no_warning(self):
        page = self.page([18.0 + i * 0.5 for i in range(12)])
        self.assertIn("no warning today", page)
        self.assertIn("2.5% of businesses said AI had cut their headcount", page)

    def test_flat_use_warns(self):
        self.assertIn("a warning today", self.page([18.0, 19.0, 20.0] + [21.0] * 9))

    def test_old_or_short_series_is_checked_by_hand(self):
        self.assertIn("enough surveys yet", self.page([18.0, 19.0, 20.0]))
        page = self.page([18.0 + i * 0.5 for i in range(12)], today=date(2027, 1, 1))
        self.assertIn("which is unusually old", page)

    def test_web_page_instead_of_a_spreadsheet(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(b, "LAST_GOOD", tmp), \
                mock.patch.object(b, "_download", return_value=b"<html><title>Access Denied</title></html>"):
            with self.assertRaisesRegex(RuntimeError, "sent a web page instead of data .Access Denied."):
                b.btos()  # nothing saved to fall back on


class SharePrices(unittest.TestCase):
    """The table. The warnings under it are tested in WeakBorrowers, Landlords and HardwareShares."""
    DAYS = [(date(2026, 12, 14) - timedelta(days=n)).isoformat() for n in range(80)][::-1]

    def build(self, ends={}, down=(), short=()):
        def closes(ticker):
            if ticker in down:
                raise RuntimeError("down")
            days = self.DAYS[:-1] if ticker in short else self.DAYS
            return [(d, 100.0 if i < 60 else ends.get(ticker, 95.0)) for i, d in enumerate(days)]
        with mock.patch.object(b, "yahoo_closes", closes), mock.patch.object(b, "STATUS", []) as status, \
                mock.patch.object(b, "SECTION", [("Share prices", "share-prices")]), mock.patch.object(b, "WARNINGS", []), \
                mock.patch.object(b, "TODAY", date(2026, 12, 16)), mock.patch("sys.stderr", io.StringIO()):
            page = b.page_version(b.block_share_prices())
        return page, [s[2] for s in status]

    def names(self, page):
        return re.findall(r"<tr><td>(.*?)</td>", page)

    def test_the_furthest_below_its_high_comes_first(self):
        page, _ = self.build({"AMZN": 40.0, "SPCX": 70.0, "QQQ": 110.0}, down=("IREN",))
        names = self.names(page)
        self.assertEqual(names[:2] + names[-2:], ["Amazon (AMZN)", "SpaceX (SPCX)", "Nasdaq-100 (QQQ)", "IREN"])
        self.assertEqual((len(names), len(set(names))), (27, 27))

    def test_shares_that_are_only_shown_change_no_warning(self):
        shown = [t for t, _ in b.OTHER_SHARES]
        calm = self.build()[1]
        self.assertEqual(calm, [False] * 4)
        self.assertEqual(self.build(down=shown)[1], calm)
        self.assertEqual(self.build({t: 1.0 for t in shown})[1], calm)

    def test_the_indebted_companies_only_need_the_same_day_as_each_other(self):
        compared = [t for t, _ in b.WEAK_BORROWERS + b.LANDLORDS] + ["QQQ"]
        self.assertEqual(self.build(short=compared)[1], [False] * 4)  # a day behind the others, together
        self.assertEqual(self.build(short=("QQQ",))[1], [None, None, False, False])

    def test_a_short_history_is_pointed_out(self):
        self.assertIn("The 52-week high only goes back to September 2026 for SpaceX and September 2026 for Anthropic, when "
                      "trading began.", self.build()[0])

    def test_falls_are_red_and_rises_are_green(self):
        def rgb(v):
            return [int(b.move_cell(v)[1][-7 + i:][:2], 16) for i in (0, 2, 4)]
        for a, z in ((-1, -20), (-20, -70)):
            self.assertGreater(rgb(a)[1], rgb(z)[1])  # the bigger fall is the darker red
            self.assertGreater(rgb(-a)[0], rgb(-z)[0])
        self.assertGreater(rgb(-5)[0], rgb(-5)[1])
        self.assertGreater(rgb(5)[1], rgb(5)[0])
        self.assertEqual(rgb(-80), rgb(-99))
        self.assertEqual((b.move_cell(None), b.move_cell(0.04)), ("n/a", "+0.0%"))

    def test_a_shaded_cell_is_still_a_number_and_plain_in_markdown(self):
        table = b.table(["Company", "1 month"], [["Nvidia", b.move_cell(-25.6)], ["AMD", b.move_cell(3)]])
        self.assertIn('data-n="2"', table)
        self.assertIn("| Nvidia | -25.6% |\n| AMD | +3.0% |", b.markdown(table))


class HardwareShares(unittest.TestCase):
    def build(self, anthropic=(97, 80, 120), fall=10, down=(), late=()):
        days = [(date(2026, 12, 14) - timedelta(days=n)).isoformat() for n in range(70)][::-1]

        def closes(ticker):
            if ticker in down:
                raise RuntimeError("down")
            if ticker == "ANT":
                return list(zip(days[-len(anthropic):], anthropic))
            ends = [(date.fromisoformat(d) - timedelta(days=30)).isoformat() for d in days] if ticker in late else days
            return [(d, 100.0 if i < 69 else 100.0 - fall) for i, d in enumerate(ends)]
        with mock.patch.object(b, "yahoo_closes", closes), mock.patch.object(b, "STATUS", []) as status, \
                mock.patch.object(b, "SECTION", [("Shares", "shares")]), mock.patch.object(b, "WARNINGS", []), \
                mock.patch("sys.stderr", io.StringIO()):
            page = b.page_version(b.block_share_prices())
        return page, [s[2] for s in status][2:]

    def test_past_closes_below_the_ipo_price_are_counted(self):
        with mock.patch.object(b, "page_version", b.llms_version):
            self.assertIn("closed below its IPO price on 1 day, most recently Dec 13, 2026.", self.build()[0])

    def test_a_calm_month(self):
        page, crossed = self.build()
        self.assertEqual(crossed, [False, False])
        self.assertIn("<td>Anthropic (ANT)</td><td>$120.00</td><td>+0.0%</td><td>n/a</td><td>n/a</td>", page)
        self.assertIn("Anthropic closed at $120.00 on Dec 14, 2026, 44.6% above its IPO price of $83.", page)
        self.assertIn("the 11 hardware makers fell 10.0% on average, and 11 of them fell.", page)
        self.assertIn("<td>Samsung</td><td>₩90</td>", page)
        self.assertIn("<td>Kioxia</td><td>¥90</td>", page)

    def test_the_two_warnings(self):
        page, crossed = self.build(anthropic=(97, 82), fall=21)
        self.assertEqual(crossed, [True, True])
        self.assertIn("1.2% below its IPO price", page)

    def test_a_missing_or_old_price_needs_checking(self):
        page, crossed = self.build(down=("MU",), late=("285A.T",))
        self.assertEqual(crossed, [False, None])
        self.assertIn("There's no one-month change today for Micron and Kioxia.", page)
        self.assertIn("from the close of 2026-11-14", page)
        self.assertEqual(self.build(down=("ANT",))[1], [None, False])

    def test_a_blank_latest_close_comes_from_the_price_at_the_close(self):
        def closes(hour, minute=0, day=15, ticker="MSFT", offset=-5, last=None):
            stamps = [int(datetime(2026, 12, d, 14, 30, tzinfo=timezone.utc).timestamp()) for d in (14, 15)]
            at = datetime(2026, 12, day, hour, minute, tzinfo=timezone(timedelta(hours=offset)))
            data = {"chart": {"result": [{
                "timestamp": stamps, "indicators": {"quote": [{"close": [428.19, last]}]},
                "meta": {"regularMarketPrice": 422.28, "regularMarketTime": int(at.timestamp()), "gmtoffset": offset * 3600}}]}}
            with mock.patch.object(b, "fetch_json", return_value=data), mock.patch.object(b, "TODAY", date(2026, 12, 16)):
                return b.yahoo_closes(ticker)
        before, filled = [("2026-12-14", 428.19)], [("2026-12-14", 428.19), ("2026-12-15", 422.28)]
        self.assertEqual(closes(16), filled)
        self.assertEqual(closes(15, 30, ticker="005930.KS", offset=9), filled)
        self.assertEqual(closes(15, 59), before)      # still trading when the response was saved
        self.assertEqual(closes(16, day=14), before)  # a price from the day before
        self.assertEqual(closes(16, last=422.5)[-1], ("2026-12-15", 422.5))  # the daily list comes first

    def test_asian_closes_count_once_their_markets_shut(self):
        stamps = [int(datetime(2026, 12, d, tzinfo=timezone.utc).timestamp()) for d in (15, 16)]
        data = {"chart": {"result": [{"timestamp": stamps, "indicators": {"quote": [{"close": [1.0, 2.0]}]}}]}}
        with mock.patch.object(b, "fetch_json", return_value=data), mock.patch.object(b, "TODAY", date(2026, 12, 16)):
            for hour, ticker, n in ((3, "285A.T", 1), (15, "285A.T", 2), (15, "MU", 1), (22, "MU", 2)):
                with mock.patch.object(b, "NOW", datetime(2026, 12, 16, hour, tzinfo=timezone.utc)):
                    self.assertEqual(len(b.yahoo_closes(ticker)), n, (hour, ticker))


class AiByCountry(unittest.TestCase):
    HEADER = b"Economy,H1 2025 AI Diffusion,H2 2025 AI Diffusion,Q1 2026 AI Diffusion,Q2 2026 AI Diffusion\r\n"
    OECD = ("REF_AREA,Reference area,TIME_PERIOD,OBS_VALUE,OBS_STATUS\nKOR,Korea,2024,32.9,A\nKOR,Korea,2022,28.0,B\n"
            "USA,United States,2021,5.7,B\nFRA,France,2026,,A\nFRA,France,2025,18.2,A\nDNK,Denmark,2025,42.0,A\n"
            "OECD,OECD,2025,50.0,B\n").encode()

    def build(self, oecd=OECD, today=date(2026, 12, 16), files=("AI_Diffusion_Q12026.csv", "AI_Diffusion_Q22026_Update.csv", "US")):
        rows = (b"South Korea,25.90%,30.70%,37.10%,40.6%\r\nUnited States,26.30%,28.30%,31.30%,33.0%\r\n"
                b"T\x9frkiye,13.40%,14.60%,17.40%,17.0%\r\nMali,8.70%,9.30%,10.10%,90.4%\r\nTogo,8.70%,9.30%,10.10%,90.4%\r\n")
        rows += b"".join(b"Place %d,1%%,1%%,1%%,%d.5%%\r\n" % (n, n % 9 + 1) for n in range(100))
        self.asked = []

        def fetch(url, *args, check=None, **kw):
            self.asked.append(url)
            body = (json.dumps([{"name": f} for f in files]).encode() if url == b.AI_USERS_LIST
                    else oecd if url == b.OECD_AI_URL else self.HEADER + rows)
            if isinstance(body, Exception):
                raise body
            if check:
                check(url, body)
            return body
        with mock.patch.object(b, "fetch", fetch), mock.patch.object(b, "TODAY", today), \
                mock.patch.object(b, "WARNINGS", []) as self.warnings, mock.patch("sys.stderr", io.StringIO()):
            return b.block_ai_countries()

    def test_the_page_compares_countries_in_the_newest_file(self):
        page = b.page_version(self.build())
        self.assertTrue(self.asked[1].endswith("/AI_Diffusion_Q22026_Update.csv"))
        self.assertIn("<td>3</td><td>South Korea</td><td>40.6%</td><td>+14.7 points</td>", page)
        self.assertIn("rose in 2 of the 3 countries with their own estimate", page)
        self.assertIn("in 2025 ran from 18.2% in France to 42.0% in Denmark. South Korea's was 32.9% in 2024.", page)
        self.assertIn("rose the most in South Korea, by 14.7 points", page)  # not Mali, which shares its figures
        self.assertNotIn("Mali", page)
        self.assertEqual(self.warnings, [])

    def test_llms_txt_lists_every_country(self):
        text = b.markdown(b.llms_version(self.build()))
        self.assertIn("| Türkiye | 13.4 | 14.6 | 17.4 | 17.0 |", text)
        self.assertIn("| Mali † | 8.7 |", text)
        self.assertIn("| Korea |  | 28.0 \\* | 32.9 |  |", text)

    def test_the_oecd_failing_leaves_the_people(self):
        page = b.page_version(self.build(RuntimeError("down")))
        self.assertIn("<td>40.6%</td>", page)
        self.assertIn("The OECD's figures for businesses couldn't be read today.", page)
        self.assertIn("OECD", self.warnings[0])

    def test_a_report_that_may_count_more_tools_says_so(self):
        self.HEADER = self.HEADER.replace(b"Q2 2026", b"Q3 2026")
        page = b.page_version(self.build(files=("AI_Diffusion_Q22026_Update.csv", "AI_Diffusion_2026Q3.csv")))
        self.assertTrue(self.asked[1].endswith("/AI_Diffusion_2026Q3.csv"))
        self.assertIn("People using AI, Q3 2026", page)
        self.assertIn("newer figures may not compare with older ones", page)
        self.assertNotIn("Chinese", page)
        self.assertIn("may count more AI tools", self.warnings[0])

    def test_old_figures_are_called_old(self):
        self.assertIn("which is unusually old", self.build(today=date(2027, 6, 1)))
        self.assertEqual(len(self.warnings), 1)

    def test_periods(self):
        self.assertEqual(b.period_end("AI_Diffusion_Q22026_Update.csv"), ("2026-06-30", "Q2 2026"))
        self.assertEqual(b.period_end("H2 2025 AI Diffusion"), ("2025-12-31", "H2 2025"))
        self.assertEqual(b.period_end("AI_2026Q3.csv"), ("2026-09-30", "Q3 2026"))
        self.assertIsNone(b.period_end("Economy"))


class HardDrives(unittest.TestCase):
    ENDS = ["2025-06-27", "2025-10-03", "2026-01-02", "2026-04-03", "2026-07-03", "2026-10-02"]

    def page(self, seagate, wd=(40, 42, 44, 46, 48, 50), ends=ENDS):
        margins = {1137789: seagate, 106040: wd}

        def concept(cik, name):
            if margins[cik] is None:
                raise RuntimeError("SEC 503")
            if name == "InventoryNet":
                return [{"end": e, "val": 1.5e9, "filed": e} for e in ends]
            value = lambda m: 4e9 if name == b.HDD_REVENUE else 4e9 * (1 - m / 100)
            return [{"start": (date.fromisoformat(e) - timedelta(days=90)).isoformat(), "end": e, "val": value(m), "filed": e}
                    for e, m in zip(ends, margins[cik])]
        with mock.patch.object(b, "sec_concept", concept), mock.patch.object(b, "TODAY", date(2026, 12, 16)), \
                mock.patch.object(b, "STATUS", []), mock.patch.object(b, "SECTION", [("Drives", "drives")]), \
                mock.patch.object(b, "WARNINGS", []):
            return b.page_version(b.block_hard_drives()), b.STATUS[-1][2]

    def test_rising_margins_are_fine(self):
        page, crossed = self.page((35, 37, 39, 41, 43, 45))
        self.assertIs(crossed, False)
        self.assertIn("Gross margin was 45.0% at Seagate and 50.0% at Western Digital. Both are higher than in any of the four "
                      "quarters before.", page)

    def test_a_margin_well_below_its_recent_best_is_a_warning(self):
        page, crossed = self.page((35, 37, 39, 41, 40, 39.4))
        self.assertIs(crossed, True)
        self.assertIn('<span class="bad">39.4%</span>', page)
        self.assertIn("Seagate's is 1.6 points below its best of the four quarters before.", page)
        self.assertIs(self.page((35, 37, 39, 41, 40, 39.6))[1], False)  # 1.4 points

    def test_a_maker_that_cannot_be_read_leaves_the_other(self):
        page, crossed = self.page((35, 37, 39, 41, 43, 45), None)
        self.assertIsNone(crossed)
        self.assertIn("Western Digital couldn't be read today.", page)
        self.assertIs(self.page((35, 37, 39, 41, 40, 30), None)[1], True)

    def test_a_missing_quarter_needs_checking(self):
        self.assertIsNone(self.page((35, 37, 41, 43, 45), (40, 42, 46, 48, 50), self.ENDS[:2] + self.ENDS[3:])[1])

    def test_the_history_counts_the_quarters_past_the_line(self):
        quarters = {e: (4e9, m, None) for e, m in zip(self.ENDS, (35, 37, 39, 41, 38, 42))}
        self.assertEqual(b.margin_history("Seagate", quarters), " Seagate was past the line in 1 of the 2 quarters from July 2026 "
                         "to October 2026, most recently in July 2026.")

    def test_western_digital_starts_after_the_split(self):
        ends = ["2024-12-27", "2025-03-28"]
        facts = lambda cik, name: [{"start": (date.fromisoformat(e) - timedelta(days=90)).isoformat(), "end": e, "val": 1e9,
                                    "filed": e} for e in ends]
        with mock.patch.object(b, "sec_concept", facts):
            self.assertEqual(list(b.drive_maker(*b.HDD_MAKERS[1][1:])), ["2025-03-28"])


class Payback(unittest.TestCase):
    """Capex of $10B a quarter needs 40 x 2/7 = $11.4B of new revenue a year."""

    def page(self, revenue_step, missing=None):
        def concept(cik, name):
            if cik == missing:
                raise RuntimeError("SEC 503")
            return quarters(val=lambda i: 10e9)
        def other(cik, name):
            if name == b.REVENUE_CONCEPTS[0]:
                return quarters(val=lambda i: 50e9 + i * revenue_step)
            return quarters(val=lambda i: 2e9 + i * 1e9) if name == "Depreciation" else []
        with mock.patch.object(b, "sec_concept", side_effect=concept), \
                mock.patch.object(b, "sec_concept_or_empty", side_effect=other), \
                mock.patch.object(b, "TODAY", date(2026, 5, 1)):
            return b.block_payback()

    def test_enough_new_revenue_is_no_warning(self):
        page = self.page(1e9)  # each quarter $1B above the last: $16B more over four quarters
        self.assertIn("no warning today", page)
        self.assertIn("<td>11.4</td><td>16.0</td><td>1.40</td>", page)
        self.assertIn("All 5 together added $80B against $57B needed", page)

    def test_too_little_new_revenue_warns(self):
        page = self.page(0.5e9)  # $8B more
        self.assertIn("a warning today", page)
        self.assertIn('<span class="bad">0.70</span>', page)
        self.assertIn("MSFT, GOOGL, AMZN, META and ORCL added less revenue than their spending calls for", page)

    def test_one_company_down_is_checked_by_hand(self):
        page = self.page(1e9, missing=1652044)
        self.assertIn("checking by hand today", page)
        self.assertIn("not available today (SEC 503)", page)
        self.assertIn("All 4", page)

    def test_newest_tag_wins(self):
        old, new = quarters(n=4), quarters(n=8)
        with mock.patch.object(b, "sec_concept_or_empty", side_effect=lambda cik, c: new if c == "Revenues" else old):
            self.assertEqual(len(b.newest_flows(1, b.REVENUE_CONCEPTS)), 8)


class NvidiaFinancing(unittest.TestCase):
    def page(self, gains):
        ends = quarter_ends(8)
        stakes = [{"end": e, "val": (i + 1) * 5e9, "filed": "2026-08-01"} for i, e in enumerate(ends)]
        flows = quarters(n=len(gains), start=date(2024, 7, 1), val=lambda i: gains[i])
        def other(cik, name):
            if name == "GainLossOnInvestments":
                return flows
            return stakes if name.startswith("EquitySecuritiesWithout") else []
        with mock.patch.object(b, "sec_concept_or_empty", side_effect=other), \
                mock.patch.object(b, "sec_concept", return_value=quarters(val=lambda i: 50e9)), \
                mock.patch.object(b, "TODAY", date(2026, 8, 1)):
            return b.block_nvidia_financing()

    def test_gain_is_no_warning(self):
        page = self.page([1e9] * 8)
        self.assertIn("no warning today", page)
        self.assertIn("$40.0B (2026-06-30)</td><td>$20.0B (2025-06-30)</td><td>×2.0", page)
        self.assertIn("not reported", page)  # the two figures with no facts

    def test_loss_warns(self):
        page = self.page([1e9] * 7 + [-2e9])
        self.assertIn("a warning today", page)
        self.assertIn("a loss of $2.0B on its investments in the quarter to Jun 30, 2026, after a gain of $1.0B the quarter before", page)

    def test_untagged_gains_are_checked_by_hand(self):
        self.assertIn("doesn't tag its investment gains and losses", self.page([]))


class Landlords(unittest.TestCase):
    def page(self, six, landlords):
        def closes(ticker, span="1y"):
            end = landlords if ticker in dict(b.LANDLORDS) else six if ticker in dict(b.WEAK_BORROWERS) else 99.0
            return [(str(date(2026, 1, 1) + timedelta(days=i)), 100.0 if i < 60 else end) for i in range(80)]
        with mock.patch.object(b, "yahoo_closes", side_effect=closes):
            return b.block_share_prices()

    def test_chip_owners_falling_alone_warns_on_both_lines(self):
        page = self.page(70.0, 101.0)
        self.assertEqual(page.count("a warning today"), 2)
        self.assertIn("the six fell 30.0% on average and the landlords rose 1.0%", page)

    def test_everything_falling_together_warns_only_against_the_market(self):
        page = self.page(70.0, 70.0)
        self.assertEqual(page.count("a warning today"), 1)
        self.assertEqual(page.count("no warning today"), 3)


class Glance(unittest.TestCase):
    def test_a_section_is_listed_under_its_worst_line(self):
        with mock.patch.object(b, "STATUS", [("Spreads", "spreads", False), ("Capex", "capex", False),
                                              ("Capex", "capex", True), ("Annuities", "annuities", None)]):
            page = b.glance()
        self.assertIn('There\'s a warning today</span> in these sections.</p><ul><li><a href="#capex">Capex</a></li></ul>', page)
        self.assertIn('checking by hand today.</p><ul><li><a href="#annuities">Annuities</a></li></ul>', page)
        self.assertIn('no warning today in these.</p><ul><li><a href="#spreads">Spreads</a></li></ul>', page)

    def test_the_menu_is_closed_and_counts_sections(self):
        two_lines = [("Capex", "capex", False), ("Capex", "capex", True), ("Spreads", "spreads", False),
                     ("Annuities", "annuities", None)]
        with mock.patch.object(b, "STATUS", two_lines):
            self.assertIn('<details class="glance"><summary data-state="warning">There\'s a warning today in 1 of the 3 '
                          "sections that test for one, and 1 more needs checking by hand.</summary>", b.glance())
        with mock.patch.object(b, "STATUS", two_lines[2:]):
            self.assertIn('<summary data-state="check">', b.glance())
        with mock.patch.object(b, "STATUS", []):
            self.assertEqual(b.glance(), "")

    def test_the_count_reads_well_for_any_number(self):
        self.assertEqual(b.warning_count(10, 2, 22), "There are warnings today in 10 of the 22 sections that test for "
                                                     "them, and 2 more need checking by hand.")
        self.assertEqual(b.warning_count(1, 0, 22), "There's a warning today in 1 of the 22 sections that test for one.")
        self.assertEqual(b.warning_count(0, 0, 22), "There are no warnings today in the 22 sections that test for them.")
        self.assertEqual(b.warning_count(0, 1, 22), "There are no warnings today in the 22 sections that test for them, "
                                                    "but 1 needs checking by hand.")

    def test_lines_are_recorded_under_the_section_being_built(self):
        with mock.patch.object(b, "STATUS", []), mock.patch.object(b, "SECTION", [("GPU rental prices", "gpu-rental-prices")]):
            b.line("Rule.", True, " Detail. ", "it fell")
            self.assertEqual(b.STATUS, [("GPU rental prices", "gpu-rental-prices", True, "Detail.", "it fell", 1)])
            self.assertIn("| GPU rental prices | **Warning** | Detail. | It fell. |", b.markdown(b.summary()))


class Looks(unittest.TestCase):
    """What makes the page readable at a glance: the state of each box, aligned numbers and chart labels."""

    def test_a_box_carries_its_state(self):
        with mock.patch.object(b, "SECTION", [None]):
            for crossed, state in ((True, "warning"), (None, "check"), (False, "fine")):
                self.assertIn(f'<div class="line" data-state="{state}">', b.line("Rule.", crossed))
                self.assertIn(f"[data-state={state}]::before", b.CSS)
        self.assertNotIn("data-state", b.no_line("No set level."))
        with mock.patch.object(b, "STATUS", [("Spreads", "spreads", False), ("Capex", "capex", True)]):
            self.assertLess(b.glance().index('data-state="warning"'), b.glance().index('data-state="fine"'))

    def test_a_worse_warning_is_redder(self):
        reds = [b.redness(times) for times in (0, 1, 1.25, 2, 2.5, 40)]
        self.assertEqual(reds, sorted(reds))
        self.assertEqual((reds[0], reds[1], reds[-1]), (0, 0.35, 1))
        self.assertEqual(b.redness(0.5), 0.35)  # one flagged story is half of two, and still a warning
        self.assertEqual((b.any_fall(0), b.any_fall(-10)), (1, 2))

    def test_a_section_is_as_red_as_its_worst_line(self):
        with mock.patch.object(b, "STATUS", []), mock.patch.object(b, "SECTION", [("Spreads", "spreads")]):
            lines = b.line("Rule.", False, times=9) + b.line("Rule.", True, times=2) + b.line("Rule.", True)
            self.assertEqual(b.section(lines), f'<div class="part" style="--bad:0.85"><h3 id="spreads">Spreads</h3>{lines}</div>')
            b.SECTION[0] = ("Capex", "capex")
            self.assertTrue(b.section(b.line("Rule.", False, times=9)).startswith('<div class="part"><h3 id="capex">'))
            b.SECTION[0] = ("Annuities", "annuities")
            self.assertTrue(b.section(b.line("Rule.", None)).startswith('<div class="part"><h3'))
            self.assertEqual(b.rednesses(b.STATUS), {"spreads": 0.85, "capex": 0})  # annuities can't be judged
            b.SECTION[0] = ("Swaps", "swaps")  # no warning line at all
            self.assertEqual(b.section("x"), '<div class="part"><h3 id="swaps">Swaps</h3>x</div>')
            self.assertEqual(b.markdown(b.section("<p>x</p>")), "### Swaps\n\nx\n")

    def test_columns_of_numbers_are_found(self):
        rows = [["1", "46bp", "AAA", "4 below", "$2.78", "+34.3%", "2026-09-30", "n/a"],
                ["2", '<span class="bad">1,217bp</span>', "B+", "5 below", "₩1,176,000", "too few sellers", "2026-10-02", "n/a"],
                ["3", '<span class="error">not available today (SEC 503)</span>', "BB", "none", "n/a", "-2%", "n/a", "n/a"]]
        self.assertEqual(b.number_columns(rows), [2, 5, 6])
        self.assertEqual(b.number_columns([]), [])
        self.assertIn('<table data-n="2"><tr><th>', b.table(["A", "B"], [["x", "×7.5"], ["y", "+14.7 points"]]))

    def test_dates_in_tables_stay_on_one_line_on_the_page_only(self):
        html = b.table(["A", "B"], [["GOOGL", "$802B (2026-09-30)"]])
        self.assertIn('<td>$802B (<span class="date">2026-09-30</span>)</td>', b.page_version(html))
        self.assertIn("<td>$802B (2026-09-30)</td>", b.llms_version(html))

    def test_labels_at_the_ends_of_lines_never_overlap(self):
        self.assertEqual(b.spread_out([50, 20, 100], 16, 200), [50, 20, 100])
        self.assertEqual(b.spread_out([50, 48, 51], 16, 200), [64, 48, 80])
        self.assertEqual(b.spread_out([198, 199], 16, 200), [184, 200])  # pushed up from the bottom edge

    def swap_chart(self, closes, top=(0.8, 0.2), chance=0.2):
        month = b.cds_signal.Month(date(2026, 11, 1), chance, None, None, 9, False, 9, None, None, None)
        month = month._replace(mid=date(2026, 11, 28), last=date(2026, 11, 30), lo=chance, hi=chance)
        return b.cds_signal.svg_chart("CRWV", [month], closes, date(2026, 1, 1), date(2026, 12, 1), top)

    def test_a_credit_default_swap_chart_has_prices_on_the_left_and_chances_on_the_right(self):
        svg = self.swap_chart([(date(2026, 3, 1), 100.0), (date(2026, 11, 30), 25.0)])
        ticks = re.findall(r'<text x="([\d.]+)" y="([\d.]+)" text-anchor="end" fill="#\w+">([^<]+)</text>', svg)
        right = {text: float(y) for x, y, text in ticks if x == "960"}
        left = {text: float(y) for x, y, text in ticks if float(x) < 46}
        self.assertEqual(list(right), [f"{n}%" for n in range(0, 81, 10)])
        self.assertEqual(list(left), ["$0", "$20", "$40", "$60", "$80", "$100"])
        self.assertEqual(right["0%"], left["$0"])  # both start at zero
        self.assertGreater(left["$100"], right["80%"])  # the highest price fits under the top

    def test_the_latest_price_and_chance_are_written_apart(self):
        svg = self.swap_chart([(date(2026, 3, 1), 100.0), (date(2026, 11, 30), 26.0)], chance=0.2)  # nearly the same height
        ys = {text: float(y) for y, text in re.findall(r'y="([\d.]+)" font-weight="700" [^>]*stroke[^>]*>([^<]+)</text>', svg)}
        self.assertEqual(set(ys), {"$26.00", "20%"})
        self.assertGreaterEqual(abs(ys["$26.00"] - ys["20%"]), 15.9)

    def test_a_credit_default_swap_chart_without_share_prices_has_no_price_axis(self):
        svg = self.swap_chart([])
        self.assertNotIn("$", svg)
        self.assertNotIn("Share price", svg)
        self.assertNotIn("stock price", svg)
        self.assertIn("80%", svg)

    def test_every_bar_fits_its_chart(self):
        chart = b.column_chart(["2026-06-30", "2026-09-30"], [("Spending", b.SERIES[0], [10, 40]), ("Cash", b.SERIES[1], [60, -30])],
                               b.money_b, tip=b.money_tip)
        ys = [float(y) for path in re.findall(r'<path d="([^"]+)"', chart) for y in re.findall(r"[V,](-?[\d.]+)", path)]
        self.assertTrue(ys and all(0 <= y <= 210 for y in ys))
        self.assertIn('font-weight="700">40</text>', chart)  # the latest quarter is labeled
        self.assertIn('font-weight="700">−30</text>', chart)


class HowBad(unittest.TestCase):
    """How many times its limit each warning says it has reached, which sets the red of its section. A
    wrong scale would still look like a shade of red, so it is only caught here."""

    def times(self, build, *args, **kwargs):
        seen, real = [], b.line

        def line(rule, crossed, detail="", test="", times=1):
            if crossed:
                seen.append(round(times, 2))
            return real(rule, crossed, detail, test, times)
        with mock.patch.object(b, "line", line):
            build(*args, **kwargs)
        return seen

    def test_each_signal_is_measured_against_its_own_limit(self):
        self.assertEqual(self.times(SpotPrices().page, [3.0] * 17 + [2.0] * 13), [1.67])  # a fall of 33%, limit 20%
        self.assertEqual(self.times(Buildout().page, [40.0] * 20 + [45.0, 50.0, 47.0]), [1.2])  # 0.3 points, limit 0.25
        self.assertEqual(self.times(HardDrives().page, (35, 37, 39, 41, 40, 38)), [2.0])  # 3 points, limit 1.5
        self.assertEqual(self.times(Landlords().page, 70.0, 101.0), [1.5, 1.5])  # a fall of 30%, limit 20%
        self.assertEqual(self.times(HardwareShares().build, anthropic=(97, 74.7), fall=30), [2.0, 1.5])  # 10% below the IPO price
        self.assertEqual(self.times(lambda: b.receivables_line(*Receivables().series(60e9))), [1.32])  # 60.7 days after 46.0

    def test_on_demand_gpu_prices_have_their_own_limit(self):
        with mock.patch.object(b, "gpu_weekly", side_effect=lambda slug, billing="ON_DEMAND", months="":
                               gpu_weeks([3.0] * 17 + [2.4] * 13) if billing == "ON_DEMAND" else []):
            self.assertEqual(self.times(b.block_gpu_prices), [2.0])  # a fall of 20%, limit 10%

    def test_where_any_fall_is_a_warning_its_size_counts(self):
        self.assertEqual(self.times(Adoption().page, [18.0, 19.0, 20.0] + [21.0] * 9), [1.0])  # flat
        self.assertEqual(self.times(Adoption().page, [20.0] * 9 + [18.0] * 3), [2.0])  # 10% lower
        self.assertEqual(self.times(NvidiaFinancing().page, [1e9] * 7 + [-2e9]), [1.5])  # 5% of $40B of stakes


class TwoVersions(unittest.TestCase):
    """Each block writes the page and llms.txt at once, marking what belongs to only one of them."""

    def test_each_version_has_its_own_parts_and_the_shared_ones(self):
        html = "<p>Both.</p>" + b.for_page("<p>Page.</p>\n<p>Two.</p>") + b.for_llms("<p>Long.</p>") + b.for_page("<p>End.</p>")
        self.assertEqual(b.page_version(html), "<p>Both.</p><p>Page.</p>\n<p>Two.</p><p>End.</p>")
        self.assertEqual(b.llms_version(html), "<p>Both.</p><p>Long.</p>")

    def test_the_marks_cannot_be_nested(self):
        self.assertRaises(ValueError, b.for_llms, "a" + b.for_page("b"))
        self.assertEqual(b.for_page(""), "")

    def test_the_background_stays_off_the_page(self):
        with mock.patch.object(b, "SECTION", [None]):
            html = b.line("Any fall is bad.", False, "It rose.", "it fell") + b.background("Why.", b.table(["A"], [["1"]]), "")
        page = b.page_version(html)
        self.assertEqual(page, '<div class="line" data-state="fine"><p>There\'s no warning today. It rose.</p><p>Any fall is bad.</p></div>')
        self.assertIn("<p>Any fall is bad.</p></div><h4>Background and data</h4><p>Why.</p><table>", b.llms_version(html))

    def test_the_page_shows_the_newest_flagged_stories_and_folds_the_rest(self):
        story = lambda n, verdict: {"headlines": [{"date": "2026-12-14", "link": f"https://n.test/{n}", "title": f"T{n}", "when": None}],
                                    "verdict": verdict, "reason": "cut to B", "label": f"Event {n}", "new": False}
        stories = [story(n, "alert") for n in range(5)] + [story(9, "ok")]
        feeds = {"B": {"stories": stories, "error": None, "capped": False, "available": 6}}
        with mock.patch.object(b, "headlines", return_value=(feeds, "")):
            html, crossed, detail = b.feed_block("B")
        shown, folded = b.page_version(html).split("<details>", 1)
        self.assertEqual(shown.count("<li>"), b.VISIBLE_FLAGGED)
        self.assertIn('<a href="https://n.test/0">T0</a>, Dec 14. <span class="muted">Cut to B.</span>', shown)
        self.assertEqual(folded.count("<li>"), 6)
        self.assertNotIn("Event 0", shown + folded)
        self.assertEqual(b.llms_version(html).count("Event: Event"), 6)
        self.assertIs(crossed, True)

    def test_the_two_files_open_the_way_the_worker_expects(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = lambda name: os.path.join(tmp, name)
            with mock.patch.multiple(b, CACHED=False, HTTP_CACHE=tmp, FETCHED_AT=path("at"), OUT=path("page"), LLMS_OUT=path("llms"),
                                     SECTIONS=[("1. Credit", [("Spreads", lambda: b.line("Any rise.", True, "Up.", "it rose"))])],
                                     STATUS=[], SECTION=[None], WARNINGS=[], FALLBACKS=[], tidy_caches=mock.DEFAULT), \
                    mock.patch("sys.stdout", io.StringIO()):
                b.main()
            with open(path("page")) as f, open(path("llms")) as g:
                page, llms = f.read(), g.read()
        self.assertTrue(llms.startswith(f"# AI Bubble Watch\n\n{b.LLMS_NOTE} It was last updated"))  # a notice goes under the title
        self.assertIn("| Spreads | **Warning** | Up. | It rose. |", llms)
        self.assertIn("<meta name='generated' content='", page)
        self.assertIn("<body>", page)
        self.assertIn('<li><a href="#spreads">Spreads</a></li>', page)
        for text in (page.replace(b.LLMS_COMMENT, ""), llms):
            self.assertNotIn("<!--", text)

    def test_long_daily_series_are_thinned_to_weeks(self):
        days = [(date(2026, 1, 1) + timedelta(days=i)).isoformat() for i in range(200)]
        kept = b.thinned(days, days=30)
        self.assertEqual(kept[-30:], days[-30:])
        self.assertEqual(kept[:2], ["2026-01-04", "2026-01-11"])  # Sundays, the last day of each week


class NewFeed(unittest.TestCase):
    def test_reply_lines_for_every_feed_are_read(self):
        reply = {"choices": [{"finish_reason": "stop", "message": {"content":
                 "G1 NEW ALERT | Neocloud files for Chapter 11 | GPU cloud bankruptcy\nG2 SAME G1\nA1 NEW OK | Lease signed"}}],
                 "usage": {"total_tokens": 10}}
        with mock.patch.object(b, "check_model"), mock.patch.object(b, "deepseek", return_value=reply):
            new, same, tokens = b.classify([])
        self.assertEqual(new["G1"], ("ALERT", "Neocloud files for Chapter 11", "GPU cloud bankruptcy"))
        self.assertEqual(same, {"G2": "G1"})
        self.assertIn("A1", new)

    def test_every_feed_but_annuities_is_in_the_headlines_section(self):
        story = {"headlines": [{"date": "2026-11-13", "link": "https://example.com/a", "title": "t", "when": None}],
                 "verdict": "ok", "reason": "", "new": False}
        feeds = {f: {"stories": [story], "error": None, "capped": False, "available": 1} for f in b.FEEDS}
        with mock.patch.object(b, "headlines", return_value=(feeds, "")):
            page = b.block_news()
        self.assertIn('<h3 id="news-of-too-much-computing-power">News of too much computing power</h3>', page)
        self.assertNotIn("Annuity sales", page)


class LimraReleases(unittest.TestCase):
    SITEMAP = (b"<urlset><url><loc>https://www.limra.com/en/newsroom/news-releases/2026/q2-annuity-sales/</loc></url>"
               b"</urlset>")
    NEWSROOM = (b'<a href="/en/newsroom/news-releases/2026/q2-annuity-sales">Q2</a>'
                b'<a href="/en/newsroom/news-releases/2026/q3-annuity-sales-$126.3-billion">Q3</a>')

    def test_newsroom_page_adds_what_the_sitemap_lacks(self):
        pages = {b.LIMRA_SITEMAP: self.SITEMAP, b.LIMRA_NEWSROOM: self.NEWSROOM}
        with mock.patch.object(b, "fetch", side_effect=lambda url, **kw: pages[url]):
            urls, problem = b.limra_release_urls()
        self.assertIsNone(problem)
        self.assertIn("https://www.limra.com/en/newsroom/news-releases/2026/q3-annuity-sales-$126.3-billion", urls)

    def test_each_release_is_read_once_however_it_is_listed(self):
        pages = {b.LIMRA_SITEMAP: self.SITEMAP, b.LIMRA_NEWSROOM: self.NEWSROOM}
        read = []
        def release(url):
            read.append(url)
            return dict(released="2026-11-05", status="preliminary", quarters=[], definition_change=None)
        with mock.patch.object(b, "fetch", side_effect=lambda url, **kw: pages[url]), \
                mock.patch.object(b, "read_release", side_effect=release), \
                mock.patch.object(b, "load_json_store", return_value={}), mock.patch.object(b, "save_json_store"):
            b.limra_quarters()
        self.assertEqual(len(read), 2)  # Q2 once (listed with and without a final slash), and Q3

    def test_sitemap_alone_when_the_newsroom_page_is_down(self):
        def fetch(url, **kw):
            if url == b.LIMRA_NEWSROOM:
                raise RuntimeError("HTTP Error 503")
            return self.SITEMAP
        with mock.patch.object(b, "fetch", side_effect=fetch):
            urls, problem = b.limra_release_urls()
        self.assertEqual(len(urls), 1)
        self.assertIn("newsroom page couldn't be read today (HTTP Error 503)", problem)


class MarketImpliedRatings(unittest.TestCase):
    def test_grid_matches_the_articles_table(self):
        cases = {48: "A+", 85: "BBB+", 94: "BBB", 112: "BBB-", 129: "BBB-", 147: "BB+", 179: "BB", 266: "B+",
                 316: "B+", 1145: "CCC-", 10: "AAA"}
        for bp, rating in cases.items():
            self.assertEqual(b.NOTCHES[b.implied_notch(bp)], rating, bp)
        self.assertEqual(b.NOTCHES[b.implied_notch(134)], "BBB-")
        self.assertEqual(b.NOTCHES[b.implied_notch(135)], "BB+")

    def page(self, spreads, today=date(2026, 11, 20)):
        """spreads: {ticker: five-year spread in bp for November}, the rest of AGENCY_RATINGS without trades."""
        import math
        to_p = lambda bp: 1 - math.exp(-5 * b.cds_signal.hazard_from_spread(bp / 1e4))
        data = {t: ([b.cds_signal.Month(date(2026, 11, 1), to_p(bp), to_p(bp), to_p(bp), 10, False, 8,
                                        date(2026, 11, 10), date(2026, 11, 19), None)], {}, [])
                for t, bp in spreads.items()}
        with mock.patch.object(b, "cds_data", return_value=data), mock.patch.object(b, "TODAY", today), \
                mock.patch.object(b, "WARNINGS", []):
            return b.block_cds_ratings(), list(b.WARNINGS)

    def test_a_wide_gap_warns_and_names_the_fallen_angels(self):
        page, _ = self.page({"MSFT": 48, "META": 112, "ORCL": 316, "CRWV": 1145})
        self.assertIn("a warning today", page)
        self.assertIn("4 companies with recent trades average 4.8 notches below", page)
        self.assertIn("Oracle is rated investment grade but trades at BB or worse", page)
        self.assertIn("Alphabet, Amazon, Nvidia, AMD, Broadcom and SpaceX have no recent trades", page)

    def test_spreads_in_line_with_ratings_do_not(self):
        page, _ = self.page({"MSFT": 20, "ORCL": 120})
        self.assertIn("no warning today", page)
        self.assertIn("<td>none</td>", page)

    def test_a_name_just_past_the_line_is_not_listed(self):
        page, _ = self.page({"NVDA": 136, "ORCL": 316})
        self.assertIn(" Oracle is rated investment grade but trades at BB or worse.", page)
        self.assertNotIn("Nvidia is rated", page)

    def test_old_ratings_are_flagged(self):
        _, warnings = self.page({"MSFT": 48}, today=date(2027, 6, 1))
        self.assertTrue(any("update AGENCY_RATINGS" in w for w in warnings))


class OtherGuarantees(unittest.TestCase):
    def test_each_guarantor_gets_a_row(self):
        facts = {1652044: [{"end": "2025-06-30", "val": 2e9, "filed": "x"}, {"end": "2026-06-30", "val": 7.6e9, "filed": "x"}],
                 1730168: [{"end": "2026-08-02", "val": 29e9, "filed": "x"}]}
        with mock.patch.object(b, "sec_concept_or_empty", side_effect=lambda cik, c: facts[cik]):
            rows = b.other_guarantees()
        self.assertEqual([[r[0]] + r[2:] for r in rows],
                         [["Alphabet", "$7.6B (2026-06-30)", "$2.0B (2025-06-30)", "×3.8"],
                          ["Broadcom", "$29.0B (2026-08-02)", "n/a", "n/a"]])


if __name__ == "__main__":
    unittest.main()


class MarkdownPage(unittest.TestCase):
    """llms.txt is the finished page converted to Markdown, with each chart given as its values."""

    def md(self, body):
        return b.llms_text(f"<!doctype html>\n{b.LLMS_COMMENT}\n<html><head><title>bubble</title>"
                          f"<style>p{{margin:0}}</style></head><body>{body}</body></html>")

    def test_text_blocks(self):
        self.assertEqual(
            self.md('<h1>AI Bubble Watch</h1>\n<p class="muted">It draws on <a href="https://a.test/x">In the Gaps</a>'
                    ' and more.</p><h2>1. Credit</h2><h3 id="one">One &amp; two</h3><h4>Four</h4>'),
            "# AI Bubble Watch\n\nIt draws on [In the Gaps](https://a.test/x) and more.\n\n## 1. Credit\n\n"
            "### One & two\n\n#### Four\n")

    def test_a_warning_line_is_quoted_and_red_text_is_bold(self):
        with mock.patch.object(b, "SECTION", [None]):
            self.assertEqual(self.md(b.line("Any fall is bad.", True, "It fell 12%.", "it fell") + b.line("It may rise.", None)),
                             "> **There's a warning today.** It fell 12%.\n>\n> Any fall is bad.\n\n"
                             "> This needs checking by hand today.\n>\n> It may rise.\n")

    def test_tables(self):
        html = b.table(["Company", "Cash flow ($B)"], [["MSFT", b.billions(-5.9e9, True)], ["A|B", b.not_available("x")]])
        self.assertEqual(self.md(html), "| Company | Cash flow ($B) |\n|---|---|\n| MSFT | **-5.9** |\n"
                                        "| A\\|B | not available today (x) |\n")
        self.assertEqual(b.md_table(["A"], [["one\ntwo"]])[2], "| one two |")  # a cell never breaks its row

    def test_stories_keep_their_folded_reports(self):
        story = lambda n, more=(): {"headlines": [{"date": f"2026-12-0{i}", "link": f"https://n.test/{i}",
                                                   "title": f"Story {i} [Video]"} for i in (n, *more)],
                                    "verdict": "alert" if more else "ok", "reason": "A downgrade", "new": bool(more),
                                    "label": "Cut to B" if more else ""}
        html = ("<ul>" + b.story_item(story(1, (2, 3))) + b.story_item(story(4)) + "</ul>"
                "<details><summary>1 more story, 0 of them new today</summary><ul>" + b.story_item(story(5))
                + "</ul></details>")
        self.assertEqual(self.md(html), (
            "- **ALERT** **NEW** 2026-12-01 · [Story 1 \\[Video\\]](https://n.test/1)\n"
            "  A downgrade\n"
            "  Event: Cut to B\n"
            "  2 more reports, the latest on 2026-12-03\n"
            "  - 2026-12-02 · [Story 2 \\[Video\\]](https://n.test/2)\n"
            "  - 2026-12-03 · [Story 3 \\[Video\\]](https://n.test/3)\n"
            "- 2026-12-04 · [Story 4 \\[Video\\]](https://n.test/4)\n\n"
            "1 more story, 0 of them new today\n\n"
            "- 2026-12-05 · [Story 5 \\[Video\\]](https://n.test/5)\n"))

    def test_links_within_the_page_and_icon_links(self):
        with mock.patch.object(b, "STATUS", [("Bond spreads", "bond-spreads", True)]):
            glance = b.glance()
        self.assertEqual(self.md(glance + '<p>Last.</p>' + b.GITHUB_LINK),
                         "There's a warning today in 1 of the 1 sections that test for one.\n\n"
                         "**There's a warning today** in these sections.\n\n- Bond spreads\n\nLast.\n\n"
                         "[Source code on GitHub](https://github.com/barancimen/bubble)\n")
        self.assertEqual(self.md('<p><a href="#">No link</a> and <a href="https://a.test/b_(c) d">one</a></p>'),
                         "No link and [one](<https://a.test/b_(c)%20d>)\n")

    def test_formatting_characters_are_escaped(self):
        self.assertEqual(self.md("<p>2*3 [x] &lt;b&gt; ~5 _a_ CDS_VALIDATION.md `c`</p><p># not a heading</p>"
                                 "<p>1. not a list</p><p>- nor this</p>"),
                         "2\\*3 \\[x\\] \\<b> \\~5 \\_a\\_ CDS_VALIDATION.md \\`c\\`\n\n\\# not a heading\n\n"
                         "1\\. not a list\n\n\\- nor this\n")

    def test_a_column_chart_becomes_its_values(self):
        chart = b.column_chart(["2026-06-30", "2026-09-30"], [("Capital spending", b.SERIES[0], [10, 12.5]),
                                                              ("Free cash flow", b.SERIES[1], [3, -5.9])],
                               b.money_b, tip=b.money_tip, aria="MSFT's spending")
        self.assertIn("<title>Free cash flow, quarter ending 2026-09-30: −$5.9B</title>", chart)
        self.assertEqual(self.md(f'<div class="multiples"><div><h5>MSFT</h5>{chart}</div></div>'),
                         "##### MSFT\n\nChart: MSFT's spending\n\n"
                         "| Quarter ending | Capital spending | Free cash flow |\n|---|---|---|\n"
                         "| 2026-06-30 | $10.0B | $3.0B |\n| 2026-09-30 | $12.5B | -$5.9B |\n")

    def test_a_line_chart_is_given_once_with_gaps_left_empty(self):
        fmt = lambda v, tick=False: f"${v:.2f}"
        lines = [("H100", b.SERIES[0], [("2026-11-16", 2.1), ("2026-11-23", 2.15)]), ("B200", b.SERIES[1], [("2026-11-23", 5)])]
        html = (f'<div class="wide">{b.line_chart(lines, fmt, aria="Prices")}</div>'
                f'<div class="narrow">{b.line_chart(lines, fmt, w=380, aria="Prices")}</div><p>After.</p>')
        self.assertEqual(self.md(html), "Chart: Prices\n\n| Week of | H100 | B200 |\n|---|---|---|\n"
                                        "| 2026-11-16 | $2.10 |  |\n| 2026-11-23 | $2.15 | $5.00 |\n\nAfter.\n")
        quarters = b.line_chart([("Total", b.SERIES[0], [("2026-04-01", 4.5), ("2026-07-01", 4.6)])],
                                lambda v, tick=False: f"{v:.1f}%", when=b.quarter_name, head="Quarter", cell=b.quarter_name)
        self.assertIn("| Quarter | Total |\n|---|---|\n| Q2 2026 | 4.5% |\n| Q3 2026 | 4.6% |", self.md(quarters))

    def test_a_cds_chart_becomes_three_tables(self):
        M, day = b.cds_signal.Month, lambda m, d: date(2026, m, d)
        months = [M(day(10, 1), 0.577, 0.512, 0.594, 49, False, 12, day(10, 15), day(10, 30), None),
                  M(day(11, 1), 0.619, None, None, 38, False, 2, day(11, 12), day(11, 27), 0.075, True),
                  M(day(12, 1), 0.13, None, None, 3, True, 3, day(12, 2), day(12, 4), 0.03)]
        level = dict(date=day(10, 15), bp=1038.0, source="CNBC", url="https://c.test", note="close (ICE)",
                     out_of_sample=False)
        old = dict(level, date=date(2020, 1, 1))  # before the chart's window, so not drawn
        with mock.patch.object(b, "TODAY", day(12, 5)), mock.patch.object(b, "CDS_NAMES", [("CRWV", "CoreWeave")]), \
                mock.patch.object(b, "cds_data", return_value={"CRWV": (months, {}, [])}), \
                mock.patch.object(b, "reported_levels", return_value=({"CRWV": [old, level]}, None)), \
                mock.patch.object(b, "yahoo_closes", return_value=[("2026-12-03", 88.123), ("2026-12-04", 90.5)]):
            md = self.md(b.block_cds())
        self.assertIn("#### CoreWeave (CRWV)\n\nChart: CRWV: chance of default within five years by month", md)
        self.assertIn("Monthly estimate from trades\n\n"
                      "| Month | Chance of default in five years | 90% interval | Trades | Trading days | Note |\n"
                      "|---|---|---|---|---|---|\n"
                      "| Oct 2026 | 57.7% | 51.2% to 59.4% | 49 | 12 |  |\n"
                      "| Nov 2026 | 61.9% |  | 38 | 2 | The data don't show who paid the up-front payments, and this "
                      "reading fits the months around it better than the other one, 7.5%. There were only 2 trading "
                      "days, so treat this with caution. |\n"
                      "| Dec 1–4, 2026 | 13% if the buyers paid the up-front payments and 3% if the sellers did |  | 3 "
                      "| 3 | The data don't show who paid the up-front payments. |\n", md)
        self.assertIn("Levels reported in the news\n\n| Date | Reported by | Five-year spread | Chance of default in "
                      "five years | This page's estimate from trades in the days before | Note |\n|---|---|---|---|---|---|\n"
                      "| 2026-10-15 | CNBC | 1,038bp | 58% |  | close (ICE) |\n\n", md)
        self.assertIn("Share price at each day's close\n\n| Date | Close ($) |\n|---|---|\n"
                      "| 2026-12-03 | 88.12 |\n| 2026-12-04 | 90.50 |\n\n#### Latest estimates\n\n| Company | Latest month |", md)

    def test_a_page_that_cannot_be_converted_says_so(self):
        with mock.patch.object(b, "markdown", side_effect=ValueError("x")), mock.patch("sys.stderr", io.StringIO()):
            text = b.llms_text("<html></html>")
        self.assertIn("couldn't be built", text)
        self.assertTrue(text.startswith("# AI Bubble Watch\n"))

    def test_the_page_tells_bots_where_the_markdown_is(self):
        self.assertEqual(b.LLMS_COMMENT, "<!-- View the markdown version of this page with raw data at "
                                         "https://gestaltschaft.com/bubble/llms.txt -->")
        self.assertNotIn("--", b.LLMS_COMMENT[4:-3])  # a comment can't contain two hyphens in a row
