# AI Bubble Watch

This repo builds a single web page that tracks signs that the AI investment boom is turning into a bust. It is live at gestaltschaft.com/bubble. A much longer version for language models, in Markdown, is at gestaltschaft.com/bubble/llms.txt. `README.md` belongs to the owner and should only be changed when they ask. This file is for agents working on the code.

## What the page shows

Each signal gets a section with a chart or table and one or more warning lines. A warning line says whether there's a warning today, no warning, or something that needs checking by hand, then what the figures say and why they matter. There is no overall score. A menu at the top of the page says how many sections have a warning and lists every section by the most serious state of its lines. The background of a section gets redder the further its worst reading is past that section's own limit.

The page is short on purpose. `llms.txt` has the same signals and verdicts, and adds the exact test behind each warning, the method, the background and the full data.

The signals come mostly from three sources. The first is Ares's Fall 2026 newsletter "In the Gaps", which is about the debt financing AI data centers. The second is Groundbreaker. The third is John Hempton's interview "Why Data Centres Will Change the World and Bankrupt Their Builders", whose link is stored as `HEMPTON_URL`. Hempton argues that computing power is expensive to build, cheap to run and sold in competition, so its builders lose money once supply catches up with demand. The owner suggested the hard drive signal.

| Section | Data | Function |
|---|---|---|
| Corporate bond spreads | FRED | `block_spreads` |
| Default risk from credit default swaps, charted for CoreWeave, Oracle and Nvidia | DTCC swap trades, via `cds/cds_signal.py`, with share prices from Yahoo Finance and levels reported in the press | `block_cds` |
| Market-implied ratings of ten AI companies | DTCC swap trades, with agency ratings and a ratings grid from Groundbreaker | `block_cds_ratings` |
| Share prices of every listed company the other sections cover, with QQQ | Yahoo Finance | `block_share_prices` |
| Big tech's capital spending and free cash flow | SEC EDGAR | `block_hyperscalers` |
| Revenue against capital spending | SEC EDGAR | `block_payback` |
| Nvidia's revenue and receivables | SEC EDGAR | `block_nvidia` |
| Stakes in and guarantees for other companies, from Nvidia, Alphabet and Broadcom | SEC EDGAR | `block_nvidia_financing` |
| Contract backlog | SEC EDGAR | `block_backlog` |
| Commitments not on the balance sheet | SEC EDGAR | `block_commitments` |
| GPU rental prices, on demand, spot and reserved | GetDeploying CSV files | `block_gpu_prices` |
| Hard drive makers' margins, from Seagate and Western Digital | SEC EDGAR | `block_hard_drives` |
| Investment in computers and software as a share of GDP | FRED | `block_buildout` |
| US businesses using AI | Census Bureau BTOS spreadsheet | `block_adoption` |
| AI use by country, for people and for businesses | Microsoft's AI Diffusion files on GitHub, and the OECD | `block_ai_countries` |
| Annuity sales | LIMRA press releases, read by DeepSeek, and a ninth news feed | `block_annuities` |
| News, in eight feeds | Google News RSS, judged by DeepSeek | `block_news` |

None of these needs an API key except DeepSeek, which reads its key from `DEEPSEEK_API_KEY` or `.deepseek_api_key`. FRED's API key is optional and is read from `FRED_API_KEY` or `.fred_api_key`. Both files are ignored by git.

## Files

| Path | What it is |
|---|---|
| `bubble_watch.py` | The whole page builder. Standard library only. |
| `test_bubble_watch.py` | Unit tests for it. |
| `cds/cds_signal.py` | Prices DTCC credit default swap trades into default probabilities and draws the CDS charts. |
| `cds/test_cds_signal.py` | Tests for the CDS code. |
| `cds/CDS_VALIDATION.md` | How the CDS estimate is built and checked against published levels. |
| `cds/README.clank.md` | Notes for agents on the files in `cds/`, with a worked CoreWeave example. |
| `cds/published_levels.csv` | CDS levels reported in the press, used to check the estimate. |
| `cds/cds_check.py`, `cds/pd.py`, `cds/pd_history.py`, `cds/common.py` | Command-line tools for checking CDS numbers. |
| `cds/cds.py` | An older standalone DTCC downloader that needs pandas and requests. The page doesn't use it. |
| `serve_dashboard.py` | A small server on port 8080 for the page, at `/`, and its Markdown version, at `/llms.txt`. Its systemd service, `bubble-dashboard`, is installed but disabled. |
| `site/` | The Cloudflare Worker that serves the page and `llms.txt`. `publish.sh` copies `dashboard.html` and `llms.txt` into it and deploys with wrangler. |

These are generated and not in git: `dashboard.html`, `llms.txt`, `dashboard-preview.html`, `llms-preview.txt`, `data/`, `cds/dtcc_cache/`, `site/public/` and `site/node_modules/`.

## How it runs

Cron runs `bubble_watch.py` at 03:00 and 15:00 UTC and then `site/publish.sh`, with output appended to `data/run.log`. A full run takes about four minutes. `site/publish.sh` reads a Cloudflare token from `~/.cloudflare-token`. The Worker shows a red banner on the page, and a bold line under the title of `llms.txt`, if they are more than 30 hours old. `serve_dashboard.py` does the same.

To rebuild and publish by hand, run `SEC_USER_AGENT="bubble-watch admin@example.com" python3 bubble_watch.py` and then `./site/publish.sh`.

## How `bubble_watch.py` is put together

Every download goes through `fetch`. It saves each response in `data/http_cache` so that `--cached` runs can replay it. It also keeps the last response that passed its checks in `data/last_good`. When a download fails or returns something other than data, such as a maintenance page, `fetch` uses the saved copy and says so on the page.

`fred_series` has two ways to read a FRED series. With a key it asks FRED's API at `api.stlouisfed.org` first. If that fails, or there is no key, it reads the series' table page, `fred.stlouisfed.org/data/<series>`. `fetch_any` tries the ways in order. When a later one works, the earlier failure goes only to the log as a `NOTE` line, because the figures are still today's. When every way fails, it uses the newest saved copy from any of them and says so on the page. `fetch` is `fetch_any` with one way.

`_download` adds the FRED key to the address only as it sends the request. The address that names the saved copies never holds the key, so it stays out of `data/`, the log and the page.

In December 2026 FRED's bot filter began refusing a script's requests for `graph/fredgraph.csv` with HTTP 403, unless its servers already held a copy of the file, which they keep for about ten minutes. That is why the page moved off that address. `_download` spaces out requests to the sites in `PAUSES`, which are FRED's website and Google News.

At the end of a full run, `tidy_caches` deletes the saved responses that no later run can read. In `data/http_cache` those are the files the run didn't write, because `--cached` replays only the last full run. In `data/last_good` they are the date slices of Google News searches saved on an earlier day. `search` splits a busy search into slices whose addresses hold dates counted from today, so those addresses are new every day.

`main` builds the page from `SECTIONS`, a list of headings and block functions. Each block returns HTML. If a block raises an exception, its section shows the error and the rest of the page is still built. `per_item` lets a block go on when one company or series fails, and it marks the line as needing a check by hand.

`line(rule, crossed, detail, test, times)` draws a warning line. `crossed` is True for a warning, False for none and None for a check by hand. `detail` says what the figures show today, and `rule` says why that matters or how far is too far. Both are short whole sentences. `test` is the exact condition for a warning, and only goes in `llms.txt`. `times` is how many times its limit the reading has reached. Where one company is enough for a warning it's the number of companies, where any fall is a warning it comes from `any_fall`, and in the news it's half the number of flagged stories. Each call is also recorded in `STATUS`, which `glance` uses for the menu at the top of the page and `summary` for the table at the top of `llms.txt`. `no_line` is for signals without a fixed line.

Thresholds are constants near the top of the file, and the page text is built from them. `SETTINGS` lists them for `llms.txt`, so add a new one there too.

## The page and llms.txt

Each block returns one piece of HTML that holds both versions of its section. `for_page` marks HTML that only the page shows, `for_llms` marks HTML that only `llms.txt` has, and anything unmarked is in both. The marks are HTML comments and can't be nested. `main` builds everything once, then writes `page_version` of it as `dashboard.html` and `llms_version` of it, converted by `markdown`, as `llms.txt`.

When you add to a section, keep the page to a chart or a small table and a line or two of text. Put methods, caveats, history and full tables in `background`, which adds a "Background and data" part to the section in `llms.txt`. `INTRODUCTION` and `about` hold what `llms.txt` says about the whole page.

`markdown` knows only the elements this script writes. If a block starts using a new element, add it to the `Markdown` class and to its tests.

The page should be readable at a glance. These are the conventions for its looks:

- Text is `#111` or `#333`, and nothing is smaller than 13px on a wide screen. The grid lines of a chart are the only pale thing on the page.
- `line` gives each box a `data-state` of `warning`, `check` or `fine`, and `glance` does the same for its count and its three lists. `CSS` turns that into a color and an icon beside the words. The icons come from the style sheet, so they stay out of `llms.txt`. `Markdown` looks for `class="line"` exactly, so don't add a second class to the box.
- A cell passed to `table` can be a pair of its HTML and the attributes of its `<td>`. `move_cell` uses this to color a share price change, on a scale that reaches its darkest shade at `MOVE_FULL_PCT`. Companies in `OTHER_SHARES` are in the share prices table but in no warning.
- `section` puts each section on its background, and `redness` turns `times` into a shade from 0 to 1. The worst line counts. A numbered heading takes the average of its sections, leaving out those that can only be checked by hand. The strongest shade is still pale, so that text and charts stay readable on it.
- `table` finds the columns of numbers and the page aligns them on the right.
- A chart has one axis, from zero, with about five horizontal lines and the latest values written beside the marks in bold. The credit default swap charts are the exception, because the owner asked for the share price and the chance of default on one plot. The price is on the left axis in gray and the chance of default is on the right axis in blue, with a line every 10%. Both start at zero, and the right axis is the same for all three companies.
- `SERIES` holds the chart colors in the order to use them. They were checked as a set for color blindness, for 3:1 contrast on white and against the red of a warning, so check them again if you change one. `cds/cds_signal.py` uses the first two.
- A wide chart comes with a narrow copy for screens up to 800px, in `<div class="wide">` and `<div class="narrow">`. Look at the page at 1000, 700 and 390px wide after changing a chart, because labels can be cut off or run into each other.

A chart can't be read as text, so each chart keeps the values it draws. `column_chart` and `line_chart` do this themselves, and `block_cds` does it for the CDS charts, by calling `with_values`. That numbers the chart with a `data-chart` attribute and stores its tables in `CHARTS`. Where the HTML has the chart, the Markdown has a line starting "Chart:" with the chart's `aria-label`, followed by those tables. A new kind of chart needs its own `with_values` call, or it is left out of `llms.txt`.

In the Markdown, links within the page become plain text, the copy of a chart sized for phones is dropped, red and bold text are both bold, and a warning line is a quoted block. The news comes last because it's most of the file. If the conversion fails, `llms.txt` says so in one line, because the Worker would otherwise go on serving the last one as if it were new.

The page starts with an HTML comment, `LLMS_COMMENT`, that tells bots where the Markdown is.

Some data is kept between runs in `data/`. `headlines.json` stores every headline and the model's verdict on it, so each headline is judged once. `limra.json` stores the figures read from each LIMRA release. `oracle_prepayments.json` stores a figure that Oracle tags only in its own XBRL extension. `cds_news.json` stores CDS levels read from headlines.

## The CDS estimate

DTCC doesn't report who paid a trade's up-front payment, and the two readings can be several times apart. `cds_signal.py` settles this from quoted spreads and coupon dates where it can. A month it can't settle takes the reading closer, on a log scale, to the nearest settled months, and the chart shows it as a hollow dot. `cds/CDS_VALIDATION.md` explains the whole method.

## Hand-maintained data

`AGENCY_RATINGS` in `bubble_watch.py` holds the agency ratings of the ten companies in the market-implied ratings table, and `NOTCH_MEDIANS` holds the typical five-year spread for each rating. Both come from Groundbreaker's "Mark to Swap" article of November 20, 2026. Nothing updates them, so the page warns once the ratings are more than `AGENCY_STALE_DAYS` old. When a rating changes, edit the dict and `AGENCY_AS_OF`.

## The language model

DeepSeek is used in three places, always as `deepseek-flash`. `check_model` stops each use if that name no longer points at `DEEPSEEK_MODEL_NAME`. Its answers are checked against the source text before they are used.

For the news feeds, each entry in `HEADLINE_FEEDS` has an id, a title, the Google News searches, the rule the model is given, the rule shown on the page and the background for `llms.txt`. Changing the model's rule or `CLASSIFY_INSTRUCTIONS` changes `criteria_hash`, which makes the model judge every stored story in that feed again. Changing the title or the last two costs nothing. The page shows the newest `VISIBLE_FLAGGED` flagged stories in each feed and folds the full list away. `MAX_HEADLINES` caps the headlines per run at 750, shared fairly between feeds.

## Checking a change

Run `python3 -m unittest test_bubble_watch`, which takes about a second. The CDS tests, `cd cds && python3 -m unittest test_cds_signal`, take under a minute.

Run `python3 bubble_watch.py --cached` to rebuild the page from the responses saved by the last full run. It writes `dashboard-preview.html` and `llms-preview.txt`, makes no network or model calls and takes under a minute. A source added since the last full run has no saved response, so its section shows an error until the next full run.

The tests look for the phrases "There's a warning today", "There's no warning today" and "This needs checking by hand today". If you change that wording, change the tests too.

The machine is small, with one CPU and less than 300 MB of free memory, so keep test runs small and put a time limit on them.

## Writing for the page

The owner wants every word on the page in plain, natural English and as short as it can be. That means full sentences, contractions where they sound natural, and no bold labels, colons before a punchline, asides in brackets or dashes, strings of semicolons or coined names. Don't give every section the same stock opening. The owner had "Worry if ..." removed for that reason. `llms.txt` can be as long as it needs to be, in the same plain English. Every claim in it should come from a source the page names or from the code.

## Known gaps

The page doesn't cover private credit prices, the exit clauses in individual deals, or commitments that only appear in the text of filings. It also lacks what OpenAI and Anthropic earn and spend on computing power. Anthropic filed an S-1 in October 2026 under CIK 2130357, but its financial statements aren't tagged for machines yet. Once it files quarterly reports, `sec_concept` can read them as it does for the other companies. Toshiba, the third hard drive maker, doesn't file with the SEC, so only the news feed covers it. No regular source says how many people pay for AI in each country.

Microsoft said its next AI Diffusion report after Q2 2026 will count more AI tools. When it comes out, check whether the older periods were revised too, and update `AI_USERS_OLD_TOOLS` and the text around it.

Yahoo adjusts past share prices for splits, but `ANTHROPIC_IPO_PRICE` is fixed. If Anthropic splits its shares, divide it by the same ratio.

The cron line still uses a placeholder contact for `SEC_USER_AGENT`.
