"""a1.bg programme schedules as an XMLTV source.

a1.bg publishes each channel's weekly schedule as JSON at::

    https://www.a1.bg/api/maxProgramScheduleData/<FileName>

The ``FileName`` comes from the page's ``ProgramSchedule`` component, e.g.
``{"ChannelName": "Max One", "FileName": "350"}`` embedded in the
``[[...slug]]`` page JSON.

The payload looks like::

    {"03.11": {"dayname": "Вторник",
                "schedules": {"07:15": {"title": "200% Вълк", "is_live": 0},
                              "09:00": {"title": "Фабрика за сънища", ...},
                              ...}},
     "04.11": {...}, ...}

Only the *start* time is given. The end time is the next programme's start;
the last programme of a day ends at midnight — which is how a1.bg's own
guide renders it ("07:15 - 09:00", ..., "22:00 - 00:00").

Times are Bulgarian local time. We compute the Europe/Sofia offset
ourselves (EET = UTC+2, EEST = UTC+3 in summer, EU DST rules) rather than
depending on ``zoneinfo``/``tzdata``, which is not guaranteed to be
installed on the server.

The result is a plain XMLTV document, so it plugs into the existing
pipeline like any other feed — no special-casing in the matcher or the
merge step.
"""
from __future__ import annotations

import datetime as _dt
import gzip
import json
import urllib.error
import urllib.request
from typing import Dict, List, Optional, Tuple

# a1.bg blocks requests without a browser-ish User-Agent.
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

API_BASE = "https://www.a1.bg/api/maxProgramScheduleData/"

TIMEOUT_S = 30


# ---------------------------------------------------------------------------
# Europe/Sofia offset.
# ---------------------------------------------------------------------------
def _last_sunday(year: int, month: int) -> _dt.date:
    """The last Sunday of ``month`` in ``year``."""
    for day in range(31, 24, -1):
        try:
            date = _dt.date(year, month, day)
        except ValueError:
            continue
        if date.weekday() == 6:  # Sunday
            return date
    raise ValueError(f"no Sunday in {year}-{month:02d}")


def sofia_offset(local: _dt.datetime) -> _dt.timedelta:
    """UTC offset for a naive Europe/Sofia local datetime.

    Bulgaria follows the EU rules: EET (UTC+2) in winter, EEST (UTC+3) from
    03:00 local on the last Sunday of March to 04:00 local on the last
    Sunday of October.
    """
    year = local.year
    dst_start = _dt.datetime.combine(_last_sunday(year, 3), _dt.time(3, 0))
    dst_end = _dt.datetime.combine(_last_sunday(year, 10), _dt.time(4, 0))
    in_dst = dst_start <= local < dst_end
    return _dt.timedelta(hours=3 if in_dst else 2)


def local_to_utc(local: _dt.datetime) -> _dt.datetime:
    """Convert a naive Europe/Sofia local datetime to an aware UTC one."""
    return (local - sofia_offset(local)).replace(tzinfo=_dt.timezone.utc)


# ---------------------------------------------------------------------------
# Fetching.
# ---------------------------------------------------------------------------
def fetch_schedule(channel_file: str) -> dict:
    """Fetch one channel's schedule JSON from a1.bg.

    ``channel_file`` is the ``FileName`` from the page's ProgramSchedule
    component (e.g. "350" for MAX One).

    Raises ``RuntimeError`` on any failure — the caller turns that into a
    skipped source rather than a broken run.
    """
    url = API_BASE + channel_file
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
        "Referer": "https://www.a1.bg/",
    })
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"a1.bg {url}: HTTP {e.code}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"a1.bg {url}: {e.reason}") from e

    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise RuntimeError(f"a1.bg {url}: bad JSON ({e})") from e
    if not isinstance(data, dict):
        raise RuntimeError(f"a1.bg {url}: expected an object, got "
                          f"{type(data).__name__}")
    return data


# ---------------------------------------------------------------------------
# Parsing.
# ---------------------------------------------------------------------------
def _resolve_date(day: str, month: str, today: _dt.date) -> _dt.date:
    """Turn a "DD.MM" key into a real date.

    The API omits the year, and the week it returns can straddle New Year,
    so pick the year that puts the date closest to today.
    """
    try:
        dd, mm = int(day), int(month)
    except ValueError:
        raise ValueError(f"bad date key {day}.{month}") from None

    best: Optional[_dt.date] = None
    best_delta = None
    for year in (today.year, today.year + 1, today.year - 1):
        try:
            candidate = _dt.date(year, mm, dd)
        except ValueError:
            continue
        delta = abs((candidate - today).days)
        if best_delta is None or delta < best_delta:
            best, best_delta = candidate, delta
    if best is None:
        raise ValueError(f"bad date key {day}.{month}")
    return best


def schedule_to_xmltv(payload: dict, channel_id: str,
                       today: Optional[_dt.date] = None) -> str:
    """Convert an a1.bg schedule payload into an XMLTV document.

    ``channel_id`` is the XMLTV channel id to attribute the programmes to.
    """
    if today is None:
        today = _dt.datetime.now(_dt.timezone.utc).date()

    programmes: List[Tuple[_dt.datetime, _dt.datetime, str]] = []

    for key, day in payload.items():
        if not isinstance(day, dict):
            continue
        schedules = day.get("schedules")
        if not isinstance(schedules, dict):
            continue
        parts = key.split(".")
        if len(parts) != 2:
            continue
        try:
            date = _resolve_date(parts[0], parts[1], today)
        except ValueError:
            continue

        # Times are local; sort them so "end = next start" works.
        entries = []
        for hhmm, info in schedules.items():
            if not isinstance(info, dict):
                continue
            title = (info.get("title") or "").strip()
            if not title:
                continue
            try:
                hh, mm = (int(x) for x in hhmm.split(":"))
                local = _dt.datetime.combine(date, _dt.time(hh, mm))
            except (ValueError, TypeError):
                continue
            entries.append((local, title))
        entries.sort(key=lambda e: e[0])

        for i, (local_start, title) in enumerate(entries):
            if i + 1 < len(entries):
                local_stop = entries[i + 1][0]
            else:
                # Last programme of the day runs to midnight.
                local_stop = _dt.datetime.combine(
                    date + _dt.timedelta(days=1), _dt.time(0, 0))
            if local_stop <= local_start:
                continue
            programmes.append((local_to_utc(local_start),
                               local_to_utc(local_stop), title))

    programmes.sort(key=lambda p: p[0])

    lines = ['<?xml version="1.0" encoding="UTF-8" ?>',
             '<tv generator-info-name="a1.bg schedule scraper">',
             f'  <channel id="{_esc(channel_id)}">',
             f'    <display-name>{_esc(channel_id)}</display-name>',
             '  </channel>']
    for start, stop, title in programmes:
        lines.append(
            f'  <programme start="{start.strftime("%Y%m%d%H%M%S")} +0000" '
            f'stop="{stop.strftime("%Y%m%d%H%M%S")} +0000" '
            f'channel="{_esc(channel_id)}">')
        lines.append(f'    <title>{_esc(title)}</title>')
        lines.append('  </programme>')
    lines.append('</tv>')
    return "\n".join(lines) + "\n"


def _esc(text: str) -> str:
    """XML-escape a text node / attribute value."""
    return (text.replace("&", "&amp;").replace("<", "&lt;")
                .replace(">", "&gt;").replace('"', "&quot;"))


# ---------------------------------------------------------------------------
# The MAX One source.
# ---------------------------------------------------------------------------
# FileName from the ProgramSchedule component on https://www.a1.bg/max-one
MAX_ONE_FILE = "350"
MAX_ONE_CHANNEL_ID = "Max One.bg"


def a1_maxone_xmltv() -> bytes:
    """Fetch the MAX One schedule and return it as gzipped XMLTV bytes.

    This is the payload the pipeline caches as
    ``cache/epg_ripper_A1MAXONE.xml.gz``.
    """
    payload = fetch_schedule(MAX_ONE_FILE)
    xml = schedule_to_xmltv(payload, MAX_ONE_CHANNEL_ID)
    return gzip.compress(xml.encode("utf-8"), compresslevel=6)


if __name__ == "__main__":  # pragma: no cover - manual inspection helper
    data = fetch_schedule(MAX_ONE_FILE)
    print(f"days: {sorted(data.keys())}")
    for key, day in sorted(data.items()):
        sched = day.get("schedules") or {}
        print(f"  {key} ({day.get('dayname')}): {len(sched)} programmes")
    xml = schedule_to_xmltv(data, MAX_ONE_CHANNEL_ID)
    print()
    print(xml[:1200])
