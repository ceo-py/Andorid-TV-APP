"""Тв-Програма.bg (tv-programa.bg) schedules as an XMLTV source.

The site publishes a per-channel programme at ``/tv/<slug>/`` for the
current day, and at ``/tv/<slug>/<weekday>/`` for the rest of the week
(weekday names in Bulgarian). It is the most complete free Bulgarian guide
there is — 89 channels, mainstream and niche.

The page carries the date in its header ("за Сряда, 4 Ноември 2026") and
the programme as a table of rows::

    <tr class="dark [passed]">
      <td class="timeHolder"><div class="programTime">
        <span style="...">07:50</span>     <- today's/past rows
        00:35                             <- future rows: bare text
      </div></td>
      <td><a href="/predavane/...">
        <span style="..."><strong>Title</strong>, description</span>   <- past rows
        <strong>Title</strong>                                          <- future rows
      </a></td>
      ...
    </tr>

Both row shapes are handled.

Times are Bulgarian local time — Europe/Sofia, computed with the same
helper the a1.bg scraper uses (``a1_schedule.sofia_offset``), so we don't
depend on ``zoneinfo``/``tzdata``.

Result: an XMLTV document where the channel id is the site's slug, e.g.
``bnt3``, so the pipeline can match it the same way as any other feed.
"""
from __future__ import annotations

import concurrent.futures
import datetime as _dt
import gzip
import html as _html
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Dict, List, Optional, Tuple

from a1_schedule import local_to_utc

# The site is behind a punycode domain; the unicode form works too but the
# ASCII one is what we serve over TLS.
BASE = "https://www.xn----8sbafg9clhjcp.bg"

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

TIMEOUT_S = 25

# How many days of programme to pull per channel.
DAYS = 3

# How many channel pages to fetch at once.
PARALLEL = 12

# Bulgarian month names -> month number.
_BG_MONTHS = {
    "януари": 1, "февруари": 2, "март": 3, "април": 4, "май": 5, "юни": 6,
    "юли": 7, "август": 8, "септември": 9, "октомври": 10, "ноември": 11,
    "декември": 12,
}

# The channel list, keyed by slug -> display name. Scraped from
# /televizii/ — kept inline so the daily job doesn't need a second
# request for the index.
CHANNELS: Dict[str, str] = {}


# ---------------------------------------------------------------------------
# Fetching.
# ---------------------------------------------------------------------------
def _get(url: str) -> Optional[str]:
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "bg,en;q=0.8",
    })
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
            return resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError:
        return None
    except urllib.error.URLError:
        return None
    except Exception:
        return None


def fetch_channel_list() -> Dict[str, str]:
    """Scrape the channel index at /televizii/.

    Returns ``{slug: display_name}``. Falls back to the baked-in
    :data:`CHANNELS` when the site is unreachable.
    """
    page = _get(f"{BASE}/televizii/")
    if not page:
        return dict(CHANNELS)

    out: Dict[str, str] = {}
    # The name lives in the second cell of each row: <td class="tvLi"> ...
    # <a href="/tv/slug/"><strong>NAME</strong></a>
    for m in re.finditer(r'<td class="tvLi"[^>]*>(.*?)</td>', page, re.DOTALL):
        cell = m.group(1)
        sm = re.search(r"<strong[^>]*>(.*?)</strong>", cell, re.DOTALL)
        lm = re.search(r'href="/tv/([^"/]+)/"', cell)
        if not (sm and lm):
            continue
        name = _html.unescape(re.sub(r"<[^>]+>", "", sm.group(1))).strip()
        if name:
            out.setdefault(lm.group(1), name)
    return out or dict(CHANNELS)


# ---------------------------------------------------------------------------
# Parsing.
# ---------------------------------------------------------------------------
_DATE_RE = re.compile(
    r"за\s*<strong>([^<]+)</strong>\s*,\s*(\d{1,2})\s+([А-Яа-я]+)\s+(\d{4})")

_TIME_RE = re.compile(
    r'<td class="timeHolder"[^>]*>\s*<div class="programTime"[^>]*>\s*'
    r'(?:<span[^>]*>)?\s*(\d{1,2}:\d{2})\s*(?:</span>)?\s*</div>', re.DOTALL)

_ROW_RE = re.compile(r"<tr[^>]*>(.*?)</tr>", re.DOTALL)
_PRED_TITLE_RE = re.compile(r'href="/predavane/[^"]*"[^>]*>(.*?)</a>', re.DOTALL)


def parse_date(page: str) -> Optional[_dt.date]:
    """Pull the page's date out of the "за <weekday>, <d> <month> <year>" header."""
    m = _DATE_RE.search(page)
    if not m:
        return None
    _weekday, day, month_name, year = m.groups()
    month = _BG_MONTHS.get(month_name.strip().lower())
    if not month:
        return None
    try:
        return _dt.date(int(year), month, int(day))
    except ValueError:
        return None


def parse_programmes(page: str, date: _dt.date) -> List[Tuple[_dt.datetime, str]]:
    """Extract (start_utc, title) for every programme row on the page.

    The title cell holds either ``<span><strong>Title</strong>, description</span>``
    (past rows) or a bare ``<strong>Title</strong>`` (future rows). Only the
    bold title is taken — the trailing ", description" text after it is a
    separate detail, not part of the name.
    """
    out: List[Tuple[_dt.datetime, str]] = []
    for row in _ROW_RE.findall(page):
        tm = _TIME_RE.search(row)
        if not tm:
            continue
        try:
            hh, mm = (int(x) for x in tm.group(1).split(":"))
            local = _dt.datetime.combine(date, _dt.time(hh, mm))
        except (ValueError, TypeError):
            continue

        title = ""
        pm = _PRED_TITLE_RE.search(row)
        if pm:
            bold = re.search(r"<strong[^>]*>(.*?)</strong>", pm.group(1), re.DOTALL)
            if bold:
                title = _html.unescape(
                    re.sub(r"<[^>]+>", "", bold.group(1))).strip()
        if not title:
            continue
        out.append((local_to_utc(local), title))
    out.sort(key=lambda p: p[0])
    return out


def _week_urls(page: str, slug: str) -> List[str]:
    """The site's own week-navigation URLs for a channel, in order."""
    seen = []
    for m in re.finditer(r'href="(/tv/' + re.escape(slug) + r'/[^"]*)"', page):
        href = m.group(1)
        if href not in seen:
            seen.append(href)
    return seen


def fetch_channel(slug: str, days: int = DAYS) -> List[Tuple[_dt.date, _dt.datetime, str]]:
    """Fetch one channel's programme for up to ``days`` days.

    Returns ``[(date, start_utc, title)]``.
    """
    today_page = _get(f"{BASE}/tv/{slug}/")
    if not today_page:
        return []

    today = parse_date(today_page)
    if today is None:
        return []

    out: List[Tuple[_dt.date, _dt.datetime, str]] = []
    seen_days = {today}
    for prog in parse_programmes(today_page, today):
        out.append((today, prog[0], prog[1]))

    # The week nav lists the other days; follow it.
    urls = _week_urls(today_page, slug)
    for href in urls:
        if len(seen_days) >= days:
            break
        page = _get(BASE + href)
        if not page:
            continue
        date = parse_date(page)
        if date is None or date in seen_days:
            continue
        seen_days.add(date)
        for prog in parse_programmes(page, date):
            out.append((date, prog[0], prog[1]))
    return out


# ---------------------------------------------------------------------------
# XMLTV generation.
# ---------------------------------------------------------------------------
def _esc(text: str) -> str:
    return (text.replace("&", "&amp;").replace("<", "&lt;")
                .replace(">", "&gt;").replace('"', "&quot;"))


def bgtv_xmltv() -> bytes:
    """Fetch every channel's programme and return it as gzipped XMLTV bytes.

    This is the payload the pipeline caches as ``cache/epg_ripper_BGTV.xml.gz``.
    """
    channels = fetch_channel_list()
    if not channels:
        raise RuntimeError("no channels found on tv-programa.bg")

    def one(slug: str) -> Tuple[str, List[Tuple[_dt.date, _dt.datetime, str]]]:
        return slug, fetch_channel(slug)

    results: Dict[str, List[Tuple[_dt.date, _dt.datetime, str]]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=PARALLEL) as pool:
        futures = [pool.submit(one, slug) for slug in channels]
        for fut in concurrent.futures.as_completed(futures):
            try:
                slug, progs = fut.result()
            except Exception:
                continue
            results[slug] = progs

    lines = ['<?xml version="1.0" encoding="UTF-8" ?>',
             '<tv generator-info-name="tv-programa.bg scraper">']
    for slug, name in sorted(channels.items()):
        lines.append(f'  <channel id="{_esc(slug)}">')
        lines.append(f'    <display-name>{_esc(name)}</display-name>')
        lines.append('  </channel>')

    total = 0
    for slug, progs in sorted(results.items()):
        # Stop time = the next programme's start; the last programme of a
        # day runs to midnight. Group by day so we can find each day's
        # boundary.
        by_day: Dict[_dt.date, List[Tuple[_dt.datetime, str]]] = {}
        for date, start, title in progs:
            by_day.setdefault(date, []).append((start, title))

        for date, entries in by_day.items():
            entries.sort(key=lambda e: e[0])
            for i, (start, title) in enumerate(entries):
                if i + 1 < len(entries):
                    stop = entries[i + 1][0]
                else:
                    # Last programme of the day runs to midnight.
                    stop = local_to_utc(_dt.datetime.combine(
                        date + _dt.timedelta(days=1), _dt.time(0, 0)))
                if stop <= start:
                    continue
                lines.append(
                    f'  <programme start="{start.strftime("%Y%m%d%H%M%S")} +0000" '
                    f'stop="{stop.strftime("%Y%m%d%H%M%S")} +0000" '
                    f'channel="{_esc(slug)}">')
                lines.append(f'    <title>{_esc(title)}</title>')
                lines.append('  </programme>')
                total += 1

    lines.append('</tv>')
    print(f"tv-programa.bg: {len(results)}/{len(channels)} channels, "
          f"{total} programmes", flush=True)
    return gzip.compress("\n".join(lines).encode("utf-8"), compresslevel=6)


if __name__ == "__main__":  # pragma: no cover - manual inspection helper
    chans = fetch_channel_list()
    print(f"channels: {len(chans)}")
    progs = fetch_channel("bnt3")
    print(f"bnt3: {len(progs)} programmes")
    for d, s, t in progs[:10]:
        print(f"  {d} {s:%H:%M} {t}")
