#!/usr/bin/env python3
"""
ao3_metadata_scraper.py — AO3 Metadata Scraper
===============================================

Three-step pipeline for scraping metadata from Archive of Our Own.
Inspired by https://github.com/radiolarian/AO3Scraper  (CC BY-NC 4.0)

Step 1 — Build page URL list
    You tell it how many pages to scrape (or it fetches page 1 to find out).
    It writes every page URL to a plain text file — one URL per line.
    You can open this file and verify the URLs before anything else runs.

Step 2 — Collect work IDs
    Reads the page URLs file from Step 1, fetches each listing page,
    extracts every work ID, and writes them to a second text file.
    20 work IDs per listing page is normal.

Step 3 — Collect metadata (optional, --work-pages)
    By default Step 2 already writes the metadata CSV from what each listing
    page shows, so no work pages are visited. With --work-pages, Step 3
    instead fetches each individual work page (one extra request per work),
    which also gives the original published date.
    Body text is never downloaded.

All three steps are resumable: each output file is written incrementally
and the scraper skips entries already present on restart.

Usage
-----
    # Full pipeline — pages 1 to 62
    python ao3_metadata_scraper.py \\
        "https://archiveofourown.org/works?work_search[sort_column]=kudos_count&tag_id=Sherlock+%28TV%29" \\
        --start-page 1 --end-page 62

    # Scrape only pages 10 through 20
    python ao3_metadata_scraper.py \\
        "https://archiveofourown.org/works?tag_id=Sherlock+%28TV%29" \\
        --start-page 10 --end-page 20

    # Visit every work page too (slower; adds the published date)
    python ao3_metadata_scraper.py <url> --end-page 62 --work-pages

    # Run steps individually
    python ao3_metadata_scraper.py <url> --start-page 1 --end-page 5 --step1-only
    python ao3_metadata_scraper.py --step2 pages.txt --ids-out ids.txt
    python ao3_metadata_scraper.py --step3 ids.txt --out metadata.csv

    # Resume an interrupted Step 3
    python ao3_metadata_scraper.py --step3 ids.txt --out metadata.csv --resume

    # Retry what failed (pages and works), up to 3 passes, 10 min apart
    python ao3_metadata_scraper.py --retry --ids-out ids.txt --out metadata.csv \\
        --rounds 3 --pause 10

Note on rate limiting
---------------------
    AO3's ToS requires a minimum 5-second delay between requests.
    Do not reduce REQUEST_DELAY below 5.
    See: https://archiveofourown.org/TOS
"""

from __future__ import annotations

import argparse
import csv
import os
import re
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode, urlparse, parse_qs, urlunparse

import requests
from bs4 import BeautifulSoup


# =============================================================================
# Configuration
# =============================================================================

REQUEST_DELAY: float = 5.0   # seconds between every request — AO3 ToS minimum
PAGE_DELAY:    float = 30.0  # seconds before each listing (search/tag) page —
                             # AO3's search servers refuse requests far more often
STOP_AFTER_FAILURES: int = 10  # stop a run after this many failures in a row
                               # (0 = never); the rest are left for --retry
MAX_RETRIES:   int   = 3     # attempts per URL; failures are retried later
RETRY_DELAY:   float = 15.0  # base back-off in seconds (doubles each attempt)
REQUEST_TIMEOUT: int = 60    # seconds per request — AO3 can be slow under load

# HTTP status codes that are transient and worth retrying.
# 429 = rate-limited, 500/502/503/504 = server errors, 525 = Cloudflare SSL
# handshake error (also transient — a back-off usually clears it).
_RETRY_STATUSES = {429, 500, 502, 503, 504, 525}

AO3_BASE = "https://archiveofourown.org"

METADATA_COLUMNS: list[str] = [
    "work_id", "title", "author", "rating", "warnings", "category",
    "fandom", "relationship", "character", "additional_tags", "language",
    "series", "published", "status", "status_date", "words", "chapters",
    "comments", "kudos", "bookmarks", "hits", "summary",
]


# =============================================================================
# HTTP helper
# =============================================================================

def make_session(user_header: str = "") -> requests.Session:
    """Return a Session with a descriptive User-Agent."""
    session = requests.Session()
    ua = "Mozilla/5.0 (compatible; ao3-metadata-scraper/1.0)"
    if user_header:
        ua = f"{ua}; {user_header}"
    session.headers.update({"User-Agent": ua})
    return session


def _retry_after(resp: requests.Response) -> float:
    """Seconds from AO3's Retry-After header (sent with 429s), or 0."""
    try:
        return max(0.0, float(resp.headers.get("Retry-After", 0)))
    except (TypeError, ValueError):
        return 0.0


# Reason for the most recent failure, written to the error logs so the
# retry step can tell temporary failures (429, 5xx, timeouts) from permanent
# ones (404, 403, Access Denied).
_last_error = ""
_last_detail = ""   # headers / page title of the last failure


def _fail(reason: str, detail: str = "") -> None:
    global _last_error, _last_detail
    _last_error, _last_detail = reason, detail


def _source(resp) -> str:
    """Best guess at who refused a request, from its headers and page."""
    h = {k.lower(): v for k, v in resp.headers.items()}
    body = (resp.text or "")[:5000]
    if (h.get("cf-mitigated", "").lower() == "challenge"
            or "Just a moment" in body or "challenge-platform" in body):
        return "Cloudflare challenge"
    if "1015" in body and "rate limited" in body.lower():
        return "Cloudflare rate limit"
    if body.lstrip().startswith("Retry later"):
        return "AO3 rate limit"
    if resp.status_code >= 500 and ("Cloudflare Ray ID" in body
                                    or "cf-error-details" in body):
        return "Cloudflare error page"
    if resp.status_code >= 500:
        return "AO3 server error"
    return f"unrecognised HTTP {resp.status_code} page"


def _describe(resp) -> str:
    """One-line diagnostic for the error logs: source, key headers, page title."""
    h = {k.lower(): v for k, v in resp.headers.items()}
    body = resp.text or ""
    m = re.search(r"<title[^>]*>(.*?)</title>", body, re.S | re.I)
    page = re.sub(r"<[^>]+>", " ", m.group(1) if m else body[:500])
    parts = [f"source={_source(resp)}"]
    for k in ("server", "cf-mitigated", "retry-after", "cf-ray"):
        if h.get(k):
            parts.append(f"{k}={h[k]}")
    parts.append("page=" + " ".join(page.split())[:120])
    return "; ".join(parts)


def _failure_summary(rows: list[list[str]]) -> str:
    """Count logged failures by their likely source (the detail column)."""
    counts: dict[str, int] = {}
    for r in rows:
        detail = r[2] if len(r) > 2 else ""
        if detail.startswith("source="):
            src = detail.split(";")[0][len("source="):]
        elif r[1:2] == ["stopped early"]:
            src = "not tried (stopped early)"
        else:
            src = r[1] if len(r) > 1 else "unknown"
        counts[src] = counts.get(src, 0) + 1
    return ", ".join(f"{k}: {v}" for k, v in
                     sorted(counts.items(), key=lambda kv: -kv[1]))


def _stop_early(streak: int) -> bool:
    """True (with a message) once STOP_AFTER_FAILURES temporary failures in
    a row have happened. 0 turns the early stop off."""
    if not STOP_AFTER_FAILURES or streak < STOP_AFTER_FAILURES:
        return False
    print(f"\n  ✋ Stopped early: {streak} requests in a row failed "
          f"(last: {_last_error}; {_last_detail}).\n"
          f"     The rest are logged as 'stopped early' for the retry step. "
          f"Wait a while (hours, not minutes) before retrying.", flush=True)
    return True


def fetch(url: str, session: requests.Session,
          delay: float | None = None) -> BeautifulSoup | None:
    """
    GET *url* and return a BeautifulSoup, or None on failure.

    Sleeps *delay* seconds first (default REQUEST_DELAY, the AO3 ToS
    minimum; listing pages use PAGE_DELAY). Tries up to
    MAX_RETRIES times, with exponential back-off on any status in
    _RETRY_STATUSES or a network/timeout exception, honouring AO3's
    Retry-After header when it is longer.

    Back-off schedule (RETRY_DELAY = 15 s, MAX_RETRIES = 3):
        attempt 1 fail → wait 15 s
        attempt 2 fail → wait 30 s
        attempt 3 fail → give up, return None (about 45 s in all)

    Failures are meant to be fast: they are logged with a reason, and the
    retry step (``--retry`` / the notebook's retry cell) tries them again
    later. The reason for the last failure is kept in ``_last_error``.
    """
    time.sleep(REQUEST_DELAY if delay is None else max(REQUEST_DELAY, delay))

    wait = RETRY_DELAY
    for attempt in range(1, MAX_RETRIES + 1):
        last = attempt == MAX_RETRIES
        try:
            resp = session.get(url, timeout=REQUEST_TIMEOUT)

            if resp.status_code == 200:
                return BeautifulSoup(resp.text, "html.parser")

            if resp.status_code not in _RETRY_STATUSES:
                # 404, 403, etc. — permanent, not worth retrying
                _fail(f"HTTP {resp.status_code}", _describe(resp))
                print(f"  HTTP {resp.status_code}: {url}", flush=True)
                return None

            _fail(f"HTTP {resp.status_code}", _describe(resp))
            wait = max(wait, _retry_after(resp))
            problem = f"HTTP {resp.status_code}"

        except requests.exceptions.Timeout:
            _fail("timeout", f"no response within {REQUEST_TIMEOUT}s")
            problem = f"Timed out after {REQUEST_TIMEOUT}s"

        except requests.RequestException as exc:
            _fail(f"network error: {type(exc).__name__}", str(exc)[:200])
            problem = f"Network error: {exc}"

        if last:
            break
        print(f"  {problem} (attempt {attempt}/{MAX_RETRIES}) — "
              f"waiting {wait:.0f}s …", flush=True)
        time.sleep(wait)
        wait *= 2              # exponential back-off

    print(f"  {problem} — gave up after {MAX_RETRIES} attempts: {url}",
          flush=True)
    return None


def _is_temporary(reason: str) -> bool:
    """
    True for failures worth retrying later (429, 5xx, timeouts, network
    errors, and unknown reasons from older logs). False for permanent ones:
    other 4xx statuses (404, 403, ...) and Access Denied.
    """
    r = reason.strip()
    if r.startswith("HTTP 429"):
        return True
    return not (r.startswith("HTTP 4") or r == "Access Denied")


def _read_errors(path: str) -> list[list[str]]:
    """Rows (without header) of an error log, or [] if it doesn't exist."""
    if not os.path.exists(path):
        return []
    with open(path, newline="", encoding="utf-8") as f:
        rows = list(csv.reader(f))
    return [r for r in rows[1:] if r and r[0].strip()]


def _write_errors(path: str, header: list[str], rows: list[list[str]]) -> None:
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


def _pages_errors_path(ids_out: str) -> str:
    """errors_<ids file stem>.csv, next to the IDs file."""
    stem = os.path.splitext(os.path.basename(ids_out))[0]
    return os.path.join(os.path.dirname(ids_out) or ".", f"errors_{stem}.csv")


def _works_errors_path(out: str) -> str:
    """errors_<output CSV name>, next to the output CSV."""
    return os.path.join(os.path.dirname(out) or ".",
                        "errors_" + os.path.basename(out))


# =============================================================================
# Step 1 — Build the list of page URLs
# =============================================================================

def _page_url(base_url: str, page: int) -> str:
    """
    Return *base_url* with ``page=N`` set in the query string.

    Replaces any existing ``page=`` parameter so the function is safe to
    call on a URL that already contains a page number.
    """
    parsed     = urlparse(base_url)
    qs         = parse_qs(parsed.query, keep_blank_values=True)
    qs["page"] = [str(page)]
    return urlunparse(parsed._replace(
        query=urlencode({k: v[0] for k, v in qs.items()})
    ))


def step1_build_page_list(
    base_url:   str,
    start_page: int,
    end_page:   int,
    pages_out:  str,
) -> list[str]:
    """
    Build every listing-page URL from *start_page* to *end_page* (inclusive)
    and write them to *pages_out*, one URL per line.

    URLs are constructed by injecting ``page=N`` into *base_url* and
    incrementing N by 1 on each step — no network requests are made.

    Parameters
    ----------
    base_url   : AO3 search / tag / fandom URL (any page= in it is replaced)
    start_page : first page number to include, e.g. ``1``
    end_page   : last page number to include, e.g. ``62``
    pages_out  : file path to write the URL list

    Returns
    -------
    list[str] — ordered list of page URLs from start_page to end_page
    """
    if end_page < start_page:
        raise ValueError(
            f"end_page ({end_page}) must be >= start_page ({start_page})"
        )

    page_urls: list[str] = []
    page = start_page
    while page <= end_page:
        page_urls.append(_page_url(base_url, page))
        page += 1           # n+1 — advance to the next page

    Path(pages_out).write_text("\n".join(page_urls) + "\n", encoding="utf-8")
    print(f"  ✓ {len(page_urls)} URL(s) written → {pages_out}", flush=True)
    return page_urls


# =============================================================================
# Step 2 — Extract work IDs from each listing page
# =============================================================================

def _ids_from_soup(soup: BeautifulSoup) -> list[str]:
    """
    Return all work IDs found in one listing page's HTML.

    AO3 renders each work in a listing as::

        <li id="work_NNNNNNN" class="work blurb group" ...>

    The numeric ID is extracted from the ``id`` attribute.
    """
    ids = []
    for li in soup.find_all("li", id=re.compile(r"^work_\d+")):
        raw = re.sub(r"^work_", "", li.get("id", "")).split()[0]
        if raw.isdigit():
            ids.append(raw)
    return ids


# -----------------------------------------------------------------------------
# Metadata straight from listing pages ("blurbs")
# -----------------------------------------------------------------------------
# Each entry on a search/tag listing page already shows nearly everything a
# work page does. Reading it there saves one request per work. The only field
# a listing does not show is the original "published" date (left empty).

_AGO_UNITS = {"minute": 1 / 1440, "hour": 1 / 24, "day": 1, "month": 30, "year": 365}


def _btext(tag) -> str:
    return tag.get_text(" ", strip=True) if tag else ""


def _blurb_date(text: str, today: date | None = None) -> str:
    """
    Listing dates are "05 Dec 2026", or "3 days" / "about 5 hours" for works
    updated in the last 30 days. Return YYYY-MM-DD (relative dates are
    counted back from today, so they can be a day out).
    """
    text = text.strip()
    try:
        return datetime.strptime(text, "%d %b %Y").date().isoformat()
    except ValueError:
        pass
    today = today or date.today()
    if re.search(r"less than|half a minute", text):
        return today.isoformat()
    m = re.search(r"(\d+)?\s*(minute|hour|day|month|year)", text)
    if not m:
        return text
    n = int(m.group(1) or 1)
    return (today - timedelta(days=n * _AGO_UNITS[m.group(2)])).isoformat()


def _blurb_row(li, today: date | None = None) -> dict | None:
    """Metadata dict for one <li class="work blurb"> listing entry, or None."""
    wid = re.sub(r"^work_", "", li.get("id", "")).split()[0]
    header = li.find("div", class_="header")
    h4 = header.find("h4", class_="heading") if header else None
    if not wid.isdigit() or h4 is None:
        return None

    title_a = h4.find("a", href=re.compile(r"/works/\d+"))
    if title_a is None:
        return None               # unrevealed ("mystery") works show nothing
    authors = [a.get_text(strip=True) for a in h4.find_all("a", rel="author")]
    if authors:
        author = ", ".join(authors)
    else:
        author = "Anonymous" if "Anonymous" in h4.get_text() else ""

    def tag_list(scope, cls):
        if scope is None:
            return ""
        return ", ".join(a.get_text(strip=True)
                         for item in scope.find_all("li", class_=cls)
                         for a in item.find_all("a", class_="tag"))

    req = header.find("ul", class_="required-tags")

    def symbol(cls):
        s = req.find("span", class_=cls) if req else None
        return s.get("title", "") if s else ""

    wip = req.find("span", class_="iswip") if req else None
    complete = bool(wip) and "complete-yes" in wip.get("class", [])
    fandoms = header.find("h5", class_="fandoms")
    tags = li.find("ul", class_="tags")
    bq = li.find("blockquote", class_="summary")
    series = li.find("ul", class_="series")
    stats = li.find("dl", class_="stats")

    def stat(cls, missing=""):
        dd = stats.find("dd", class_=cls) if stats else None
        return dd.get_text(strip=True) if dd else missing

    return {
        "work_id": wid,
        "title": _btext(title_a),
        "author": author,
        "rating": symbol("rating"),
        "warnings": tag_list(tags, "warnings"),
        "category": symbol("category"),
        "fandom": ", ".join(a.get_text(strip=True) for a in
                            fandoms.find_all("a", class_="tag")) if fandoms else "",
        "relationship": tag_list(tags, "relationships"),
        "character": tag_list(tags, "characters"),
        "additional_tags": tag_list(tags, "freeforms"),
        "language": stat("language"),
        "series": "; ".join(_btext(s) for s in series.find_all("li")) if series else "",
        "published": "",                       # not shown on listing pages
        "status": "Completed" if complete else "Updated",
        "status_date": _blurb_date(_btext(header.find("p", class_="datetime")), today),
        "words": stat("words"),
        "chapters": stat("chapters"),
        # comments/kudos/bookmarks are left out of a listing when they are 0
        "comments": stat("comments", "0"),
        "kudos": stat("kudos", "0"),
        "bookmarks": stat("bookmarks", "0"),
        "hits": stat("hits"),
        "summary": bq.get_text(separator="\n", strip=True) if bq else "",
    }


def _rows_from_soup(soup: BeautifulSoup) -> list[dict]:
    """Metadata rows for every work on one listing page."""
    rows = []
    for li in soup.find_all("li", id=re.compile(r"^work_\d+")):
        row = _blurb_row(li)
        if row:
            rows.append(row)
    return rows


def _append_rows(path: str, rows: list[dict]) -> None:
    """Append metadata rows to a CSV, writing the header if it is new."""
    new_file = not os.path.exists(path) or os.path.getsize(path) == 0
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=METADATA_COLUMNS, extrasaction="ignore")
        if new_file:
            w.writeheader()
        w.writerows(rows)


def step2_collect_ids(
    page_urls: list[str],
    session:   requests.Session,
    ids_out:   str,
    meta_out:  str | None = None,
) -> list[str]:
    """
    Fetch every listing page URL and extract work IDs into *ids_out*.

    With *meta_out*, also writes each work's metadata, as shown on the
    listing page, to that CSV (a fresh file each run). Step 3 is then not
    needed; only the "published" date is missing.

    Pages that fail are logged with a reason to errors_<ids stem>.csv
    for the retry step.

    Parameters
    ----------
    page_urls : list of page URLs from Step 1
    session   : active requests.Session
    ids_out   : path to write the work-IDs file (one ID per line)
    meta_out  : optional metadata CSV to fill from the listing pages

    Returns
    -------
    list[str] — all collected work IDs, in order
    """
    total     = len(page_urls)
    all_ids: list[str] = []
    failed: list[list[str]] = []
    in_csv: set[str] = set()
    if meta_out and os.path.exists(meta_out):
        os.remove(meta_out)                    # fresh metadata file each run

    print(f"\n{'─'*60}", flush=True)
    print(f"Step 2: fetching {total} listing page(s) → {ids_out}"
          + (f" + {meta_out}" if meta_out else ""), flush=True)
    print(f"{'─'*60}\n", flush=True)

    streak = 0
    for i, url in enumerate(page_urls, start=1):
        print(f"  [{i:>{len(str(total))}}/{total}] {url}", flush=True)
        soup = fetch(url, session, delay=PAGE_DELAY)

        if soup is None:
            failed.append([url, _last_error, _last_detail])
            print(f"    fetch failed — logged for retry.", flush=True)
            streak = streak + 1 if _is_temporary(_last_error) else 0
            if _stop_early(streak):
                failed += [[u, "stopped early", ""] for u in page_urls[i:]]
                break
            continue
        streak = 0

        page_ids = _ids_from_soup(soup)
        all_ids.extend(page_ids)
        if meta_out:
            rows = [r for r in _rows_from_soup(soup) if r["work_id"] not in in_csv]
            in_csv.update(r["work_id"] for r in rows)
            _append_rows(meta_out, rows)
        print(f"    {len(page_ids)} IDs found  (running total: {len(all_ids)})",
              flush=True)

    # Deduplicate while preserving order (some fandoms overlap pages)
    seen: set[str] = set()
    unique: list[str] = []
    for wid in all_ids:
        if wid not in seen:
            seen.add(wid)
            unique.append(wid)

    if len(unique) < len(all_ids):
        print(f"  Deduplicated: {len(all_ids)} → {len(unique)} IDs.", flush=True)

    Path(ids_out).write_text("\n".join(unique) + "\n", encoding="utf-8")
    print(f"\n  ✓ {len(unique)} work IDs written → {ids_out}", flush=True)
    if meta_out:
        print(f"  ✓ {len(in_csv)} metadata rows written → {meta_out}", flush=True)

    err_path = _pages_errors_path(ids_out)
    _write_errors(err_path, ["url", "reason", "detail"], failed)
    if failed:
        print(f"  {len(failed)} page(s) failed → {err_path} "
              f"(retry them later)", flush=True)
        print(f"  Failures by likely source — {_failure_summary(failed)}", flush=True)
    return unique


# =============================================================================
# Step 3 — Scrape metadata from each work page
# =============================================================================

def _text(tag) -> str:
    return tag.get_text(strip=True) if tag else ""


def _tags(meta_dl, cls: str) -> str:
    """Join all <a> texts inside <dd class='{cls}'> with ', '."""
    dd = meta_dl.find("dd", class_=cls) if meta_dl else None
    return ", ".join(a.get_text(strip=True) for a in dd.find_all("a")) if dd else ""


def _stat(meta_dl, label: str) -> str:
    """Read one value from the <dl class='stats'> block by its <dt> label."""
    stats = meta_dl.find("dl", class_="stats") if meta_dl else None
    if not stats:
        return ""
    dt = stats.find("dt", string=re.compile(re.escape(label), re.I))
    return _text(dt.find_next_sibling("dd")) if dt else ""


def _scrape_one(work_id: str, session: requests.Session) -> dict | None:
    """
    Fetch one AO3 work page and return a metadata dict.

    Appends ``?view_adult=true`` to bypass the mature-content gate.
    Returns None if the page is inaccessible or marked Access Denied.
    Body text is never fetched or stored.
    """
    soup = fetch(
        f"{AO3_BASE}/works/{work_id}?view_adult=true", session
    )
    if soup is None:
        return None
    if soup.find("p", string=re.compile(r"Access Denied", re.I)):
        _fail("Access Denied")
        print(f"  [work {work_id}] Access Denied", flush=True)
        return None

    # Title
    title = _text(soup.find("h2", class_="title heading"))

    # Author(s)
    byline = soup.find("h3", class_="byline heading")
    if byline:
        authors = [a.get_text(strip=True)
                   for a in byline.find_all("a", rel="author")]
        author  = ", ".join(authors) if authors else _text(byline)
    else:
        author = ""

    # Summary
    sdiv    = soup.find("div", class_="summary module")
    bq      = sdiv.find("blockquote", class_="userstuff") if sdiv else None
    summary = bq.get_text(separator="\n", strip=True) if bq else ""

    # Meta group
    meta = soup.find("dl", class_="work meta group")

    rating          = _tags(meta, "rating")
    warnings        = _tags(meta, "warning")
    category        = _tags(meta, "category")
    fandom          = _tags(meta, "fandom")
    relationship    = _tags(meta, "relationship")
    character       = _tags(meta, "character")
    additional_tags = _tags(meta, "freeform")
    language        = _text(meta.find("dd", class_="language") if meta else None)

    s_dd   = meta.find("dd", class_="series") if meta else None
    if s_dd:
        parts  = [s.get_text(strip=True)
                  for s in s_dd.find_all("span", class_="position")]
        series = "; ".join(parts) if parts else _text(s_dd)
    else:
        series = ""

    published = _stat(meta, "Published:")
    words     = _stat(meta, "Words:")
    chapters  = _stat(meta, "Chapters:")
    comments  = _stat(meta, "Comments:")
    kudos     = _stat(meta, "Kudos:")
    bookmarks = _stat(meta, "Bookmarks:")
    hits      = _stat(meta, "Hits:")

    c_dt = meta.find("dt", string=re.compile(r"Completed", re.I)) if meta else None
    u_dt = meta.find("dt", string=re.compile(r"Updated",   re.I)) if meta else None
    if c_dt:
        status, status_date = "Completed", _text(c_dt.find_next_sibling("dd"))
    elif u_dt:
        status, status_date = "Updated",   _text(u_dt.find_next_sibling("dd"))
    else:
        status = status_date = ""

    return {
        "work_id": work_id, "title": title, "author": author,
        "rating": rating, "warnings": warnings, "category": category,
        "fandom": fandom, "relationship": relationship, "character": character,
        "additional_tags": additional_tags, "language": language,
        "series": series, "published": published, "status": status,
        "status_date": status_date, "words": words, "chapters": chapters,
        "comments": comments, "kudos": kudos, "bookmarks": bookmarks,
        "hits": hits, "summary": summary,
    }


def step3_collect_metadata(
    work_ids: list[str],
    session:  requests.Session,
    out:      str,
    resume:   bool = False,
) -> list[dict]:
    """
    Scrape metadata for every ID in *work_ids* and write to *out* (CSV).

    Each row is flushed to disk immediately so progress survives interruption.
    With ``resume=True``, reads *out* for already-done IDs and skips them.
    Failed works go to ``errors_<out>``.

    Parameters
    ----------
    work_ids : ordered list of numeric work ID strings from Step 2
    session  : active requests.Session
    out      : output CSV path
    resume   : append to existing file, skip already-scraped IDs

    Returns
    -------
    list[dict] — rows written in this run
    """
    # Open output CSV
    done: set[str] = set()
    if resume and os.path.exists(out):
        with open(out, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                wid = row.get("work_id", "").strip()
                if wid:
                    done.add(wid)
        print(f"  Resuming — {len(done)} already in {out}", flush=True)
        fout   = open(out, "a", newline="", encoding="utf-8")
        writer = csv.DictWriter(fout, fieldnames=METADATA_COLUMNS,
                                extrasaction="ignore")
    else:
        fout   = open(out, "w", newline="", encoding="utf-8")
        writer = csv.DictWriter(fout, fieldnames=METADATA_COLUMNS,
                                extrasaction="ignore")
        writer.writeheader()

    err_path = _works_errors_path(out)
    ferr      = open(err_path, "a" if resume else "w",
                     newline="", encoding="utf-8")
    err_w     = csv.writer(ferr)
    if not resume:
        err_w.writerow(["work_id", "reason", "detail"])

    todo  = [wid for wid in work_ids if wid not in done]
    total = len(todo)
    w     = len(str(total))

    print(f"\n{'─'*60}", flush=True)
    print(f"Step 3: scraping {total} work(s) → {out}", flush=True)
    print(f"{'─'*60}\n", flush=True)

    written: list[dict] = []
    streak = 0
    try:
        for i, wid in enumerate(todo, start=1):
            print(f"  [{i:>{w}}/{total}] {wid} … ", end="", flush=True)
            row = _scrape_one(wid, session)
            if row:
                streak = 0
                writer.writerow(row)
                fout.flush()
                written.append(row)
                print(f"✓  {row['title'][:55]}", flush=True)
            else:
                err_w.writerow([wid, _last_error, _last_detail])
                ferr.flush()
                print(f"✗  ({_last_error}, logged)", flush=True)
                streak = streak + 1 if _is_temporary(_last_error) else 0
                if _stop_early(streak):
                    err_w.writerows([[x, "stopped early", ""] for x in todo[i:]])
                    ferr.flush()
                    break
    finally:
        fout.close()
        ferr.close()

    print(f"\n{'─'*60}", flush=True)
    print(f"✓ Done. {len(written)} rows → {out}", flush=True)
    if os.path.exists(err_path) and os.path.getsize(err_path) > 20:
        print(f"  Errors → {err_path}", flush=True)

    return written


# =============================================================================
# Retry — try failed listing pages and works again
# =============================================================================

def _retry_works_once(out: str, session: requests.Session) -> int:
    """One pass over errors_<out>: retry temporary failures. Returns how many
    still fail temporarily."""
    err_path = _works_errors_path(out)
    done: set[str] = set()
    if os.path.exists(out):
        with open(out, newline="", encoding="utf-8") as f:
            done = {r.get("work_id", "").strip() for r in csv.DictReader(f)}

    latest: dict[str, list[str]] = {}      # work_id → latest log row
    for row in _read_errors(err_path):
        wid = row[0].strip()
        if wid not in done:
            latest[wid] = [wid] + (row[1:] if len(row) > 1 else [""])
    todo = [w for w, r in latest.items() if _is_temporary(r[1])]
    permanent = [r for r in latest.values() if not _is_temporary(r[1])]

    if not todo:
        print(f"  Works: nothing to retry in {err_path}"
              f" ({len(permanent)} permanent failure(s) kept).", flush=True)
        _write_errors(err_path, ["work_id", "reason", "detail"], permanent)
        return 0

    print(f"  Works: retrying {len(todo)} failed work(s) …", flush=True)
    new_file = not os.path.exists(out) or os.path.getsize(out) == 0
    still: list[list[str]] = []
    recovered = 0
    streak = 0
    w = len(str(len(todo)))
    with open(out, "a", newline="", encoding="utf-8") as fout:
        writer = csv.DictWriter(fout, fieldnames=METADATA_COLUMNS,
                                extrasaction="ignore")
        if new_file:
            writer.writeheader()
        for i, wid in enumerate(todo, start=1):
            print(f"  [{i:>{w}}/{len(todo)}] {wid} … ", end="", flush=True)
            row = _scrape_one(wid, session)
            if row:
                streak = 0
                writer.writerow(row)
                fout.flush()
                recovered += 1
                print(f"✓  {row['title'][:55]}", flush=True)
            else:
                still.append([wid, _last_error, _last_detail])
                print(f"✗  ({_last_error})", flush=True)
                streak = streak + 1 if _is_temporary(_last_error) else 0
                if _stop_early(streak):
                    still += [latest[x] for x in todo[i:]]
                    break

    _write_errors(err_path, ["work_id", "reason", "detail"], permanent + still)
    left = sum(_is_temporary(r[1]) for r in still)
    print(f"  Works: {recovered} recovered, {left} still failing, "
          f"{len(permanent) + len(still) - left} permanent.", flush=True)
    if still:
        print(f"  Failures by likely source — {_failure_summary(still)}", flush=True)
    return left


def _retry_pages_once(
    ids_out: str, session: requests.Session, meta_out: str | None = None,
) -> tuple[list[str], int]:
    """One pass over the failed listing pages from Step 2. Adds any new work
    IDs to *ids_out* (and, with *meta_out*, their listing metadata to that
    CSV). Returns (new IDs, pages still failing temporarily)."""
    err_path = _pages_errors_path(ids_out)
    rows = _read_errors(err_path)
    if not rows:
        return [], 0
    todo = [r[0] for r in rows if _is_temporary(r[1] if len(r) > 1 else "")]
    permanent = [r for r in rows if not _is_temporary(r[1] if len(r) > 1 else "")]
    if not todo:
        return [], 0

    print(f"  Pages: retrying {len(todo)} failed listing page(s) …", flush=True)
    known: list[str] = []
    if os.path.exists(ids_out):
        known = [ln.strip() for ln in Path(ids_out).read_text().splitlines()
                 if ln.strip().isdigit()]
    seen = set(known)
    new_ids: list[str] = []
    still: list[list[str]] = []
    by_url = {r[0]: r for r in rows}
    streak = 0
    for i, url in enumerate(todo, start=1):
        print(f"  {url}", flush=True)
        soup = fetch(url, session, delay=PAGE_DELAY)
        if soup is None:
            still.append([url, _last_error, _last_detail])
            streak = streak + 1 if _is_temporary(_last_error) else 0
            if _stop_early(streak):
                still += [by_url[u] for u in todo[i:]]
                break
            continue
        streak = 0
        page_new = [w for w in _ids_from_soup(soup) if w not in seen]
        seen.update(page_new)
        new_ids.extend(page_new)
        if meta_out:
            _append_rows(meta_out, [r for r in _rows_from_soup(soup)
                                    if r["work_id"] in page_new])

    if new_ids:
        Path(ids_out).write_text("\n".join(known + new_ids) + "\n",
                                 encoding="utf-8")
    _write_errors(err_path, ["url", "reason", "detail"], permanent + still)
    left = sum(_is_temporary(r[1]) for r in still)
    print(f"  Pages: {len(todo) - len(still)} recovered "
          f"({len(new_ids)} new work IDs added to {ids_out}), "
          f"{left} still failing.", flush=True)
    if still:
        print(f"  Failures by likely source — {_failure_summary(still)}", flush=True)
    return new_ids, left


def retry_failed(
    ids_out:  str,
    out:      str,
    session:  requests.Session,
    rounds:   int   = 1,
    pause_minutes: float = 0.0,
    from_listings: bool = True,
) -> int:
    """
    Retry everything that failed temporarily (429, 5xx, timeouts), *rounds*
    times, pausing *pause_minutes* between rounds. Permanent failures
    (404, 403, Access Denied) are kept in the error logs but not retried.

    Each round: retries failed works from errors_<out>, then failed listing
    pages from errors_<ids stem>.csv. Works those pages turn up are written
    to *out* from the listing (*from_listings*, the default) or scraped from
    their work pages. Stops early once nothing is left. Returns how many works and
    pages still fail temporarily.
    """
    left = 0
    for rnd in range(1, rounds + 1):
        print(f"\n{'─'*60}\nRetry round {rnd}/{rounds}\n{'─'*60}", flush=True)
        left = _retry_works_once(out, session)
        new_ids, pages_left = _retry_pages_once(
            ids_out, session, meta_out=out if from_listings else None)
        if new_ids and not from_listings:
            step3_collect_metadata(new_ids, session, out, resume=True)
            left = sum(_is_temporary(r[1] if len(r) > 1 else "")
                       for r in _read_errors(_works_errors_path(out)))
        left += pages_left
        if left == 0:
            print("\n✓ Nothing left to retry.", flush=True)
            break
        if rnd < rounds and pause_minutes > 0:
            print(f"\n  {left} still failing — pausing {pause_minutes:g} min "
                  f"before the next round …", flush=True)
            time.sleep(pause_minutes * 60)
    else:
        print(f"\n  {left} still failing. Run the retry again later.",
              flush=True)
    return left


# =============================================================================
# CLI
# =============================================================================

def _args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="ao3_metadata_scraper",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=__doc__,
    )

    src = p.add_mutually_exclusive_group()
    src.add_argument("url", nargs="?", default=None, metavar="URL",
                     help="AO3 search/tag/fandom URL — runs all 3 steps")
    src.add_argument("--step2", metavar="PAGES_FILE",
                     help="Run Step 2 only from an existing page-URLs file")
    src.add_argument("--step3", metavar="IDS_FILE",
                     help="Run Step 3 only from an existing work-IDs file")
    src.add_argument("--retry", action="store_true",
                     help="Retry failed pages and works logged by earlier "
                          "runs (uses --ids-out and --out)")

    p.add_argument("--start-page", type=int, default=1, metavar="N",
                   help="First listing page to include (default: 1)")
    p.add_argument("--end-page",   type=int, default=None, metavar="N",
                   help="Last listing page to include (required with a URL)")
    p.add_argument("--pages-out", default="ao3_pages.txt", metavar="FILE",
                   help="Step 1 output (default: ao3_pages.txt)")
    p.add_argument("--ids-out",  default="ao3_work_ids.txt", metavar="FILE",
                   help="Step 2 output (default: ao3_work_ids.txt)")
    p.add_argument("--out",      default="ao3_metadata.csv", metavar="FILE",
                   help="Step 3 output (default: ao3_metadata.csv)")
    p.add_argument("--step1-only", action="store_true",
                   help="Run Step 1 only (build page list, stop)")
    p.add_argument("--work-pages", action="store_true",
                   help="Collect metadata by visiting each work page (Step 3) "
                        "instead of from the listing pages. One extra request "
                        "per work; adds the published date")
    p.add_argument("--resume", action="store_true",
                   help="Step 3: append to existing CSV, skip done IDs")
    p.add_argument("--rounds", type=int, default=1, metavar="N",
                   help="--retry: number of passes over the failures (default: 1)")
    p.add_argument("--pause", type=float, default=0.0, metavar="MIN",
                   help="--retry: minutes to wait between passes (default: 0)")
    p.add_argument("--page-delay", type=float, default=PAGE_DELAY, metavar="SEC",
                   help=f"Seconds before each listing page (default: {PAGE_DELAY:g})")
    p.add_argument("--stop-after", type=int, default=STOP_AFTER_FAILURES, metavar="N",
                   help="Stop a run after N failures in a row and leave the rest "
                        f"for --retry; 0 = never (default: {STOP_AFTER_FAILURES})")
    p.add_argument("--header", default="", metavar="AGENT",
                   help='User-Agent suffix e.g. "MyProject/1.0; me@email.com"')
    return p.parse_args()


def main() -> None:
    global PAGE_DELAY, STOP_AFTER_FAILURES
    args    = _args()
    PAGE_DELAY, STOP_AFTER_FAILURES = args.page_delay, max(0, args.stop_after)
    session = make_session(args.header)

    # ── Retry failures ───────────────────────────────────────────────────────
    if args.retry:
        left = retry_failed(args.ids_out, args.out, session,
                            rounds=max(1, args.rounds), pause_minutes=args.pause,
                            from_listings=not args.work_pages)
        sys.exit(1 if left else 0)

    # ── Step 2 only ──────────────────────────────────────────────────────────
    if args.step2:
        p = Path(args.step2)
        if not p.exists():
            sys.exit(f"File not found: {args.step2}")
        urls = [ln.strip() for ln in p.read_text().splitlines() if ln.strip()]
        ids  = step2_collect_ids(urls, session, args.ids_out,
                                 meta_out=None if args.work_pages else args.out)
        if not ids:
            sys.exit("No IDs collected.")
        if args.work_pages:
            step3_collect_metadata(ids, session, args.out, resume=args.resume)
        return

    # ── Step 3 only ──────────────────────────────────────────────────────────
    if args.step3:
        p = Path(args.step3)
        if not p.exists():
            sys.exit(f"File not found: {args.step3}")
        ids = [ln.strip() for ln in p.read_text().splitlines()
               if ln.strip().isdigit()]
        if not ids:
            sys.exit("No valid IDs found in file.")
        step3_collect_metadata(ids, session, args.out, resume=args.resume)
        return

    # ── Full pipeline ─────────────────────────────────────────────────────────
    if not args.url:
        sys.exit("Provide a URL or use --step2 / --step3 / --retry. "
                 "Run with --help.")

    if "archiveofourown.org" not in args.url:
        print("Warning: URL doesn't look like an AO3 URL.", file=sys.stderr)

    if args.end_page is None:
        sys.exit(
            "Error: --end-page N is required when scraping from a URL.\n"
            "Check the last page number on your search results page in a browser,\n"
            "then re-run with e.g. --end-page 62"
        )

    print(f"\n── Step 1: Build page URL list ──────────────────────────────")
    print(f"URL  : {args.url}")
    print(f"Pages: {args.start_page} → {args.end_page}\n", flush=True)
    page_urls = step1_build_page_list(
        args.url, args.start_page, args.end_page, args.pages_out
    )
    if not page_urls:
        sys.exit("Step 1 produced no URLs.")

    if args.step1_only:
        print(f"\nStopping after Step 1 (--step1-only).")
        print(f"Inspect {args.pages_out}, then run:")
        print(f"  python {sys.argv[0]} --step2 {args.pages_out} "
              f"--ids-out {args.ids_out} --out {args.out}")
        return

    print(f"\n── Step 2: Collect work IDs ─────────────────────────────────")
    ids = step2_collect_ids(page_urls, session, args.ids_out,
                            meta_out=None if args.work_pages else args.out)
    if not ids:
        sys.exit("Step 2 collected no IDs.")
    if not args.work_pages:
        print(f"\nMetadata taken from the listing pages → {args.out} "
              f"(Step 3 skipped; use --work-pages to visit each work).")
        return

    print(f"\n── Step 3: Collect metadata ─────────────────────────────────")
    step3_collect_metadata(ids, session, args.out, resume=args.resume)


if __name__ == "__main__":
    main()
