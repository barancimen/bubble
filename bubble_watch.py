#!/usr/bin/env python3
"""Daily AI-bubble watch.

Fetches raw signals from free public sources and writes two versions of one page
next to this script: dashboard.html, a short one for people, and llms.txt, a long one
in Markdown for language models, with the method, background and full data behind each
signal. Each signal has its own warning line; there is no overall score. The signals follow Ares's Fall 2026 "In the Gaps" newsletter and John
Hempton's 2026 interview on the Joe Walker Podcast (HEMPTON_URL below).

Run from cron once or twice a day, e.g. at 03:00 and 15:00 UTC; by 15:00 FRED has usually posted the day's spreads (the server's clock is UTC):
    0 3,15 * * * SEC_USER_AGENT="Your Name you@example.com" /usr/bin/python3 /root/bubble/bubble_watch.py

The SEC asks every client to identify itself with a name and contact email,
so set SEC_USER_AGENT. Headlines are classified by DeepSeek V4.1 Flash; the
API key is read from DEEPSEEK_API_KEY or .deepseek_api_key next to this
script. Standard library only; no installs needed.

    python3 bubble_watch.py --cached

rebuilds the page from the responses saved by the last full run, without any network or
DeepSeek calls: use it to check layout and wording changes in about a minute. It writes
dashboard-preview.html and llms-preview.txt, never the live files.
"""
import csv
import functools
import hashlib
import html
import io
import json
import math
import os
import re
import statistics as st
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser

sys.path.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "cds"))  # CDS code and data live in ./cds
import cds_signal  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "dashboard.html")
PREVIEW = os.path.join(HERE, "dashboard-preview.html")  # what a --cached run writes
LLMS_OUT = os.path.join(HERE, "llms.txt")  # the same page as Markdown, for language models
LLMS_PREVIEW = os.path.join(HERE, "llms-preview.txt")
PAGE_URL = "https://gestaltschaft.com/bubble"
LLMS_URL = "https://gestaltschaft.com/bubble/llms.txt"  # where site/src/worker.js serves llms.txt
SEC_UA = os.environ.get("SEC_USER_AGENT", "bubble-watch admin@example.com")
WEB_UA = "Mozilla/5.0 (X11; Linux x86_64)"
FRED_KEY_FILE = os.path.join(HERE, ".fred_api_key")
FRED_API_HOST = "api.stlouisfed.org"


def fred_api_key():
    """The key for FRED's API, from FRED_API_KEY or .fred_api_key next to this file, or "" when
    there is none or it can't be a key. Without one, FRED series are read from their table pages."""
    text = os.environ.get("FRED_API_KEY", "").strip()
    if not text:
        try:
            with open(FRED_KEY_FILE) as f:
                text = f.read().strip()
        except OSError:
            return ""
    if not re.fullmatch(r"[0-9a-z]{32}", text):  # the form FRED gives its keys
        if text:
            print("NOTE: the FRED API key isn't 32 lower-case letters and digits, so it isn't used", file=sys.stderr)
        return ""
    return text


FRED_API_KEY = fred_api_key()

# Warning lines. Edit these to taste.
BBB_WIDENING_BP = 30      # BBB spread this far above its 1-year low
HY_WIDENING_BP = 100      # High-yield spread this far above its 1-year low
GPU_DROP_13W_PCT = 10     # GPU on-demand median falls this much over 13 weeks
GPU_START = date(2026, 2, 2)  # the price series became automated here; earlier weeks are hand-entered
GPU_AVG_WEEKS = 4         # changes compare averages over this many weeks
GPU_SPOT_DROP_13W_PCT = 20   # GPU spot median falls this much over 13 weeks (spot swings more than on-demand)
GPU_SPOT_MIN_SELLERS = 5     # weeks with fewer spot sellers are too thin to compare
SEC_STALE_DAYS = 140      # a newest filed quarter older than this gets a warning
REVENUE_PER_CAPEX = 2 / 7    # Hempton: about $7 trillion of AI capex needs about $2 trillion of revenue a year
BUILDOUT_DROP_PTS = 0.25     # tech investment this many points of GDP below its high of the last two years
HDD_MARGIN_DROP_PTS = 1.5    # a hard drive maker's gross margin this many points below its best of the four quarters before
ADOPTION_BACK = 6            # surveys (about three months) over which business use of AI should still be rising

# John Hempton (Bronte Capital) on the Joe Walker Podcast: "Why Data Centres Will Change the World and
# Bankrupt Their Builders". The signals marked "Hempton" on the page come from this interview.
HEMPTON_URL = "https://www.youtube.com/watch?v=GY5YyPLfqp0"
# Groundbreaker's "Mark to Swap" (Nov 20, 2026), the source of the market-implied ratings below.
MARK_TO_SWAP_URL = "https://www.groundbrkr.com/p/mark-to-swap-how-the-market-is-mispricing"

ARES_URL = "https://www.ares.com/content/dam/aresmgmt/Documents/In-the-Gaps/Ares_InTheGaps_Newsletter_Fall-2026.pdf"
GROUNDBREAKER_URL = "https://www.groundbrkr.com/t/ai"

HYPERSCALERS = [  # ticker, SEC CIK, XBRL concept the company uses for capex
    ("MSFT", 789019, "PaymentsToAcquirePropertyPlantAndEquipment"),
    ("GOOGL", 1652044, "PaymentsToAcquirePropertyPlantAndEquipment"),
    ("AMZN", 1018724, "PaymentsToAcquireProductiveAssets"),
    ("META", 1326801, "PaymentsToAcquirePropertyPlantAndEquipment"),
    ("ORCL", 1341439, "PaymentsToAcquirePropertyPlantAndEquipment"),
]
BACKLOG = [("ORCL", 1341439), ("MSFT", 789019), ("GOOGL", 1652044), ("AVGO", 1730168), ("CRWV", 1769628)]
GUARANTORS = [("GOOGL", 1652044, "Alphabet"), ("AVGO", 1730168, "Broadcom")]  # tag their guarantees as Nvidia does
NVDA_CIK = 1045810
# Hard drive makers that file with the SEC, and the first quarter end to use. Western Digital's earlier
# figures mix in Sandisk, the flash memory business it split off in February 2025.
HDD_MAKERS = [("Seagate", 1137789, "2015"), ("Western Digital", 106040, "2025-03-28")]
HDD_REVENUE, HDD_COST = "RevenueFromContractWithCustomerExcludingAssessedTax", "CostOfGoodsAndServicesSold"
COMMITMENTS = [  # ticker, CIK, concept, what the company's filings say the tagged figure is
    ("GOOGL", 1652044, "LongTermPurchaseCommitmentAmount", "Purchase commitments, mostly long-term supply agreements"),
    ("META", 1326801, "UnrecordedUnconditionalPurchaseObligationBalanceSheetAmount",
     "Data center and network leases signed but not yet started"),
    ("ORCL", 1341439, "UnrecordedUnconditionalPurchaseObligationBalanceSheetAmount",
     "Purchase obligations for cloud components and power"),
    ("NVDA", 1045810, "UnrecordedUnconditionalPurchaseObligationBalanceSheetAmount",
     "Data center leases signed but not yet started, tagged once a year"),
]
# The share prices section, as Yahoo ticker and name. The first four lists have warning lines.
WEAK_BORROWERS = [("CRWV", "CoreWeave"), ("IREN", "IREN"), ("HUT", "Hut 8"), ("CIFR", "Cipher"), ("WULF", "TeraWulf"),
                  ("APLD", "Applied Digital")]
WEAK_BASKET_PCT, WEAK_EACH_PCT, QQQ_CALM_PCT = 20, 15, 5  # see block_share_prices
HARDWARE = [  # chips, then memory, then hard drives
    ("NVDA", "Nvidia"), ("AMD", "AMD"), ("AVGO", "Broadcom"), ("TSM", "TSMC"),
    ("005930.KS", "Samsung"), ("000660.KS", "SK hynix"), ("MU", "Micron"), ("SNDK", "Sandisk"), ("285A.T", "Kioxia"),
    ("WDC", "Western Digital"), ("STX", "Seagate"),
]
HARDWARE_DROP_PCT = 20    # average one-month fall in their shares
SHARES_MAX_LAG = 12     # days a share's latest close may trail the newest one: markets differ in their holidays
ANTHROPIC_IPO_PRICE = 83  # dollars, from the prospectus
ANTHROPIC_PROSPECTUS = "https://www.sec.gov/Archives/edgar/data/2130357/000162828026074944/anthropicpbc-424b4.htm"
LANDLORDS = [("DLR", "Digital Realty"), ("EQIX", "Equinix")]  # own the buildings and power, not the chips
OTHER_SHARES = [  # other listed companies that the page's sections cover: only shown, and in no warning line
    ("ORCL", "Oracle"), ("MSFT", "Microsoft"), ("GOOGL", "Alphabet"), ("AMZN", "Amazon"), ("META", "Meta"), ("SPCX", "SpaceX"),
]
NEW_LISTINGS = ["SPCX", "ANT"]  # listed in 2026, so their 52-week highs may cover less than a year
MOVE_FULL_PCT = 75  # a share price change this big gets the darkest red or green
CDS_NAMES = [("CRWV", "CoreWeave"), ("ORCL", "Oracle"), ("NVDA", "Nvidia")]  # charted, and looked for in the news

# Market-implied ratings, following Groundbreaker's "Mark to Swap": the median five-year CDS spread (bp)
# at each S&P notch, with the boundary between two notches at the geometric mean of their medians.
NOTCHES = ["AAA", "AA+", "AA", "AA-", "A+", "A", "A-", "BBB+", "BBB", "BBB-",
           "BB+", "BB", "BB-", "B+", "B", "B-", "CCC+", "CCC", "CCC-"]
NOTCH_MEDIANS = [20, 26, 34, 41, 49, 58, 68, 81, 95, 120, 151, 190, 237, 296, 370, 488, 644, 850, 980]
# Agency ratings of the companies behind the AI build, from the table in "Mark to Swap". Nothing updates
# these, so they are dated, and a warning appears once they are AGENCY_STALE_DAYS old.
AGENCY_RATINGS = {"MSFT": ("Microsoft", "AAA"), "GOOGL": ("Alphabet", "AA+"), "AMZN": ("Amazon", "AA"),
                  "META": ("Meta", "AA-"), "NVDA": ("Nvidia", "AA"), "AMD": ("AMD", "A"),
                  "AVGO": ("Broadcom", "A-"), "SPACEX": ("SpaceX", "BBB"), "ORCL": ("Oracle", "BBB-"),
                  "CRWV": ("CoreWeave", "B+")}
AGENCY_AS_OF = date(2026, 11, 19)
AGENCY_STALE_DAYS = 120
NOTCH_GAP_LINE = 4  # average notches below the agency ratings; Wall Street's broker-dealers were 4.6 in Feb 2007
GPU_MODELS = [("nvidia-h100", "H100"), ("nvidia-h200", "H200"), ("nvidia-b200", "B200"), ("nvidia-b300", "B300")]

# Headline classification. "deepseek-flash" is DeepSeek's unversioned name, so each run checks
# which model is behind it and pauses classification if it's no longer V4.1 Flash.
DEEPSEEK_MODEL = "deepseek-flash"
DEEPSEEK_MODEL_NAME = "DeepSeek-V4.1-Flash"
DEEPSEEK_KEY_FILE = os.path.join(HERE, ".deepseek_api_key")
DEEPSEEK_TIMEOUT = 600
MAX_HEADLINES = 750       # across all feeds; Google News returns at most 100 per search
VISIBLE_FLAGGED = 3       # flagged stories shown per feed; the full list is folded away
HEADLINE_STORE = os.path.join(HERE, "data", "headlines.json")
STORE_DAYS = 90           # forget headlines not seen for this long


# ---------- fetching ----------
# Every full run saves each response in HTTP_CACHE; --cached replays them instead of fetching.

CACHED = "--cached" in sys.argv[1:]
HTTP_CACHE = os.path.join(HERE, "data", "http_cache")
LAST_GOOD = os.path.join(HERE, "data", "last_good")  # the newest response that passed its checks, per URL
FETCHED_AT = os.path.join(HTTP_CACHE, "fetched_at")
SAVED = set()  # the files in HTTP_CACHE that this run wrote


def _run_clock():
    """(today, now in UTC) for this run: the real clock, or in a --cached run the moment the saved
    responses were fetched, so that dated searches and date windows match the data."""
    if CACHED:
        try:
            with open(FETCHED_AT) as f:
                t = datetime.strptime(f.read().strip()[:16], "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
            return t.date(), t
        except (OSError, ValueError):
            pass
    now = datetime.now(timezone.utc)
    return now.date(), now


TODAY, NOW = _run_clock()
WARNINGS = []  # problems worth a reader's attention, shown at the top of the page and logged
FALLBACKS = []  # notes on saved copies used in place of failed downloads, also shown in their section


def warn(text):
    WARNINGS.append(text)
    print(f"WARNING: {text}", file=sys.stderr)


def short_error(e):
    """An exception as one short line for the public page; the full text goes to the log."""
    text = re.sub(r"\b(sk|key|token|bearer)[-_ ][A-Za-z0-9_-]{8,}", "[redacted]", " ".join(str(e).split()), flags=re.I)
    text = text.replace(FRED_API_KEY, "[redacted]") if FRED_API_KEY else text
    return text[:160] + ("…" if len(text) > 160 else "")


def load_json_store(path):
    """A dict saved by an earlier run, or {} if there is none. A file that can't be read is set
    aside (renamed .corrupt-<time>) rather than silently replaced, and the run says so."""
    try:
        with open(path) as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
        raise ValueError("not a JSON object")
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        if CACHED:
            warn(f"{os.path.basename(path)} couldn't be read ({short_error(e)}), so this page is built without it")
        else:
            os.replace(path, f"{path}.corrupt-{NOW:%Y%m%d%H%M}")
            warn(f"{os.path.basename(path)} couldn't be read ({short_error(e)}); it was set aside and is being rebuilt")
        return {}


def save_json_store(path, data):
    """Writes a store atomically. A --cached run never writes: it only rebuilds the page."""
    if CACHED:
        return
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1)
    os.replace(tmp, path)


def _cache_path(url):
    return os.path.join(HTTP_CACHE, hashlib.sha256(url.encode()).hexdigest())


NEWS_PAUSE = 3          # seconds between Google News requests, which refuses quick bursts with HTTP 429
FRED_PAUSE = 1          # seconds between requests to FRED, as its robots.txt asks
PAUSES = {"news.google.com": NEWS_PAUSE, "fred.stlouisfed.org": FRED_PAUSE}
RATE_LIMIT_WAIT = 60    # seconds to wait after a 429 that doesn't say how long (Retry-After)
RATE_LIMIT_MAX = 300    # never wait longer than this, so a run can't hang
_last_request = {}      # time.monotonic() of the last request to each host in PAUSES


def retry_after(e):
    """Seconds a 429 response asks the client to wait before trying again."""
    value = (e.headers or {}).get("Retry-After") or ""
    try:
        wait = float(value)
    except ValueError:
        try:  # it can also be an HTTP date
            wait = (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError):
            wait = RATE_LIMIT_WAIT
    return min(max(wait, 1), RATE_LIMIT_MAX)


def _download(url, ua, tries):
    """The response from the network (saved for --cached runs), or in a --cached run the saved one.
    The FRED API's key is added to the address only as the request is sent. `url` never holds it,
    so neither do the saved copies, their notes, the log or the page."""
    if CACHED:
        try:
            with open(_cache_path(url), "rb") as f:
                return f.read()
        except OSError:
            raise RuntimeError(f"not saved by the last full run: {url}") from None
    host = urllib.parse.urlsplit(url).hostname
    key = FRED_API_KEY if host == FRED_API_HOST else ""
    req = urllib.request.Request(url + (f"&api_key={key}" if key else ""), headers={"User-Agent": ua} if ua else {})
    for attempt in range(tries):
        if host in PAUSES:
            time.sleep(max(0, _last_request.get(host, 0.0) + PAUSES[host] - time.monotonic()))
            _last_request[host] = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                body = r.read()
            break
        except urllib.error.HTTPError as e:
            if e.code == 404 or attempt == tries - 1:
                if key:  # the error holds the address it was sent to, so a copy without it is raised
                    raise urllib.error.HTTPError(url, e.code, e.msg, e.headers, None) from None
                raise
            time.sleep(retry_after(e) if e.code == 429 else 5)
        except Exception as e:  # OSError covers URLError and timeouts
            if key and key in f"{e} {e!r}":
                raise RuntimeError(f"{e}".replace(key, "[redacted]")) from None
            if not isinstance(e, OSError) or attempt == tries - 1:
                raise
            time.sleep(5)
    os.makedirs(HTTP_CACHE, exist_ok=True)
    tmp = _cache_path(url) + ".tmp"
    with open(tmp, "wb") as f:
        f.write(body)
    os.replace(tmp, _cache_path(url))
    SAVED.add(_cache_path(url))
    return body


def describe(url):
    """A short name for where a response comes from, e.g. "fred.stlouisfed.org (BAMLH0A0HYM2)"."""
    u = urllib.parse.urlsplit(url)
    q = urllib.parse.parse_qs(u.query)
    what = (q["series_id"][0] if "series_id" in q else "a news search" if "q" in q
            else "/".join(u.path.rstrip("/").split("/")[-3 if u.hostname == "data.sec.gov" else -1:]))
    return f"{u.hostname} ({what})"


def saved_copy(url):
    """(body, time saved) of the newest response from `url` that passed its checks, or None."""
    path = os.path.join(LAST_GOOD, os.path.basename(_cache_path(url)))
    try:
        with open(path, "rb") as f:
            body = f.read()
        with open(path + ".json") as f:
            return body, json.load(f)["saved"]
    except (OSError, ValueError, KeyError):
        return None


def fetch_any(ways):
    """(position, body) of the first of `ways` that works. Each is (url, ua, tries, check), and
    check(url, body) raises if the body isn't the data asked for (such as a maintenance page sent
    with status 200). A response that passes is kept in LAST_GOOD. When every way fails, the newest
    copy kept from any of them is used instead and the page says so, with the time it was saved.
    When a later way works, the earlier failures go only to the log, since the figures are today's.
    For a single way a 404 is an answer (e.g. a concept a company doesn't report), so it is raised."""
    problems = []
    for i, (url, ua, tries, check) in enumerate(ways):
        try:
            body = _download(url, ua, tries)
            if check:
                check(url, body)
        except Exception as e:
            if isinstance(e, urllib.error.HTTPError) and e.code == 404 and len(ways) == 1:
                raise
            problems.append((describe(url), e))
            continue
        if not CACHED:
            os.makedirs(LAST_GOOD, exist_ok=True)
            path = os.path.join(LAST_GOOD, os.path.basename(_cache_path(url)))
            for suffix, data in (("", body), (".json", json.dumps(dict(url=url, saved=f"{NOW:%Y-%m-%d %H:%M}")).encode())):
                with open(path + suffix + ".tmp", "wb") as f:
                    f.write(data)
                os.replace(path + suffix + ".tmp", path + suffix)
        for name, problem in problems:
            print(f"NOTE: The download from {name} failed ({short_error(problem)}), so {describe(url)} was read instead.",
                  file=sys.stderr)
        return i, body
    newest = None  # (time saved, position, body); of two saved at the same time, the way tried first
    for i, (url, *_) in enumerate(ways):
        copy = saved_copy(url)
        if copy and (newest is None or copy[1] > newest[0]):
            newest = (copy[1], i, copy[0])
    if newest is None:
        for name, problem in problems[:-1]:
            print(f"ERROR in the download from {name}: {short_error(problem)}", file=sys.stderr)
        raise problems[-1][1] from None
    saved, i, body = newest
    (name, problem), others = problems[0], problems[1:]
    note = (f"Today's download from {name} failed ({short_error(problem)})"
            + "".join(f" and so did the one from {name} ({short_error(problem)})" for name, problem in others)
            + f", so this uses the copy saved at {saved} UTC.")
    FALLBACKS.append(note)
    warn(note)
    return i, body


def fetch(url, ua=WEB_UA, tries=3, check=None):
    """The response body, or the copy kept from an earlier run when today's download fails (see fetch_any)."""
    return fetch_any([(url, ua, tries, check)])[1]


DATED_SEARCH = re.compile(r"\bafter:\d{4}-\d{2}-\d{2} before:\d{4}-\d{2}-\d{2}")  # a date slice, as search() writes it


def unused_copies():
    """The saved responses that no later run can read, as paths.
    In HTTP_CACHE they are the files this run didn't write, because a --cached run replays only the
    last full run. In LAST_GOOD they are the date slices of Google News searches that an earlier
    day's run saved: a slice's address holds dates counted from the day of its run (see search), so
    no run on a later day asks for it. Every other saved copy is kept, since its address may be
    asked for again. So is any file changed since this run began, which another run may be writing."""
    began = NOW.timestamp()
    old = lambda path: os.path.isfile(path) and os.path.getmtime(path) < began
    paths = [os.path.join(HTTP_CACHE, name) for name in sorted(os.listdir(HTTP_CACHE))]
    out = [p for p in paths if p != FETCHED_AT and p not in SAVED and old(p)]
    for name in sorted(os.listdir(LAST_GOOD)) if os.path.isdir(LAST_GOOD) else []:
        if not name.endswith(".json"):
            continue
        note = os.path.join(LAST_GOOD, name)
        try:
            with open(note) as f:
                saved = json.load(f)
            url = urllib.parse.urlsplit(saved["url"])
            query = urllib.parse.parse_qs(url.query).get("q", [""])[0]
            slice_of_an_earlier_day = (url.hostname == "news.google.com" and DATED_SEARCH.search(query) is not None
                                       and date.fromisoformat(saved["saved"][:10]) < TODAY)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue  # a note that can't be read says nothing about its copy, so the copy stays
        if slice_of_an_earlier_day:
            out += [p for p in (note[:-len(".json")], note) if old(p)]
    return out


def tidy_caches():
    """Deletes unused_copies() once a full run has written the page. A --cached run deletes nothing,
    and neither does a run that saved no response at all. A failure here is logged, never raised:
    the page is already written."""
    if CACHED or not SAVED:
        return
    try:
        for path in unused_copies():
            os.remove(path)
    except Exception as e:
        print(f"ERROR while deleting old saved responses: {e!r}", file=sys.stderr)


def not_data(url, body):
    """The error for a response that isn't the data asked for, such as a maintenance page sent with
    status 200: names the site and the page's title."""
    title = re.search(rb"<title>(.*?)</title>", body[:5000], re.S | re.I)
    title = " ".join(title.group(1).decode("utf-8", "replace").split()).strip("<> ") if title else ""
    return RuntimeError(f"{urllib.parse.urlsplit(url).hostname} sent a web page instead of data"
                        + (f" ({title})" if title else ""))


def fetch_json(url, ua=WEB_UA, valid=None):
    """Parsed JSON; valid(data) says whether it holds what was asked for."""
    def check(url, body):
        try:
            data = json.loads(body)
        except ValueError:
            raise not_data(url, body) from None
        if valid and not valid(data):
            raise RuntimeError(f"{urllib.parse.urlsplit(url).hostname} sent no usable data")
    return json.loads(fetch(url, ua, check=check))


def xml_check(url, body):
    try:
        ET.fromstring(body)
    except ET.ParseError:
        raise not_data(url, body) from None


def sec_concept(cik, concept):
    time.sleep(0.2)  # SEC allows at most 10 requests per second
    url = f"https://data.sec.gov/api/xbrl/companyconcept/CIK{cik:010d}/us-gaap/{concept}.json"
    return fetch_json(url, SEC_UA, valid=lambda d: "USD" in d.get("units", {}))["units"]["USD"]


def latest_filed(facts, key):
    best = {}
    for f in facts:
        k = key(f)
        if k not in best or f["filed"] > best[k]["filed"]:
            best[k] = f
    return best


def days_between(a, b):
    return (date.fromisoformat(b) - date.fromisoformat(a)).days


def consecutive(ends):
    """True when each quarter end follows the one before by one quarter (none missing)."""
    return all(80 <= days_between(a, b) <= 100 for a, b in zip(ends, ends[1:]))


def quarterly_flows(facts):
    """Quarterly values from flow facts. 10-Q cash-flow statements are
    year-to-date, so a quarter is the difference of two YTD figures."""
    facts = latest_filed([f for f in facts if "start" in f], lambda f: (f["start"], f["end"]))
    q = {e: f["val"] for (s, e), f in facts.items() if 80 <= days_between(s, e) <= 100}
    for (s, e), f in facts.items():
        if e in q:
            continue
        for (s2, e2), f2 in facts.items():
            if s2 == s and 80 <= days_between(e2, e) <= 100:
                q[e] = f["val"] - f2["val"]
                break
    return dict(sorted(q.items()))


def point_in_time(facts):
    facts = latest_filed(facts, lambda f: f["end"])
    return {e: f["val"] for e, f in sorted(facts.items())}


def year_earlier(series, end):
    target = date.fromisoformat(end) - timedelta(days=365)
    for e, v in series.items():
        if abs((date.fromisoformat(e) - target).days) <= 10:
            return v
    return None


FRED_ROW = re.compile(r"<th[^>]*>\s*(\d{4}-\d{2}-\d{2})\s*</th>\s*<td[^>]*>\s*([^\s<]+)\s*</td>")  # a row of the table
FRED_MORE = re.compile(r"#(\d{4}-\d{2}-\d{2})\|\s*([^\s#<]+)")  # a row past the first 1,000, which the page keeps in one string


def fred_url(series_id):
    """The page on FRED that lists every value of a series in a table."""
    return f"https://fred.stlouisfed.org/data/{series_id}"


def fred_rows(series_id, body):
    """[(date, value)], oldest first, from the table page of a FRED series. Raises if the page isn't
    that series' table (such as a maintenance page sent with status 200) or its table stops early."""
    text = body.decode("utf-8", "replace")
    if not re.search(rf"Series ID</th>\s*<td[^>]*>\s*{re.escape(series_id)}\s*</td>", text):
        title = re.search(r"<title>(.*?)</title>", text[:5000], re.S | re.I)
        title = " ".join(title.group(1).split()).strip("<> ") if title else ""
        raise RuntimeError(f"fred.stlouisfed.org sent a page without the table for {series_id}" + (f" ({title})" if title else ""))
    more = re.search(r'<div id="extra-rows">(.*?)</div>', text, re.S)
    pairs = sorted(FRED_ROW.findall(text) + (FRED_MORE.findall(more.group(1)) if more else []))
    rows = [(d, float(v)) for d, v in pairs if v != "."]  # a day without a value, such as a holiday, is "."
    if not rows:
        raise RuntimeError(f"FRED sent no values for {series_id}")
    end = re.search(r"Date Range</th>\s*<td[^>]*>[^<]*?(\d{4}-\d{2}-\d{2})\s*</td>", text)
    if end and pairs[-1][0] < end.group(1):
        raise RuntimeError(f"FRED's table for {series_id} stops at {pairs[-1][0]}, before the series ends at {end.group(1)}")
    return rows


def fred_api_url(series_id):
    """Where FRED's API gives every value of a series. _download adds the key."""
    return f"https://{FRED_API_HOST}/fred/series/observations?series_id={series_id}&file_type=json"


def fred_api_rows(series_id, body):
    """[(date, value)], oldest first, from the FRED API's answer for a series. Raises if the
    answer isn't a full list of values."""
    try:
        data = json.loads(body)
        pairs = sorted((o["date"], o["value"]) for o in data["observations"])
        count = int(data["count"])
    except (ValueError, KeyError, TypeError):
        raise RuntimeError(f"FRED's API sent something other than the values of {series_id}") from None
    if count > len(pairs):  # one answer holds at most 100,000 values
        raise RuntimeError(f"FRED's API sent {len(pairs)} of the {count} values of {series_id}")
    if not all(isinstance(d, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", d) for d, _ in pairs):
        raise RuntimeError(f"FRED's API sent a date in another form for {series_id}")
    rows = [(d, float(v)) for d, v in pairs if v != "."]  # a day without a value, such as a holiday, is "."
    if not rows:
        raise RuntimeError(f"FRED sent no values for {series_id}")
    return rows


def fred_series(series_id, scale=100):
    """[(date, value × scale)], oldest first. The spread series are in percent, so the default
    scale turns them into basis points; scale=1 keeps a series in its own units."""
    # With a key (see fred_api_key) the series comes from FRED's API, and from its table page when
    # the API fails. Without one only the table page is read. FRED's bot filter refuses a script's
    # request for graph/fredgraph.csv (HTTP 403 after a 10-second wait) unless its servers already
    # hold a copy of the file, which they keep for about ten minutes. It doesn't filter the table
    # pages, though they stall on browser-like user agents and answer Python's default one.
    ways = [(fred_url(series_id), 3, fred_rows)]
    if FRED_API_KEY:  # one try, because the table page comes next
        ways.insert(0, (fred_api_url(series_id), 1, fred_api_rows))
    i, body = fetch_any([(url, None, tries, lambda url, body, read=read: read(series_id, body)) for url, tries, read in ways])
    return [(d, round(v * scale, 6)) for d, v in ways[i][2](series_id, body)]  # without float dust


def yahoo_closes(ticker, span="1y"):
    """[(date, close)] for each trading day. Yahoo can leave the latest day blank in its daily list for
    many hours, so that day's close comes from its latest market price if that was set at or after the close."""
    asian = ticker.endswith((".KS", ".T"))
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?range={span}&interval=1d"
    r = fetch_json(url, valid=lambda d: bool((d.get("chart") or {}).get("result")))["chart"]["result"][0]
    days = [datetime.fromtimestamp(t, timezone.utc).date().isoformat() for t in r["timestamp"]]
    closes, meta = list(r["indicators"]["quote"][0]["close"]), r.get("meta", {})
    if closes and closes[-1] is None and meta.get("regularMarketPrice") and "regularMarketTime" in meta and "gmtoffset" in meta:
        local = datetime.fromtimestamp(meta["regularMarketTime"] + meta["gmtoffset"], timezone.utc)
        if local.date().isoformat() == days[-1] and f"{local:%H:%M}" >= ("15:30" if asian else "16:00"):
            closes[-1] = meta["regularMarketPrice"]
    out = [(d, c) for d, c in zip(days, closes) if c is not None]
    # While the market is open, Yahoo's last bar is today's running price, not a close.
    closed_by = 7 if asian else 21  # UTC; Seoul and Tokyo close at 06:30
    if out and out[-1][0] == TODAY.isoformat() and NOW.hour < closed_by:
        out = out[:-1]
    return out


@functools.lru_cache(maxsize=None)
def gpu_table(slug):
    """{(billing type, months reserved or ""): [(week start, price, providers)]} for one GPU: the
    weekly median $/GPU-hour with each provider counted once, oldest first, complete weeks only.
    Billing types are ON_DEMAND, SPOT, RESERVATION (by months committed) and CUSTOM."""
    def check(url, body):
        if b"billing_type" not in body.split(b"\n", 1)[0]:
            raise not_data(url, body)
    text = fetch(f"https://getdeploying.com/dataset/gpu-prices/{slug}.csv", check=check).decode("utf-8", "replace")
    out = {}
    for r in csv.DictReader(text.splitlines()):
        if r["provider_median_price"] and date.fromisoformat(r["date"]) + timedelta(days=7) <= TODAY:  # else still filling in
            out.setdefault((r["billing_type"], r.get("reservation_months") or ""), []).append(
                (r["date"], float(r["provider_median_price"]), int(r["provider_count"])))
    return {k: sorted(v) for k, v in out.items()}


def gpu_weekly(slug, billing="ON_DEMAND", months=""):
    """One GPU's weekly prices for one way of renting it (see gpu_table). On-demand is the main
    series, so having none of it is an error; the other ways may simply not be on offer."""
    weeks = gpu_table(slug).get((billing, months), [])
    if not weeks and billing == "ON_DEMAND":
        raise RuntimeError(f"no on-demand rows for {slug}")
    return weeks


def gpu_change(weeks, end, back, min_sellers=1):
    """% change in the GPU_AVG_WEEKS-week average price between the weeks ending at week `end` (a
    date) and those `back` weeks earlier. None if either stretch has a week missing or a week with
    fewer than min_sellers providers, where a median says little."""
    by = {d: (price, n) for d, price, n in weeks}

    def avg(last):
        days = [(last - timedelta(weeks=k)).isoformat() for k in range(GPU_AVG_WEEKS)]
        if any(d not in by or by[d][1] < min_sellers for d in days):
            return None
        return st.mean(by[d][0] for d in days)

    now, then = avg(end), avg(end - timedelta(weeks=back))
    return (now / then - 1) * 100 if now and then else None


def news(query):
    url = ("https://news.google.com/rss/search?q=" + urllib.parse.quote(query)
           + "&hl=en-US&gl=US&ceid=US:en")
    root = ET.fromstring(fetch(url, check=xml_check))
    items = []
    for i in root.findall("./channel/item"):
        try:
            when = parsedate_to_datetime(i.findtext("pubDate"))
        except (TypeError, ValueError):
            continue
        link = i.findtext("link") or ""
        if not link.startswith(("https://", "http://")):  # no javascript: or other schemes
            link = "#"
        items.append({"when": when, "title": i.findtext("title") or "", "link": link})
    return items


def deepseek(path, payload=None):
    if CACHED:
        raise RuntimeError("not called in a --cached run")
    key = os.environ.get("DEEPSEEK_API_KEY")
    if not key:
        with open(DEEPSEEK_KEY_FILE) as f:
            key = f.read().strip()
    req = urllib.request.Request(
        "https://api.deepseek.com" + path,
        data=json.dumps(payload).encode() if payload else None,
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=DEEPSEEK_TIMEOUT) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        print(f"DeepSeek API error {e.code}: {e.read()[:500].decode(errors='replace')}", file=sys.stderr)
        raise RuntimeError(f"DeepSeek API error {e.code} (details in the run log)") from None


# ---------- rendering helpers ----------

def esc(s):
    return html.escape(str(s))


def billions(v, red_if_negative=False):
    s = f"{v / 1e9:,.1f}"
    return f'<span class="bad">{s}</span>' if red_if_negative and v < 0 else s


def pct(v, red_if_negative=False):
    if v is None:
        return "n/a"
    s = f"{v:+.1f}%"
    return f'<span class="bad">{s}</span>' if red_if_negative and v < 0 else s


def move_cell(v):
    """A table cell for a change in percent, red for a fall and green for a rise, darker for a bigger one.
    The scale is the same in every column and on every day."""
    if v is None or round(v, 1) == 0:
        return pct(v)
    depth = 0.1 + 0.9 * min(1, abs(v) / MOVE_FULL_PCT)
    darkest = (232, 120, 120) if v < 0 else (110, 190, 130)
    return pct(v), ' style="background:#' + "".join(f"{round(255 - (255 - c) * depth):02x}" for c in darkest) + '"'


# Every block returns one piece of HTML that holds both versions of its section. for_page() marks
# what only people see and for_llms() what only llms.txt has; anything unmarked is in both. main()
# then takes page_version() and llms_version() of the finished page.
PAGE_MARKS = ("<!--page-->", "<!--/page-->")
LLMS_MARKS = ("<!--llms-->", "<!--/llms-->")


def _mark(marks, html_):
    if any(m in html_ for m in PAGE_MARKS + LLMS_MARKS):
        raise ValueError("for_page() and for_llms() can't hold one another")
    return marks[0] + html_ + marks[1] if html_ else ""


def for_page(html_):
    return _mark(PAGE_MARKS, html_)


def for_llms(html_):
    return _mark(LLMS_MARKS, html_)


def _version(html_, keep, drop):
    html_ = re.sub(re.escape(drop[0]) + ".*?" + re.escape(drop[1]), "", html_, flags=re.S)
    return html_.replace(keep[0], "").replace(keep[1], "")


def page_version(html_):
    whole = lambda m: re.sub(r"\d{4}-\d\d-\d\d", r'<span class="date">\g<0></span>', m[0])  # see .date in CSS
    return re.sub(r"<td>[^<]+</td>", whole, _version(html_, PAGE_MARKS, LLMS_MARKS))


def llms_version(html_):
    return _version(html_, LLMS_MARKS, PAGE_MARKS)


def background(*parts):
    """What llms.txt adds to a section: paragraphs of text, and tables made with table()."""
    return for_llms("<h4>Background and data</h4>" + "".join(
        p if p.startswith("<") and not p.startswith("<a ") else f"<p>{p}</p>" for p in parts if p))


STATUS = []        # (section title, anchor, crossed, detail, test, times) for every warning line on the page, in order
SECTION = [None]   # (title, anchor) of the section being built, set by main() and block_news()


def slug(title):
    """An id for a heading, so that the list at the top of the page can link to it."""
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")


STATES = {True: "warning", None: "check", False: "fine"}  # a warning line's crossed -> its data-state


def line(rule, crossed, detail="", test="", times=1):
    """The warning line for one signal: whether it is crossed now (crossed=None means the reader
    has to check it by hand), what the figures say (detail), and why that matters or how far is too
    far (rule). Both are whole sentences. Keep them short and leave the reasoning to background().
    test is the exact condition for a warning, for the table at the top of llms.txt. times is
    how many times its limit a warning's reading has reached, which sets how red the section's
    background is: the number of companies if one is enough for a warning, or any_fall() if there's
    no limit to divide by. The data-state attribute gives the box its color and icon (see CSS)."""
    detail = detail.strip()
    if SECTION[0]:
        STATUS.append((*SECTION[0], crossed, detail, test, times if crossed else 0))
    if crossed is None:
        status = "This needs checking by hand today."
    else:
        status = '<span class="bad">There\'s a warning today.</span>' if crossed else "There's no warning today."
    return (f'<div class="line" data-state="{STATES[crossed]}"><p>{status}{" " * bool(detail)}{detail}</p>'
            f"<p>{rule}</p></div>")


def any_fall(percent):
    """line()'s times for a signal where any fall is a warning. A fall of 10% counts as twice the limit."""
    return 1 + abs(percent) / 10


def redness(times):
    """How red the background of a section is, from 0 (white) to 1, for a warning that has reached
    times its limit. It starts at 0.35 and is at its reddest from about 2.5 times the limit."""
    return min(1, 0.35 + 0.5 * math.log2(max(1, times))) if times else 0


def rednesses(status):
    """The redness of each section in part of STATUS, set by its worst line. A section that can only
    be checked by hand today is left out, because nobody knows how bad it is."""
    known = {}
    for _, anchor, crossed, _, _, times in status:
        if crossed is not None:
            known[anchor] = max(known.get(anchor, 0), redness(times))
    return known


def shade(red):
    """The style attribute that gives a section or its heading its background (see --bad in CSS)."""
    return f' style="--bad:{red:.2f}"' if red else ""


def section(html_):
    """The section being built, with its heading, on a background as red as its warnings are bad."""
    title, anchor = SECTION[0]
    red = rednesses(s for s in STATUS if s[1] == anchor).get(anchor, 0)
    return f'<div class="part"{shade(red)}><h3 id="{anchor}">{esc(title)}</h3>{html_}</div>'


def no_line(text):
    """The box for a signal that has no fixed warning line."""
    return f'<div class="line"><p>{text}</p></div>'


def and_list(items):
    """ "A", "A and B" or "A, B and C"."""
    items = list(items)
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1] if items else ""


def moved(v):
    """ "rose 4.5%" or "fell 23.6%"."""
    return f"{'rose' if v >= 0 else 'fell'} {abs(v):.1f}%"


def day(d):
    """A date for a sentence, e.g. "Jul 26, 2026"."""
    d = date.fromisoformat(d) if isinstance(d, str) else d
    return f"{d:%b} {d.day}, {d.year}"


def short_day(d):
    """A date for a table on the page, e.g. "Jul 26"."""
    d = date.fromisoformat(d) if isinstance(d, str) else d
    return f"{d:%b} {d.day}"


def not_available(err=None):
    """A table cell for a figure that could not be read today."""
    return f'<span class="error">not available today{f" ({esc(err)})" if err else ""}</span>'


NUMBER = re.compile(r"[-+−×]?[$₩¥€]?\d[\d,.]*(%|bp|[BMK]|x| points)?")


def number_columns(rows):
    """The columns, counted from 1, that hold numbers, or words in place of one such as "n/a". Not
    the first, which names the row."""
    plain = [[re.sub(r"<[^>]+>", "", str(c[0] if isinstance(c, tuple) else c)).strip() for c in r] for r in rows]
    words = lambda c: not re.search(r"\d", c) or c.startswith("not available")
    return [i + 1 for i, cells in enumerate(zip(*plain)) if i and any(map(NUMBER.fullmatch, cells))
            and all(NUMBER.fullmatch(c) or words(c) for c in cells)]


def table(header, rows):
    """A table. Its data-n attribute lists the columns of numbers, which the page aligns on the right.
    A cell is its HTML, or (HTML, attributes of its <td>)."""
    numbers = number_columns(rows)
    cell = lambda c: f"<td{c[1]}>{c[0]}</td>" if isinstance(c, tuple) else f"<td>{c}</td>"
    head = "".join(f"<th>{h}</th>" for h in header)
    body = "".join("<tr>" + "".join(map(cell, r)) + "</tr>" for r in rows)
    aligned = f' data-n="{" ".join(map(str, numbers))}"' if numbers else ""
    return f"<table{aligned}><tr>{head}</tr>{body}</table>"


def joined(series):
    """Rows for one table of several series with their own dates: [[date, value or None, ...]] from
    [{date: value}], oldest first."""
    return [[d] + [s.get(d) for s in series] for d in sorted(set().union(*series))]


def thinned(dates, days=90):
    """The dates of a long daily series that llms.txt lists: every one from the last `days` days, and
    the last one of each week before that."""
    dates = sorted(dates)
    start = (date.fromisoformat(dates[-1]) - timedelta(days=days)).isoformat()
    weekly = set({date.fromisoformat(d).isocalendar()[:2]: d for d in dates}.values())
    return [d for d in dates if d > start or d in weekly]


def source(text, url):
    return f'<p class="muted">Source: <a href="{esc(url)}">{esc(text)}</a></p>'


# ---------- charts ----------
# Inline SVG, no scripts (the page's security policy blocks them): hover text comes from <title>
# elements, and llms.txt has every value.

# Blue, orange, green and indigo. Each has at least 3:1 contrast on white, and any two can be told
# apart with any kind of color blindness and from the red of a warning.
SERIES = ["#1a73e8", "#e0550f", "#0b9866", "#31208a"]
INK, GRID = "#111", "#dcdfe4"


CHAR = 7.8  # about how wide a character of the charts' text is, for margins


def svg_open(w, h, aria):
    return (f'<svg viewBox="0 0 {w} {h}" width="100%" role="img" aria-label="{esc(aria)}" fill="{INK}" '
            'style="font:13px system-ui,sans-serif;display:block">')


CHARTS = {}  # chart number -> the values that chart draws, which the Markdown page shows in its place


def with_values(svg, *blocks):
    """Numbers a chart (its data-chart attribute) and keeps the values it draws for markdown().
    Each block is a table, (caption or "", header, rows), or a sentence."""
    CHARTS[len(CHARTS) + 1] = blocks
    return svg.replace("<svg ", f'<svg data-chart="{len(CHARTS)}" ', 1)


def ascii_minus(text):
    """Chart labels use a typographic minus sign; tables of values use the one on the keyboard."""
    return text.replace("−", "-")


def legend(items):
    """A legend with one item per line, its symbol first: [(name, color)], or [(name, style)] for a
    symbol drawn with its own CSS. name may hold HTML."""
    key = lambda k: f"background:{k}" if k.startswith("#") else k
    return '<ul class="legend">' + "".join(
        f'<li><span class="sym"><span class="key" style="{key(k)}"></span></span>{n}</li>' for n, k in items) + "</ul>"


def nice_ticks(lo, hi, n=4):
    """Round tick values spanning lo..hi (always including 0 when the range crosses it)."""
    span = (hi - lo) or abs(hi) or 1
    raw = span / n
    mag = 10 ** math.floor(math.log10(raw))
    step = next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw)
    t, ticks = math.floor(lo / step) * step, []
    while t <= math.ceil(hi / step) * step + step / 1e6:
        ticks.append(round(t, 10))
        t += step
    return ticks


def bar_path(x, w, y0, y1, r=4):
    """A bar from baseline y0 to y1: 4px rounded at the data end, square at the baseline."""
    r = min(r, abs(y1 - y0), w / 2)
    if y1 <= y0:  # grows up
        return (f"M{x:.1f},{y0:.1f}V{y1 + r:.1f}Q{x:.1f},{y1:.1f} {x + r:.1f},{y1:.1f}"
                f"H{x + w - r:.1f}Q{x + w:.1f},{y1:.1f} {x + w:.1f},{y1 + r:.1f}V{y0:.1f}Z")
    return (f"M{x:.1f},{y0:.1f}V{y1 - r:.1f}Q{x:.1f},{y1:.1f} {x + r:.1f},{y1:.1f}"
            f"H{x + w - r:.1f}Q{x + w:.1f},{y1:.1f} {x + w:.1f},{y1 - r:.1f}V{y0:.1f}Z")


def short_date(d):
    """Month and year for axis labels, e.g. "Jun ’26" (an apostrophe so it can't read as a day)."""
    d = date.fromisoformat(d) if isinstance(d, str) else d
    return f"{d:%b} ’{d:%y}"


def column_chart(cats, series, fmt, domain=None, w=300, h=210, tip=None, aria=""):
    """Grouped columns per quarter on one axis, with the date under each and the value of the latest
    quarter written out. The rest are on hover. series: [(name, color, [value per cat])].
    domain=(lo, hi) shares a scale across small multiples."""
    vals = [v for _, _, vs in series for v in vs]
    lo, hi = domain or (min(vals), max(vals))
    lo, hi = min(0, lo), max(0, hi) or 1  # bars grow from zero, so zero is always on the scale
    mt, mb, ph = 20, 36, h - 56
    if lo < 0:  # room for a label under the lowest bar
        lo -= 16 / ph * (hi - lo)
    ticks = [t for t in nice_ticks(lo, hi, n=5) if lo <= t <= hi]
    tick = lambda t: fmt(t, tick=float(t).is_integer())
    ml = 14 + max(len(tick(t)) for t in ticks) * CHAR
    mr = 24 if len(series) > 1 else 4
    pw = w - ml - mr
    y = lambda v: mt + (hi - v) / (hi - lo) * ph
    band = pw / len(cats)
    bw = min(24, band * 0.76 / len(series) - 2)
    out = [svg_open(w, h, aria)]
    for t in ticks:
        out.append(f'<line x1="{ml:.1f}" x2="{w - mr}" y1="{y(t):.1f}" y2="{y(t):.1f}" stroke="{GRID}"/>')
        out.append(f'<text x="{ml - 6:.1f}" y="{y(t) + 4.5:.1f}" text-anchor="end">{tick(t)}</text>')
    group = len(series) * bw + (len(series) - 1) * 2
    for i, cat in enumerate(cats):
        x0 = ml + band * i + (band - group) / 2
        d, cx = date.fromisoformat(cat), ml + band * (i + 0.5)
        out.append(f'<text x="{cx:.1f}" y="{h - 21}" text-anchor="middle">{d:%b}</text>')
        if i == 0 or cat[:4] != cats[i - 1][:4]:  # the year, where it changes
            out.append(f'<text x="{cx:.1f}" y="{h - 5}" text-anchor="middle">{d:%Y}</text>')
        for k, (name, color, vs) in enumerate(series):
            v = vs[i]
            x = x0 + k * (bw + 2)
            out.append(f'<path d="{bar_path(x, bw, y(0), y(v))}" fill="{color}"><title>{esc(name)}, quarter ending {esc(cat)}: {(tip or fmt)(v)}</title></path>')
            if i == len(cats) - 1:
                ty = y(v) - 5 if v >= 0 else y(v) + 14
                # side by side, the first label ends with its bar and the last one starts with its bar
                lx, anchor = ((x + bw / 2, "middle") if len(series) == 1 else (x + bw, "end") if k == 0 else (x, "start"))
                out.append(f'<text x="{lx:.1f}" y="{ty:.1f}" text-anchor="{anchor}" font-weight="700">{fmt(v, tick=abs(v) >= 10)}</text>')
    out.append(f'<line x1="{ml:.1f}" x2="{w - mr}" y1="{y(0):.1f}" y2="{y(0):.1f}" stroke="{INK}"/></svg>')
    return with_values("".join(out), ("", ["Quarter ending"] + [name for name, _, _ in series],
                                      [[cat] + [ascii_minus((tip or fmt)(vs[i])) for _, _, vs in series]
                                       for i, cat in enumerate(cats)]))


def spread_out(ys, gap, bottom):
    """The positions ys moved apart to at least gap, keeping their order and staying above bottom."""
    order = sorted(range(len(ys)), key=lambda i: ys[i])
    out = list(ys)
    for a, b in zip(order, order[1:]):
        out[b] = max(out[b], out[a] + gap)
    limit = bottom
    for i in reversed(order):
        out[i] = min(out[i], limit)
        limit = out[i] - gap
    return out


def line_chart(series, fmt, w=960, h=260, aria="", years=0, when=None, head="Week of", cell=str):
    """Lines on one axis from zero, each with its name and latest value at its end. Months are marked
    under the axis and named as often as there's room. For long histories, years=N names every Nth
    year instead. series: [(name, color, [(ISO date, value)])]. Hover any point for its value;
    when(date) words the point's date there ("week of ..." by default). In the table of values kept
    for the Markdown page, head is the heading of the date column and cell(date) the text of each date."""
    when = when or (lambda d: f"week of {d}")
    days = sorted({date.fromisoformat(d) for _, _, pts in series for d, _ in pts})
    hi = max(v for _, _, pts in series for _, v in pts) * 1.04
    ticks = [t for t in nice_ticks(0, hi, n=6) if t <= hi]
    ends = [f"{name} {fmt(data[-1][1])}" for name, _, data in series]
    tick = lambda t: fmt(t, tick=float(t).is_integer())
    ml = 14 + max(len(tick(t)) for t in ticks) * CHAR
    mr = 16 + max(map(len, ends)) * CHAR * 1.08  # the end labels sit in the right margin, in bold
    mt, mb = 10, 28
    pw, ph = w - ml - mr, h - mt - mb
    span = (days[-1] - days[0]).days or 1
    x = lambda d: ml + (d - days[0]).days / span * pw
    y = lambda v: mt + (hi - v) / hi * ph
    out = [svg_open(w, h, aria)]
    for t in ticks:
        out.append(f'<line x1="{ml:.1f}" x2="{ml + pw:.1f}" y1="{y(t):.1f}" y2="{y(t):.1f}" stroke="{GRID if t else INK}"/>')
        out.append(f'<text x="{ml - 6:.1f}" y="{y(t) + 4.5:.1f}" text-anchor="end">{tick(t)}</text>')
    if years:
        marks = [(date(yr, 1, 1), str(yr)) for yr in range(days[0].year + 1, days[-1].year + 1) if yr % years == 0]
        every = 1
    else:
        marks, m = [], (days[0].replace(day=28) + timedelta(days=4)).replace(day=1)  # first month start inside
        while m <= days[-1]:
            marks.append((m, short_date(m)))
            m = (m.replace(day=28) + timedelta(days=4)).replace(day=1)
        every = max(1, math.ceil(CHAR * 9 / (pw / span * 30.4)))
    for k, (d, text) in enumerate(marks):
        out.append(f'<line x1="{x(d):.1f}" x2="{x(d):.1f}" y1="{mt + ph}" y2="{mt + ph + 5}" stroke="{INK}"/>')
        if k % every == 0:
            out.append(f'<text x="{x(d):.1f}" y="{h - 7}" text-anchor="middle">{esc(text)}</text>')
    for name, color, data in series:
        pts = " ".join(f"{x(date.fromisoformat(d)):.1f},{y(v):.1f}" for d, v in data)
        out.append(f'<polyline points="{pts}" fill="none" stroke="{color}" stroke-width="2.5" '
                   'stroke-linejoin="round" stroke-linecap="round"/>')
    places = spread_out([y(data[-1][1]) for _, _, data in series], 16, mt + ph)
    for (name, color, data), text, place in zip(series, ends, places):
        ex, ey = x(date.fromisoformat(data[-1][0])), y(data[-1][1])
        if abs(place - ey) > 3:  # a label moved off its line is joined to it
            out.append(f'<path d="M{ex:.1f},{ey:.1f}L{ex + 11:.1f},{place:.1f}" stroke="{color}"/>')
        out.append(f'<circle cx="{ex:.1f}" cy="{ey:.1f}" r="5" fill="{color}" stroke="#fff" stroke-width="2"/>')
        out.append(f'<text x="{ex + 12:.1f}" y="{place + 4.5:.1f}" font-weight="700">{esc(text)}</text>')
    for name, color, data in series:  # generous invisible hover targets
        for d, v in data:
            out.append(f'<circle cx="{x(date.fromisoformat(d)):.1f}" cy="{y(v):.1f}" r="7" fill="transparent">'
                       f'<title>{esc(name)}, {esc(when(d))}: {fmt(v)}</title></circle>')
    out.append("</svg>")
    values = [dict(data) for _, _, data in series]  # a series may lack some dates: its cell stays empty
    return with_values("".join(out), ("", [head] + [name for name, _, _ in series],
                                      [[cell(d.isoformat())] + [ascii_minus(fmt(v[d.isoformat()])) if d.isoformat() in v else ""
                                                                for v in values] for d in days]))


def money_b(v, tick=False):
    """$B for charts; ticks drop the decimal."""
    if tick:
        return f"{v:,.0f}".replace("-", "−")
    return f"−{abs(v):,.1f}" if v < 0 else f"{v:,.1f}"


def money_tip(v):
    """A value in $B for a tooltip, e.g. "−$5.9B"."""
    return f"−${abs(v):,.1f}B" if v < 0 else f"${v:,.1f}B"


# ---------- signal blocks ----------

def sec_concept_or_empty(cik, concept):
    """Like sec_concept, but [] when the company doesn't report that concept at all."""
    try:
        return sec_concept(cik, concept)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return []
        raise
    except RuntimeError:
        if CACHED and not os.path.exists(_cache_path(
                f"https://data.sec.gov/api/xbrl/companyconcept/CIK{cik:010d}/us-gaap/{concept}.json")):
            return []  # a --cached run that never fetched it
        raise


def stale(end, what, max_days=SEC_STALE_DAYS):
    """Warns (and returns a note) when the newest filed figure is older than max_days."""
    age = (TODAY - date.fromisoformat(end)).days
    if age > max_days:
        warn(f"The newest filed figures for {what} are for {end}, {age} days ago.")
        return (f" The newest figures are for {day(end)}, which is unusually old. The filing may be late or the "
                "figure renamed.")
    return ""


def per_item(items, name, fn):
    """[(item, fn(item) or None, error or None)] in order, so one company, ticker or series that
    can't be read leaves the others on the page. Each failure is listed at the top of the page;
    if every item fails, the whole signal fails."""
    out = []
    for it in items:
        try:
            out.append((it, fn(it), None))
        except Exception as e:
            print(f"ERROR in {name(it)}: {e!r}", file=sys.stderr)
            out.append((it, None, short_error(e)))
    if all(err for *_, err in out):
        raise RuntimeError(" ".join(f"Could not read {name(it)} ({err})." for it, _, err in out))
    for it, _, err in out:
        if err:
            warn(f"Could not read {name(it)} today ({err}).")
    return out


def unavailable(names):
    """The detail sentence for a warning line that is missing some of its items."""
    return f" {and_list(names)} couldn't be read today." if names else ""


def then_and_now(series, err=None):
    """Three table cells for a figure tagged at various dates: the latest, the one nearest a year
    before it (some aren't tagged every quarter, hence the wide window), and the change."""
    if err or not series:
        return [not_available(err) if err else "not reported", "n/a", "n/a"]
    last = list(series)[-1]
    earlier = [(e, v) for e, v in series.items() if 250 <= days_between(e, last) <= 460]
    prev = min(earlier, key=lambda ev: abs(days_between(ev[0], last) - 365)) if earlier else None
    return [f"${series[last] / 1e9:,.1f}B ({esc(last)})", f"${prev[1] / 1e9:,.1f}B ({esc(prev[0])})" if prev else "n/a",
            f"×{series[last] / prev[1]:.1f}" if prev and prev[1] > 0 else "n/a"]


HISTORY_QUARTERS = 20  # quarters of company figures listed in llms.txt
ORACLE_STORE = os.path.join(HERE, "data", "oracle_prepayments.json")
ORACLE_PREPAID = "IncreaseDecreaseInDeferredRevenuesFromCustomerPrepaymentsWithSignificantFinancingComponent"


def oracle_prepayments():
    """{quarter end: (customer prepayments with a significant financing component, first day they
    cover)} that Oracle counts in operating cash flow. The line is in Oracle's own XBRL extension,
    which the SEC's API leaves out, so it is read from each filing's XBRL instance once and
    remembered. Quarters before the line first appeared count as zero. Where the earlier quarters of
    a fiscal year weren't tagged, the remainder of the year-to-date figure is posted to its last
    quarter but covers from the first day after the latest earlier figure."""
    store = load_json_store(ORACLE_STORE)
    sub = fetch_json("https://data.sec.gov/submissions/CIK0001341439.json", SEC_UA)["filings"]["recent"]
    for i, form in enumerate(sub["form"]):
        acc, period = sub["accessionNumber"][i], sub["reportDate"][i]
        if form not in ("10-Q", "10-K") or period < "2025-05-01" or acc in store:
            continue
        base = f"https://www.sec.gov/Archives/edgar/data/1341439/{acc.replace('-', '')}/"
        time.sleep(0.2)
        names = [x["name"] for x in fetch_json(base + "index.json", SEC_UA)["directory"]["item"]]
        inst = next((n for n in names if n.endswith("_htm.xml")), None)
        facts = []
        if inst:
            time.sleep(0.2)
            root = ET.fromstring(fetch(base + inst, SEC_UA, check=xml_check))
            ctx = {}
            for c in root.iter():
                if c.tag.endswith("}context") and not any(x.tag.endswith("}segment") for x in c.iter()):
                    sd, ed = c.find(".//{*}startDate"), c.find(".//{*}endDate")
                    if sd is not None and ed is not None:
                        ctx[c.get("id")] = (sd.text, ed.text)
            facts = sorted({(*ctx[e.get("contextRef")], float(e.text)) for e in root.iter()
                            if e.tag.endswith("}" + ORACLE_PREPAID) and e.get("contextRef") in ctx and e.text})
        store[acc] = dict(period=period, form=form, facts=facts)
    save_json_store(ORACLE_STORE, store)
    ytd = {(s0, e): v for rec in store.values() for s0, e, v in rec["facts"]}
    out = {}
    for (s0, e), v in ytd.items():
        if days_between(s0, e) <= 100:
            out[e] = (v, s0)
            continue
        prev = max(((e2, v2) for (s2, e2), v2 in ytd.items() if s2 == s0 and e2 < e), default=None)
        if prev is None:  # no earlier figure this fiscal year: it covers the whole year so far
            out[e] = (v, s0)
        else:
            out[e] = (v - prev[1], (date.fromisoformat(prev[0]) + timedelta(days=1)).isoformat())
    return out


def block_hyperscalers():
    def company(item):
        ticker, cik, capex_concept = item
        ocf = quarterly_flows(sec_concept(cik, "NetCashProvidedByUsedInOperatingActivities"))
        capex = quarterly_flows(sec_concept(cik, capex_concept))
        lease = quarterly_flows(sec_concept_or_empty(cik, "FinanceLeasePrincipalPayments"))
        prepaid_spans = oracle_prepayments() if ticker == "ORCL" else {}
        prepaid = {e: v for e, (v, _) in prepaid_spans.items()}
        ends = [e for e in capex if e in ocf]
        fcf = {e: ocf[e] - capex[e] - lease.get(e, 0) - prepaid.get(e, 0) for e in ends}
        last = ends[-1]
        notes = stale(last, f"{ticker} capex and cash flow")
        ttm = None
        if len(ends) < 4 or not consecutive(ends[-4:]):
            notes += f" {ticker}'s last four filed quarters aren't consecutive, so its four-quarter figure isn't shown."
        elif any(v and days_between(s, ends[-4]) > 100 for e, (v, s) in prepaid_spans.items() if e in ends[-4:]):
            notes += (f" {ticker} has only tagged its customer prepayments for a period starting before the last "
                      "four quarters, so its four-quarter figure isn't shown.")
        else:
            ttm = sum(fcf[e] for e in ends[-4:])
        untagged = [e for e in ends[-4:] if lease and e not in lease and e > min(lease)]
        if untagged:
            tagged = max(e for e in lease if e < untagged[0])
            notes += (f" {ticker} hasn't tagged finance lease repayments for the quarters to "
                      f"{and_list(day(e) for e in untagged)}, so they count as zero. They were "
                      f"${lease[tagged] / 1e9:,.2f}B in the quarter to {day(tagged)}.")
        grew = lambda e: (capex[e] / prior - 1) * 100 if (prior := year_earlier(capex, e)) else None
        yoys = [grew(e) for e in ends[-2:]]
        last6 = ends[-6:]
        if prepaid:
            notes += (" Oracle counts customers' advance payments for its data centers as operating cash flow, "
                      f"${sum(prepaid.get(e, 0) for e in ends[-4:]) / 1e9:,.1f}B over the last four quarters. This "
                      "page leaves them out because they're customers' money, not cash Oracle earned.")
            for e, (v, s) in prepaid_spans.items():
                if v and e in last6 and days_between(s, e) > 100:
                    notes += (f" Oracle only tagged these as one total of ${v / 1e9:,.1f}B for {day(s)} to "
                              f"{day(e)}, so the figures put it all in the quarter to {day(e)}.")
        in_b = lambda series, e: f"{series[e] / 1e9:,.2f}" if e in series else ""
        history = [[ticker, e, in_b(ocf, e), in_b(capex, e), in_b(lease, e), in_b(prepaid, e), in_b(fcf, e), pct(grew(e))]
                   for e in ends[-HISTORY_QUARTERS:]]
        return dict(last=last, ttm=ttm, yoys=yoys, notes=notes, history=history,
                    panel=(ticker, last6, [capex[e] / 1e9 for e in last6], [fcf[e] / 1e9 for e in last6]))

    brief, rows, panels, fcf_negative, fcf_unknown, capex_down, unknown, missing, notes = [], [], [], [], [], [], [], [], ""
    history, latest = [], []
    for (ticker, *_), r, err in per_item(HYPERSCALERS, lambda it: f"{it[0]}'s capital spending and cash flow", company):
        if err:
            missing.append(ticker)
            brief.append([ticker, not_available(err), "n/a"])
            rows.append([ticker, not_available(err), "n/a", "n/a"])
            continue
        yoys, ttm = r["yoys"], r["ttm"]
        notes += r["notes"]
        history += r["history"]
        latest.append(yoys[-1])
        if None in yoys:
            unknown.append(ticker)
        elif all(y < 0 for y in yoys):
            capex_down.append(ticker)
        if ttm is None:
            fcf_unknown.append(ticker)
        elif ttm < 0:
            fcf_negative.append(ticker)
        panels.append(r["panel"])
        cash = billions(ttm, True) if ttm is not None else "n/a"
        growth = " and ".join(pct(y, True) for y in yoys)
        brief.append([ticker, cash, growth])
        rows.append([ticker, esc(r["last"]), cash, growth])
    lo = min(0, *(min(f) for *_, f in panels))
    hi = max(0, *(max(c + f) for _, _, c, f in panels))
    out = for_page(
        legend([("Capital spending", SERIES[0]), ("Free cash flow", SERIES[1])])
        + '<p class="muted">In $ billions, by quarter.</p><div class="multiples">'
        + "".join(
            f"<div><h5>{AGENCY_RATINGS[t][0]} ({t})</h5>" + column_chart(ends, [("Capital spending", SERIES[0], c), ("Free cash flow", SERIES[1], f)],
                                               money_b, (lo, hi), tip=money_tip,
                                               aria=f"{t} capital spending and free cash flow, last six quarters") + "</div>"
            for t, ends, c, f in panels) + "</div>"
        + table(["Company", "Free cash flow, last four quarters ($B)", "Spending vs a year earlier, last two quarters"], brief))
    out += for_llms(table(["Company", "Latest quarter", "Free cash flow, last four quarters ($B)",
                           "Spending vs a year earlier, last two quarters"], rows))
    detail = f"{and_list(capex_down)} spent less than a year earlier in both of the last two quarters." if capex_down else ""
    if not capex_down and not missing and latest and all(y is not None and y > 0 for y in latest):
        detail = "All of them spent more in their latest quarter than a year earlier."
    if unknown:
        detail += f" There's no year-earlier figure for {and_list(unknown)}."
    detail += unavailable(missing)
    out += line(
        "It would take two quarters in a row of spending less than a year earlier at one of them. Companies announce cuts on "
        "earnings calls months before they show up here.",
        True if capex_down else (None if unknown or missing else False), detail,
        "any one company's capital spending was lower than in the same quarter a year earlier in both of its last two quarters",
        len(capex_down))
    out += line(
        "Below zero means a company's spending and lease payments used more cash than its business brought in over the year.",
        True if fcf_negative else (None if fcf_unknown or missing else False),
        (f"Free cash flow over the last four quarters was negative at {and_list(fcf_negative)}." if fcf_negative else "")
        + (f" There's no four-quarter figure for {and_list(fcf_unknown)}." if fcf_unknown else "")
        + unavailable(missing),
        "any one company's free cash flow adds up to less than zero over its last four quarters",
        len(fcf_negative))
    out += background(
        "Capital spending is what these companies pay for data centers, chips and other equipment. Ares expects disappointing "
        "AI revenue to make boards cut back. Microsoft, Alphabet, Amazon and Meta report around the end of January, April, July and October, and "
        "Oracle in the middle of March, June, September and December. Ares also pointed to recent quarters of negative free "
        "cash flow at Alphabet and Amazon. Single quarters swing with the seasons, so they don't count on their own.",
        "Free cash flow here is operating cash flow minus purchases of property and equipment and repayments of finance "
        "leases, as filed. That's Meta's definition, and Amazon and Microsoft work theirs out differently. 10-Q cash flow "
        "statements give totals for the year so far, so a quarter is the difference between two of those totals. Finance "
        f"lease repayments count as zero in quarters where a company didn't tag them.{notes}",
        f"<p>Up to {HISTORY_QUARTERS} quarters for each company, in $ billions. An empty cell means the company didn't tag "
        "the figure for that quarter.</p>",
        table(["Company", "Quarter ending", "Operating cash flow", "Capital spending", "Finance lease repayments",
               "Customer prepayments left out", "Free cash flow", "Spending vs a year earlier"], history))
    return out + source("SEC filings", "https://www.sec.gov/edgar/search/")


REVENUE_CONCEPTS = ["RevenueFromContractWithCustomerExcludingAssessedTax", "Revenues"]  # companies use one or the other


def newest_flows(cik, concepts):
    """Quarterly flows under whichever of the concepts the company has filed most recently
    (companies switch tags over the years, and the old one stays in the SEC's data)."""
    best = {}
    for c in concepts:
        q = quarterly_flows(sec_concept_or_empty(cik, c))
        if q and (not best or max(q) > max(best)):
            best = q
    return best


def block_payback():
    """Hempton's arithmetic applied to what the five have filed: is revenue growing by as much as
    the capex needs? Each company's last four quarters are set against the four before."""
    def company(item):
        ticker, cik, capex_concept = item
        capex = quarterly_flows(sec_concept(cik, capex_concept))
        rev = newest_flows(cik, REVENUE_CONCEPTS)
        dep = quarterly_flows(sec_concept_or_empty(cik, "Depreciation"))
        ends = [e for e in capex if e in rev][-8:]
        if len(ends) < 8 or not consecutive(ends):  # two full years are needed
            return dict(last=ends[-1] if ends else None)
        total = lambda d, es: sum(d[e] for e in es)
        now, before = ends[4:], ends[:4]
        r = dict(last=ends[-1], capex=total(capex, now), capex0=total(capex, before),
                 rev=total(rev, now), rev0=total(rev, before),
                 quarters=[[ticker, e, f"{capex[e] / 1e9:,.2f}", f"{rev[e] / 1e9:,.2f}",
                            f"{dep[e] / 1e9:,.2f}" if e in dep else ""] for e in ends])
        if all(e in dep for e in ends):
            r.update(dep=total(dep, now), dep0=total(dep, before))
        return r

    grew = lambda new, old: f"{(new / old - 1) * 100:+.0f}%"
    ratio = lambda v: f'<span class="bad">{v:.2f}</span>' if v < 1 else f"{v:.2f}"
    brief, rows, quarters, short, unknown, missing, notes = [], [], [], [], [], [], ""
    capex_sum = need_sum = added_sum = 0
    for (ticker, *_), r, err in per_item(HYPERSCALERS, lambda it: f"{it[0]}'s revenue and capital spending", company):
        if err:
            missing.append(ticker)
            brief.append([ticker, not_available(err)] + ["n/a"] * 3)
            rows.append([ticker, not_available(err)] + ["n/a"] * 6)
            continue
        if r.get("capex", 0) <= 0 or r["rev0"] <= 0 or r["capex0"] <= 0:
            unknown.append(ticker)
            brief.append([ticker] + ["n/a"] * 4)
            rows.append([ticker, esc(r["last"] or "n/a")] + ["n/a"] * 6)
            continue
        notes += stale(r["last"], f"{ticker}'s revenue and capital spending")
        need, added = r["capex"] * REVENUE_PER_CAPEX, r["rev"] - r["rev0"]
        capex_sum, need_sum, added_sum = capex_sum + r["capex"], need_sum + need, added_sum + added
        if added < need:
            short.append(ticker)
        quarters += r["quarters"]
        figures = [billions(need), billions(added, True), ratio(added / need)]
        brief.append([ticker, billions(r["capex"])] + figures)
        rows.append([ticker, esc(r["last"]), billions(r["capex"]),
                     f"{r['capex'] / r['rev'] * 100:.0f}%, was {r['capex0'] / r['rev0'] * 100:.0f}%",
                     f"{grew(r['dep'], r['dep0'])}, revenue {grew(r['rev'], r['rev0'])}" if r.get("dep0") else "n/a"]
                    + figures)
    counted = len(rows) - len(missing) - len(unknown)
    if counted > 1:
        figures = [billions(need_sum), billions(added_sum, True), ratio(added_sum / need_sum)]
        brief.append([f"<b>All {counted}</b>", billions(capex_sum)] + figures)
        rows.append([f"<b>All {counted}</b>", "", billions(capex_sum), "", ""] + figures)
    out = for_page(table(["Last four quarters, $B", "Capital spending", "New revenue needed", "New revenue added",
                          "Added ÷ needed"], brief))
    out += for_llms(table(["Company", "Four quarters to", "Capital spending ($B)", "Spending as % of revenue",
                           "Depreciation growth", "Revenue needed a year ($B)", "Revenue added over the year ($B)",
                           "Added ÷ needed"], rows))
    cents = f"{REVENUE_PER_CAPEX * 100:.0f} cents"
    out += line(
        f'By <a href="{HEMPTON_URL}">John Hempton</a>\'s rough math, every dollar of AI spending needs about {cents} of new '
        "revenue a year to pay off. Each company should be adding at least that much.",
        True if short else (None if unknown or missing else False),
        (f"{and_list(short)} added less revenue than {'its' if len(short) == 1 else 'their'} spending calls for."
         if short else "")
        + (f" All {counted} together added ${added_sum / 1e9:,.0f}B against ${need_sum / 1e9:,.0f}B needed."
           if counted > 1 else "")
        + (f" {and_list(unknown)} {'hasn' if len(unknown) == 1 else 'haven'}'t filed two full years of consecutive quarters."
           if unknown else "")
        + unavailable(missing) + notes,
        "any one company's revenue over its last four quarters, minus its revenue over the four before, is less than 2/7 of "
        "its capital spending over the last four", len(short))
    out += background(
        "Hempton reckons the $7 trillion or so of AI spending planned through 2030 needs about $2 trillion a year in "
        f"revenue, because the chips wear out in about five years and are expensive to run. That's where the {cents} come "
        "from. He doubts the money is there. Households won't pay that much, and businesses would only pay it out of wages "
        "they save, about a tenth of all the wages paid in rich countries.",
        "Revenue needed is a company's capital spending over its last four quarters times 2/7. Revenue added is its revenue "
        "over those four quarters minus its revenue over the four before. A ratio below 1 means it added less than its "
        "spending calls for.",
        "This is a rough test. It flatters the companies because revenue from all their businesses counts, and it's harsh on "
        "them because spending includes things like warehouses and replacement equipment, and data centers earn nothing until "
        "they're switched on. When depreciation grows faster than revenue, margins are being squeezed. Hempton notes how much "
        "depends on how long chips are assumed to last. When Google changed its estimate from four years to six, its profits "
        "moved by billions.",
        "<p>The eight quarters behind each company's figures, in $ billions. An empty cell means the company didn't tag "
        "depreciation on its own for that quarter.</p>",
        table(["Company", "Quarter ending", "Capital spending", "Revenue", "Depreciation"], quarters))
    return out + source("SEC filings", "https://www.sec.gov/edgar/search/")


def block_nvidia():
    rev = quarterly_flows(sec_concept(NVDA_CIK, "Revenues"))
    ends = list(rev)[-6:]
    gap = not consecutive(ends[-2:])
    change = None if gap else (rev[ends[-1]] / rev[ends[-2]] - 1) * 100
    out = for_page('<p class="muted">Quarterly revenue in $ billions.</p><div style="max-width:440px">'
                   + column_chart(ends, [("Revenue", SERIES[0], [rev[e] / 1e9 for e in ends])], money_b,
                                  w=380, h=210, tip=money_tip, aria="Nvidia quarterly revenue, last 6 quarters") + "</div>")
    out += line("AI spending ends up as Nvidia's sales, so any fall from one quarter to the next is a bad sign.",
                None if gap else change < 0,
                (f"The last two filed quarters, to {day(ends[-2])} and {day(ends[-1])}, aren't consecutive."
                 if gap else f"Revenue {moved(change)} on the quarter before.")
                + stale(ends[-1], "Nvidia's revenue"),
                "Nvidia's revenue in its newest quarter is lower than in the quarter before", any_fall(change or 0))
    try:  # the receivables shouldn't take the revenue line down with them
        ar, ar_err = point_in_time(sec_concept(NVDA_CIK, "AccountsReceivableNetCurrent")), None
    except Exception as e:
        print(f"ERROR in Nvidia receivables: {e!r}", file=sys.stderr)
        ar, ar_err = {}, short_error(e)
        warn(f"Could not read Nvidia's receivables today ({ar_err}).")
    out += receivables_line(rev, ar, ar_err)
    owed, allq = days_owed(rev, ar), list(rev)
    rows = []
    for p, e in list(zip([None] + allq, allq))[-HISTORY_QUARTERS:]:
        prior = year_earlier(rev, e)
        rows.append([e, f"{rev[e] / 1e9:,.2f}", pct((rev[e] / rev[p] - 1) * 100) if p and consecutive([p, e]) else "n/a",
                     pct((rev[e] / prior - 1) * 100) if prior else "n/a",
                     f"{ar[e] / 1e9:,.2f}" if e in ar else "", f"{owed[e]:.1f}" if e in owed else ""])
    out += background(
        "A fall in Nvidia's revenue means the buyers of AI chips are slowing down. Nvidia also forecasts the next quarter's "
        "revenue when it reports in late February, May, August and November, and a weak forecast is an earlier "
        "warning.",
        "Days of sales owed is what customers owed Nvidia at the end of a quarter, divided by that quarter's revenue, times "
        "the days in the quarter. Slower payment can mean Nvidia is giving buyers more time to keep sales going, which is a "
        "form of lending. It can also just mean sales bunched up at the end of the quarter, so check the 10-Q. A quarter is "
        f"compared with the {DSO_LOOKBACK} before it.{receivables_history(owed)}",
        f"<p>Nvidia's last {len(rows)} quarters, with revenue and receivables in $ billions:</p>",
        table(["Quarter ending", "Revenue", "vs the quarter before", "vs a year earlier", "Receivables",
               "Days of sales owed"], rows))
    return out + source("SEC filings (Nvidia)",
                        "https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK=0001045810")


DSO_LOOKBACK = 12  # quarters: a three-year high in days of sales owed


def days_owed(rev, ar):
    """{quarter end: days of sales owed}: receivables ÷ the quarter's revenue × days in the quarter."""
    return {e: ar[e] / rev[e] * days_between(p, e) for p, e in zip(rev, list(rev)[1:])
            if e in ar and consecutive([p, e])}


def at_three_year_high(dso, i):
    """Whether the i-th quarter is above the DSO_LOOKBACK before it; None when they aren't all there."""
    ends = list(dso)
    before = ends[i - DSO_LOOKBACK:i]
    if i < DSO_LOOKBACK or not consecutive(before + [ends[i]]):
        return None
    return dso[ends[i]] > max(dso[e] for e in before)


def receivables_history(dso):
    """A sentence on the earlier quarters that set a three-year high, if there were any."""
    ends = list(dso)
    tested = [(e, at_three_year_high(dso, i)) for i, e in enumerate(ends)]
    past = [f"{date.fromisoformat(e):%b %Y}" for e, high in tested[:-1] if high]
    if not past:
        return ""
    first = next(e for e, high in tested if high is not None)
    return (f" Since {first[:4]} a three-year high has happened in {and_list(past)}. Nvidia's revenue went on to fall "
            "from late 2018 and from mid-2022.")


def receivables_line(rev, ar, err=None):
    """Warning line for Nvidia's days of sales outstanding: receivables at quarter end ÷ the
    quarter's revenue × days in the quarter, against its high over the previous three years."""
    dso = days_owed(rev, ar)
    ends = list(dso)
    rule = ("A new three-year high can mean Nvidia is giving customers longer to pay, or only that sales came late in the "
            "quarter.")
    test = f"Nvidia's days of sales owed are higher than at each of the {DSO_LOOKBACK} quarter ends before"
    last = list(rev)[-1] if rev else None
    if err or last not in dso:
        return line(rule, None, f"Nvidia's receivables couldn't be read today ({esc(err)})." if err
                    else f"Nvidia hasn't filed receivables for the quarter to {day(last)}.", test)
    i = len(ends) - 1
    verdict = at_three_year_high(dso, i)
    if verdict is None:
        return line(rule, None, "A quarter is missing from the last three years of figures.", test)
    high = max(ends[i - DSO_LOOKBACK:i], key=dso.get)
    return line(rule, verdict,
                f"Customers owed {dso[last]:.1f} days of sales on {day(last)}. The previous three-year high was "
                f"{dso[high]:.1f}, on {day(high)}.", test, dso[last] / dso[high])


NVDA_FINANCING = [  # XBRL concept, what the figure is, a short name for sentences
    ("EquitySecuritiesWithoutReadilyDeterminableFairValueAmount", "Stakes in private companies",
     "stakes in private companies"),
    ("EquitySecuritiesFvNi", "Shares in listed companies", "shares in listed companies"),
    ("GuaranteeObligationsMaximumExposure", "Guarantees, at the most it could owe", "guarantees"),
]


def block_nvidia_financing():
    """Circular funding: what Nvidia has put into, or promised on behalf of, other companies, many
    of them its customers, and whether those stakes are gaining or losing value."""
    fetched = per_item(NVDA_FINANCING, lambda it: f"Nvidia's {it[2]}",
                       lambda it: point_in_time(sec_concept_or_empty(NVDA_CIK, it[0])))
    rows, latest, notes, kept = [], {}, "", {}
    for (concept, what, short), series, err in fetched:
        rows.append(["Nvidia", esc(what)] + then_and_now(series, err))
        if err or not series:
            continue
        kept[concept] = series
        last = list(series)[-1]
        latest[concept] = (last, series[last])
        note = stale(last, f"Nvidia's {short}", 400)
        notes = notes or note
        if note:
            rows[-1][-1] += " *"
    rows += other_guarantees()
    out = table(["Company", "What its filings show", "Latest", "About a year earlier", "Change"], rows)
    newest = max((d for d, _ in latest.values()), default=None)
    together = sum(v for d, v in latest.values() if d == newest)
    scale = ""
    try:  # revenue only gives a sense of scale, so it shouldn't take the rest down with it
        rev = quarterly_flows(sec_concept(NVDA_CIK, "Revenues"))
        ends = list(rev)[-4:]
        counted = [short for c, _, short in NVDA_FINANCING if latest.get(c, ("",))[0] == newest]  # not all have this date
        if newest and len(ends) == 4 and consecutive(ends) and len(counted) > 1:
            scale = (f" On {day(newest)} Nvidia's {and_list(counted)} came to ${together / 1e9:,.0f}B, against "
                     f"${sum(rev[e] for e in ends) / 1e9:,.0f}B of revenue over the last four quarters.")
    except Exception as e:
        print(f"ERROR in Nvidia revenue (for scale): {e!r}", file=sys.stderr)
    rule = ("Nvidia invests in some of its customers and guarantees their leases, so it pays for part of its own sales. A "
            "quarterly loss on its investments means the companies it backs are being marked down.")
    test = "Nvidia reported a net loss on its investments for its newest quarter"
    try:
        gains, err = quarterly_flows(sec_concept_or_empty(NVDA_CIK, "GainLossOnInvestments")), None
    except Exception as e:
        print(f"ERROR in Nvidia investment gains: {e!r}", file=sys.stderr)
        gains, err = {}, short_error(e)
        warn(f"Could not read Nvidia's gains and losses on investments today ({err}).")
    ends = list(gains)
    gain = lambda e: f"a {'loss' if gains[e] < 0 else 'gain'} of ${abs(gains[e]) / 1e9:,.1f}B"
    if not ends:
        out += line(rule, None, (f"Nvidia's investment gains and losses couldn't be read today ({esc(err)})."
                                 if err else "Nvidia doesn't tag its investment gains and losses."), test)
    elif (TODAY - date.fromisoformat(ends[-1])).days > SEC_STALE_DAYS:
        out += line(rule, None, f"The newest figure is for the quarter to {day(ends[-1])}.", test)
    else:
        held = sum(latest[c][1] for c, *_ in NVDA_FINANCING[:2] if c in latest)  # the stakes, not the guarantees
        out += line(rule, gains[ends[-1]] < 0,
                    f"Nvidia had {gain(ends[-1])} on its investments in the quarter to {day(ends[-1])}"
                    + (f", after {gain(ends[-2])} the quarter before." if len(ends) > 1 and consecutive(ends[-2:]) else "."), test,
                    any_fall(gains[ends[-1]] / held * 100 if held else 0))
    cell = lambda v: "" if v is None else f"{v / 1e9:,.2f}"
    history = joined([kept.get(c, {}) for c, *_ in NVDA_FINANCING] + [gains])[-HISTORY_QUARTERS:] if kept or gains else []
    out += background(
        "Nvidia sells chips to companies it also invests in or guarantees, so some of its sales are paid for with its own "
        f'money. <a href="{HEMPTON_URL}">John Hempton</a> says "circular funding has almost always been bad news in finance", '
        f"though he thinks this spending is real.{scale}",
        "These are Nvidia's own totals, not split by company, and not every company is a customer. The guarantees are the most "
        "Nvidia could owe. They cover land, power and building leases for AI data center operators if they default. Gains "
        "include paper gains when a private company raises money at a higher price."
        + notes.replace(" The newest", " * The newest", 1),
        "According to Groundbreaker, Alphabet backs Fluidstack's leases for Anthropic and Broadcom stands behind the companies "
        "that finance Anthropic's chips. Like Nvidia, they lend their own credit to deals that couldn't get it on their own, "
        "so when their credit default swaps widen, everything they back is worth less.",
        "<p>What Nvidia has tagged by date, in $ billions. The guarantees aren't tagged every quarter.</p>" if history else "",
        table(["Date"] + [what for _, what, _ in NVDA_FINANCING] + ["Gain or loss on investments in the quarter"],
              [[d] + [cell(v) for v in vs] for d, *vs in history]) if history else "")
    return out + source("SEC filings", "https://www.sec.gov/edgar/search/")


def other_guarantees():
    """Table rows for the guarantees that Alphabet and Broadcom tag the same way as Nvidia, the most
    each could owe."""
    return [[name, "Guarantees, at the most it could owe"] + then_and_now(series, err)
            for (_, _, name), series, err in per_item(
                GUARANTORS, lambda it: f"{it[2]}'s guarantees",
                lambda it: point_in_time(sec_concept_or_empty(it[1], "GuaranteeObligationsMaximumExposure")))]


def block_backlog():
    rows, history, crossed, unknown, missing, panels, dips, dipped, notes = [], [], [], [], [], [], [], [], ""
    fetched = per_item(BACKLOG, lambda it: f"{it[0]}'s backlog",
                       lambda it: point_in_time(sec_concept(it[1], "RevenueRemainingPerformanceObligation")))
    for (ticker, _), rpo, err in fetched:
        if err or not rpo:
            missing.append(ticker)
            rows.append([ticker, not_available(err), "n/a", "n/a"])
            continue
        ends = list(rpo)
        q = [(rpo[e] / rpo[p] - 1) * 100 if consecutive([p, e]) else None  # None: a quarter is missing
             for p, e in zip(ends, ends[1:])]
        prior = year_earlier(rpo, ends[-1])
        yoy = (rpo[ends[-1]] / prior - 1) * 100 if prior else None
        if (yoy is not None and yoy < 0) or (len(q) >= 2 and None not in q[-2:] and q[-1] < 0 and q[-2] < 0):
            crossed.append(ticker)
        elif None in q[-2:]:
            unknown.append(ticker)
        elif q and q[-1] < 0:
            dipped.append(ticker)
        worst = min(((c, e) for c, e in zip(q, ends[1:]) if c is not None), default=None)
        if worst and worst[0] < 0:
            dips.append(f"{worst[0]:.1f}% at {ticker} in {date.fromisoformat(worst[1]):%B %Y}")
        notes += stale(ends[-1], f"{ticker}'s backlog")
        last6 = ends[-6:]
        panels.append((ticker, last6, [rpo[e] / 1e9 for e in last6]))
        rows.append([ticker, esc(ends[-1]), pct(q[-1], True) if q else "n/a", pct(yoy, True)])
        for e, c in list(zip(ends, [None] + q))[-HISTORY_QUARTERS:]:
            before = year_earlier(rpo, e)
            history.append([ticker, e, f"{rpo[e] / 1e9:,.1f}", pct(c), pct((rpo[e] / before - 1) * 100 if before else None)])
    # each on its own scale, because what counts is whether a company's own backlog falls
    out = for_page('<p class="muted">In $ billions, by quarter. Each chart has its own scale.</p><div class="multiples">'
                   + "".join(f"<div><h5>{AGENCY_RATINGS[t][0]} ({t})</h5>" + column_chart(
                       ends, [("Backlog", SERIES[0], v)], money_b, tip=money_tip,
                       aria=f"{t} contract backlog, last six quarters") + "</div>" for t, ends, v in panels) + "</div>")
    out += table(["Company", "Latest quarter", "vs the quarter before", "vs a year earlier"], rows)
    out += line(
        "Backlog is work customers have signed for but not yet received. One dip is normal, but two in a row or a fall from a "
        "year earlier isn't.",
        True if crossed else (None if unknown or missing else False),
        (f"Backlog is down on a year earlier, or has fallen two quarters running, at {and_list(crossed)}."
         if crossed else "")
        + (f" Backlog dipped in the latest quarter at {and_list(dipped)}." if dipped else "")
        + (f" A quarter is missing from {and_list(unknown)}'s latest figures." if unknown else "")
        + unavailable(missing) + notes,
        "any one company's backlog is lower than a year earlier, or fell in each of its last two quarters", len(crossed))
    out += background(
        "Much of this backlog is reportedly computing power promised to OpenAI and Anthropic, like OpenAI's $300B deal with "
        "Oracle, so a lasting fall can mean those deals are being cut back. CoreWeave's backlog also secures its GPU loans.",
        "The figure is each company's remaining performance obligation, the part of its signed contracts it hasn't yet "
        "recorded as revenue. It covers all of a company's business, not only AI. One quarter's dip isn't "
        "enough for a warning, since backlog shrinks as work is delivered."
        + (f" The biggest one-quarter falls so far were {and_list(dips)}." if dips else ""),
        f"<p>Up to {HISTORY_QUARTERS} quarters for each company:</p>",
        table(["Company", "Quarter ending", "Backlog ($B)", "vs the quarter before", "vs a year earlier"], history))
    return out + source("SEC filings", "https://www.sec.gov/edgar/search/")


def drive_maker(cik, first):
    """{quarter end: (revenue, gross margin in %, inventory or None)} from the quarter ending `first` on."""
    rev, cost = (quarterly_flows(sec_concept(cik, c)) for c in (HDD_REVENUE, HDD_COST))
    stock = point_in_time(sec_concept(cik, "InventoryNet"))
    return {e: (v, (1 - cost[e] / v) * 100, stock.get(e)) for e, v in rev.items() if e >= first and e in cost}


def margin_drop(quarters, i):
    """Points by which the i-th quarter's gross margin is below its best of the four quarters before
    (negative when it's above); None when those four aren't all there."""
    ends = list(quarters)
    before = ends[max(i - 4, 0):i]
    if len(before) < 4 or not consecutive(before + [ends[i]]):
        return None
    return max(quarters[e][1] for e in before) - quarters[ends[i]][1]


def margin_history(name, quarters):
    """Sentences on how often a drive maker has been past the warning line."""
    ends = list(quarters)
    drops = {e: d for i, e in enumerate(ends) if (d := margin_drop(quarters, i)) is not None}
    past = [e for e in drops if drops[e] >= HDD_MARGIN_DROP_PTS]
    if not past:
        return ""
    return (f" {name} was past the line in {len(past)} of the {len(drops)} quarters from {date.fromisoformat(min(drops)):%B %Y} "
            f"to {date.fromisoformat(max(drops)):%B %Y}, most recently in {date.fromisoformat(past[-1]):%B %Y}.")


def block_hard_drives():
    """Whether hard drives are still scarce, from what their makers earn on them."""
    rows, history, crossed, unknown, missing, margins, below, notes, past, worst = [], [], [], [], [], [], [], "", "", 0
    for (name, *_), quarters, err in per_item(HDD_MAKERS, lambda it: f"{it[0]}'s revenue and costs",
                                              lambda it: drive_maker(it[1], it[2])):
        if err or not quarters:
            missing.append(name)
            rows.append([name, not_available(err)] + ["n/a"] * 4)
            continue
        ends = list(quarters)
        last = ends[-1]
        revenue, margin, _ = quarters[last]
        drop = margin_drop(quarters, len(ends) - 1)
        past += margin_history(name, quarters)
        yoy = lambda e: pct((quarters[e][0] / prior - 1) * 100
                            if (prior := year_earlier({x: q[0] for x, q in quarters.items()}, e)) else None, True)
        low = drop is not None and drop >= HDD_MARGIN_DROP_PTS
        if drop is None:
            unknown.append(name)
        else:
            worst = max(worst, drop)
            if low:
                crossed.append(name)
            margins.append(f"{margin:.1f}% at {name}")
            if drop > 0:
                below.append(f" {name}'s is {drop:.1f} points below its best of the four quarters before.")
        notes += stale(last, f"{name}'s revenue")
        shown = f"{margin:.1f}%"
        rows.append([name, esc(last), f"${revenue / 1e9:.2f}B", yoy(last), f'<span class="bad">{shown}</span>' if low else shown,
                     f"{margin + drop:.1f}%" if drop is not None else "n/a"])
        for e in ends[-HISTORY_QUARTERS:]:
            v, m, stock = quarters[e]
            history.append([name, e, f"{v / 1e9:.2f}", yoy(e), f"{m:.1f}%", f"{stock / 1e9:.2f}" if stock else ""])
    out = table(["Company", "Latest quarter", "Revenue", "vs a year earlier", "Gross margin", "Best of the four quarters before"],
                rows)
    out += line(
        "While data centers buy every drive they can get, the makers can keep raising prices. "
        f"A margin {HDD_MARGIN_DROP_PTS} points below its recent best would suggest that's ending.",
        True if crossed else (None if unknown or missing else False),
        (f"Gross margin was {and_list(margins)}." if margins else "")
        + ("".join(below) or (" Both are higher than in any of the four quarters before." if len(margins) == 2 else ""))
        + (f" {and_list(unknown)} {'hasn' if len(unknown) == 1 else 'haven'}'t filed five consecutive quarters." if unknown else "")
        + unavailable(missing) + notes,
        f"either company's gross margin in its newest quarter is {HDD_MARGIN_DROP_PTS} points or more below its highest in the "
        "four quarters before", worst / HDD_MARGIN_DROP_PTS)
    out += background(
        'In December 2026 <a href="https://www.techpowerup.com/355785/seagate-sold-out-its-2027-hdd-production-sees-room-for-'
        'higher-prices">the press reported</a> that Seagate had sold out its 2027 production of hard drives for data centers '
        "and saw room to raise prices further. "
        "If AI spending slows, orders for drives should slow too. Being sold out isn't a figure the companies file, so this "
        "section follows their margins, and the section on hard drive news looks for reports of orders or prices being cut.",
        "Gross margin is the share of revenue left after the cost of making the drives. It's worked out here from the revenue "
        "and cost of sales in SEC filings, so it can differ slightly from the adjusted figure in the companies' press releases.",
        "In the last slump Seagate crossed this line in the quarter to April 1, 2022, and its quarterly revenue nearly halved "
        "by September 2023. Hard drives have always gone through booms and slumps, though. A warning here means more "
        f"when other sections show one too.{past}",
        "These figures cover all the drives the companies sell, not only those for data centers. Western Digital's start in March "
        "2025 because it split off its flash memory business, Sandisk, that February. Toshiba, the third maker, doesn't file "
        "with the SEC.",
        f"<p>Up to {HISTORY_QUARTERS} quarters for each company, with revenue and inventories in $ billions. Rising inventories "
        "can mean drives are no longer selling as fast as they're made.</p>",
        table(["Company", "Quarter ending", "Revenue", "vs a year earlier", "Gross margin", "Inventories"], history))
    return out + source("SEC filings", "https://www.sec.gov/edgar/search/")


def block_commitments():
    brief, rows, history = [], [], []
    fetched = per_item(COMMITMENTS, lambda it: f"{it[0]}'s commitments",
                       lambda it: point_in_time(sec_concept_or_empty(it[1], it[2])))
    for (ticker, _, _, what), series, err in fetched:
        if err or not series:
            state = not_available(err) if err else "not reported"
            brief.append([ticker, esc(what), state, "n/a"])
            rows.append([ticker, esc(what), state, "n/a", "n/a"])
            continue
        last = list(series)[-1]
        earlier = [(e, v) for e, v in series.items() if 300 <= days_between(e, last) <= 460]
        prev = earlier[-1] if earlier else None
        note = stale(last, f"{ticker}'s commitments", 400)  # some are tagged only once a year
        change = (f"×{series[last] / prev[1]:.1f}" if prev and prev[1] > 0 else "n/a") + (" *" if note else "")
        brief.append([ticker, esc(what), f"${series[last] / 1e9:,.0f}B ({esc(last)})", change])
        rows.append([ticker, esc(what), f"${series[last] / 1e9:,.1f}B ({esc(last)})",
                     f"${prev[1] / 1e9:,.1f}B ({esc(prev[0])})" if prev else "n/a", change])
        history += [[ticker, e, f"{v / 1e9:,.2f}"] for e, v in list(series.items())[-HISTORY_QUARTERS:]]
    out = for_page(table(["Company", "What it is", "Latest", "Change over a year"], brief))
    out += for_llms(table(["Company", "What the filing says it is", "Latest", "About a year earlier", "Change"], rows))
    out += no_line("The companies have promised to pay these amounts, but they don't appear as debt on their balance sheets. "
                   "There's no set warning level.")
    out += background(
        "These include leases on data centers that haven't started yet and long-term supply deals. Ares counts about $3 "
        "trillion of them at the eight biggest AI companies. There's no warning level for this one. The sign to look for is "
        "commitments that keep growing much faster than cash flow.",
        "Each company tags something different, so compare each with its own past and not with the others. Microsoft and "
        "Amazon don't tag a comparable figure, and some of Alphabet's, Oracle's and Nvidia's commitments only appear in the "
        "text of their filings, where this page can't read them. * marks a figure that hasn't been updated for over a year.",
        "<p>Every figure tagged so far, in $ billions:</p>" if history else "",
        table(["Company", "Date", "Commitments ($B)"], history) if history else "")
    return out + source("SEC filings", "https://www.sec.gov/edgar/search/")


def gpu_other_ways(slug, name, on_demand):
    """One GPU's spot and one-year prices: {row (for llms.txt), price, reserved, change (over 13 weeks,
    or None), worst (the worst such change so far, or None), spot and year ([(week, price, sellers)])}."""
    since = lambda weeks: [w for w in weeks if w[0] >= GPU_START.isoformat()]
    spot, year = since(gpu_weekly(slug, "SPOT")), since(gpu_weekly(slug, "RESERVATION", "12"))
    out = dict(row=[name, "no spot listings", "n/a", "n/a", "n/a"], price="none", reserved="n/a", change=None, worst=None,
               spot=spot, year=year)
    reserved = "n/a"
    if year:
        out["reserved"] = reserved = f"${year[-1][1]:.2f}"
        if on_demand.get(year[-1][0]):
            reserved += f", {year[-1][1] / on_demand[year[-1][0]] * 100:.0f}% of on-demand"
    if spot:
        week, price, sellers = spot[-1]
        changes = [gpu_change(spot, date.fromisoformat(d), 13, GPU_SPOT_MIN_SELLERS) for d, _, _ in spot]
        share = f"{price / on_demand[week] * 100:.0f}%" if on_demand.get(week) else "n/a"
        c13 = changes[-1]
        bad = c13 is not None and c13 <= -GPU_SPOT_DROP_13W_PCT
        shown = f'<span class="bad">{pct(c13)}</span>' if bad else pct(c13) if c13 is not None else "too few sellers"
        out.update(price=f"${price:.2f}", change=c13, shown=shown, worst=min((c for c in changes if c is not None), default=None))
        out["row"] = [name, f"${price:.2f} from {sellers} sellers", share, shown, pct(out["worst"])]
    out["row"].append(reserved)
    return out


def block_gpu_prices():
    brief, rows, crossed, lines, changes, worst_text, missing, weekly = [], [], [], [], [], [], [], []
    spot_rows, spot_crossed, spot_changes, spot_worst, spot_thin = [], [], [], [], []
    fetched = per_item(GPU_MODELS, lambda it: f"{it[1]} rental prices",
                       lambda it: [w for w in gpu_weekly(it[0]) if w[0] >= GPU_START.isoformat()])
    for i, ((slug, name), weeks, err) in enumerate(fetched):
        if err or len(weeks) < 2:
            missing.append(name)
            brief.append([name, not_available(err)] + ["n/a"] * 4)
            rows.append([name, not_available(err), "n/a", "n/a", "n/a", "n/a", "n/a"])
            continue
        try:  # the spot prices shouldn't take the on-demand line down with them
            other = gpu_other_ways(slug, name, {w: p for w, p, _ in weeks})
        except Exception as e:
            print(f"ERROR in {name} spot prices: {e!r}", file=sys.stderr)
            warn(f"Could not read {name} spot prices today ({short_error(e)}).")
            other = dict(row=[name, not_available()] + ["n/a"] * 4, price=not_available(), reserved="n/a", change=None,
                         worst=None, spot=[], year=[])
        spot_rows.append(other["row"])
        spot13, worst_spot = other["change"], other["worst"]
        if spot13 is None:
            spot_thin.append(name)
        else:
            spot_changes.append(spot13)
            if spot13 <= -GPU_SPOT_DROP_13W_PCT:
                spot_crossed.append(name)
        if worst_spot is not None:
            spot_worst.append(f"{worst_spot:+.1f}% for {name}")
        lines.append((name, SERIES[i], [(w, p) for w, p, _ in weeks]))
        week, price, providers = weeks[-1]
        avg = lambda j: st.mean(p for _, p, _ in weeks[j - GPU_AVG_WEEKS + 1:j + 1])  # 4-week average ending at week j

        def change(n, j=len(weeks) - 1):
            return (avg(j) / avg(j - n) - 1) * 100 if j - n >= GPU_AVG_WEEKS - 1 else None

        c13 = change(13)
        if c13 is not None:
            changes.append(c13)
            if c13 <= -GPU_DROP_13W_PCT:
                crossed.append(name)
        worst = min((change(13, j) for j in range(13 + GPU_AVG_WEEKS - 1, len(weeks))), default=None)
        if worst is not None:
            worst_text.append(f"{worst:+.1f}% for {name}")
        mix = ", a big change from the week before" if abs(providers - weeks[-2][2]) > 0.2 * weeks[-2][2] else ""
        shown = f'<span class="bad">{pct(c13)}</span>' if name in crossed else pct(c13)
        brief.append([name, f"${price:.2f}", shown, other["price"], other.get("shown", "n/a"), other["reserved"]])
        rows.append([
            name, f"${price:.2f}", f"{esc(week)}, {providers} providers{mix}", pct(change(4)), shown,
            pct(worst), pct((avg(len(weeks) - 1) / avg(GPU_AVG_WEEKS - 1) - 1) * 100),
        ])
        by = [{w: (p, n) for w, p, n in series} for series in (weeks, other["spot"], other["year"])]
        weekly += [[name, w] + [x for s in by for x in ((f"{s[w][0]:.2f}", s[w][1]) if w in s else ("", ""))]
                   for w in sorted(set().union(*by))]
    fmt = lambda v, tick=False: f"${v:.0f}" if tick else f"${v:.2f}"
    out = for_page(
        '<p class="muted">The median price to rent one GPU on demand, in dollars per hour. Fewer than 10 providers listed '
          "the B300 before August 10, 2026, so its early prices are less reliable.</p>"
        + f'<div class="wide">{line_chart(lines, fmt, aria="Weekly median GPU rental prices")}</div>'
        + f'<div class="narrow">{line_chart(lines, fmt, w=380, h=260, aria="Weekly median GPU rental prices")}</div>'
        + table(["$ per hour", "On demand", "13-week change", "Spot", "13-week change", "Reserved for a year"], brief))
    out += for_llms(table(["GPU", "Latest weekly median ($/hour)", "Week", "4-week change", "13-week change",
                           "Worst 13-week change", f"Change since {day(GPU_START)}"], rows))
    ranged = lambda kind, v: (f"The {kind} price changed by {v[0]:+.1f}% over 13 weeks." if len(v) == 1 else
                              f"Changes in {kind} prices over 13 weeks run from {min(v):+.1f}% to {max(v):+.1f}%." if v else "")
    out += line(
        f"When rents fall, so does the value of the chips behind GPU loans. The limit is {GPU_DROP_13W_PCT}% over 13 weeks.",
        True if crossed else (None if missing else False),
        (f"The on-demand price fell {GPU_DROP_13W_PCT}% or more over 13 weeks for {and_list(crossed)}."
         if crossed else ranged("on-demand", changes)) + unavailable(missing),
        f"any GPU's average on-demand price over the last {GPU_AVG_WEEKS} weeks is {GPU_DROP_13W_PCT}% or more below its "
        f"average over the {GPU_AVG_WEEKS} weeks ending 13 weeks earlier", -min(changes, default=0) / GPU_DROP_13W_PCT)
    if spot_rows:
        out += for_llms("<h4>Spot and reserved prices</h4>" + table(
            ["GPU", "Latest weekly spot median ($/hour)", "Spot as % of on-demand", "13-week change",
             "Worst 13-week change", "Reserved for a year"], spot_rows))
        out += line(
            f"Spare capacity shows up in spot prices first. They swing more, so the limit is a fall of {GPU_SPOT_DROP_13W_PCT}%.",
            True if spot_crossed else (False if spot_changes else None),
            (f"The spot price fell {GPU_SPOT_DROP_13W_PCT}% or more over 13 weeks for {and_list(spot_crossed)}."
             if spot_crossed else ranged("spot", spot_changes))
            + (f" The 13-week change isn't shown for {and_list(spot_thin)}, which had fewer than {GPU_SPOT_MIN_SELLERS} "
               "spot sellers in some of the weeks compared." if spot_thin else ""),
            f"any GPU's average spot price over the last {GPU_AVG_WEEKS} weeks is {GPU_SPOT_DROP_13W_PCT}% or more below its "
            f"average over the {GPU_AVG_WEEKS} weeks ending 13 weeks earlier, with {GPU_SPOT_MIN_SELLERS} or more sellers in "
            "every one of those weeks", -min(spot_changes, default=0) / GPU_SPOT_DROP_13W_PCT)
    out += background(
        "These are advertised prices to rent one GPU for an hour. On demand means no commitment. Spot capacity also has no "
        "commitment but can be taken back at any time, so it's what providers couldn't sell any other way. Reserved means a "
        "one-year commitment. Each provider counts once in a week's median, sold-out listings are left out, and the current "
        "week is left out until it's complete. The median shifts as providers come and go, so the tables give the number "
        "of providers.",
        f"Changes compare averages over {GPU_AVG_WEEKS} weeks, because single weeks jump around when listings sell out. Since "
        f"{day(GPU_START)}, when the price data became automated, the worst 13-week changes in on-demand prices were "
        f"{and_list(worst_text) or 'not available'}. Spot prices are only compared when every week in both averages had at "
        f"least {GPU_SPOT_MIN_SELLERS} sellers."
        + (f" The worst 13-week changes in spot prices were {and_list(spot_worst)}." if spot_worst else "")
        + " Fewer than 10 providers listed the B300 before August 10, 2026, so its prices before then are less reliable.",
        "Falling rents mean the chips backing GPU loans are losing value faster than lenders expected. Ares notes that H100 "
        "rents fell from about $8.50 an hour to $3.00 between 2023 and 2025, and Nvidia now brings out a new generation of "
        f'chips about every year. <a href="{HEMPTON_URL}">John Hempton</a>\'s argument is that computing power is expensive '
        "to build, cheap to run and much the same whoever sells it, so once there's more than buyers want, the price falls "
        "toward the cost of running it. He thinks today's shortage will be over within two years at the rate things are "
        "being built.",
        "<p>Weekly medians in dollars per hour, with how many providers each is based on:</p>",
        table(["GPU", "Week of", "On demand", "Providers", "Spot", "Spot sellers", "Reserved for a year",
               "Providers reserving for a year"], weekly))
    return out + (
        '<p class="muted">Source: <a href="https://getdeploying.com/dataset/gpu-prices">GetDeploying</a>, licensed '
        '<a href="https://creativecommons.org/licenses/by/4.0/">CC BY 4.0</a></p>')


# ---------- size of the build-out ----------
# US private investment in computers, communications equipment and software as a share of GDP, from
# the national accounts (BEA, via FRED), back to 1990 so that the telecom boom is on the same chart.

BUILDOUT = [  # FRED series, what it is, short name for the chart
    ("A679RC1Q027SBEA", "Computers, communications equipment and software", "Total"),
    ("B935RC1Q027SBEA", "Computers and their peripherals alone", "Computers"),
]
BUILDOUT_FROM = "1990-01-01"
BUILDOUT_STALE_DAYS = 250  # a quarter is first estimated a month after it ends and stays the newest for three more


def quarter_name(d):
    """ "Q3 2026" for a date in that quarter (FRED dates a quarter by its first day)."""
    d = date.fromisoformat(d) if isinstance(d, str) else d
    return f"Q{(d.month - 1) // 3 + 1} {d.year}"


def drop_episodes(points, limit, window=8):
    """[(first date, last date, deepest drop)] for runs of quarters in which the value is at least
    `limit` below its high over that quarter and the `window` quarters before it."""
    episodes, run = [], None
    for i in range(window, len(points)):
        d, v = points[i]
        drop = max(x for _, x in points[i - window:i + 1]) - v
        if drop >= limit:
            run = [d, d, drop] if run is None else [run[0], d, max(run[2], drop)]
        elif run:
            episodes.append(tuple(run))
            run = None
    if run:
        episodes.append(tuple(run))
    return episodes


def block_buildout():
    gdp = dict(fred_series("GDP", scale=1))

    def share(item):
        pts = [(d, v / gdp[d] * 100) for d, v in fred_series(item[0], scale=1) if d in gdp and d >= BUILDOUT_FROM]
        if len(pts) < 12:
            raise RuntimeError(f"too little history for {item[0]}")
        return pts

    rows, lines, missing, verdict, detail, history, notes, drop = [], [], [], None, "", "", "", 0
    fetched = per_item(BUILDOUT, lambda it: f"FRED series {it[0]}", share)
    for i, ((sid, name, short), pts, err) in enumerate(fetched):
        if err:
            missing.append(name)
            rows.append([esc(name), not_available(err), "n/a", "n/a", "n/a"])
            continue
        d, v = pts[-1]
        if (TODAY - date.fromisoformat(d)).days > BUILDOUT_STALE_DAYS:
            warn(f"FRED's newest figure for {name.lower()} is for {quarter_name(d)}.")
            notes = f" The newest figures are for {quarter_name(d)}, which is unusually old."
        boom = max((p for p in pts if "1995" <= p[0] < "2003"), key=lambda p: p[1], default=None)
        rows.append([esc(name), f"{v:.2f}% in {quarter_name(d)}", f"{pts[-5][1]:.2f}%",
                     f"{boom[1]:.2f}% in {quarter_name(boom[0])}" if boom else "n/a",
                     f"{v - boom[1]:+.2f} points" if boom else "n/a"])
        lines.append((short, SERIES[i], pts))
        if i == 0:  # the line is drawn on the broad measure
            high = max(pts[-9:], key=lambda p: p[1])
            drop = high[1] - v
            verdict = drop >= BUILDOUT_DROP_PTS
            detail = (f"Investment was {v:.2f}% of GDP in {quarter_name(d)}, " + ("its highest in two years."
                      if high[0] == d else f"{high[1] - v:.2f} points below its two-year high of {high[1]:.2f}% "
                      f"in {quarter_name(high[0])}."))
            past = [e for e in drop_episodes(pts, BUILDOUT_DROP_PTS) if e[1] != d]
            since = date.fromisoformat(pts[8][0]).year
            times = {1: "once", 2: "twice"}.get(len(past), f"{len(past)} times")
            history = (f" That hasn't happened since {since}." if not past else
                       f" Since {since} that's happened {times}, "
                       + and_list(f"from {quarter_name(a)} to {quarter_name(b)}" for a, b, _ in past)
                       + f", with the deepest fall {max(x for *_, x in past):.2f} points.")
    fmt = lambda v, tick=False: f"{v:.0f}%" if tick else f"{v:.1f}%"
    out = for_page('<p class="muted">US business investment in computers, communications equipment and software as a share of '
                   "GDP, with computers on their own below.</p>")
    aria = "US investment in computers, communications equipment and software as a share of GDP since 1990"
    dates = dict(when=quarter_name, head="Quarter", cell=quarter_name)
    out += (f'<div class="wide">{line_chart(lines, fmt, years=5, aria=aria, **dates)}</div>'
            f'<div class="narrow">{line_chart(lines, fmt, w=380, h=260, years=10, aria=aria, **dates)}</div>')
    out += for_llms(table(["Investment as % of GDP", "Latest", "A year earlier", "Peak of the 1990s boom",
                           "Change since that peak"], rows))
    out += line(
        f"A drop of {BUILDOUT_DROP_PTS} points of GDP from the two-year high would mean the build-out has turned. These "
        "figures cover the whole economy, so they move slowly.",
        verdict, (detail or unavailable(missing[:1])) + notes,
        f"investment in computers, communications equipment and software is {BUILDOUT_DROP_PTS} points of GDP or more below "
        "its highest share in the newest quarter and the eight before it", drop / BUILDOUT_DROP_PTS)
    out += background(
        "This is private investment in computers, communications equipment and software from the national accounts, divided "
        "by GDP. Both are seasonally adjusted yearly rates. The chart's second line is computers and their peripherals "
        "alone. The figures come out about a month after a quarter ends and are revised later.",
        f"A fall counts when the share is {BUILDOUT_DROP_PTS} points or more below its high of that quarter and the eight "
        f"before it.{history} These are economy-wide figures, so they confirm a downturn more than predict one.",
        f'<a href="{HEMPTON_URL}">John Hempton</a> compares the AI boom with the fiber optic boom of the late 1990s, which '
        'changed the world even though "more or less every penny that was ever invested in fiber optics went to zero".')
    return out + source("US Bureau of Economic Analysis, via FRED", "https://fred.stlouisfed.org/series/A679RC1Q027SBEA")


# ---------- businesses using AI ----------
# The Census Bureau's Business Trends and Outlook Survey asks a panel of US businesses every two
# weeks whether they used AI in the last two weeks. Its national estimates come as one small
# spreadsheet with every survey so far; an .xlsx is a zip of XML files, read here directly.

BTOS_URL = "https://www.census.gov/hfp/btos/downloads/National.xlsx"
BTOS_STALE_DAYS = 45  # surveys end every two weeks and are published about two weeks later
XLSX = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
XLSX_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
BTOS_USE = re.compile(r"did this business use .*intelligence", re.I)
BTOS_NEXT = re.compile(r"during the next six months, do you think this business will be using .*intelligence", re.I)
BTOS_HEADCOUNT = re.compile(r"affect the number of employees \(total headcount\)", re.I)


def xlsx_rows(body, sheet):
    """[{column letter: text}] for the rows of one named sheet of an .xlsx file (empty cells left out)."""
    with zipfile.ZipFile(io.BytesIO(body)) as z:
        shared = []
        if "xl/sharedStrings.xml" in z.namelist():
            shared = ["".join(t.text or "" for t in si.iter(XLSX + "t"))
                      for si in ET.fromstring(z.read("xl/sharedStrings.xml")).iter(XLSX + "si")]
        rels = {r.get("Id"): r.get("Target") for r in ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))}
        target = next((rels.get(s.get(XLSX_REL)) for s in ET.fromstring(z.read("xl/workbook.xml")).iter(XLSX + "sheet")
                       if s.get("name") == sheet), None)
        if not target:
            raise RuntimeError(f'the spreadsheet has no sheet named "{sheet}"')
        rows = []
        for row in ET.fromstring(z.read(target.lstrip("/") if target.startswith("/") else "xl/" + target)).iter(XLSX + "row"):
            cells = {}
            for c in row.iter(XLSX + "c"):
                col = re.match(r"[A-Z]+", c.get("r") or "")
                if c.get("t") == "inlineStr":
                    text = "".join(t.text or "" for t in c.iter(XLSX + "t"))
                else:
                    text = c.findtext(XLSX + "v")
                    if text is not None and c.get("t") == "s":
                        text = shared[int(text)]
                if col and text not in (None, ""):
                    cells[col.group(0)] = text
            rows.append(cells)
    return rows


def btos():
    """({(question, answer): {survey: % of businesses}}, {survey: last day of its collection
    period}) from the survey's national estimates. A survey is named by year and fortnight, e.g.
    "202622"; a "." in the spreadsheet means the question wasn't asked or published then."""
    def check(url, body):
        if not body.startswith(b"PK"):
            raise not_data(url, body)
    body = fetch(BTOS_URL, check=check)
    est = xlsx_rows(body, "Response Estimates")
    col = {v.strip().lower(): k for k, v in est[0].items()} if est else {}
    if "question" not in col or "answer" not in col:
        raise RuntimeError("the survey spreadsheet's layout has changed (no Question and Answer columns)")
    answers = {}
    for r in est[1:]:
        q, a = r.get(col["question"]), r.get(col["answer"])
        if q and a:
            answers[(q, a)] = {survey: float(r[c].rstrip("%")) for c, survey in est[0].items()
                               if re.fullmatch(r"20\d{4}", survey) and re.fullmatch(r"\d+(\.\d+)?%?", r.get(c, ""))}
    days = xlsx_rows(body, "Collection and Reference Dates")
    dcol = {v.strip().lower(): k for k, v in days[0].items()} if days else {}
    if "smpdt" not in dcol or "col end" not in dcol:
        raise RuntimeError("the survey spreadsheet's layout has changed (no survey dates)")
    ends = {}
    for r in days[1:]:
        survey, end = r.get(dcol["smpdt"]), r.get(dcol["col end"], "")
        if survey and re.fullmatch(r"\d+(\.0+)?", end):  # Excel stores a date as days since 1899-12-30
            ends[survey] = date(1899, 12, 30) + timedelta(days=int(float(end)))
        elif survey and re.match(r"\d{4}-\d\d-\d\d", end):
            ends[survey] = date.fromisoformat(end[:10])
    return answers, ends


def btos_series(answers, ends, pattern, answer="Yes"):
    """(question as worded now, [(ISO date the survey ended, %)]) for the question matching pattern."""
    for (q, a), values in answers.items():
        if pattern.search(q) and a == answer:
            return q, sorted((ends[s].isoformat(), v) for s, v in values.items() if s in ends)
    return None, []


def block_adoption():
    answers, ends = btos()
    question, use = btos_series(answers, ends, BTOS_USE)
    _, soon = btos_series(answers, ends, BTOS_NEXT)
    if len(use) < 2:
        raise RuntimeError("the survey spreadsheet has no figures for businesses using AI")
    last_day, latest = use[-1]
    old = (TODAY - date.fromisoformat(last_day)).days > BTOS_STALE_DAYS
    if old:
        warn(f"The newest survey of businesses using AI ended on {day(last_day)}.")
    lines = [("Now", SERIES[0], use)] + ([("Expected", SERIES[1], soon)] if len(soon) > 1 else [])
    fmt = lambda v, tick=False: f"{v:.0f}%" if tick else f"{v:.1f}%"
    when = lambda d: f"survey ending {d}"
    out = for_page(legend([("Used AI in the last two weeks", SERIES[0])]
                          + ([("Expect to be using AI in six months", SERIES[1])] if len(soon) > 1 else []))
                   + '<p class="muted">The share of US businesses answering yes.</p>')
    aria = "Share of US businesses using AI, by survey"
    dates = dict(when=when, head="Survey ending")
    out += (f'<div class="wide">{line_chart(lines, fmt, aria=aria, **dates)}</div>'
            f'<div class="narrow">{line_chart(lines, fmt, w=380, h=260, aria=aria, **dates)}</div>')
    back = lambda pts: f"{pts[-1 - ADOPTION_BACK][1]:.1f}%" if len(pts) > ADOPTION_BACK else "n/a"
    rows = [["Used AI in the last two weeks", f"{latest:.1f}% on {esc(last_day)}", back(use),
             f"{use[0][1]:.1f}% on {esc(use[0][0])}"]]
    if len(soon) > 1:
        rows.append(["Expect to be using AI in six months", f"{soon[-1][1]:.1f}% on {esc(soon[-1][0])}",
                     back(soon), f"{soon[0][1]:.1f}% on {esc(soon[0][0])}"])
    out += for_llms(table(["Share of US businesses", "Latest", "About three months earlier",
                           "First survey with this question"], rows))
    crossed, detail, fall = None, "", 0
    if old:
        detail = f"The newest survey ended on {day(last_day)}, which is unusually old."
    elif len(use) < ADOPTION_BACK + 3:
        detail = "There haven't been enough surveys yet."
    else:
        now = st.mean(v for _, v in use[-3:])
        then = st.mean(v for _, v in use[-3 - ADOPTION_BACK:-ADOPTION_BACK])
        crossed, fall = now <= then, (now / then - 1) * 100
        detail = f"The last three surveys averaged {now:.1f}%, against {then:.1f}% about three months earlier."
    out += line(
        "The spending only pays off if businesses keep taking up AI, so this share should keep rising.",
        crossed, detail,
        f"the last three surveys average no more than the three that ended {ADOPTION_BACK} surveys earlier", any_fall(fall))
    headcount = {a: v for (q, a), v in answers.items() if BTOS_HEADCOUNT.search(q)}
    surveys = sorted(s for s in headcount.get("Decreased", {}) if s in headcount.get("Increased", {}) and s in ends)
    jobs = ""
    if surveys:
        s = surveys[-1]
        jobs = (f"In the survey to {day(ends[s])}, {headcount['Decreased'][s]:.1f}% of businesses said AI had "
                f"cut their headcount over the past six months and {headcount['Increased'][s]:.1f}% said it had "
                "raised it.")
    asked = [(q, a, max(v), v[max(v)]) for (q, a), v in answers.items() if v and re.search("intelligence", q, re.I)]
    newest = max((s for *_, s, _ in asked), default=None)
    out += background(
        "The Census Bureau's Business Trends and Outlook Survey asks a panel of US businesses every two weeks. The warning "
        "compares the average of the last three surveys with the average of three surveys "
        f"{ADOPTION_BACK} surveys earlier, because single surveys wobble. The last one ended on {day(last_day)}."
        + (f" The question now reads “{esc(question.split('?')[0])}?”" if question else ""),
        f'<a href="{HEMPTON_URL}">John Hempton</a> thinks the spending only pays off if AI replaces a big chunk of the wage '
        "bill, and doubts it can spread through businesses fast enough. AI can only take over a job once the people doing it "
        "have shown it how, and they have little reason to. If use stalls while spending keeps climbing, the revenue isn't "
        "coming.",
        jobs,
        "<p>Every question about AI in the newest survey, with the share of businesses giving each answer:</p>" if newest else "",
        table(["Question", "Answers"], [[esc(q), ", ".join(f"{esc(a)} {v:.1f}%" for q2, a, s, v in asked if q2 == q and s == newest)]
                                        for q in dict.fromkeys(q for q, _, s, _ in asked if s == newest)]) if newest else "")
    return out + source("US Census Bureau, Business Trends and Outlook Survey",
                        "https://www.census.gov/hfp/btos/data_downloads")


# Microsoft's estimate of the share of people using generative AI, in a new file for each report, and
# the OECD's figures for businesses. The countries are the ones the page shows; llms.txt has them all.
AI_USERS_REPO = "microsoft/ai-diffusion-report"
AI_USERS_LIST = f"https://api.github.com/repos/{AI_USERS_REPO}/contents/data"
AI_USERS_STALE_DAYS = 300  # reports come every three to six months, about three months after the period ends
AI_USERS_OLD_TOOLS = "2026-06-30"  # last period before Microsoft planned to count more AI tools
OECD_AI_URL = ("https://sdmx.oecd.org/public/rest/data/OECD.STI.DEP,DSD_ICT_B@DF_BUSINESSES,/..G14_B.PT_ENT._T.S_GE10"
               "?startPeriod=2021&dimensionAtObservation=AllDimensions&format=csvfilewithlabels")
AI_COUNTRIES = ["United Arab Emirates", "Singapore", "France", "United Kingdom", "South Korea", "Canada", "United States",
                "Germany", "Japan", "Brazil", "India", "China"]


def period_end(text):
    """(last day, name) of the half-year or quarter named in text, such as "H1 2025", "Q22026" or "2026Q3"; None
    without one."""
    m = re.search(r"(?P<a>H[12]|Q[1-4])[ _]?(?P<b>20\d\d)|(?P<y>20\d\d)[ _]?(?P<p>H[12]|Q[1-4])", text)
    if not m:
        return None
    part, year = m["a"] or m["p"], m["b"] or m["y"]
    month = int(part[1]) * (6 if part[0] == "H" else 3)
    return f"{year}-{month:02d}-{30 if month in (6, 9) else 31}", f"{part} {year}"


def ai_users():
    """({country: {last day of the period: % of people aged 15 to 64}}, {last day: the period's name}), from the
    newest of Microsoft's files."""
    files = fetch_json(AI_USERS_LIST, valid=lambda d: isinstance(d, list))
    names = [f["name"] for f in files if f["name"].endswith(".csv") and period_end(f["name"])]
    if not names:
        raise RuntimeError("Microsoft's list of files has no country figures")

    def check(url, body):
        if not body.lstrip(b"\xef\xbb\xbf").startswith(b"Economy,") or body.count(b"\n") < 100:
            raise not_data(url, body)
    body = fetch(f"https://raw.githubusercontent.com/{AI_USERS_REPO}/HEAD/data/"
                 + urllib.parse.quote(max(names, key=period_end)), check=check)
    try:
        text = body.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = body.decode("mac_roman")  # as the file for Q2 2026 was saved
    header, *rows = csv.reader(text.splitlines())
    periods = {i: period_end(h) for i, h in enumerate(header) if period_end(h)}
    users = {r[0].strip(): {periods[i][0]: float(v.strip(" %")) for i, v in enumerate(r)
                            if i in periods and re.fullmatch(r"\d+(\.\d+)?%?", v.strip())} for r in rows if r and r[0].strip()}
    if not periods:
        raise RuntimeError("the layout of Microsoft's country figures has changed")
    return users, dict(sorted(periods.values()))


def oecd_ai():
    """{country code: (name, {year: (% of businesses with ten or more staff using AI, whether it's flagged as not
    comparable)})}."""
    def check(url, body):
        if b"OBS_VALUE" not in body.split(b"\n", 1)[0]:
            raise not_data(url, body)
    out = {}
    for r in csv.DictReader(fetch(OECD_AI_URL, check=check).decode("utf-8-sig").splitlines()):
        if r["OBS_VALUE"]:
            out.setdefault(r["REF_AREA"], (r["Reference area"], {}))[1][r["TIME_PERIOD"]] = (
                float(r["OBS_VALUE"]), r["OBS_STATUS"] in ("B", "D"))
    return {c: (name, dict(sorted(years.items()))) for c, (name, years) in out.items()}


def business_range(firms):
    """Sentences on how many businesses use AI in different countries."""
    places = {c: v for c, v in firms.items() if c not in ("OECD", "EU27_2020")}
    if not places:
        return ""
    year = max(y for _, years in places.values() for y in years)
    newest = {c: years[year][0] for c, (_, years) in places.items() if year in years}
    low, high = min(newest, key=newest.get), max(newest, key=newest.get)
    out = (f" Among businesses with ten or more staff, the share using AI in {year} ran from {newest[low]:.1f}% in "
           f"{esc(places[low][0])} to {newest[high]:.1f}% in {esc(places[high][0])}.")
    korea = places.get("KOR", ("", {}))[1]
    if korea and "KOR" not in (low, high):
        out += f" South Korea's was {korea[max(korea)][0]:.1f}% in {max(korea)}."
    return out


def block_ai_countries():
    """How widely people and businesses use AI in other countries. It has no warning line."""
    users, periods = ai_users()
    now, before = list(periods)[-1], list(periods)[-2]
    ago = next((e for e in periods if e[:4] == str(int(now[:4]) - 1) and e[4:] == now[4:]), None)
    try:  # the OECD's figures shouldn't take Microsoft's down with them
        firms, problem = oecd_ai(), None
    except Exception as e:
        print(f"ERROR in the OECD's figures for businesses using AI: {e!r}", file=sys.stderr)
        firms, problem = {}, short_error(e)
        warn(f"Could not read the OECD's figures for businesses using AI today ({problem}).")
    ranked = sorted((c for c in users if now in users[c]), key=lambda c: -users[c][now])
    series = [tuple(u.items()) for u in users.values()]
    shared = {c for c, u in users.items() if series.count(tuple(u.items())) > 1}  # an average for several countries
    gain = {c: users[c][now] - users[c][ago] for c in ranked if ago in users[c] and c not in shared}
    rows = [[ranked.index(c) + 1, esc(c), f"{users[c][now]:.1f}%", f"{gain[c]:+.1f} points" if c in gain else "n/a"]
            for c in ranked if c in AI_COUNTRIES]
    own = [c for c in ranked if before in users[c] and c not in shared]
    rose = sum(users[c][now] > users[c][before] for c in own)
    old = now <= AI_USERS_OLD_TOOLS
    most = max(gain, key=gain.get, default=None)
    if not old:
        warn("Microsoft's newest figures for AI use by country may count more AI tools than before. Check the text in that section.")
    out = for_page('<p class="muted">The share of people aged 15 to 64 who used generative AI, as estimated by Microsoft.</p>')
    out += table(["Rank", "Country", f"People using AI, {periods[now]}", "Change in a year"], rows)
    out += no_line(
        f"From {periods[before]} to {periods[now]} the share rose in {rose} of the {len(own)} countries with their own estimate."
        + (f" Over a year it rose the most in {esc(most)}, by {gain[most]:.1f} points." if most else "")
        + (" Microsoft says it doesn't count some popular Chinese AI tools yet, so China's figure is probably too low." if old else
           " Microsoft planned to count more AI tools after Q2 2026, so newer figures may not compare with older ones.")
        + (business_range(firms) if firms else " The OECD's figures for businesses couldn't be read today.")
        + " There's no set warning level."
        + (f" The newest figures are for {periods[now]}, which is unusually old."
           if (TODAY - date.fromisoformat(now)).days > AI_USERS_STALE_DAYS else ""))
    if (TODAY - date.fromisoformat(now)).days > AI_USERS_STALE_DAYS:
        warn(f"Microsoft's newest figures for AI use by country are for {periods[now]}.")
    years = sorted({y for _, v in firms.values() for y in v})
    us = firms.get("USA", ("", {}))[1]
    out += background(
        "The owner of this page suggested comparing countries, because AI is used much more in some than in others.",
        f'The figures for people come from Microsoft\'s <a href="https://github.com/{AI_USERS_REPO}">AI Diffusion reports</a>. '
        "They're estimates from anonymous usage data that Microsoft collects, adjusted for each country's population, internet "
        "access and mix of devices. They aren't a survey, and Microsoft is one of the companies whose spending this page "
        "follows. The 2025 figures cover half-years and the 2026 ones cover quarters.",
        "In its report for Q2 2026 Microsoft said many newer AI tools aren't counted yet. It planned to add them in the next "
        "report, which it expected to raise the figures in nearly all countries and most of all in China. A jump after Q2 2026 "
        "may only reflect that.",
        (f"{len(shared)} countries and territories, marked †, have exactly the same figures as others in the list. They look like "
         "averages for a group of neighbors, not separate estimates." if shared else ""),
        "The figures for businesses are collected by the OECD from national surveys, which ask businesses with ten or more staff "
        "whether they use AI."
        + (f" The newest one for the US is from {max(us)}." if us else "")
        + " The Census Bureau's survey in the section above asks a different question, so the two can't be compared directly.",
        "None of these figures say how many people or businesses pay for AI.",
        "<p>Share of people aged 15 to 64 using generative AI, in percent:</p>",
        table(["Rank", "Country or territory"] + list(periods.values()),
              [[i, esc(c) + (" †" if c in shared else "")] + [users[c].get(e, "") for e in periods] for i, c in enumerate(ranked, 1)]),
        "<p>Share of businesses with ten or more staff using AI, in percent. * marks a change in the survey "
        "or a different definition, so compare that figure with others carefully.</p>" if firms else "",
        table(["Country"] + years, [[esc(name)] + [f"{v[y][0]:.1f}{' *' if v[y][1] else ''}" if y in v else "" for y in years]
                                    for name, v in sorted(firms.values())]) if firms else "")
    return out + ('<p class="muted">Sources: <a href="https://github.com/' + AI_USERS_REPO + '">Microsoft AI Diffusion report</a> and '
                  '<a href="https://data-explorer.oecd.org/">OECD, ICT Access and Usage by Businesses</a></p>')


def spread_episodes(rows, limit):
    """(first date scanned, [(start, end, peak excess)]) for runs of consecutive observations at
    least limit bp above the trailing 1-year low. Only dates with a full year of history before
    them are scanned, since FRED serves just the last three years of these series."""
    pts = [(date.fromisoformat(d), v) for d, v in rows]
    first = pts[0][0] + timedelta(days=365)
    episodes, run = [], None
    for d, v in pts:
        if d < first:
            continue
        excess = v - min(x for e, x in pts if d - timedelta(days=365) <= e <= d)
        if excess >= limit:
            run = [d, d, excess] if run is None else [run[0], d, max(run[2], excess)]
        elif run:
            episodes.append(tuple(run))
            run = None
    if run:
        episodes.append(tuple(run))
    return first, episodes


def describe_episodes(name, limit, first, episodes):
    if not episodes:
        return f"Since {first:%B %Y}, {name} haven't been {limit}bp above their one-year low."
    spans = and_list(f"on {day(a)}" if a == b else f"from {day(a)} to {day(b)}" for a, b, _ in episodes)
    times = {1: "once", 2: "twice"}.get(len(episodes), f"{len(episodes)} times")
    return (f"Since {first:%B %Y}, {name} have crossed their line {times}, {spans}, peaking "
            f"{max(p for *_, p in episodes):.0f}bp above their low.")


def block_spreads():
    brief, full, above_low, crossed, history, missing, daily, reached = [], [], [], [], [], [], [], [1]
    series = [("BAMLC0A4CBBB", "BBB corporate, the lowest investment grade", "BBB spreads", BBB_WIDENING_BP),
              ("BAMLH0A0HYM2", "High-yield corporate", "high-yield spreads", HY_WIDENING_BP)]
    for (series_id, name, short, limit), rows, err in per_item(series, lambda it: f"the {it[2][:-1]} series",
                                                               lambda it: fred_series(it[0])):
        if err:
            missing.append(short)
            brief.append([name, not_available(err), "n/a", "n/a", f"{limit}bp"])
            full.append([name, not_available(err), "n/a", "n/a", "n/a", f"+{limit}bp"])
            continue
        daily.append((short, dict(rows)))
        history.append(describe_episodes(short, limit, *spread_episodes(rows, limit)))
        d, latest = rows[-1]
        if (TODAY - date.fromisoformat(d)).days > 6:
            warn(f"The newest FRED figure for {short} is for {day(d)}.")
        year_ago = (date.fromisoformat(d) - timedelta(days=365)).isoformat()
        low_d, low = min(((x, v) for x, v in rows if x >= year_ago), key=lambda p: p[1])
        month_ago = [v for x, v in rows
                     if x <= (date.fromisoformat(d) - timedelta(days=30)).isoformat()][-1]
        above = latest - low
        reached.append(above / limit)
        if above >= limit:
            crossed.append(short)
        above_low.append(f"{short} are {above:.0f}bp above their one-year low" if not above_low else
                         f"{short} are {above:.0f}bp above theirs")
        widening = f'<span class="bad">{above:.0f}bp</span>' if above >= limit else f"{above:.0f}bp"
        brief.append([name, f"{latest:.0f}bp on {short_day(d)}", f"{month_ago:.0f}bp", widening, f"{limit}bp"])
        full.append([name, f"{latest:.0f}bp on {esc(d)}", f"{month_ago:.0f}bp", f"{low:.0f}bp on {esc(low_d)}",
                     widening, f"{limit}bp"])
    out = for_page(table(["Spread over Treasuries", "Latest", "30 days earlier", "Above one-year low", "Warning at"], brief))
    out += for_llms(table(["Spread over Treasuries", "Latest", "30 days earlier", "One-year low", "Above that low",
                           "Warning at"], full))
    reading = and_list(above_low)
    out += line(
        f"The limits are {BBB_WIDENING_BP}bp for BBB bonds and {HY_WIDENING_BP}bp for high yield. These spreads cover all "
        "companies, so they confirm stress more than they predict it.",
        True if crossed else (None if missing else False),
        (f"{reading[0].upper()}{reading[1:]}." if reading else "") + unavailable(missing),
        f"BBB spreads are {BBB_WIDENING_BP}bp or more above their lowest daily value of the last 365 days, or high-yield "
        f"spreads are {HY_WIDENING_BP}bp or more above theirs", max(reached))
    listed = thinned(set().union(*(v for _, v in daily)))
    out += background(
        "A spread is the extra yearly yield investors ask for to hold company bonds instead of Treasuries. 100bp is one "
        "percentage point. Both series are ICE BofA option-adjusted spreads that FRED publishes in percent, and this page "
        "turns them into basis points.",
        "The rise is measured from the lowest daily value in the 365 days up to the latest one. " + " ".join(history)
        + " FRED only serves the last three years of these series, and a year of that is needed to find the first low.",
        "These two series cover public bonds from every industry, not only AI companies. They leave out the private "
        "placements and securitizations that Ares describes.",
        "<p>The spreads in basis points, every day for the last 90 days and the last day of each week before that:</p>",
        table(["Date"] + [short[0].upper() + short[1:] for short, _ in daily],
              [[d] + [f"{v[d]:.0f}" if d in v else "" for _, v in daily] for d in listed]))
    return out + source("ICE BofA spreads via FRED", "https://fred.stlouisfed.org/series/BAMLC0A4CBBB")


# ---------- CDS levels reported in the news ----------
# The DTCC-based estimate is checked against 5-year CDS levels reported in the press: a curated
# list (cds/published_levels.csv) plus levels stated in news headlines from now on. DeepSeek reads
# each candidate headline once; a level is used only if its number and unit appear in the
# headline word for word.

CDS_NEWS_STORE = os.path.join(HERE, "data", "cds_news.json")
CDS_NEWS_DAYS = 30
CDS_WORDS = re.compile(r"credit[- ]default[- ]swaps?|\bCDS\b", re.I)
CDS_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?\s*(?:bp\b|bps\b|basis points?|percentage points?)", re.I)
CDS_NEWS_INSTRUCTIONS = """\
You read news headlines about credit default swaps (CDS). For each numbered headline, say whether it \
states the LEVEL of the named company's 5-year CDS spread: the spread itself, not a change in it, \
and not a bond spread, a bond yield, an index or another company.

Answer with one line per headline:
ID | LEVEL | <the number exactly as written in the headline> | <its unit exactly as written>
or
ID | NONE

A change ("up 40bp", "widens by 40 basis points") is NONE, and so is a bound ("tops 1,000bp", \
"above 300 basis points", "nearly 900bp"). If the headline gives several levels, use the latest one. \
If it doesn't say which maturity, assume 5 years; any other stated maturity is NONE."""


BOUND_WORDS = re.compile(r"(above|over|exceed(s|ed|ing)?|tops?|topped|surpass(es|ed)?|beyond|more than|at least|"
                         r"nearly|almost|near|under|below|past|crosse?s?d?)\s+$", re.I)


def is_bound(title, number):
    """True when the number is a threshold ("tops 1,000bp") rather than a level."""
    i = title.find(number)
    return i < 0 or bool(BOUND_WORDS.search(title[:i]))


def written_number(title, bp):
    """The number in a headline that states a level of bp basis points, as it is written there
    ("384.87", "1,041.4", or "4.52" when the headline counts in percentage points), or None."""
    numbers = [(text, float(text.replace(",", ""))) for text in re.findall(r"\d+(?:,\d{3})*(?:\.\d+)?", title)]
    for scale in (1, 100):  # basis points first, so that the 5 of "5-year" isn't read as 500bp
        for text, value in numbers:
            if abs(value * scale - bp) < 1e-6:
                return text
    return None


def cds_news_levels():
    """{ticker: [dict(date, bp, source, url, title)]} from the headline store, after reading any new
    candidate headlines."""
    store = load_json_store(CDS_NEWS_STORE)
    candidates = []
    for ticker, name in ([] if CACHED else CDS_NAMES):  # a --cached run only reuses what's stored
        query = f'"{name}" ("credit default swap" OR "credit default swaps" OR CDS) when:{CDS_NEWS_DAYS}d'
        for h in (x for part in search(query) for x in part):
            title, key = h["title"], headline_key(h["title"])
            if (key in store or name.lower() not in title.lower() or not CDS_WORDS.search(title)
                    or not CDS_NUMBER.search(title)):
                continue
            candidates.append((ticker, name, h, key))
    if candidates and not CACHED:
        check_model("reading CDS levels in headlines")
        r = deepseek("/chat/completions", {
            "model": DEEPSEEK_MODEL, "reasoning_effort": "high", "max_tokens": 16000,
            "messages": [{"role": "system", "content": CDS_NEWS_INSTRUCTIONS},
                         {"role": "user", "content": "\n".join(f"{i}. [{name}] {h['title']}"
                                                               for i, (_, name, h, _) in enumerate(candidates))}]})
        choice = r["choices"][0]
        if choice.get("finish_reason") != "stop":
            raise RuntimeError(f"the model stopped early ({choice.get('finish_reason')})")
        answers = {}
        for row in (choice["message"].get("content") or "").splitlines():
            m = re.match(r"\s*(\d+)\s*\|\s*(LEVEL|NONE)\s*(?:\|\s*([\d,.]+)\s*\|\s*(.+?))?\s*$", row)
            if m:
                answers[int(m.group(1))] = m.groups()[1:]
        for i, (ticker, name, h, key) in enumerate(candidates):
            if i not in answers:
                continue  # left out: try again next run
            kind, number, unit = answers[i]
            bp = None
            if (kind == "LEVEL" and number and unit and f"{number}" in h["title"] and unit.lower() in h["title"].lower()
                    and not is_bound(h["title"], number)):
                value = float(number.replace(",", ""))
                bp = value * 100 if unit.lower().startswith("percentage") else value
                if not 1 <= bp <= 10000:
                    bp = None
            store[key] = dict(ticker=ticker, date=h["when"].date().isoformat(), title=h["title"],
                              url=h["link"], bp=bp, model=DEEPSEEK_MODEL_NAME)
        save_json_store(CDS_NEWS_STORE, store)
    out = {t: [] for t, _ in CDS_NAMES}
    for v in store.values():
        # Checked again on the way out, since older runs also stored thresholds as levels.
        number = written_number(v["title"], v["bp"]) if v.get("bp") and v["ticker"] in out else None
        if number and not is_bound(v["title"], number):
            title = v["title"]
            source = title.rsplit(" - ", 1)[1] if " - " in title else "news"
            out[v["ticker"]].append(dict(date=date.fromisoformat(v["date"]), bp=v["bp"], source=source,
                                         url=v["url"], title=title))
    return out


def reported_levels():
    """{ticker: [dict(date, bp, source, url, note, out_of_sample)]}: the curated published levels
    plus those read from headlines (a headline within a day and 3% of a curated level is the same
    report). Levels found after the method was fixed count as out of sample."""
    out = {}
    curated = cds_signal.published_levels()
    try:
        news_levels, problem = cds_news_levels(), None
    except Exception as e:
        news_levels, problem = {}, f"CDS levels in today's headlines weren't read: {short_error(e)}"
    for ticker, _ in CDS_NAMES:
        rows = [dict(r, out_of_sample=r["role"] == "holdout") for r in curated.get(ticker, [])]
        for n in news_levels.get(ticker, []):
            if not any(abs((n["date"] - r["date"]).days) <= 1 and abs(n["bp"] / r["bp"] - 1) <= 0.03 for r in rows):
                rows.append(dict(n, note=n["title"], out_of_sample=True))
        out[ticker] = sorted(rows, key=lambda r: r["date"])
    return out, problem


def pct_text(p):
    """A default probability with honest precision: whole percents from 10% up."""
    return f"{p * 100:.0f}%" if p >= 0.095 else f"{p * 100:.1f}%"


@functools.lru_cache(maxsize=None)
def cds_data():
    """cds_signal.series for every company it prices, computed once per run."""
    return cds_signal.series(TODAY, download=not CACHED)


def implied_notch(bp):
    """Index in NOTCHES of the rating whose typical five-year spread bp matches."""
    for i in range(len(NOTCH_MEDIANS) - 1):
        if bp <= math.sqrt(NOTCH_MEDIANS[i] * NOTCH_MEDIANS[i + 1]):
            return i
    return len(NOTCH_MEDIANS) - 1


def block_cds_ratings():
    if (TODAY - AGENCY_AS_OF).days > AGENCY_STALE_DAYS:
        warn(f"The agency ratings in the market-implied ratings table are from {day(AGENCY_AS_OF)}. Check them "
             "and update AGENCY_RATINGS.")
    data = cds_data()
    bp = lambda p: cds_signal.par_spread(-math.log(1 - p) / cds_signal.HORIZON) * 1e4
    month_no = lambda d: d.year * 12 + d.month
    brief, full, gaps, fallen, missing = [], [], [], [], []
    for ticker, (name, agency) in AGENCY_RATINGS.items():
        have = [m for m in data.get(ticker, ([],))[0] if m.median is not None and not m.unresolved]
        settled = [m for m in have if m.days >= cds_signal.MIN_DAYS]  # early in a month, use the month before
        m = settled[-1] if settled else have[-1] if have else None
        if not m or month_no(TODAY) - month_no(m.month) > 1:
            missing.append(name)
            brief.append([name, "no recent trades", agency, "n/a", "n/a"])
            full.append([name, ticker, "no recent trades", "n/a", "n/a", agency, "n/a", "n/a"])
            continue
        spread = bp(m.median)
        a, n = NOTCHES.index(agency), implied_notch(spread)
        gaps.append(n - a)
        # Listed only a full notch inside high yield, so a name on the line doesn't flip between runs.
        deep = a <= NOTCHES.index("BBB-") and n >= NOTCHES.index("BB")
        if deep:
            fallen.append(name)
        gap = f"{n - a} below" if n > a else f"{a - n} above" if a > n else "none"
        implied = f'<span class="bad">{NOTCHES[n]}</span>' if deep else NOTCHES[n]
        brief.append([name, f"{spread:,.0f}bp", agency, implied, gap])
        full.append([name, ticker, f"{spread:,.0f}bp in {m.month:%b %Y}", f"{m.n} on {m.days} day{'s' * (m.days != 1)}",
                     pct_text(m.median), agency, implied, gap])
    avg = st.mean(gaps) if gaps else None
    out = for_page(table(["Company", "Five-year spread", "Agency rating", "Trades like", "Notches apart"], brief))
    out += for_llms(table(["Company", "Ticker", "Five-year spread, latest month", "Trades in that month",
                           "Chance of default in five years", "Agency rating", "Rating its spread trades like",
                           "Notches apart"], full))
    out += line(
        f"The limit is an average of {NOTCH_GAP_LINE} notches. Wall Street's brokers were 4.6 notches below their ratings in "
        "February 2007.",
        None if avg is None else avg >= NOTCH_GAP_LINE,
        (f"The {len(gaps)} companies with recent trades average {avg:.1f} notches below their agency ratings."
         if avg is not None else "")
        + (f" {and_list(fallen)} {'is' if len(fallen) == 1 else 'are'} rated investment grade but "
           f"{'trades' if len(fallen) == 1 else 'trade'} at BB or worse." if fallen else "")
        + (f" {and_list(missing)} {'has' if len(missing) == 1 else 'have'} no recent trades." if missing else ""),
        f"the companies with recent trades are, on average, {NOTCH_GAP_LINE} or more notches below their agency ratings",
        (avg or 0) / NOTCH_GAP_LINE)
    edges = [math.sqrt(x * y) for x, y in zip(NOTCH_MEDIANS, NOTCH_MEDIANS[1:])]
    grid = [[r, f"{mid}bp", (f"up to {edges[0]:.0f}bp" if i == 0 else f"above {edges[-1]:.0f}bp" if i == len(edges)
                            else f"{edges[i - 1]:.0f} to {edges[i]:.0f}bp")]
            for i, (r, mid) in enumerate(zip(NOTCHES, NOTCH_MEDIANS))]

    def cell(m):
        if m is None or m.median is None:
            return ""
        if m.unresolved:
            return f"{bp(m.alt):,.0f} or {bp(m.median):,.0f}"
        return f"{bp(m.median):,.0f}" + "*" * m.inferred + "†" * (m.days < cds_signal.MIN_DAYS)
    months = {t: {m.month: m for m in data.get(t, ([],))[0]} for t in AGENCY_RATINGS}
    every = sorted(set().union(*months.values()))
    out += background(
        f'This follows Groundbreaker\'s article <a href="{MARK_TO_SWAP_URL}">Mark to Swap</a>. It matches each company\'s '
        "five-year credit default swap spread to the rating whose typical spread is the same, the way Moody's builds its "
        "market-implied ratings. The article found the companies behind the AI build about five notches below their "
        "ratings, while the broad investment-grade index traded a little above its own. Wall Street's broker-dealers "
        "were 4.6 notches below in February 2007 and 6.5 by July, with their ratings unchanged.",
        "Investment grade ends at about 135bp. A company rated investment grade that trades beyond that risks a downgrade "
        "that would force insurers and funds to sell its debt or hold much more capital against it. The warning names a "
        "company only once it trades at BB or worse, a full notch past the edge, so that one near the edge doesn't come "
        "and go between updates.",
        "The spreads are this page's own estimates from DTCC trades, worked out as in the section above. A company's "
        f"latest month is used if it has at least {cds_signal.MIN_DAYS} trading days, and otherwise the newest month that "
        "does. A company with nothing settled this month or last is left out of the average. Months in which the two "
        "readings of a trade can't be told apart aren't used.",
        f"The agency ratings are as of {day(AGENCY_AS_OF)}, from the article's table. Nothing updates them "
        "automatically, so a downgrade shows up in the news sections first, and the page says so once they're more than "
        f"{AGENCY_STALE_DAYS} days old.",
        "<p>The typical five-year spread for each rating, from the article, and the range of spreads matched to it. The "
        "boundary between two ratings is the geometric mean of their typical spreads.</p>",
        table(["Rating", "Typical spread", "Spreads matched to it"], grid),
        "<p>Each company's estimated five-year spread by month, in basis points. * means the data don't show who paid the "
        "up-front payments and the month takes the reading that fits the months around it. † means there were fewer than "
        f"{cds_signal.MIN_DAYS} trading days. Two figures mean the month couldn't be settled. The newest month is still "
        "under way. An empty cell had no usable trades.</p>",
        table(["Month"] + list(AGENCY_RATINGS),
              [[f"{m:%Y-%m}"] + [cell(months[t].get(m)) for t in AGENCY_RATINGS] for m in every]) if every else "")
    return out + source("DTCC swap trades, with ratings from Groundbreaker", MARK_TO_SWAP_URL)


def block_cds():
    today = TODAY
    start = today - timedelta(days=cds_signal.WINDOW_DAYS)
    data = {t: v for t, v in cds_data().items() if t in dict(CDS_NAMES)}
    reported, problem = reported_levels()
    to_pd = cds_signal.pd_from_spread
    # one probability scale for all three, so they can be compared
    peak = max([s.hi or s.median for series, *_ in data.values() for s in series if s.median is not None]
               + [to_pd(r["bp"] / 1e4) for rows in reported.values() for r in rows if start <= r["date"] <= today] + [0.01])
    top = cds_signal.nice_pd_max(peak)
    blue, orange = cds_signal.PD_COLOR, cds_signal.NEWS_COLOR
    dot = f"border:2px solid {blue};width:8px;height:8px;border-radius:50%"
    keys = [("Monthly estimate from trades, with its 90% range", f"background:{blue};{dot}"),
            ("Less certain estimate, because the data don't show who paid", f"background:#fff;{dot}")]
    if any(s.unresolved for series, *_ in data.values() for s in series if s.median is not None):
        keys.append(("Month with two possible estimates",
                     f"background:{blue};opacity:.3;width:10px;height:16px;border-radius:5px"))
    keys.append(("Level reported in the news",
                 f"background:{orange};width:10px;height:10px;transform:rotate(45deg);border-radius:1px"))
    keys.append(("Share price", f"background:{cds_signal.PRICE_COLOR};width:16px;height:2px"))
    out = for_page(legend(keys))
    brief, rows, gaps = [], [], []
    for ticker, name in CDS_NAMES:
        try:
            closes = [(date.fromisoformat(d), c) for d, c in yahoo_closes(ticker, "2y")]
            note = ""
        except Exception as e:
            closes, note = [], f'<p class="error">The share price couldn\'t be read today ({esc(short_error(e))}).</p>'
        series, by_rec, pts = data[ticker]
        marks, levels = [], []
        for r in reported[ticker]:
            mine, n = cds_signal.estimate_near(pts, r["date"])
            check = (f" Trades in the days before put it at {mine:,.0f}bp."
                     if mine else "")
            if mine and r["out_of_sample"] and start <= r["date"] <= today:
                gaps.append(abs(mine / r["bp"] - 1))
            note_text = f" ({r['note']})" if r.get("note") and r["note"] != r.get("title") else ""
            marks.append((r["date"], to_pd(r["bp"] / 1e4),
                          f"{r['source']} reported a five-year spread of {r['bp']:,.0f}bp on {day(r['date'])}"
                          f"{note_text}, which is a {pct_text(to_pd(r['bp'] / 1e4))} chance of default.{check}"))
            if start <= r["date"] <= today:  # the ones the chart draws
                levels.append([r["date"].isoformat(), r["source"], f"{r['bp']:,.0f}bp", pct_text(to_pd(r["bp"] / 1e4)),
                               f"{mine:,.0f}bp" if mine else "", r["note"] if note_text else ""])
        # What the chart draws, as tables for the Markdown page.
        months = cds_signal.month_table(series, today)
        values = [("Monthly estimate from trades", *months) if months[1]
                  else "There are no usable trades in this period."]
        if levels:
            values.append(("Levels reported in the news",
                           ["Date", "Reported by", "Five-year spread", "Chance of default in five years",
                            "This page's estimate from trades in the days before", "Note"], levels))
        drawn = [[d.isoformat(), f"{c:,.2f}"] for d, c in closes if start <= d <= today and c > 0]
        if drawn:
            values.append(("Share price at each day's close", ["Date", "Close ($)"], drawn))
        draw = lambda w: cds_signal.svg_chart(ticker, series, closes, start, today, top, marks, w)
        out += (f'<h4>{esc(name)} ({ticker})</h4><div class="wide">{with_values(draw(960), *values)}</div>'
                f'<div class="narrow">{draw(380)}</div>{note}')
        have = [s for s in series if s.median is not None]
        latest_news = max(reported[ticker], key=lambda r: r["date"], default=None)
        news_brief = (f'<a href="{esc(latest_news["url"])}">{latest_news["bp"]:,.0f}bp</a> on {short_day(latest_news["date"])}'
                      if latest_news else "none found")
        news_cell = (f'{news_brief} from {esc(latest_news["source"])}, or {pct_text(to_pd(latest_news["bp"] / 1e4))}'
                     if latest_news else "none found")
        if not have:
            brief.append([esc(name), "no trades", "n/a", "n/a", news_brief])
            rows.append([f"{esc(name)} ({ticker})", "no trades", "n/a", "n/a", "n/a", news_cell, "0"])
            continue
        s = have[-1]
        period = (f"{s.month:%b} 1–{s.last.day}, {s.month:%Y}" if (s.last.year, s.last.month) == (today.year, today.month)
                  else f"{s.month:%b %Y}")
        bp = lambda p: cds_signal.par_spread(-math.log(1 - p) / cds_signal.HORIZON) * 1e4
        if s.unresolved:
            chance = f"{pct_text(s.alt)} or {pct_text(s.median)}"
            est = f"{chance}, depending on who paid"
            spread = f"{bp(s.alt):,.0f} or {bp(s.median):,.0f}bp"
            rec = "n/a"
        else:
            chance = pct_text(s.median)
            est = (f"{chance}, the reading that fits the months around it" if s.inferred
                   else chance if pct_text(s.lo) == pct_text(s.hi)
                   else f"{chance}, from {pct_text(s.lo)} to {pct_text(s.hi)}")
            spread = f"{bp(s.median):,.0f}bp"
            rec_lo, rec_hi = (by_rec.get(r) for r in cds_signal.RECOVERY_RANGE)
            rec = f"{pct_text(rec_lo)} to {pct_text(rec_hi)}" if rec_lo is not None and rec_hi is not None else "n/a"
        brief.append([esc(name), period, chance, spread, news_brief])
        rows.append([f"{esc(name)} ({ticker})", period, est, spread, rec, news_cell, f"{s.n} on {s.days} day{'s' * (s.days != 1)}"])
    rec_lo, rec_hi = (f"{r:.0%}" for r in cds_signal.RECOVERY_RANGE)
    out += for_page(table(["Company", "Latest month", "Chance of default in five years", "Five-year spread",
                           "Latest level in the news"], brief))
    out += for_llms("<h4>Latest estimates</h4>" + table(
        ["Company", "Latest month", "Chance of default in five years, with 90% range", "Five-year spread",
         f"At {rec_lo} to {rec_hi} recovery", "Latest level in the news", "Trades"], rows))
    out += no_line(
        "These are the chances of default implied by what it costs to insure each company's debt. The real chances are "
        "probably lower, because that cost includes a premium for risk."
        + (f" The estimates are typically about {st.median(gaps) * 100:.0f}% off the levels reported in the news." if gaps else "")
        + " There's no set warning level.")
    if problem:
        out += f'<p class="error">{esc(problem)}</p>'
    out += background(
        "A credit default swap pays its buyer if the company defaults, so its price shows how likely traders think that "
        "is. There's no warning level for this one. The sign to look for is an estimate that climbs for several months "
        "running, above all if CoreWeave and Oracle climb together. Nvidia's spread now also moves with the leases it "
        "guarantees, so it no longer shows chip demand alone.",
        "The estimate comes from trades that DTCC publishes under the SEC's Regulation SBSR. It uses standard US dollar "
        f"trades on each company's own debt with {cds_signal.TENOR[0]} to {cds_signal.TENOR[1]} years left, and leaves out "
        "index trades, changes to existing trades and obvious misprints. For each trade, the script finds the constant "
        f"yearly default rate that matches the price, assuming lenders get back {cds_signal.R:.0%} of what they're owed and "
        f"an interest rate of {cds_signal.RATE * 100:g}% a year. The chance of default within {cds_signal.HORIZON} years is "
        f"then 1 - exp(-{cds_signal.HORIZON} × that rate). The default rate is close to the spread divided by "
        f"{1 - cds_signal.R:g}, so on this page a spread of 100bp puts the chance of default at {pct_text(to_pd(0.01))}, 500bp "
        f"at {pct_text(to_pd(0.05))} and 1,000bp at {pct_text(to_pd(0.1))}.",
        "Each month's figure is the median of its trades. The 90% range comes from resampling whole trading days, and it "
        "covers only the scatter of the trades, not doubts about the assumptions. A month with fewer than "
        f"{cds_signal.MIN_DAYS} trading days is marked as thin.",
        "DTCC doesn't say who paid a trade's up-front payment, so that's worked out from quoted spreads and from how "
        "prices move around coupon dates. When neither settles it, a month takes whichever of its two readings is closer "
        "to the months around it. That's usually easy to tell, because the two are several times apart.",
        f"The {cds_signal.R:.0%} recovery is the usual assumption for swaps on ordinary unsecured debt, not an estimate for "
        f"these companies. The result depends heavily on it, so the table above also gives the latest month at {rec_lo} and "
        f"{rec_hi}. If lenders got back less than assumed, the implied chance of default would be lower.",
        (f"The estimate was checked against {len(gaps)} levels reported in the news that weren't used to build the method. "
         f"It was off by {st.median(gaps) * 100:.0f}% typically and {max(gaps) * 100:.0f}% at most. These are differences "
         "in the spread, not in the chance of default. A news report is dated by when it was published, so a level that "
         "is repeated in a later story counts again." if gaps else ""),
        'The code is in <a href="https://github.com/barancimen/bubble/blob/main/cds/cds_signal.py">cds/cds_signal.py</a> and '
        'the method and its checks are written up in '
        '<a href="https://github.com/barancimen/bubble/blob/main/cds/CDS_VALIDATION.md">cds/CDS_VALIDATION.md</a>.')
    return out + (
        '<p class="muted">Sources: <a href="https://pddata.dtcc.com/ppd/secdashboard">DTCC swap trades</a>, press reports '
        "and Yahoo Finance</p>")


def share_moves(series):
    """(latest close, % change over 21 trading days, over 63, % from the highest close) from [(date, close)]. A
    change is None when the series is too short for it."""
    closes = [c for _, c in series]
    back = lambda n: (closes[-1] / closes[-1 - n] - 1) * 100 if len(closes) > n + 1 else None
    return closes[-1], back(21), back(63), (closes[-1] / max(closes) - 1) * 100


def block_share_prices():
    """Every listed company the page covers, the furthest below its 52-week high first, and four warning
    lines: the six most indebted AI companies against the market and against the landlords,
    Anthropic, and hardware makers."""
    names = dict(WEAK_BORROWERS + [("QQQ", "Nasdaq-100")] + LANDLORDS + [("ANT", "Anthropic")] + HARDWARE + OTHER_SHARES)
    abroad = lambda t: t.endswith((".KS", ".T"))
    label = lambda t: esc(names[t] if abroad(t) or names[t] == t else f"{names[t]} ({t})")
    prices, moves, ends, rows, unread = {}, {}, {}, [], []
    for ticker, series, err in per_item(list(names), lambda t: f"the {names[t]} share price", yahoo_closes):
        if err or not series:
            unread.append([label(ticker), not_available(err), "n/a", "n/a", "n/a"])
            continue
        prices[ticker], ends[ticker] = dict(series), series[-1][0]
    newest = max(ends.values())
    us_day = max((d for t, d in ends.items() if not abroad(t)), default=newest)
    compared = [t for t, _ in WEAK_BORROWERS + LANDLORDS] + ["QQQ"]  # with each other, so on the same day
    compared_day = max((ends[t] for t in compared if t in ends), default=newest)
    for ticker, series in prices.items():
        last, r1m, r3m, dd = share_moves(list(series.items()))
        end = ends[ticker]
        behind, lagging = not abroad(ticker) and end < us_day, days_between(end, newest) > SHARES_MAX_LAG
        old = lagging or (ticker in compared and end < compared_day)  # from an older saved copy
        moves[ticker] = None if old else r1m
        shown = f"₩{last:,.0f}" if ticker.endswith(".KS") else f"¥{last:,.0f}" if ticker.endswith(".T") else f"${last:,.2f}"
        if behind or lagging:
            shown += f' <span class="error">from the close of {esc(end)}</span>'
        rows.append((dd, [label(ticker), shown, move_cell(dd), move_cell(r1m), move_cell(r3m)]))
    rows = [r for _, r in sorted(rows, key=lambda r: r[0])] + unread
    recent = [f"{date.fromisoformat(first):%B %Y} for {names[t]}" for t in NEW_LISTINGS
              if t in prices and (TODAY - date.fromisoformat(first := min(prices[t]))).days < 355]
    out = ('<p class="muted">' + for_page("Falls are red and rises are green, darker for bigger moves. ")
           + f"US prices are from the close on {day(us_day)}."
           + (f" The 52-week high only goes back to {and_list(recent)}, when trading began." if recent else "") + "</p>"
           + table(["Company", "Latest close", "From 52-week high", "1 month", "3 months"], rows))

    group = [t for t, _ in WEAK_BORROWERS]
    # Every one of the six and QQQ is needed: an average over fewer can't say the line wasn't reached.
    lacking = [names[t] for t in group + ["QQQ"] if moves.get(t) is None]
    basket = None if lacking else st.mean(moves[t] for t in group)
    fell = [t for t in group if moves.get(t) is not None and moves[t] <= -WEAK_EACH_PCT]
    qqq = moves.get("QQQ")
    crossed = (None if lacking
               else basket <= -WEAK_BASKET_PCT and len(fell) >= 4 and qqq > -QQQ_CALM_PCT)
    out += line(
        f"This looks for the six most indebted, {and_list(names[t] for t in group)}, falling together while the market holds "
        f"up. It takes an average fall of {WEAK_BASKET_PCT}% in a month, with at least four of them down {WEAK_EACH_PCT}%, "
        f"while QQQ loses less than {QQQ_CALM_PCT}%.",
        crossed, (f"Over the last month the six {moved(basket)} on average, {len(fell)} fell "
                  f"{WEAK_EACH_PCT}% or more, and QQQ {moved(qqq)}." if crossed is not None
                  else f"There's no one-month change today for {and_list(lacking)}."),
        f"over the last 21 trading days the six fell {WEAK_BASKET_PCT}% or more on average, at least four of them fell "
        f"{WEAK_EACH_PCT}% or more, and QQQ fell less than {QQQ_CALM_PCT}% or rose", -(basket or 0) / WEAK_BASKET_PCT)
    # The same fall measured against the landlords, who own buildings and power but not the chips.
    rented = [moves[t] for t, _ in LANDLORDS if moves.get(t) is not None]
    land = st.mean(rented) if len(rented) == len(LANDLORDS) else None
    apart = None if basket is None or land is None else basket <= -WEAK_BASKET_PCT and land > -QQQ_CALM_PCT
    landlords = " and ".join(name for _, name in LANDLORDS)
    out += line(
        f"John Hempton expects better chips to hurt whoever owns today's, but not landlords like {landlords}. The six falling "
        f"{WEAK_BASKET_PCT}% while those two lose less than {QQQ_CALM_PCT}% would fit that.",
        apart, (f"Over the last month the six {moved(basket)} on average and the landlords {moved(land)}."
                if apart is not None else "Some one-month changes couldn't be worked out today."),
        f"over the last 21 trading days the six fell {WEAK_BASKET_PCT}% or more on average while {landlords} fell less than "
        f"{QQQ_CALM_PCT}% on average or rose", -(basket or 0) / WEAK_BASKET_PCT)

    fresh = "ANT" in ends and days_between(ends["ANT"], newest) <= SHARES_MAX_LAG
    price = prices["ANT"][ends["ANT"]] if fresh else None
    gap = (price / ANTHROPIC_IPO_PRICE - 1) * 100 if fresh else None
    out += line(
        "Cloud companies are counting on Anthropic to pay for the computing power it has ordered. The limit is its IPO price.",
        gap < 0 if fresh else None,
        f"Anthropic closed at ${price:,.2f} on {day(ends['ANT'])}, {abs(gap):.1f}% {'below' if gap < 0 else 'above'} its IPO "
        f"price of ${ANTHROPIC_IPO_PRICE}." if fresh else "There's no recent price for Anthropic today.",
        f"Anthropic's latest close is below its IPO price of ${ANTHROPIC_IPO_PRICE}", any_fall(gap or 0))

    makers = [t for t, _ in HARDWARE]
    lacking = [names[t] for t in makers if moves.get(t) is None]
    average = None if lacking else st.mean(moves[t] for t in makers)
    down = sum(moves[t] < 0 for t in makers) if not lacking else 0
    out += line(
        f"{and_list(names[t] for t in makers)} make the chips, memory and drives that fill data centers. The limit is an "
        f"average fall of {HARDWARE_DROP_PCT}% in a month.",
        None if lacking else average <= -HARDWARE_DROP_PCT,
        f"There's no one-month change today for {and_list(lacking)}." if lacking else
        f"Over the last month the {len(makers)} hardware makers {moved(average)} on average, and {down} of them fell.",
        f"the shares of the {len(makers)} hardware makers fell {HARDWARE_DROP_PCT}% or more on average over the last 21 trading days",
        -(average or 0) / HARDWARE_DROP_PCT)

    below = [d for d, c in prices.get("ANT", {}).items() if c < ANTHROPIC_IPO_PRICE]
    listed = thinned(set().union(*prices.values()))
    out += background(
        "The table has every listed company that the other sections cover, and QQQ, a fund that follows the Nasdaq-100. It "
        "leaves out companies that only come up in the news. Oracle, Microsoft, Alphabet, Amazon, Meta and SpaceX are in the "
        "table but in none of the warnings. The furthest below its 52-week high comes first.",
        "The shares of the six most indebted companies stand in for their bonds, whose prices aren't freely available. "
        'Ares describes the miners as going "from bitcoin miner to investment grade issuer in three '
        'years (or less)", and CoreWeave is one of the biggest borrowers against GPUs.',
        "Shares like these often swing 50% or more for no credit reason, and the miners' shares also track bitcoin, so check "
        "bitcoin first. A fall alongside news of a pulled bond sale or a downgrade matters more.",
        f'The comparison with the landlords follows <a href="{HEMPTON_URL}">John Hempton</a>. They own the buildings, power '
        "and cooling. He expects better chips to make existing ones obsolete, hurting whoever owns them, while the landlords "
        '"might be fine".',
        f'Anthropic sold shares at ${ANTHROPIC_IPO_PRICE} each in its IPO, according to <a href="{ANTHROPIC_PROSPECTUS}">its '
        "prospectus</a>, and they began trading on the Nasdaq on November 19, 2026. Its changes are blank until it has traded "
        "for long enough. As of December 2026, OpenAI's shares weren't listed."
        + (f" In the last year Anthropic has closed below its IPO price on {len(below)} day{'s' * (len(below) != 1)}, most "
           f"recently {day(below[-1])}." if below else ""),
        "Nvidia, AMD and Broadcom design chips and TSMC makes them. Samsung, SK hynix and Micron make memory chips. Sandisk and "
        "Kioxia make flash memory. Western Digital and Seagate make hard drives. Toshiba "
        '<a href="https://www.irishtimes.com/business/markets/2023/12/20/toshiba-delists-after-74-years-on-tokyo-stock-market">left '
        "the stock market</a> in December 2023, but Kioxia used to be its memory business.",
        "The hardware makers sell to more than AI data centers. Samsung also makes phones and appliances, for example, so one "
        "company's shares can fall for reasons that have nothing to do with AI. That's why the warning uses the average.",
        "One month is 21 trading days and three months is 63, counted in each share's own market. The 52-week high is the "
        "highest daily close in the last year. Changes are in the currency the share trades in. The Samsung and SK hynix prices "
        "are from Seoul in won, Kioxia's is from Tokyo in yen, and TSMC's is for its New York shares. Past prices are adjusted "
        "for share splits. When Yahoo's list of daily closes is still blank for the latest day, that day's close is the last "
        "price it gives for regular trading. If a share that a warning needs is missing, the warning can't be worked out and needs checking by hand.",
        "<p>Daily closes for the last 90 days, and the last close of each week before that:</p>",
        table(["Date"] + [label(t) for t in prices],
              [[d] + [f"{v[d]:,.2f}" if d in v else "" for v in prices.values()] for d in listed]))
    return out + source("Yahoo Finance", "https://finance.yahoo.com/")



# id, title, Google News searches, what the model flags, the rule on the page, the background in llms.txt
HEADLINE_FEEDS = [
    ("A", "News of cloud companies pulling back",
     ['(Microsoft OR Google OR Amazon OR Meta OR Oracle OR OpenAI OR CoreWeave) "data center" '
      '(lease OR leases) (cancel OR canceled OR pause OR paused OR defer OR deferred OR '
      '"force majeure" OR "walks away" OR "pulls back") when:30d',
      '(Microsoft OR Google OR Amazon OR Meta OR Oracle OR OpenAI OR CoreWeave) "data center" '
      '(lease OR leases OR contract) (renegotiate OR renegotiated OR rephase OR rephasing OR '
      '"scaled back") when:30d'],
     "a hyperscaler or AI lab cancelling, deferring, pausing, renegotiating, rephasing, scaling "
     "back or walking away from a data center lease or site, or invoking a contract exit such as "
     "force majeure",
     "This looks for data center leases or sites that a big cloud company or AI lab has cancelled, delayed or renegotiated.",
     "Cloud companies and AI labs can get out of some data center leases, for example with a force majeure clause. Ares "
     "points out that these exits are written into the contracts."),
    ("B", "News of spending cuts",
     ["(Microsoft OR Alphabet OR Amazon OR Meta OR Oracle) capex (cut OR cuts OR lower OR "
      "reduce OR slows OR guidance) when:30d"],
     "Microsoft, Alphabet, Amazon, Meta or Oracle lowering its plan or guidance for future capital "
     "spending (not one quarter's spending coming in below analysts' estimates, and not an "
     "accounting reclassification of the same spending)",
     "The question is whether Microsoft, Alphabet, Amazon, Meta or Oracle has cut its spending plans. One quarter below "
     "estimates isn't enough.",
     "Ares says a decision like this would set off the guarantees. It makes the news months before it shows up in filings."),
    ("C", "News about OpenAI and Anthropic",
     ['OpenAI (funding OR revenue OR "cash burn" OR commitment OR valuation OR IPO) when:30d',
      'Anthropic (funding OR revenue OR "cash burn" OR commitment OR valuation) when:30d'],
     "OpenAI or Anthropic raising less, later or at a lower valuation than planned (including "
     "postponing a planned IPO or pricing it below its last private valuation), missing revenue "
     "targets, or cutting or renegotiating a compute commitment",
     "Much of the debt depends on these two paying. Trouble would look like disappointing fundraising, missed revenue targets "
     "or smaller commitments to buy computing power.",
     "Much of the debt depends on these two paying for the computing power they've committed to buy."),
    ("D", "News about heavily indebted AI companies",
     ["CoreWeave (downgrade OR covenant OR refinancing OR default OR notes OR bond) when:30d",
      '(IREN OR TeraWulf OR "Cipher Mining" OR "Hut 8" OR "Applied Digital") (downgrade OR '
      "covenant OR refinancing OR default OR notes OR bond) when:30d"],
     "CoreWeave or a former bitcoin miner (IREN, TeraWulf, Cipher, Hut 8, Applied Digital) "
     "getting a credit-rating or bond downgrade, missing a payment, breaching or waiving a "
     "covenant, pulling a bond deal or pricing one at a much higher yield, or its bonds or loans "
     "being reported as trading at distressed levels (for example below 80 cents on the dollar or "
     "yielding over 12%), or its credit default swaps above 1,000 basis points",
     "These companies have to keep refinancing, so trouble tends to show up here first, as a downgrade, a missed payment, a "
     "broken loan condition or a failed bond sale.",
     "The companies are CoreWeave and five former bitcoin miners, IREN, TeraWulf, Cipher, Hut 8 and Applied Digital. They have "
     "to keep refinancing, so trouble tends to show up here first."),
    ("E", "News from rating agencies",
     ['(Moody\'s OR "S&P Global Ratings" OR Fitch) ("data center" OR hyperscaler OR GPU) '
      '(downgrade OR "negative outlook" OR review OR criteria) when:30d'],
     "a rating agency downgrading a data center, GPU or hyperscaler borrower or deal, putting "
     "one on negative outlook, or tightening its criteria for these deals",
     "These are downgrades, negative outlooks and tighter rules for debt tied to data centers. One rule change can strip the "
     "investment-grade rating from a whole type of deal.",
     "A downgrade affects one borrower or deal. A change in an agency's rules can strip the investment-grade rating from a "
     "whole type of deal at once."),
    ("F", "News about annuity sales",
     ["LIMRA annuity sales when:180d"],
     "LIMRA reporting a quarter of total US annuity sales below the same quarter a year earlier",
     "LIMRA's quarterly annuity sales should be above the year before.",
     "This feed sits with the LIMRA figures in the insurance section and isn't shown on the page."),
    ("G", "News of too much computing power",
     ['("GPU" OR "AI compute" OR "data center capacity") (glut OR oversupply OR overcapacity OR '
      '"excess capacity" OR "idle capacity" OR "price war") when:30d',
      '("GPU cloud" OR neocloud OR "AI data center") (bankruptcy OR "Chapter 11" OR liquidation OR '
      'foreclosure OR "fire sale" OR "distressed sale") when:30d',
      '(Microsoft OR Alphabet OR Amazon OR Meta OR Oracle OR CoreWeave) (servers OR GPUs OR "AI chips") '
      '("useful life" OR impairment OR "write-down" OR writedown OR "write-off") when:30d',
      '(Anthropic OR OpenAI OR xAI OR SpaceX) compute (deal OR contract) (cancel OR cancels OR canceled OR '
      'terminate OR terminates OR "not renew" OR "walks away") when:30d'],
     "a seller of AI compute reporting idle, unsold or unpowered capacity or cutting its prices; a "
     "customer cancelling or not renewing a compute contract (for example Anthropic ending its "
     "deal with SpaceX); a GPU cloud or data center operator going bankrupt, or its "
     "chips or sites being sold by lenders or liquidators; or a company writing down AI chips or "
     "data centers, or shortening the useful life it depreciates them over",
     "Signs of a glut include idle capacity, price cuts, cancelled contracts, bankruptcies and write-downs of AI chips.",
     "John Hempton's argument is that once supply outruns demand, prices fall toward running costs and owners who borrowed to "
     "build can't pay."),
    ("I", "News about hard drive supply",
     ['(Seagate OR "Western Digital" OR Toshiba) ("hard drive" OR "hard drives" OR HDD OR nearline) ("sold out" OR '
      '"lead times" OR backlog OR "long-term agreements" OR "supply agreements") when:30d',
      '(Seagate OR "Western Digital" OR Toshiba) ("hard drive" OR "hard drives" OR HDD OR nearline) (oversupply OR glut OR '
      '"order cuts" OR "cancel orders" OR "weaker demand" OR "demand slows" OR "inventory correction" OR "price cuts") when:30d'],
     "a customer cancelling, cutting or delaying orders or supply agreements for data center hard drives; or Seagate, Western "
     "Digital or Toshiba reporting unsold or idle capacity, cutting prices to data center customers, or lowering its forecast "
     "because demand is weaker (not reports that drives are sold out or that prices are rising, and not shop discounts)",
     "Cancelled orders, price cuts or unsold drives would mean the makers no longer sell out far ahead.",
     "The searches also find reports that drives are still sold out, which aren't flagged but show how far ahead the makers "
     "say they've sold."),
    ("H", "News of lenders pulling back from data centers",
     ['"data center" (loan OR loans OR CMBS OR ABS OR bonds) ("below par" OR "cents on the dollar" OR '
      '"struggle to sell" OR "pull back" OR "pulls back" OR "pulled back") when:30d',
      '(Fluidstack OR Nscale OR "Lambda Labs" OR Crusoe OR "Related Digital" OR Lancium) (default OR '
      '"missed payment" OR delay OR dispute OR renegotiate OR "force majeure" OR layoffs) when:30d'],
     "banks or investors pulling back from data center loans or bonds; a data center loan or bond being sold "
     "or quoted well below face value; a data center financing being pulled or priced at a much higher "
     "yield; or a company that stands between the AI labs and their landlords, such as Fluidstack, Nscale, "
     "Lambda or Crusoe, missing a payment, delaying projects or struggling to raise money",
     "Groundbreaker argues that the build can only grow as fast as lenders will pay for it, and that middlemen such as "
     "Fluidstack, Nscale, Lambda and Crusoe fail first.",
     f'<a href="{MARK_TO_SWAP_URL}">Groundbreaker</a> argues that the build can only grow as fast as lenders will finance it. '
     "The companies that stand between the AI labs and their landlords, such as Fluidstack, Nscale, Lambda and Crusoe, are the "
     "first to fail when a lab cuts back."),
]
FEEDS = {f[0]: f for f in HEADLINE_FEEDS}

CLASSIFY_INSTRUCTIONS = """\
You screen news headlines for a credit investor who is watching for signs that the AI \
data-center boom is unwinding. You do two things: group headlines that report the same event \
into stories, and decide which stories to flag.

Flag a story only if it is a concrete event that matches its section's "Flag when" line: \
something that happened or was announced, such as a cancellation, a cut, a downgrade, a \
default, a pulled deal or a reported decline. Do not flag opinion, analysis, previews, \
explainers, speculation, stock-price moves on their own, or equity analysts changing a stock \
rating (a credit-rating or bond downgrade does count). When unsure, do not flag.

Same event means the same underlying news, for example several outlets reporting one revenue \
figure or one downgrade. Two different events about the same company are different stories.

Each section lists known stories (already judged) and new headlines. For every new headline, \
write exactly one line, in one of these forms:
<id> SAME <story id>                  same event as a known story (S…)
<id> SAME <headline id>               same event as a new headline that starts a story
<id> NEW ALERT | <label> | <reason>   starts a new story that should be flagged
<id> NEW OK | <label>                 starts a new story that should not be flagged
Some sections also list stories to re-judge, because many new reports have joined them since \
they were judged; their recent headlines are shown. For each, write one line:
<story id> JUDGE ALERT | <label> | <reason>   or   <story id> JUDGE OK | <label>
<label> names the event in at most 10 words; <reason> says why it is flagged in at most \
12 words. Write nothing else."""

SLICE_EDGES = [0, 1, 3, 7, 14]  # days back; a search that hits Google's cap is split here
REJUDGE_MIN_NEW = 5  # a story with this many reports added since it was judged is judged again
NEW_DAYS = 3  # a story counts as new only if first reported within this many days


def headline_key(title):
    return " ".join(title.lower().split())


def criteria_hash(fid):
    """Changes whenever the instructions or a feed's line change, so stories
    judged under the old wording are re-judged."""
    text = CLASSIFY_INSTRUCTIONS + FEEDS[fid][3] + DEEPSEEK_MODEL_NAME
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def window_days(query):
    return int(re.search(r"when:(\d+)d", query).group(1))


def search(query):
    """One Google News search over its when:Nd window, as a list of date slices.
    Google returns at most 100 results per search, so a busy search is split into
    slices to reach back over the whole window."""
    days = window_days(query)
    oldest = NOW - timedelta(days=days)
    within = lambda items: [h for h in items if h["when"] >= oldest]  # when:Nd is loose
    first = news(query)
    if len(first) < 95:
        return [within(first)]
    base = re.sub(r"\s*when:\d+d", "", query)
    today = TODAY
    edges = [e for e in SLICE_EDGES if e < days] + [days]
    return [within(news(f"{base} after:{(today - timedelta(days=far)).isoformat()} "
                        f"before:{(today - timedelta(days=near - 1)).isoformat()}"))
            for near, far in zip(edges, edges[1:])]


def load_store(today):
    store = load_json_store(HEADLINE_STORE) or {"created": today}
    for k, v in (("created", today), ("next_story", 1), ("items", {}), ("stories", {})):
        store.setdefault(k, v)
    return store


def save_store(store):
    save_json_store(HEADLINE_STORE, store)


def feed_quotas(available, limit):
    """{feed: how many headlines it may keep}: feeds with no more than an equal share of the cap
    keep everything, and the busier ones split what is left evenly."""
    quota, left = {}, dict(available)
    while left:
        room = limit - sum(quota.values())
        small = {f: n for f, n in left.items() if n <= room // len(left)}
        if not small:
            for i, f in enumerate(left):
                quota[f] = room // len(left) + (i < room % len(left))
            break
        quota.update(small)
        left = {f: n for f, n in left.items() if f not in small}
    return quota


def cap_round_robin(lists, limit):
    """Takes items newest-first from each list in turn, so no date slice is starved."""
    picked = [[] for _ in lists]
    total = 0
    while total < limit and any(len(p) < len(l) for p, l in zip(picked, lists)):
        for p, l in zip(picked, lists):
            if len(p) < len(l) and total < limit:
                p.append(l[len(p)])
                total += 1
    return picked


@functools.lru_cache(maxsize=None)
def check_model(task):
    """Raises if deepseek-flash no longer points at the model this script was checked against."""
    models = {m["id"]: m.get("name") for m in deepseek("/models")["data"]}
    if models.get(DEEPSEEK_MODEL) != DEEPSEEK_MODEL_NAME:
        raise RuntimeError(
            f"{DEEPSEEK_MODEL} is now {models.get(DEEPSEEK_MODEL) or 'not offered'}, not "
            f"{DEEPSEEK_MODEL_NAME}, so {task} is paused. Change DEEPSEEK_MODEL_NAME in "
            "the script to accept the new model.")


def classify(sections):
    """One DeepSeek call that groups and judges every new headline.
    `sections` is [(feed id, [(story id, story)], [new headline], [(story id, story, [headline])])],
    the last list being stories to re-judge. Returns ({id: (verdict, label, reason)} for new
    stories and re-judged ones, {id: reference} for same-event lines, tokens used)."""
    check_model("classification")
    parts = []
    for fid, known_stories, new, rejudge in sections:
        text = f"## {FEEDS[fid][1]}\nFlag when: {FEEDS[fid][3]}\n\nKnown stories:\n"
        text += "\n".join(f"{sid} [{'flagged' if s['verdict'] == 'alert' else 'not flagged'}] "
                          f"{s['label']}" for sid, s in known_stories) or "(none)"
        text += "\n\nNew headlines:\n"
        text += "\n".join(f"{h['id']}. {h['title']} ({h['date']})" for h in new) or "(none)"
        if rejudge:
            text += "\n\nStories to re-judge:\n" + "\n".join(
                f"{sid} [{'flagged' if st_['verdict'] == 'alert' else 'not flagged'}] {st_['label']}: "
                + " / ".join(f"{h['title']} ({h['date']})" for h in hs[-8:]) for sid, st_, hs in rejudge)
        parts.append(text)
    r = deepseek("/chat/completions", {
        "model": DEEPSEEK_MODEL, "reasoning_effort": "high", "max_tokens": 64000,
        "messages": [{"role": "system", "content": CLASSIFY_INSTRUCTIONS},
                     {"role": "user", "content": "\n\n".join(parts)}]})
    choice = r["choices"][0]
    if choice.get("finish_reason") != "stop":
        raise RuntimeError(f"the model stopped early ({choice.get('finish_reason')})")
    new_stories, same = {}, {}
    hid = f"[{''.join(FEEDS)}]\\d+"  # a headline id: its feed's letter and a number
    for row in (choice["message"].get("content") or "").splitlines():
        m = re.match(r"\s*(S\d+)\s+JUDGE\s+(ALERT|OK)\s*\|\s*([^|]*?)\s*(?:\|\s*(.*?))?\s*$", row)
        if m:
            new_stories[m.group(1)] = (m.group(2), m.group(3), m.group(4) or "")
            continue
        m = re.match(rf"\s*({hid})\s+NEW\s+(ALERT|OK)\s*\|\s*([^|]*?)\s*(?:\|\s*(.*?))?\s*$", row)
        if m:
            new_stories[m.group(1)] = (m.group(2), m.group(3), m.group(4) or "")
            continue
        m = re.match(rf"\s*({hid})\s+SAME\s+({hid}|S\d+)\s*$", row)
        if m:
            same[m.group(1)] = m.group(2)
    if not new_stories and not same:
        raise RuntimeError("the reply had no usable lines")
    return new_stories, same, r.get("usage", {}).get("total_tokens", 0)


def carried_over(known, fid, taken):
    """Headlines an earlier run found for this feed, still inside its search window, that
    today's searches didn't return: Google News sometimes serves an older result set for the
    same search, which would otherwise drop recent (even flagged) stories from the page."""
    oldest = NOW - timedelta(days=window_days(FEEDS[fid][2][0]))
    bucket = []
    for k, rec in known.items():
        if rec.get("feed") != fid or "when" not in rec or k in taken:
            continue
        when = datetime.fromisoformat(rec["when"])
        if when >= oldest:
            taken.add(k)
            bucket.append({"when": when, "title": rec["title"], "link": rec["link"], "key": k,
                           "feed": fid, "carried": True})
    return sorted(bucket, key=lambda h: h["when"], reverse=True)


@functools.lru_cache(maxsize=None)
def headlines():
    """Fetches every feed once, groups headlines about the same event into stories,
    and judges new headlines in a single DeepSeek call. Results are remembered, so
    each headline is judged once; a story that gains REJUDGE_MIN_NEW reports after it was
    judged is judged again. Returns ({feed id: {"stories": [...], "error": str or None,
    "capped": bool, "available": int}}, status note)."""
    today = TODAY.isoformat()
    store = load_store(today)
    known, stories = store["items"], store["stories"]

    # One bucket per feed and date slice. Each feed gets a fair share of the cap (not one in
    # proportion to how many slices its searches hit), and its slices share that evenly.
    buckets, errors, taken = {fid: [] for fid in FEEDS}, {fid: [] for fid in FEEDS}, set()
    available = {fid: 0 for fid in FEEDS}
    for fid, _, queries, *_ in HEADLINE_FEEDS:
        for q in queries:
            try:
                slices = search(q)
            except Exception as e:
                errors[fid].append(short_error(e))
                continue
            for part in slices:
                bucket = []
                for h in sorted(part, key=lambda h: h["when"], reverse=True):
                    k = headline_key(h["title"])
                    if k not in taken:
                        taken.add(k)
                        bucket.append(dict(h, key=k, feed=fid))
                available[fid] += len(bucket)
                buckets[fid].append(bucket)
    for fid in FEEDS:  # after every search, so a headline another feed found today stays there
        bucket = carried_over(known, fid, taken)
        available[fid] += len(bucket)
        buckets[fid].append(bucket)
    quotas = feed_quotas(available, MAX_HEADLINES)
    picked = [h for fid, bs in buckets.items() for b in cap_round_robin(bs, quotas[fid]) for h in b]

    current = lambda sid, fid: (sid in stories and stories[sid]["feed"] == fid
                                and stories[sid]["criteria"] == criteria_hash(fid))
    same_title = lambda key: key.rsplit(" - ", 1)[0]  # the same headline from another outlet
    by_feed, pending, twins = {}, [], {}
    for fid in FEEDS:
        items = sorted((h for h in picked if h["feed"] == fid), key=lambda h: h["when"],
                       reverse=True)
        by_title = {same_title(h["key"]): known[h["key"]]["story"] for h in items
                    if h["key"] in known and current(known[h["key"]].get("story"), fid)}
        first_of = {}
        for n, h in enumerate(items, 1):
            h.update(id=f"{fid}{n}", date=h["when"].date().isoformat())
            rec = known.setdefault(h["key"], {"first_seen": today})
            if not h.get("carried"):
                rec["last_seen"] = today
            rec.update(feed=fid, title=h["title"], link=h["link"], when=h["when"].isoformat())
            if current(rec.get("story"), fid):
                continue
            rec.pop("story", None)
            t = same_title(h["key"])
            if t in by_title:          # syndicated copy of a judged headline: same story
                rec["story"] = by_title[t]
            elif t in first_of:        # syndicated copy of another new headline: follows it
                twins[h["id"]] = first_of[t]
            else:
                first_of[t] = h["id"]
                pending.append(h)
        by_feed[fid] = items

    # Stories that have gained many reports since they were judged get judged again.
    size = {}
    for items in by_feed.values():
        for h in items:
            sid = known[h["key"]].get("story")
            if sid:
                size[sid] = size.get(sid, 0) + 1
    rejudge = {}
    for sid, n in size.items():
        st_ = stories[sid]
        st_.setdefault("judged_size", n)
        if n >= st_["judged_size"] + REJUDGE_MIN_NEW:
            hs = sorted((h for h in by_feed[st_["feed"]] if known[h["key"]].get("story") == sid), key=lambda h: h["when"])
            rejudge.setdefault(st_["feed"], []).append((sid, st_, hs))

    total = len(picked)
    status = f"This run found {total} headlines."
    if pending or rejudge:
        sections = []
        for fid, items in by_feed.items():
            new = [h for h in items if h in pending]
            if new or rejudge.get(fid):
                sids = dict.fromkeys(known[h["key"]]["story"] for h in items
                                     if "story" in known[h["key"]])
                sections.append((fid, [(sid, stories[sid]) for sid in sids], new, rejudge.get(fid, [])))
        try:
            verdicts, same, tokens = classify(sections)
            ids = {h["id"]: h for h in pending}
            assigned, rejudged = {}, 0
            for hid, (verdict, label, reason) in verdicts.items():
                if hid.startswith("S") and hid in size:  # a re-judged story
                    stories[hid].update(label=label, reason=reason, judged_size=size[hid],
                                        verdict="alert" if verdict == "ALERT" else "ok")
                    rejudged += 1
                elif hid in ids:
                    sid = f"S{store['next_story']}"
                    store["next_story"] += 1
                    stories[sid] = {"feed": hid[0], "label": label, "reason": reason,
                                    "verdict": "alert" if verdict == "ALERT" else "ok",
                                    "criteria": criteria_hash(hid[0])}
                    assigned[hid] = sid
            for _ in range(5):  # a SAME line can point at another SAME line
                for hid, ref in same.items():
                    sid = ref if ref.startswith("S") else assigned.get(ref)
                    if hid in ids and hid not in assigned and current(sid, hid[0]):
                        assigned[hid] = sid
            for hid, first in twins.items():
                if first in assigned:
                    assigned[hid] = assigned[first]
            every = {h["id"]: h for items in by_feed.values() for h in items}
            for hid, sid in assigned.items():
                known[every[hid]["key"]]["story"] = sid
            for sid in set(assigned.values()):
                stories[sid].setdefault("judged_size", sum(1 for x in assigned.values() if x == sid))
            status += f" The model judged {len(assigned)} new one{'s' * (len(assigned) != 1)}."
            if rejudged:
                status += (f" It re-judged {rejudged} stor{'y' if rejudged == 1 else 'ies'} that had picked up "
                           f"{REJUDGE_MIN_NEW} or more new reports.")
            if len(assigned) < len(pending) + len(twins):
                status += f" It skipped {len(pending) + len(twins) - len(assigned)}, which will be retried next run."
        except Exception as e:
            status += f" {len(pending)} new one{'s' * (len(pending) != 1)} couldn't be judged today ({short_error(e)})."
    else:
        status += " None were new."
    capped = {fid for fid in FEEDS if sum(1 for h in picked if h["feed"] == fid) < available[fid]}
    if capped:
        status += (f" To stay under the limit of {MAX_HEADLINES}, the oldest headlines in the busiest searches "
                   "were dropped.")

    feeds = {}
    for fid, items in by_feed.items():
        groups = {}
        for h in items:  # unjudged headlines stand alone
            groups.setdefault(known[h["key"]].get("story") or h["key"], []).append(h)
        out = []
        for gid, hs in groups.items():
            s_ = stories.get(gid)
            hs.sort(key=lambda h: h["when"])
            first_seen = min(known[h["key"]]["first_seen"] for h in hs)
            fresh = hs[0]["when"] >= NOW - timedelta(days=NEW_DAYS)
            out.append({"headlines": hs, "verdict": s_["verdict"] if s_ else None,
                        "reason": s_["reason"] if s_ else "", "label": s_["label"] if s_ else "", "latest": hs[-1]["when"],
                        "new": first_seen == today and today != store["created"] and fresh})
        out.sort(key=lambda g: g["latest"], reverse=True)
        feeds[fid] = {"stories": out, "error": "; ".join(errors[fid]) or None, "capped": fid in capped,
                      "carried": sum(1 for h in items if h.get("carried")),
                      "available": available[fid]}

    cutoff = (TODAY - timedelta(days=STORE_DAYS)).isoformat()
    store["items"] = {k: v for k, v in known.items() if v.get("last_seen", "") >= cutoff}
    used = {v.get("story") for v in store["items"].values()}
    store["stories"] = {sid: s_ for sid, s_ in stories.items() if sid in used}
    save_store(store)
    return feeds, status


def headline_link(h):
    return f'{esc(h["date"])} · <a href="{esc(h["link"])}">{esc(h["title"])}</a>'


def flagged_item(s):
    """A flagged story as the page shows it: its first report and why the model flagged it."""
    h = s["headlines"][0]
    reason = s["reason"].rstrip(".")
    reason = f' <span class="muted">{esc(reason[:1].upper() + reason[1:])}.</span>' if reason else ""
    return f'<li>{"<b>NEW</b> " * s["new"]}<a href="{esc(h["link"])}">{esc(h["title"])}</a>, {short_day(h["date"])}.{reason}</li>'


def story_item(s):
    """One story: its first report, with the other reports folded underneath."""
    first, more = s["headlines"][0], s["headlines"][1:]
    tags = '<span class="bad">ALERT</span> ' if s["verdict"] == "alert" else ""
    tags += "<b>NEW</b> " if s["new"] else ""
    reason = (f'<br><span class="muted">{esc(s["reason"])}</span>'
              if s["verdict"] == "alert" and s["reason"] else "")
    label = for_llms(f'<br>Event: {esc(s["label"])}') if s.get("label") else ""
    extra = ""
    if more:
        extra = (f"<details><summary>{len(more)} more report{'s' * (len(more) > 1)}, "
                 f"the latest on {esc(more[-1]['date'])}</summary><ul>"
                 + "".join(f"<li>{headline_link(h)}</li>" for h in more) + "</ul></details>")
    return f"<li>{tags}{headline_link(first)}{reason}{label}{extra}</li>"


def linked_alerts(stories):
    """The flagged stories that have a link, which are the ones that count toward a warning."""
    return [s for s in stories if s["verdict"] == "alert" and any(h["link"] != "#" for h in s["headlines"])]


def feed_block(fid):
    """Stories for one feed: the newest flagged ones, then all of them in a folded list, flagged
    first. Returns (html, crossed, status detail)."""
    feed = headlines()[0][fid]
    items = feed["stories"]
    flagged = [s for s in items if s["verdict"] == "alert"]
    # Only stories shown on the page with a link count toward the verdict: `items` is what is
    # shown, so a flagged story the cap left out today doesn't count.
    linked = linked_alerts(items)
    rest = [s for s in items if s["verdict"] != "alert"]
    unjudged = [s for s in items if s["verdict"] is None]
    n_headlines = sum(len(s["headlines"]) for s in items)
    dates = sorted(h["date"] for s_ in items for h in s_["headlines"])
    found = "No headlines were found."
    if dates:
        found = (f"{n_headlines} headline{'s' * (n_headlines != 1)} from {dates[0]} to {dates[-1]}, grouped into "
                 f"{len(items)} stor{'y' if len(items) == 1 else 'ies'}.")
    if feed["capped"]:
        found += " Older headlines were dropped to stay under the limit."
    if feed.get("carried"):
        n = feed["carried"]
        found += (f" {n} of these {'was' if n == 1 else 'were'} missing from today's search but kept from earlier "
                  "runs, because Google News sometimes serves older results.")
    out = for_llms(f"<p>{found}</p>") if dates else f"<p>{found}</p>"
    if feed["error"]:
        out += f'<p class="error">Some searches failed today ({esc(feed["error"])}).</p>'
    if flagged:
        out += for_page("<ul>" + "".join(map(flagged_item, flagged[:VISIBLE_FLAGGED])) + "</ul>")
    if items:
        out += (f"<details><summary>All {len(items)} stories</summary><ul>" if len(items) > 1 else
                "<details><summary>The only story</summary><ul>")
        out += "".join(map(story_item, flagged + rest)) + "</ul></details>"
    detail = []
    if linked:
        n, new = len(linked), sum(s["new"] for s in linked)
        fresh = "" if not new else ", which is new today" if n == 1 else f", {new} of them new today"
        detail.append(f"The model flagged {n} {'story' if n == 1 else 'stories'}{fresh}.")
    elif flagged:
        detail.append("The flagged stories have no link.")
    elif items and not unjudged and feed["capped"]:
        detail.append(f"The model flagged nothing in the newest {n_headlines} of {feed['available']} headlines, "
                      "but older ones were dropped.")
    elif items and not unjudged:
        detail.append(f"The model flagged nothing in {len(items)} stor{'y' if len(items) == 1 else 'ies'}.")
    if unjudged:
        detail.append(f"{len(unjudged)} headline{'s have' if len(unjudged) != 1 else ' has'}n't been judged yet.")
    if feed["error"] and not flagged:
        detail.append("Some searches failed, so stories may be missing.")
    crossed = True if linked else (None if flagged or unjudged or feed["error"] or feed["capped"] else False)
    return out, crossed, " ".join(detail)


# ---------- LIMRA quarterly annuity sales ----------
#
# LIMRA has no data feed, but every news release is listed in its sitemap (and the newest ones on
# its newsroom page, which is sometimes weeks ahead of the sitemap) and states the quarter's
# total in prose, worded differently each time. DeepSeek reads each release once and copies out the
# figures with the sentence they come from; a figure is used only if that sentence is in the
# release word for word and contains the exact total and change. Releases are remembered in
# LIMRA_STORE, so each is read once.

LIMRA_SITEMAP = "https://www.limra.com/sitemap.xml"
LIMRA_NEWSROOM = "https://www.limra.com/en/newsroom/"  # lists the newest releases, sometimes before the sitemap does
LIMRA_STORE = os.path.join(HERE, "data", "limra.json")
LIMRA_YEARS = 3  # releases this many calendar years back are read
QUARTER_WORDS = {1: "first quarter", 2: "second quarter", 3: "third quarter", 4: "fourth quarter"}
UP_WORDS = ("increase", "higher", "above", "up", "jump", "rose", "grew", "growth", "gain", "rise")
DOWN_WORDS = ("decrease", "lower", "below", "down", "fell", "decline", "drop", "slip", "dip")
STATUS_RANK = {"final": 1, "preliminary": 0}
LIMRA_CHANGE_SLACK = 3  # points a stated change may differ from the one computed from the totals
LIMRA_LAG_DAYS = 40     # days after a quarter ends by which LIMRA has published preliminary figures
LIMRA_LEAD_CHARS = 600  # a release's opening lines, which report total sales before any product line

LIMRA_INSTRUCTIONS = """\
You extract figures from a LIMRA news release about U.S. annuity sales.

Report every calendar quarter for which the release states TOTAL U.S. annuity sales (all products \
combined) for that single quarter. Ignore product lines (fixed indexed, RILA, variable, fixed-rate \
deferred, income annuities and so on), half-year, year-to-date and full-year totals, and forecasts.

For each such quarter output exactly one line:
QUARTER YYYY-Qn | TOTAL $X billion | CHANGE <change> | EVIDENCE <sentence>

TOTAL is the dollar figure exactly as written in the release. CHANGE is the change from the same \
quarter one year earlier, copied exactly as written (for example "1% increase", "2% below", \
"down 12%", "level with"), or NONE if the release doesn't state it. A change against the previous \
quarter is not a year-over-year change. EVIDENCE is the one sentence that states the total, copied \
exactly, character for character.

If the release states no single-quarter total, output only: NONE"""


def release_text(raw):
    """(plain text of a LIMRA release from its dateline on, release date, year LIMRA's sales
    definition changed if the release says so). The date comes from the dateline ("WINDSOR,
    Conn., June 11, 2026 —"), falling back to the page's own date."""
    s = re.sub(r"(?s)<(script|style).*?</\1>", " ", raw.decode("utf-8", "replace"))
    t = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", s)).split())
    released = None
    m = re.search(r"WINDSOR, Conn\.,?\s*([A-Z][a-z]+)\.?\s+(\d{1,2}),\s*(20\d\d)", t)
    if m:
        for fmt in ("%B %d %Y", "%b %d %Y"):
            try:
                released = datetime.strptime(f"{m.group(1)[:3] if fmt == '%b %d %Y' else m.group(1)} {m.group(2)} {m.group(3)}", fmt).date()
                break
            except ValueError:
                pass
    if released is None:
        m = re.search(r"\b(\d{1,2})/(\d{1,2})/(20\d\d)\b", t)
        released = date(int(m.group(3)), int(m.group(1)), int(m.group(2))) if m else None
    d = re.search(r"Beginning with the \w+ (20\d\d) report, LIMRA updated its sales definition", t)
    i = t.find("WINDSOR, Conn.")
    return (t[i:] if i >= 0 else t)[:15000], released, int(d.group(1)) if d else None


ABBREVIATIONS = re.compile(r"\b(U\.S|Inc|Conn|Corp|Co|No|vs|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\.")
PRODUCT_WORDS = re.compile(r"\b(fixed[- ]indexed|indexed|variable|fixed[- ]rate|fixed|registered|rila|fia|frd|va|"
                           r"spia|dia|income|immediate|deferred|traditional|structured|buffer)\b")
PART_YEAR = re.compile(r"first half|six months|nine months|year[- ]to[- ]date|\bYTD\b|full[- ]year|for the year|annual",
                       re.I)


def yoy_cue(year, q):
    """Words that tie a change to the same quarter a year earlier."""
    w = QUARTER_WORDS[q]
    return re.compile(rf"year[- ]over[- ]year|same (period|quarter)|prior[- ]year|(a|the) year (earlier|ago|before)|"
                      rf"{w}( of)? {year - 1}|{w} {year - 1}", re.I)


def parse_change(change, evidence, year=None, q=None):
    """Signed % change from the CHANGE field, or None unless the evidence sentence states it
    unambiguously as a change from the same quarter a year earlier."""
    if not change or change.upper() == "NONE" or change not in evidence:
        return None
    if year is not None:
        # The year-ago reference has to sit in the change's own clause: "up 17% from the first
        # quarter and down 9% from the second quarter of 2025" makes only the second one count.
        pos = evidence.index(change)
        clause = change + re.split(r",| and | but |;", evidence[pos + len(change):], maxsplit=1)[0]
        if not yoy_cue(year, q).search(clause):
            return None
    low = change.lower()
    if re.search(r"\b(level|flat|unchanged)\b", low) and "%" not in low:
        return 0.0
    m = re.search(r"(\d+(?:\.\d+)?)\s*%", low)
    if not m:
        return None
    up = any(re.search(rf"\b{w}", low) for w in UP_WORDS)
    down = any(re.search(rf"\b{w}", low) for w in DOWN_WORDS)
    if up == down:
        return None
    return float(m.group(1)) * (1 if up else -1)


def verify_quarter(line, text, released):
    """One model line -> {quarter, total, yoy, evidence} if it checks out against the text: the
    evidence is a single sentence copied word for word, about total annuity sales (not a product
    line, a half-year or year-to-date figure), naming the quarter and containing the exact total."""
    m = re.match(r"\s*(?:[-*•]\s*)?(?:QUARTER\s+)?(20\d\d)-Q([1-4])\s*\|\s*TOTAL\s+\$([\d.,]+)\s*billion\s*\|"
                 r"\s*CHANGE\s+(.*?)\s*\|\s*EVIDENCE\s+(.+?)\s*$", line)
    if not m:
        return None
    year, q, total_s, change, evidence = int(m.group(1)), int(m.group(2)), m.group(3), m.group(4), m.group(5)
    evidence = evidence.strip('"“” ')
    total = float(total_s.replace(",", ""))
    masked = ABBREVIATIONS.sub(r"\1", evidence).rstrip('.”" ')
    # About total sales: "annuity sales" with no product name in front, or, in the release's
    # opening lines (which report totals before any product line), "sales" with none.
    i = evidence.lower().find("annuity sales")
    if i < 0 and 0 <= text.find(evidence) < LIMRA_LEAD_CHARS:
        i = evidence.lower().find("sales")
    ok = (evidence in text                                      # copied, not paraphrased
          and len(evidence) <= 400
          and not re.search(r"[.!?][”\"']?\s+[A-Z“\"]", masked)  # one sentence, not a stretch of text
          and f"${total_s} billion" in evidence                 # the total is in that sentence
          and QUARTER_WORDS[q] in evidence.lower()              # and so is the quarter
          and i >= 0 and not PRODUCT_WORDS.search(evidence.lower()[max(0, i - 40):i])  # total sales
          and not PART_YEAR.search(evidence)                    # not a half-year or year-to-date total
          and 50 <= total <= 300                                # a market total, not a product line
          and released is not None and year in (released.year, released.year - 1))
    if not ok:
        return None
    return dict(quarter=f"{year}-Q{q}", total=total, yoy=parse_change(change, evidence, year, q), evidence=evidence)


def read_release(url):
    """Fetches one release and extracts its quarterly totals with DeepSeek."""
    text, released, definition = release_text(fetch(url))
    # Early figures say "according to preliminary results"; later releases revise them.
    status = "preliminary" if re.search(r"\bpreliminary results\b", text, re.I) else "final"
    rec = dict(released=released.isoformat() if released else None, status=status, quarters=[],
               definition_change=definition, model=DEEPSEEK_MODEL_NAME)
    if released is None:
        return rec
    check_model("reading LIMRA releases")
    r = deepseek("/chat/completions", {
        "model": DEEPSEEK_MODEL, "reasoning_effort": "high", "max_tokens": 16000,
        "messages": [{"role": "system", "content": LIMRA_INSTRUCTIONS},
                     {"role": "user", "content": text}]})
    choice = r["choices"][0]
    if choice.get("finish_reason") != "stop":
        raise RuntimeError(f"the model stopped early ({choice.get('finish_reason')})")
    for line in (choice["message"].get("content") or "").splitlines():
        if re.search(r"20\d\d-Q[1-4]\s*\|", line):  # the model sometimes drops "QUARTER"
            q = verify_quarter(line, text, released)
            if q:
                rec["quarters"].append(q)
            else:
                rec.setdefault("rejected", []).append(line.strip()[:300])
    return rec


def limra_release_urls():
    """([URL of every release LIMRA lists], problem or None). The sitemap has them all but can be
    weeks out of date, so the newsroom page, which shows the newest few, is read as well; if that
    page can't be read the sitemap is used alone and the problem is reported."""
    urls = re.findall(r"<loc>([^<]+)</loc>", fetch(LIMRA_SITEMAP, check=xml_check).decode("utf-8", "replace"))
    try:
        page = fetch(LIMRA_NEWSROOM).decode("utf-8", "replace")
    except Exception as e:
        return urls, (f"LIMRA's newsroom page couldn't be read today ({short_error(e)}), so only its sitemap "
                      "was searched for new releases; the sitemap can be weeks behind.")
    for href in re.findall(r'href="([^"]*/newsroom/news-releases/20\d\d/[^"]+)"', page):
        urls.append(urllib.parse.urljoin(LIMRA_NEWSROOM, html.unescape(href)))
    return urls, None


def limra_quarters():
    """({quarter: chosen figure}, [problems], info) from every annuity release in the window. Per
    quarter, a final figure beats a preliminary one, then the later release wins. info holds the
    year LIMRA changed its sales definition (or None), how far final changes have moved from
    preliminary ones, and how many figures failed the checks. A stated change that disagrees
    with the two totals by more than LIMRA_CHANGE_SLACK points is dropped."""
    store = load_json_store(LIMRA_STORE)
    problems = []
    first_year = TODAY.year - LIMRA_YEARS
    urls, problem = limra_release_urls()
    if problem:
        problems.append(problem)
    same = lambda u: u.rstrip("/").lower()  # one release can be listed with and without a final slash
    read = {same(u) for u in store}
    for url in urls:
        low = url.lower()
        if "/newsroom/news-releases/" not in low or "annuit" not in low:
            continue
        y = re.search(r"/news-releases/(20\d\d)/", url)
        if same(url) in read or (y and int(y.group(1)) < first_year):
            continue
        read.add(same(url))
        try:
            store[url] = read_release(url)
        except Exception as e:  # leave it out of the store so the next run tries again
            problems.append(f"{url}: {short_error(e)}")
    save_json_store(LIMRA_STORE, store)
    best, by_quarter = {}, {}
    for url, rec in store.items():
        for q in rec["quarters"]:
            cand = dict(q, url=url, status=rec["status"], released=rec["released"])
            by_quarter.setdefault(q["quarter"], []).append(cand)
            key = (STATUS_RANK[rec["status"]], rec["released"] or "")
            cur = best.get(q["quarter"])
            if cur is None or key > (STATUS_RANK[cur["status"]], cur["released"] or ""):
                best[q["quarter"]] = cand
    breaks = [rec.get("definition_change") for rec in store.values() if rec.get("definition_change")]
    definition = min(breaks) if breaks else None
    across = lambda q: definition is not None and int(q[:4]) == definition  # compares new with old
    for q, v in best.items():
        prev = best.get(f"{int(q[:4]) - 1}{q[4:]}")
        if prev and not across(q):
            computed = (v["total"] / prev["total"] - 1) * 100
            if v["yoy"] is None:
                v["yoy"], v["computed"] = computed, True
            elif abs(v["yoy"] - computed) > LIMRA_CHANGE_SLACK:
                problems.append(f"{q}: LIMRA's stated change ({v['yoy']:+.0f}%) doesn't match its totals "
                                f"({computed:+.0f}%), so it isn't used")
                v["yoy"] = None
    revisions = [abs(f["yoy"] - p["yoy"]) for vs in by_quarter.values()
                 for f in vs if f["status"] == "final" and f["yoy"] is not None
                 for p in vs if p["status"] == "preliminary" and p["yoy"] is not None]
    rejected = sum(len(rec.get("rejected", [])) for rec in store.values()
                   if (rec.get("released") or "") >= f"{first_year + 1}")
    return best, problems, dict(definition=definition, revision=max(revisions, default=None), rejected=rejected)


def next_quarter(q):
    y, n = int(q[:4]), int(q[-1])
    return f"{y + n // 4}-Q{n % 4 + 1}"


def quarter_end(q):
    y, n = int(q[:4]), int(q[-1])
    return date(y + n // 4, n % 4 * 3 + 1, 1) - timedelta(days=1)


def expected_limra_quarter(today):
    """The newest quarter LIMRA should have reported by today: preliminary figures come about
    four weeks after a quarter ends."""
    y, n = today.year, (today.month - 1) // 3  # quarters fully ended this year
    q = f"{y}-Q{n}" if n else f"{y - 1}-Q4"
    if (today - quarter_end(q)).days < LIMRA_LAG_DAYS:
        q = f"{int(q[:4]) - 1}-Q4" if q[-1] == "1" else f"{q[:4]}-Q{int(q[-1]) - 1}"
    return q


def fmt_change(v):
    """A whole-percent change with its sign, and plain "0%" when it rounds to zero."""
    return "0%" if round(v) == 0 else f"{v:+.0f}%"


def block_annuities():
    rule = ("Annuities bring in much of the insurance money that Ares says buys AI debt, so two quarters in a row of sales "
            "below a year earlier would be a bad sign.")
    try:
        best, problems, info = limra_quarters()
    except Exception as e:
        best, problems, info = {}, [f"LIMRA's releases couldn't be read today ({short_error(e)})."], {}
    qname = lambda q: f"Q{q[-1]} {q[:4]}"
    definition = info.get("definition")
    across = lambda q: definition is not None and int(q[:4]) == definition
    out = ""
    quarters = sorted(best)
    if quarters:
        brief, rows = [], []
        for q in reversed(quarters):
            v = best[q]
            change = "not stated" if v["yoy"] is None else fmt_change(v["yoy"])
            if v["yoy"] is not None and v["yoy"] < 0:
                change = f'<span class="bad">{change}</span>'
            brief.append([f'<a href="{esc(v["url"])}">{qname(q)}</a>', f"${v['total']:,.1f}B", change])
            rows.append([qname(q), f"${v['total']:,.1f}B",
                         change + ", from the totals" * bool(v["yoy"] is not None and v.get("computed"))
                         + " †" * bool(across(q) and v["yoy"] is not None),
                         v["status"], f'<a href="{esc(v["url"])}">{esc(v["released"])}</a>'])
        out += for_page(table(["Quarter", "US annuity sales", "vs a year earlier"], brief[:4]))
        out += for_llms(table(["Quarter", "US annuity sales", "vs a year earlier", "Figures", "LIMRA release"], rows))
    expected = expected_limra_quarter(TODAY)
    crossed, detail, preliminary, fall = None, "", "", 0
    if len(quarters) < 2:
        detail = "Too few quarters were found."
    elif expected not in best:
        detail = f"LIMRA's {qname(expected)} figures should be out by now but weren't found."
    else:
        a, b = best[quarters[-2]], best[quarters[-1]]
        if next_quarter(quarters[-2]) != quarters[-1]:
            detail = f"{qname(quarters[-2])} and {qname(quarters[-1])} aren't consecutive quarters."
        elif a["yoy"] is None or b["yoy"] is None:
            detail = "The change on a year earlier is missing for one of the last two quarters."
        elif across(quarters[-1]) or across(quarters[-2]):
            detail = (f"LIMRA reports {fmt_change(a['yoy'])} and {fmt_change(b['yoy'])} for the last two quarters, but it "
                      f"changed what it counts as a sale in January {definition}, so the comparison may not be fair.")
        else:
            crossed, fall = a["yoy"] < 0 and b["yoy"] < 0, (a["yoy"] + b["yoy"]) / 2
            detail = (f"Sales were {fmt_change(a['yoy'])} and {fmt_change(b['yoy'])} on a year earlier in the last "
                      "two quarters.")
        if b["status"] == "preliminary":
            moved_by = info.get("revision")
            preliminary = "The latest figures are preliminary" + (
                f", and final figures have moved such changes by up to {moved_by:.0f} points." if moved_by else ".")
    out += line(rule, crossed, detail,
                "total US annuity sales were lower than in the same quarter a year earlier in both of the last two quarters",
                any_fall(fall))
    for p in problems:
        out += f'<p class="error">{esc(p)}</p>'
    try:  # the news shouldn't take the LIMRA figures down with it
        news, _, news_detail = feed_block("F")
        news = llms_version(news)
    except Exception as e:
        print(f"ERROR in annuity sales news: {e!r}", file=sys.stderr)
        warn("The annuity news couldn't be read today.")
        news, news_detail = f'<p class="error">The annuity news couldn\'t be read today ({esc(short_error(e))}).</p>', ""
    rejected = info.get("rejected")
    out += background(
        "Ares says insurers are the main lenders behind AI debt, and annuities bring in much of their money.",
        "LIMRA, an insurance trade group, announces US annuity sales in news releases about a month after each quarter ends. "
        f"{esc(DEEPSEEK_MODEL_NAME)} copies each quarter's total and its change on a year earlier from the release, and a "
        "figure is only used if the sentence it comes from appears word for word and matches the total and quarter. Final "
        "figures replace preliminary ones."
        + (f" {rejected} figure{'s' * (rejected != 1)} from recent releases failed these checks." if rejected else "")
        + f" {preliminary}",
        (f"In January {definition} LIMRA started counting transfers between a company's own contracts as sales. Its "
         f"{definition} changes compare with {definition - 1} figures that may use the old definition, so they're marked † "
         "and can't settle the warning." if definition else ""))
    out += for_llms(f"<h4>{esc(FEEDS['F'][1])}</h4>{news}" + (f"<p>{news_detail}</p>" if news_detail else ""))
    return out + source("LIMRA news releases", "https://www.limra.com/en/newsroom/news-releases/")


def block_news():
    out = for_page(f'<p class="muted">{esc(DEEPSEEK_MODEL_NAME)} picks these stories out of Google News, and it can be '
                   "wrong.</p>")
    out += for_llms(
        "<p>The headlines come from Google News searches covering the last 30 days. Reports of the same event are grouped "
        f"into one story. ALERT means {esc(DEEPSEEK_MODEL_NAME)} judged the story to match what its section looks for. It "
        "reads only the headlines and it can be wrong, so read a story before relying on it. It's told to flag concrete "
        "events only, such as a cancellation, a downgrade or a default, and to leave out opinion, speculation, share price "
        f"moves and analysts' stock ratings. NEW means the story is from the last {NEW_DAYS} days and this page first saw it "
        f"today. {esc(headlines()[1])}</p>"
        "<p>The text after “Event” is the model's name for what happened, and an ALERT also has its reason for the flag. A "
        "section with nothing flagged only says there's no warning if every headline its searches found was read. When "
        "older headlines were dropped, it asks for a check by hand instead.</p>")
    for fid in FEEDS:
        if fid == "F":  # annuity sales news sits with the LIMRA figures
            continue
        _, title, queries, flag_when, rule, why = FEEDS[fid]
        html_, crossed, detail = feed_block(fid)
        SECTION[0] = (title, slug(title))
        intro = for_llms(
            f"<p>{why}</p><p>The model is told to flag {esc(flag_when)}.</p><p>The Google News "
            f"search{'es' * (len(queries) > 1)} behind this section:</p><ul>"
            + "".join(f"<li>{esc(q)}</li>" for q in queries) + "</ul>")
        stories = len(linked_alerts(headlines()[0][fid]["stories"]))
        out += section(intro + html_ + line(rule, crossed, detail, "the model flagged at least one story in this section",
                                            stories / 2))  # the model can be wrong, so two stories count as one
    return out + source("Google News", "https://news.google.com/")


SECTIONS = [
    ("1. Credit and share prices", [
        ("Corporate bond spreads", block_spreads),
        ("Default risk from credit default swaps", block_cds),
        ("Market-implied ratings", block_cds_ratings),
        ("Share prices", block_share_prices),
    ]),
    ("2. Spending and income", [
        ("Big tech's capital spending and free cash flow", block_hyperscalers),
        ("Revenue against capital spending", block_payback),
        ("Nvidia's revenue and receivables", block_nvidia),
        ("Stakes in and guarantees for other companies", block_nvidia_financing),
        ("Contract backlog", block_backlog),
        ("Commitments not on the balance sheet", block_commitments),
    ]),
    ("3. Computing power and storage", [
        ("GPU rental prices", block_gpu_prices),
        ("Hard drive makers' margins", block_hard_drives),
        ("Investment in computers and software", block_buildout),
        ("US businesses using AI", block_adoption),
        ("AI use by country", block_ai_countries),
    ]),
    ("4. Insurance", [
        ("Annuity sales", block_annuities),
    ]),
    ("5. News", [
        ("", block_news),
    ]),
]

NOT_HERE = (
    "Private credit deals, what OpenAI and Anthropic earn and spend, the price of private computing contracts and how much "
    "capacity sits idle are all missing. Company figures can be up to four months old."
)

CSS = """
body{font:16px/1.5 system-ui,sans-serif;max-width:1000px;margin:24px auto;padding:0 16px 64px;color:#111;background:#fff}
h1{font-size:34px;line-height:1.2;margin:0 0 8px}
h2{font-size:26px;line-height:1.25;margin:48px -16px 10px;border-bottom:3px solid #111;padding:8px 16px 6px}
h3{font-size:20px;line-height:1.3;margin:0 0 8px}
/* A section and its heading. --bad is how red the background is, from 0 to 1 (see redness). The
   background reaches into the page's margins, so that the text keeps its full width. */
.part{margin:10px -16px;padding:14px 16px 10px;border-radius:8px}
.part,h2{background:rgba(230,0,40,calc(var(--bad,0)*.12))}
h4{font-size:17px;margin:24px 0 4px}
table{border-collapse:collapse;width:100%;margin:10px 0;font-size:15px;line-height:1.4;font-variant-numeric:tabular-nums}
td,th{border-bottom:1px solid #b8bcc4;padding:5px 14px 5px 10px;text-align:left;vertical-align:top}
/* A table with red and green cells stays white on a section's red, or its plain cells would look like falls. */
.part table:has(td[style]) td{background:#fff}
th{background:#e4e7ec;border-bottom:2px solid #555;font-weight:700;vertical-align:bottom}
ul{margin:6px 0;padding-left:20px}
details{margin:4px 0}
summary{cursor:pointer}
.bad{color:#b00020;font-weight:700}
.error{color:#b00020}
.muted{color:#333;font-size:14px;margin:6px 0}
/* The state of a warning line: a color and an icon beside the words. */
.line,[data-state]{border-left:6px solid #6b7280;background:#f1f3f5;padding:10px 14px;margin:10px 0}
.line p{margin:0}
.line p+p{margin-top:4px;color:#333}
[data-state]{position:relative;padding-left:48px}
[data-state]::before{position:absolute;left:12px;top:10px;width:24px;height:24px;border-radius:50%;color:#fff;
  font-weight:700;line-height:24px;text-align:center}
[data-state=warning]{border-color:#b00020;background:#fdeaec}
[data-state=warning]::before{content:"!";background:#b00020}
.part [data-state=warning]{background:#fff;box-shadow:inset 0 0 0 1px #dfa0aa}  /* stands out on any shade of red */
[data-state=check]{border-color:#8a5a00;background:#fff4d6}
[data-state=check]::before{content:"?";background:#8a5a00}
[data-state=fine]{border-color:#1b6e2e;background:#eaf5ec}
[data-state=fine]::before{content:"\\2713";background:#1b6e2e}
.glance{margin:16px 0}
.glance summary{margin:0;font-weight:700}
.glance p{margin:0 0 4px;font-weight:700}
.glance ul{margin:0;columns:2;column-gap:24px}
.warnings{border:2px solid #b00020;background:#fff;padding:8px 14px;margin:12px 0}
.warnings ul{margin:4px 0}
.legend{font-size:14px;margin:8px 0;padding:0;list-style:none}
.legend li{margin:3px 0;padding-left:26px;text-indent:-26px}
.sym{display:inline-block;width:18px;margin-right:8px;text-align:center;text-indent:0}
.key{display:inline-block;width:16px;height:10px;vertical-align:middle;border-radius:2px}
.multiples{display:flex;flex-wrap:wrap;gap:8px 20px}
.multiples>div{flex:0 1 306px;min-width:260px}
.multiples h5{margin:10px 0 2px;font-size:15px}
.narrow{display:none;max-width:480px}
@media (max-width:800px){.wide{display:none}.narrow{display:block}}
@media (min-width:601px){.date{white-space:nowrap}}
@media (max-width:600px){.glance ul{columns:1}table{font-size:14px}td,th{padding:5px 6px}
  .multiples>div{flex:1 1 260px;max-width:380px}}
/* On phones a table that is still too wide scrolls sideways by itself, not the whole page. */
@media (max-width:500px){table{display:block;overflow-x:auto}table:has(td[style]) :is(td,th){padding:5px 3px}}
a.gh{position:fixed;right:16px;bottom:16px;display:grid;place-items:center;width:40px;height:40px;border-radius:50%;
  background:#fff;color:#111}
a.gh svg{width:24px;height:24px;fill:currentColor}
""" + "".join(f"table[data-n~='{i}'] :is(th,td):nth-child({i}){{text-align:right}}\n" for i in range(2, 10))

# The source code, in the bottom-right corner, as on gestaltschaft.com/feeds. The mark is GitHub's
# (Octicons mark-github, 16x16).
GITHUB_LINK = (
    '<a class="gh" href="https://github.com/barancimen/bubble" target="_blank" rel="noopener noreferrer" '
    'title="Source code on GitHub" aria-label="Source code on GitHub"><svg viewBox="0 0 16 16" aria-hidden="true">'
    '<path d="M8 0c4.42 0 8 3.58 8 8a8.013 8.013 0 0 1-5.45 7.59c-.4.08-.55-.17-.55-.38 0-.27.01-1.13.01-2.2 '
    '0-.75-.25-1.23-.54-1.48 1.78-.2 3.65-.88 3.65-3.95 0-.88-.31-1.59-.82-2.15.08-.2.36-1.02-.08-2.12 0 0-.67-.22-2.2.82'
    '-.64-.18-1.32-.27-2-.27-.68 0-1.36.09-2 .27-1.53-1.03-2.2-.82-2.2-.82-.44 1.1-.16 1.92-.08 2.12-.51.56-.82 1.28-.82 '
    '2.15 0 3.06 1.86 3.75 3.64 3.95-.23.2-.44.55-.51 1.07-.46.21-1.61.55-2.33-.66-.15-.24-.6-.83-1.23-.82-.67.01-.27.38'
    '.01.53.34.19.73.9.82 1.13.16.45.68 1.31 2.69.94 0 .67.01 1.3.01 1.49 0 .21-.15.45-.55.38A7.995 7.995 0 0 1 0 8c0-4.42 '
    '3.58-8 8-8Z"/></svg></a>'
)


def warning_count(warnings, checks, sections):
    """The line on the closed menu at the top of the page, e.g. "There are warnings today in 10 of the
    22 sections that test for them, and 2 more need checking by hand."."""
    if warnings == 1:
        text = f"There's a warning today in 1 of the {sections} sections that test for one"
    elif warnings:
        text = f"There are warnings today in {warnings} of the {sections} sections that test for them"
    else:
        text = f"There are no warnings today in the {sections} sections that test for them"
    if checks:
        text += f", {'and' if warnings else 'but'} {checks}{' more' * bool(warnings)} need{'s' * (checks == 1)} checking by hand"
    return text + "."


def glance():
    """The menu at the top of the page, closed until it's clicked. Its line counts the sections with a
    warning, out of those that have a warning line. Inside is every such section, under the worst
    state any of its lines is in, linked to the section."""
    worst = {}  # (title, anchor) -> 0 no warning, 1 check by hand, 2 warning
    for title, anchor, crossed, *_ in STATUS:
        worst[(title, anchor)] = max(worst.get((title, anchor), 0), 2 if crossed else 1 if crossed is None else 0)
    if not worst:
        return ""
    ranks = list(worst.values())
    state = STATES[{2: True, 1: None, 0: False}[max(ranks)]]
    out = (f'<details class="glance"><summary data-state="{state}">'
           f"{warning_count(ranks.count(2), ranks.count(1), len(ranks))}</summary>")
    for rank, crossed, label in ((2, True, '<span class="bad">There\'s a warning today</span> in these sections.'),
                                 (1, None, "These need checking by hand today."),
                                 (0, False, "There's no warning today in these.")):
        links = [f'<li><a href="#{esc(anchor)}">{esc(title)}</a></li>' for (title, anchor), r in worst.items() if r == rank]
        if links:
            out += f'<div data-state="{STATES[crossed]}"><p>{label}</p><ul>{"".join(links)}</ul></div>'
    return out + "</details>"


def summary():
    """The table at the top of llms.txt: every warning line with its state and what sets it off."""
    state = {True: "Warning", False: "No warning", None: "Check by hand"}
    rows = [[esc(title), f"<b>{state[crossed]}</b>" if crossed else state[crossed], detail, f"{test[:1].upper()}{test[1:]}."]
            for title, _, crossed, detail, test, _ in STATUS]
    return ("<h2>Every signal today</h2><p>A section can have more than one warning line. “Check by hand” means the data "
            "needed for a verdict are missing, too old or incomplete, so it's neither good nor bad news.</p>"
            + table(["Section", "State", "What the figures say", "What counts as a warning"], rows)) if rows else ""


# ---------- what llms.txt says about the whole page ----------

INTRODUCTION = (
    "<p>There's no overall score. Each signal is compared with its own warning line, and the lines are this page's own "
    "choices. A warning means one measure has moved the way it would be expected to in a bust.</p>"
    "<p>The signals come mostly from three sources.</p><ul>"
    f'<li>Ares\'s Fall 2026 newsletter <a href="{ARES_URL}">In the Gaps</a> is about the debt that pays for AI data '
    "centers.</li>"
    f'<li><a href="{GROUNDBREAKER_URL}">Groundbreaker\'s articles on AI</a> compare the prices of credit default swaps with '
    "agency ratings and follow the guarantees that big companies give to smaller ones.</li>"
    f'<li>John Hempton\'s interview <a href="{HEMPTON_URL}">Why Data Centres Will Change the World and Bankrupt Their '
    "Builders</a> argues that computing power is expensive to build, cheap to run and much the same whoever sells it. Like "
    "fiber optics around 2000, it can change the world and still bankrupt its builders.</li></ul>"
    "<p>In the tables, 100bp is one percentage point, $B is billions of US dollars, dates are written year, month, day, and "
    "quarters are dated by the day they end. An empty cell means there's no figure. “n/a” means one couldn't be worked "
    "out.</p>")

SETTINGS = [  # what llms.txt lists as the page's thresholds: value, meaning
    (f"{BBB_WIDENING_BP}bp", "Rise in BBB spreads above their one-year low"),
    (f"{HY_WIDENING_BP}bp", "Rise in high-yield spreads above their one-year low"),
    (f"{NOTCH_GAP_LINE} notches", "Average gap between agency ratings and the ratings that swap prices imply"),
    (f"{WEAK_BASKET_PCT}%", "Average one-month fall in the shares of the six most indebted companies"),
    (f"{WEAK_EACH_PCT}%", "One-month fall that at least four of those six need"),
    (f"{QQQ_CALM_PCT}%", "One-month fall in QQQ, or in the landlords, that counts as the rest of the market falling too"),
    (f"{REVENUE_PER_CAPEX:.3f}", "New revenue a year needed for each dollar of capital spending"),
    (f"{DSO_LOOKBACK} quarters", "How far back a high in Nvidia's days of sales owed is measured"),
    (f"{GPU_DROP_13W_PCT}%", "Fall in the on-demand price of a GPU over 13 weeks"),
    (f"{GPU_SPOT_DROP_13W_PCT}%", "Fall in the spot price of a GPU over 13 weeks"),
    (f"{GPU_SPOT_MIN_SELLERS} sellers", "Fewest spot sellers a week needs to be compared"),
    (f"${ANTHROPIC_IPO_PRICE}", "Anthropic's IPO price, which its shares shouldn't fall below"),
    (f"{HARDWARE_DROP_PCT}%", "Average one-month fall in the shares of hardware makers"),
    (f"{HDD_MARGIN_DROP_PTS} points", "Fall in a hard drive maker's gross margin from its best of the four quarters before"),
    (f"{BUILDOUT_DROP_PTS} points", "Fall in tech investment as a share of GDP from its two-year high"),
    (f"{ADOPTION_BACK} surveys", "Gap between the two averages of businesses using AI"),
    (f"{SEC_STALE_DAYS} days", "Age at which a company's newest quarterly figures are called unusually old"),
]


def sources_table():
    sec = lambda cik, concept: f"https://data.sec.gov/api/xbrl/companyconcept/CIK{cik:010d}/us-gaap/{concept}.json"
    rows = [[f"{t} capital spending", sec(c, x)] for t, c, x in HYPERSCALERS]
    rows += [[f"{t} operating cash flow", sec(c, "NetCashProvidedByUsedInOperatingActivities")] for t, c, _ in HYPERSCALERS]
    rows += [[f"{t} revenue, under one of two tags", sec(c, x)] for t, c, _ in HYPERSCALERS for x in REVENUE_CONCEPTS]
    rows += [["NVDA revenue", sec(NVDA_CIK, "Revenues")], ["NVDA receivables", sec(NVDA_CIK, "AccountsReceivableNetCurrent")],
             ["NVDA gains and losses on investments", sec(NVDA_CIK, "GainLossOnInvestments")]]
    rows += [[f"NVDA {short}", sec(NVDA_CIK, x)] for x, _, short in NVDA_FINANCING]
    rows += [[f"{t} guarantees", sec(c, "GuaranteeObligationsMaximumExposure")] for t, c, _ in GUARANTORS]
    rows += [[f"{t} backlog", sec(c, "RevenueRemainingPerformanceObligation")] for t, c in BACKLOG]
    rows += [[f"{t} commitments", sec(c, x)] for t, c, x, _ in COMMITMENTS]
    rows += [[f"{name} {what}", sec(c, x)] for name, c, _ in HDD_MAKERS
             for what, x in (("revenue", HDD_REVENUE), ("cost of sales", HDD_COST), ("inventories", "InventoryNet"))]
    rows += [["BBB spreads", fred_url("BAMLC0A4CBBB")], ["High-yield spreads", fred_url("BAMLH0A0HYM2")], ["US GDP", fred_url("GDP")]]
    rows += [[name, fred_url(sid)] for sid, name, _ in BUILDOUT]
    rows += [[f"{name} rental prices", f"https://getdeploying.com/dataset/gpu-prices/{s}.csv"] for s, name in GPU_MODELS]
    rows += [["US businesses using AI", BTOS_URL], ["People using AI by country, a list of files", AI_USERS_LIST],
             ["Businesses using AI by country", OECD_AI_URL], ["Credit default swap trades, one file a day", "https://pddata.dtcc.com/ppd/secdashboard"],
             ["Annuity sales", LIMRA_NEWSROOM]]
    return table(["Figure", "Address"], [[esc(a), esc(u)] for a, u in rows])


def about():
    """The end of llms.txt: what the page leaves out, how it's updated, its thresholds and its sources."""
    return (
        "<p>The page doesn't track the private placements and securitizations Ares describes, the exit clauses in individual "
        "deals, insurers' returns, or commitments that companies only describe in the text of their filings. From Hempton's "
        "argument, it's missing what OpenAI and Anthropic earn and spend on computing power, what private compute contracts "
        'cost, how much capacity sits idle, and what model makers charge. Ares\'s advice is to "reef early", reducing sail well '
        'before the storm, because "cycles are easy, but timing is hard."</p>'
        "<h2>How the page is made</h2>"
        "<p>A script downloads everything twice a day, at 03:00 and 15:00 UTC, and rebuilds the page. Quarterly company figures "
        "only change when a company files with the SEC, so they can be up to four months old. When a download "
        "fails, the page uses the last good copy and says so in the section. When a figure can't be read at all, its warning "
        "line asks for a check by hand, unless the figures that could be read already give a warning.</p>"
        f"<p>{esc(DEEPSEEK_MODEL_NAME)}, a language model, is used in three places. It groups and flags headlines, copies "
        "annuity sales out of LIMRA's releases, and reads credit default swap levels out of headlines. Figures it copies are "
        "checked against the source text word for word. Everything else is arithmetic on published data. The agency ratings are "
        "entered by hand.</p>"
        '<p>The code is at <a href="https://github.com/barancimen/bubble">github.com/barancimen/bubble</a>.</p>'
        "<h3>Warning levels</h3>" + table(["Value", "What it applies to"], [[esc(v), esc(m)] for v, m in SETTINGS])
        + "<h3>Where the data come from</h3><p>The SEC asks clients to identify themselves with a name and contact address. "
        "Share prices come from Yahoo Finance and headlines from Google News, whose searches are listed in each news "
        "section." + (" The FRED figures are read through FRED's API, which needs a key, and from the pages listed here when "
                      "the API fails." if FRED_API_KEY else "") + "</p>" + sources_table())


# ---------- the page as Markdown ----------
# llms.txt is llms_version() of the finished page turned into Markdown. A model can't read a drawing,
# so each chart left in it is replaced by tables of the values it draws (CHARTS).

LLMS_NOTE = (f"This is the long version of {PAGE_URL}, written for language models. It has the same signals and the same "
             "verdicts, with the method, background and data that the page leaves out. The news is at the end and takes up "
             "most of the file.")
LLMS_COMMENT = f"<!-- View the markdown version of this page with raw data at {LLMS_URL} -->"
BREAK = "\0"  # stands for a <br> until a block's text is laid out


def md_text(text):
    """Text with the characters that Markdown would read as formatting escaped."""
    text = re.sub(r"([\\`*\[\]<~])", r"\\\1", text)
    return re.sub(r"(?<![A-Za-z0-9])_|_(?![A-Za-z0-9])", r"\\_", text)


def md_url(url):
    url = url.replace(" ", "%20").replace("<", "%3C").replace(">", "%3E")
    return f"<{url}>" if "(" in url or ")" in url else url


def md_table(header, rows):
    # a cell is one line, whatever its text holds
    cells = lambda row: "| " + " | ".join(" ".join(str(c).split()).replace("|", "\\|") for c in row) + " |"
    return [cells(header), "|" + "---|" * len(header)] + [cells(r) for r in rows]


class Markdown(HTMLParser):
    """Turns the page into Markdown. It knows only the elements this script writes: headings,
    paragraphs, lists (also folded in <details>), tables, links, bold and red text, warning lines
    (quoted) and charts."""
    HEADINGS = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5}
    INLINE = ("a", "b", "span")
    BLOCKS = ("p", "ul", "li", "details", "summary", "table", "tr", "div", *HEADINGS)

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.lines = []      # the Markdown so far
        self.text = []       # pieces of the block being read
        self.open = []       # inline elements being read: (tag, where its text starts, attributes)
        self.divs = []       # the class of each <div> being read
        self.skip = None     # [tag, how many of it are open] inside an element that is left out
        self.depth = 0       # how many lists deep
        self.bullet = False  # the next block starts a list item
        self.quoted = None   # paragraphs written so far of the warning line being read
        self.rows = None     # rows of the table being read

    def gap(self):
        if self.lines and self.lines[-1] != "":
            self.lines.append("")

    def inline(self):
        """The text gathered so far, on one line except where there was a <br>."""
        text = " ".join("".join(self.text).split())
        self.text = []
        return re.sub(f" ?{BREAK} ?", "\n", text).strip("\n")

    def block(self, text=None):
        """Writes text, or the text gathered so far, as a paragraph, a quoted paragraph or a line of
        a list item."""
        text = self.inline() if text is None else text
        if not text:
            return
        # a paragraph mustn't start like a heading, a quote, a list item or a numbered item
        lines = re.sub(r"^(\d+)([.)] )", r"\1\\\2", re.sub(r"^([#>+-])", r"\\\1", text)).split("\n")
        if self.depth:
            pad = "  " * self.depth
            lines = [pad + line for line in lines]
            if self.bullet:
                lines[0] = pad[2:] + "- " + lines[0][len(pad):]
            self.bullet = False
        elif self.quoted is not None:
            if self.quoted:
                self.lines.append(">")
            else:
                self.gap()
            self.quoted += 1
            lines = ["> " + line for line in lines]
        else:
            self.gap()
        self.lines += lines

    def chart(self, attrs):
        """In place of a chart, the values it draws."""
        self.block("Chart: " + md_text(attrs.get("aria-label", "")))
        for values in CHARTS.get(int(attrs["data-chart"]), ()):
            if isinstance(values, str):
                self.block(md_text(values))
                continue
            caption, header, rows = values
            clean = lambda row: [md_text(str(c)) for c in row]
            self.block(md_text(caption))
            self.gap()
            self.lines += md_table(clean(header), [clean(row) for row in rows])

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if self.skip:
            if tag == self.skip[0]:
                self.skip[1] += 1
            return
        if tag == "svg" and "data-chart" in attrs:
            self.block()
            self.chart(attrs)
        if tag in ("svg", "style", "title") or (tag == "div" and attrs.get("class") == "narrow"):
            self.skip = [tag, 1]  # drawings, and the copy of a chart that is sized for phones
        elif tag == "br":
            self.text.append(BREAK)
        elif tag in self.INLINE:
            self.open.append((tag, len(self.text), attrs))
        elif tag in ("td", "th"):
            self.text = []
        elif tag in self.BLOCKS:
            self.block()
            if tag == "ul":
                if not self.depth:
                    self.gap()
                self.depth += 1
            elif tag == "li":
                self.bullet = True
            elif tag == "table":
                self.rows = []
            elif tag == "tr":
                self.rows.append([])
            elif tag == "div":
                self.divs.append(attrs.get("class"))
                if attrs.get("class") == "line":
                    self.quoted = 0

    def handle_endtag(self, tag):
        if self.skip:
            if tag == self.skip[0]:
                self.skip[1] -= 1
                if not self.skip[1]:
                    self.skip = None
        elif tag in self.INLINE:
            self.end_inline()
        elif tag in ("td", "th"):
            self.rows[-1].append(self.inline())
        elif tag in self.HEADINGS:
            text = self.inline()
            self.gap()
            self.lines.append("#" * self.HEADINGS[tag] + " " + text)
        elif tag == "table":
            self.gap()
            self.lines += md_table(self.rows[0], self.rows[1:])
            self.rows = None
        elif tag in self.BLOCKS:
            self.block()
            if tag == "ul":
                self.depth -= 1
            elif tag == "li":
                self.bullet = False
            elif tag == "div" and self.divs.pop() == "line":
                self.quoted = None

    def handle_data(self, data):
        if not self.skip:
            self.text.append(md_text(data))

    def end_inline(self):
        """A link becomes [text](address) and bold or red text **text**. A link within the page
        keeps only its text, and one with no text (an icon) takes its label."""
        tag, start, attrs = self.open.pop()
        inner = "".join(self.text[start:])
        text = " ".join(inner.split())
        if tag == "a":
            href = attrs.get("href", "")
            text = text or md_text(attrs.get("aria-label") or attrs.get("title") or "")
            if text and not href.startswith("#"):
                text = f"[{text}]({md_url(href)})"
        elif text and (tag == "b" or attrs.get("class") == "bad"):
            text = f"**{text}**"
        else:
            return
        self.text[start:] = [" " * inner[:1].isspace() + text + " " * inner[-1:].isspace()]


def markdown(page):
    """The page's HTML as Markdown."""
    md = Markdown()
    md.feed(page)
    md.close()
    md.block()
    return "\n".join(md.lines).strip("\n") + "\n"


def llms_text(page):
    """What goes in llms.txt: llms_version() of the page as Markdown. If it can't be converted, a
    short file that says so, because an older llms.txt left in place would be served as if it were
    this update's."""
    try:
        return markdown(llms_version(page))
    except Exception as e:
        print(f"ERROR in the Markdown version of the page: {e!r}", file=sys.stderr)
        return (f"# AI Bubble Watch\n\nThe Markdown version of this page couldn't be built in the update of "
                f"{NOW:%Y-%m-%d %H:%M} UTC. The page itself is at {PAGE_URL}.\n")


def main():
    generated = f"{NOW:%Y-%m-%d %H:%M} UTC"
    out, llms = OUT, LLMS_OUT
    if CACHED:
        if not os.path.exists(FETCHED_AT):
            sys.exit("No saved responses yet: run once without --cached first.")
        generated = f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC from data fetched at {generated}"
        out, llms = PREVIEW, LLMS_PREVIEW  # never the live page
    else:
        os.makedirs(HTTP_CACHE, exist_ok=True)
        with open(FETCHED_AT, "w") as f:
            f.write(f"{NOW:%Y-%m-%d %H:%M}")
    body = []
    for heading, blocks in SECTIONS:
        parts, first = [], len(STATUS)
        for title, fn in blocks:
            SECTION[0] = (title or heading, slug(title or heading))
            part, seen = [], len(FALLBACKS)
            try:
                part.append(fn())
            except Exception as e:  # one broken source shouldn't sink the page
                print(f"ERROR in {title or heading}: {e!r}", file=sys.stderr)
                warn(f"The section {title or heading} couldn't be built today.")
                part.append(f'<p class="error">This section couldn\'t be built today ({esc(short_error(e))}).</p>')
            part.extend(f'<p class="error">{esc(n)}</p>' for n in FALLBACKS[seen:])
            parts.append(section("\n".join(part)) if title else "\n".join(part))
        reds = rednesses(STATUS[first:]).values()  # a main heading is as red as its sections are on average
        body += [f"<h2{shade(st.mean(reds) if reds else 0)}>{esc(heading)}</h2>", *parts]
    body.append("<h2>What this page doesn't track</h2>")
    body.append(for_page(f"<p>{esc(NOT_HERE)}</p>") + for_llms(about()) + f"{GITHUB_LINK}</body></html>")
    head = [
        "<!doctype html>",
        LLMS_COMMENT,
        "<html><head><meta charset='utf-8'>",
        "<meta name='viewport' content='width=device-width,initial-scale=1'>",
        f"<meta name='generated' content='{NOW:%Y-%m-%dT%H:%M:%SZ}'>",  # read by site/src/worker.js
        f"<title>bubble</title><style>{CSS}</style></head><body>",
        "<h1>AI Bubble Watch</h1>",
        for_page(f'<p class="muted">This page tracks signs that the AI boom is turning into a bust. It was last updated '
                 f'{generated}. The signals come mostly from <a href="{ARES_URL}">Ares</a>, <a href="{GROUNDBREAKER_URL}">Groundbreaker</a> and '
                 f'<a href="{HEMPTON_URL}">John Hempton</a>. The methods, background and full data are in '
                 f'<a href="{LLMS_URL}">llms.txt</a>. The redder a section\'s background, the further it is past its warning limit.</p>'),
        for_llms(f"<p>{LLMS_NOTE} It was last updated {generated}.</p>" + INTRODUCTION),
    ]
    if WARNINGS:
        head.append('<div class="warnings"><p>These problems came up in this update.</p><ul>'
                    + "".join(f"<li>{esc(w)}</li>" for w in WARNINGS) + "</ul></div>")
    head.append(for_page(glance()))
    head.append(for_llms(summary()))
    page = "\n".join(head + body)
    for path, text in ((out, page_version(page)), (llms, llms_text(page))):
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(path + ".tmp", path)
    tidy_caches()
    print(f"Wrote {out} and {llms}" + (f" with {len(WARNINGS)} warning(s)" if WARNINGS else ""))


if __name__ == "__main__":
    main()
