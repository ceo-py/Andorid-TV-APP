"""matchtv.ru (Матч ТВ) programme schedules as an XMLTV source.

Match TV carries the Russian sports channels — Футбол 1/2/3, Матч ТВ,
Матч Премьер, Страна, Арена, Боец, Игра — which no free XMLTV feed
covers. The site publishes a per-channel, per-day programme at::

    https://matchtv.ru/tvguide/<slug>?date=YYYYMMDD

The page is a React app whose schedule is embedded in the
server-component payload as a JS object literal::

    $R[229]={id:2,tvChannelId:8,alias:"futbol-1",name:"Футбол 1",...,
             schedule:$R[231]=[
               {time:"10:00",title:"Чемпионат Италии. Обзор тура [6+]",
                genre:"футбол",current:!1,image:null,url:null,ageRating:"6+"},
               ...],
             ...}
    ...
    date:"20261104",
    availableDates:{min:"2026-10-28T00:00:00+03:00",max:"2026-11-08T00:00:00+03:00"},

Only the *start* time is given, so the end time is the next programme's
start and the last one of the day runs to midnight.

Times are Moscow time (UTC+3, no DST since 2014).

The result is a plain XMLTV document with the channel id set to the
site's alias (``futbol-1``, ``premier``, …), so it plugs into the
existing pipeline like any other feed.
"""
from __future__ import annotations

import concurrent.futures
import datetime as _dt
import gzip
import re
import urllib.error
import urllib.request
from typing import Dict, List, Optional, Tuple

BASE = "https://matchtv.ru"

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

TIMEOUT_S = 30

# Moscow time — Russia has not used DST since 2014.
MOSCOW_OFFSET = _dt.timedelta(hours=3)

# How many days of programme to pull per channel.
DAYS = 3

# How many channel pages to fetch at once.
PARALLEL = 8

# The channels matchtv.ru publishes a guide for. Discovered from the
# index page (/tvguide/) — the icons and the slug list are stable.
CHANNEL_SLUGS: Tuple[str, ...] = (
    "futbol-1", "futbol-2", "futbol-3", "matchtv", "premier",
    "strana", "arena", "igra", "boec",
)

# slug -> Russian display name (the site calls them these).
CHANNEL_NAMES: Dict[str, str] = {
    "futbol-1": "Футбол 1",
    "futbol-2": "Футбол 2",
    "futbol-3": "Футбол 3",
    "matchtv": "Матч ТВ",
    "premier": "Матч Премьер",
    "strana": "Страна",
    "arena": "Арена",
    "igra": "Игра",
    "boec": "Боец",
}

# The channel ids we publish. The site alias is used directly, with the
# Russian name kept as the display name.
CHANNEL_IDS: Dict[str, str] = {slug: slug for slug in CHANNEL_SLUGS}


# ---------------------------------------------------------------------------
# Fetching.
# ---------------------------------------------------------------------------
def _get(url: str) -> Optional[str]:
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "ru,en;q=0.8",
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


# ---------------------------------------------------------------------------
# Parsing.
# ---------------------------------------------------------------------------
_DATE_RE = re.compile(r'date:"(\d{8})"')
# One transmission: {time:"HH:MM",title:"...",genre:"...",current:!0|!1,...}
_TRANS_RE = re.compile(
    r'\{time:"(\d{1,2}:\d{2})",title:"((?:[^"\\]|\\.)*)"')
_NAME_RE = re.compile(r'alias:"[a-z0-9-]+",name:"((?:[^"\\]|\\.)*)"')
# availableDates:$R[248]={min:"...",max:"..."} — the reference id sits
# between the key and the brace.
_AVAIL_RE = re.compile(
    r'availableDates:[^=]*=\s*\{[^}]*min:"([^"]+)"[^}]*max:"([^"]+)"')


def _unescape_js(text: str) -> str:
    """Undo the JS string escaping used in the RSC payload."""
    out = []
    i = 0
    while i < len(text):
        c = text[i]
        if c == "\\" and i + 1 < len(text):
            nxt = text[i + 1]
            mapping = {"n": "\n", "t": "\t", "r": "\r", '"': '"',
                       "\\": "\\", "/": "/", "'": "'"}
            if nxt in mapping:
                out.append(mapping[nxt])
                i += 2
                continue
            if nxt == "u" and i + 5 < len(text):
                try:
                    out.append(chr(int(text[i + 2:i + 6], 16)))
                    i += 6
                    continue
                except ValueError:
                    pass
            out.append(nxt)
            i += 2
            continue
        out.append(c)
        i += 1
    return "".join(out)


def parse_page(page: str) -> Tuple[Optional[_dt.date], List[Tuple[str, str]]]:
    """Extract (date, [(start_hhmm, title)]) from a guide page.

    The transmissions are the only objects on the page with a ``time:``
    field — the "main events of the week" block uses ``startAt`` instead —
    so a plain scan for them is safe.
    """
    dm = _DATE_RE.search(page)
    date = None
    if dm:
        try:
            date = _dt.date(int(dm.group(1)[:4]), int(dm.group(1)[4:6]),
                            int(dm.group(1)[6:8]))
        except ValueError:
            date = None

    progs = [(m.group(1), _unescape_js(m.group(2)))
             for m in _TRANS_RE.finditer(page)]
    return date, progs


def parse_channel_name(page: str) -> Optional[str]:
    """The Russian display name of the channel this page is about."""
    m = _NAME_RE.search(page)
    return _unescape_js(m.group(1)) if m else None


def available_range(page: str) -> Tuple[Optional[str], Optional[str]]:
    m = _AVAIL_RE.search(page)
    if not m:
        return None, None
    return m.group(1), m.group(2)


def fetch_channel(slug: str, days: int = DAYS) -> List[Tuple[_dt.date, _dt.datetime, str]]:
    """Fetch one channel's programme for up to ``days`` days.

    Returns ``[(date, start_utc, title)]``.
    """
    out: List[Tuple[_dt.date, _dt.datetime, str]] = []
    seen: set = set()

    # The guide's day starts in the morning and runs past midnight, so ask
    # for yesterday as well — its tail covers today's early hours.
    today = _dt.datetime.now(_dt.timezone.utc).astimezone(
        _dt.timezone(MOSCOW_OFFSET)).date()
    first = today - _dt.timedelta(days=1)

    for offset in range(days + 1):
        date = first + _dt.timedelta(days=offset)
        if date in seen:
            continue
        # The date parameter is ISO with dashes: ?date=2026-11-06. The
        # compact form (?date=20261106) is silently ignored and the
        # current day comes back instead.
        page = _get(f"{BASE}/tvguide/{slug}?date={date:%Y-%m-%d}")
        if not page:
            continue
        page_date, progs = parse_page(page)
        if page_date is None or page_date != date:
            continue
        seen.add(page_date)
        # The day's list starts in the afternoon and runs past midnight,
        # so a time that goes backwards belongs to the next day.
        day = page_date
        prev_hhmm = None
        for hhmm, title in progs:
            try:
                hh, mm = (int(x) for x in hhmm.split(":"))
            except ValueError:
                continue
            if prev_hhmm is not None and (hh, mm) < prev_hhmm:
                day = day + _dt.timedelta(days=1)
            prev_hhmm = (hh, mm)
            local = _dt.datetime.combine(day, _dt.time(hh, mm))
            out.append((day,
                        (local - MOSCOW_OFFSET).replace(tzinfo=_dt.timezone.utc),
                        title))
    out.sort(key=lambda p: p[1])
    return out


# ---------------------------------------------------------------------------
# XMLTV generation.
# ---------------------------------------------------------------------------
def _esc(text: str) -> str:
    return (text.replace("&", "&amp;").replace("<", "&lt;")
                .replace(">", "&gt;").replace('"', "&quot;"))


def matchtv_xmltv() -> bytes:
    """Fetch every channel's programme and return it as gzipped XMLTV bytes.

    This is the payload the pipeline caches as
    ``cache/epg_ripper_MATCHTV.xml.gz``.
    """
    def one(slug: str) -> Tuple[str, List[Tuple[_dt.date, _dt.datetime, str]]]:
        return slug, fetch_channel(slug)

    results: Dict[str, List[Tuple[_dt.date, _dt.datetime, str]]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=PARALLEL) as pool:
        futures = {pool.submit(one, slug): slug for slug in CHANNEL_SLUGS}
        for fut in concurrent.futures.as_completed(futures):
            try:
                slug, progs = fut.result()
            except Exception:
                continue
            results[slug] = progs

    lines = ['<?xml version="1.0" encoding="UTF-8" ?>',
             '<tv generator-info-name="matchtv.ru scraper">']
    for slug in CHANNEL_SLUGS:
        cid = CHANNEL_IDS[slug]
        name = CHANNEL_NAMES[slug]
        lines.append(f'  <channel id="{_esc(cid)}">')
        lines.append(f'    <display-name>{_esc(name)}</display-name>')
        lines.append('  </channel>')

    total = 0
    for slug, progs in sorted(results.items()):
        cid = CHANNEL_IDS[slug]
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
                    stop = (start + _dt.timedelta(days=1)).replace(
                        hour=0, minute=0, second=0)
                if stop <= start:
                    continue
                lines.append(
                    f'  <programme start="{start.strftime("%Y%m%d%H%M%S")} +0000" '
                    f'stop="{stop.strftime("%Y%m%d%H%M%S")} +0000" '
                    f'channel="{_esc(cid)}">')
                lines.append(f'    <title>{_esc(title)}</title>')
                lines.append('  </programme>')
                total += 1

    lines.append('</tv>')
    print(f"matchtv.ru: {len(results)}/{len(CHANNEL_SLUGS)} channels, "
          f"{total} programmes", flush=True)
    return gzip.compress("\n".join(lines).encode("utf-8"), compresslevel=6)


if __name__ == "__main__":  # pragma: no cover - manual inspection helper
    for slug in CHANNEL_SLUGS:
        progs = fetch_channel(slug, days=1)
        print(f"{slug:<12} {CHANNEL_NAMES[slug]:<16} {len(progs):>3} programmes")
        for d, s, t in progs[:4]:
            print(f"    {d} {s:%H:%M}  {t}")
