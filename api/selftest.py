"""Self-check for the EPG fixes of 2026-12-16.

Run it from this directory:

    python selftest.py

It builds a small EPG in a temp directory, points the service at it, and
checks the three things that were broken:

  1. the ``next`` programme is filled for a channel that is on air — the
     scan used to stop at the programme covering *now*;
  2. ``If-None-Match: W/"..."`` — the tag the edge hands the client — gets a
     304 instead of the whole guide;
  3. ``/get-all-epg`` keeps the lifetime the route set (24 h for the whole
     day, 15 min for a filtered slice), which the after_request hook used
     to overwrite with 15 minutes.
"""

import json
import sys
import tempfile
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

# tv_channels imports nodriver at module level and the installed copy does
# not parse; none of the EPG endpoints use it.
sys.modules.setdefault("nodriver", types.ModuleType("nodriver"))

sys.path.insert(0, str(Path(__file__).resolve().parent))

import api  # noqa: E402
import epg_service  # noqa: E402


def _programme(start, stop, title):
    return {
        "start": start,
        "stop": stop,
        "title": title,
        "source": "T1",
        "xmltv_id": "test",
        "description": "",
    }


def _write_epg(directory, now):
    epg = {
        "TEST CHANNEL": [
            _programme((now - timedelta(hours=1)).isoformat(),
                       (now + timedelta(hours=1)).isoformat(), "On now"),
            _programme((now + timedelta(hours=1)).isoformat(),
                       (now + timedelta(hours=2)).isoformat(), "Next"),
        ],
        "LATER CHANNEL": [
            _programme((now + timedelta(hours=3)).isoformat(),
                       (now + timedelta(hours=4)).isoformat(), "Later"),
        ],
    }
    (directory / "epg.json").write_text(json.dumps(epg), encoding="utf-8")
    (directory / "epg_match.json").write_text("{}", encoding="utf-8")
    (directory / "epg_unmatched.json").write_text("[]", encoding="utf-8")
    (directory / "meta.json").write_text(
        json.dumps({"last_refresh_utc": now.isoformat()}), encoding="utf-8")


def _check_mapping(failures):
    """4. the mapping table is well formed and the country rule holds."""
    here = Path(__file__).resolve().parent
    mapping = json.loads((here / "dlhd_epg_mapping.json").read_text(encoding="utf-8"))
    for key, entry in mapping.items():
        missing = [k for k in ("epg_id", "epg_source", "programs", "display")
                   if k not in entry]
        if missing:
            failures.append("mapping %r: missing %s" % (key, ",".join(missing)))
        elif not entry["epg_id"] or not entry["epg_source"]:
            failures.append("mapping %r: empty id or source" % key)

    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "extend_dlhd_mapping", here / "tools" / "extend_dlhd_mapping.py")
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    for name, want in (("Sky Sport 1 NZ", "nz"), ("Polsat Sport Poland", "pl"),
                       ("Eurosport 1 SW", "se"), ("Star Sports Hindi IN", "in")):
        got = tool.country_hint(name)
        if got != want:
            failures.append("country_hint(%r): %r, expected %r" % (name, got, want))
    if tool.country_hint("Event SD Stream") is not None:
        failures.append("country_hint: a name without a country got one")
    if tool.country_of_id("Novasports1.gr") != "gr":
        failures.append("country_of_id: Novasports1.gr is not gr")


def main():
    now = datetime.now(timezone.utc)
    failures = []

    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        _write_epg(directory, now)
        epg_service.EPG_FILE = directory / "epg.json"
        epg_service.META_FILE = directory / "meta.json"
        epg_service.MATCH_FILE = directory / "epg_match.json"
        epg_service.UNMATCHED_FILE = directory / "epg_unmatched.json"
        epg_service._epg_cache = None
        epg_service._match_cache = None
        epg_service._meta_cache = None

        # 1. the next programme of a channel that is on air
        rows = {r["channel"]: r for r in epg_service.now_playing_all(now)}
        on_air = rows.get("TEST CHANNEL", {})
        if not on_air.get("current"):
            failures.append("now_playing_all: no current programme")
        elif on_air.get("next") is None:
            failures.append("now_playing_all: next is null for a channel on air")
        elif on_air["next"]["title"] != "Next":
            failures.append("now_playing_all: next is the wrong programme")

        current, nxt = epg_service.current_programmes("TEST CHANNEL", now)
        if current is None or nxt is None:
            failures.append("current_programmes: next is null for a channel on air")
        elif nxt["title"] != "Next":
            failures.append("current_programmes: next is the wrong programme")

        client = api.app.test_client()

        # 3. the lifetime the route set survives
        whole = client.get("/get-all-epg")
        if whole.status_code != 200:
            failures.append("get-all-epg: status %s" % whole.status_code)
        cache_control = whole.headers.get("Cache-Control")
        if cache_control != "public, max-age=86400":
            failures.append("get-all-epg: Cache-Control is %r" % cache_control)

        slice_ = client.get("/get-all-epg?category=Sport")
        cache_control = slice_.headers.get("Cache-Control")
        if cache_control != "public, max-age=900":
            failures.append("get-all-epg (slice): Cache-Control is %r" % cache_control)

        # 2. the conditional request, weak and strong
        etag = whole.headers.get("ETag")
        if not etag:
            failures.append("get-all-epg: no ETag")
        else:
            for label, tag in (("strong", etag), ("weak", "W/" + etag)):
                answer = client.get("/get-all-epg", headers={"If-None-Match": tag})
                if answer.status_code != 304:
                    failures.append("get-all-epg (%s tag): status %s" %
                                    (label, answer.status_code))

        # and the now-playing payload carries the next programme
        now_playing = client.get("/get-current-all")
        body = now_playing.get_json()
        served = {r["channel"]: r for r in body["channels"]}
        if not served.get("TEST CHANNEL", {}).get("next"):
            failures.append("get-current-all: no next programme for a channel on air")

        # 2b. "If-None-Match: *" matches any current representation
        answer = client.get("/get-all-epg", headers={"If-None-Match": "*"})
        if answer.status_code != 304:
            failures.append("get-all-epg (star tag): status %s" % answer.status_code)

        # 3b. the 503 that says "not ready" is not cacheable
        epg_service.EPG_FILE = directory / "not-there.json"
        epg_service._epg_cache = None
        not_ready = client.get("/epg-status")
        if not_ready.status_code != 503:
            failures.append("epg-status (no data): status %s" % not_ready.status_code)
        cache_control = not_ready.headers.get("Cache-Control")
        if cache_control != "no-store":
            failures.append("epg-status (no data): Cache-Control is %r" % cache_control)

    _check_mapping(failures)

    for failure in failures:
        print("FAIL " + failure)
    if failures:
        return 1
    print("ok — next is filled, the weak tag gets a 304, the lifetimes stand")
    return 0


if __name__ == "__main__":
    sys.exit(main())
