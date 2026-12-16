"""Propose EPG mappings for the DLHD channels that have none.

Run it from the ``api/`` directory, on a machine that has the pipeline's
cache (the box that runs the daily job):

    python tools/extend_dlhd_mapping.py            # proposals only
    python tools/extend_dlhd_mapping.py --apply proposals.json

Why this is cheap
-----------------
The daily pipeline spends about a minute of CPU per run re-reading 1.7 GB of
XMLTV just to learn the *names* of the channels in each feed. The parsed
channel list is already cached next to each feed
(``cache/.chindex/epg_ripper_<ID>.xml.gz.json``), so this tool reads a few
hundred kilobytes of JSON instead of the XML.

Why the matching is different from the fuzzy matcher
----------------------------------------------------
The pipeline's fuzzy matcher would have matched about 284 of the 377
channels that have no EPG — they were excluded on purpose, because names like
"TNT USA" / "TNT Brasil" collide and a wrong guess publishes the wrong
schedule. The fix is not a looser matcher but an *explicit* mapping, and the
thing that makes an explicit mapping safe is the country:

    "SKY SPORTS MAIN EVENT UK"  ->  Sky.Sports.Main.Event.uk   (UK1)
    "POLSAT SPORT POLAND"       ->  Polsat.Sport.pl            (PL1)

The country is read off the XMLTV id (its last dotted segment) and off the
catalogue name, and the two have to agree. ``--apply`` writes only into
``dlhd_epg_mapping.json``, and only adds — it never removes an audited entry.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

THIS_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(THIS_DIR))

from matchers import (  # noqa: E402
    PreparedCandidate,
    PreparedQuery,
    normalise,
    score_prepared,
)

CACHE_DIR = THIS_DIR / "cache"
CHINDEX_DIR = CACHE_DIR / ".chindex"
CHANNELS_JSON = THIS_DIR / "dlhd-channels.json"
MAPPING_JSON = THIS_DIR / "dlhd_epg_mapping.json"
UNMATCHED_JSON = THIS_DIR / "epg_data" / "latest" / "epg_unmatched.json"

# The scraped feeds publish short, colliding display names; they are
# explicit-mapping-only (see sources.FUZZY_EXCLUDED_SOURCES).
EXCLUDED_SOURCES = {"BGTV", "A1MAXONE", "MATCHTV"}

# Country words as the catalogue writes them -> the code the XMLTV ids use.
COUNTRY_WORDS: Dict[str, str] = {
    "poland": "pl", "italy": "it", "spain": "es", "greece": "gr", "mexico": "mx",
    "serbia": "rs", "israel": "il", "usa": "us", "uk": "uk", "brazil": "br",
    "argentina": "ar", "cyprus": "cy", "romania": "ro", "portugal": "pt",
    "hungary": "hu", "canada": "ca", "australia": "au", "sweden": "se",
    "india": "in", "qatar": "qa", "uae": "ae", "slovenia": "si", "croatia": "hr",
    "bulgaria": "bg", "turkey": "tr", "germany": "de", "france": "fr",
    "russia": "ru", "ireland": "ie", "austria": "at", "switzerland": "ch",
    "belgium": "be", "netherlands": "nl", "denmark": "dk", "norway": "no",
    "finland": "fi", "czech": "cz", "slovakia": "sk", "latvia": "lv",
    "lithuania": "lt", "estonia": "ee", "ukraine": "ua", "moldova": "md",
    "albania": "al", "macedonia": "mk", "montenegro": "me", "china": "cn",
    "japan": "jp", "korea": "kr", "taiwan": "tw", "vietnam": "vn",
    "thailand": "th", "malaysia": "my", "singapore": "sg", "indonesia": "id",
    "philippines": "ph", "pakistan": "pk", "bangladesh": "bd",
    "sri lanka": "lk", "nepal": "np", "saudi": "sa", "kuwait": "kw",
    "bahrain": "bh", "oman": "om", "egypt": "eg", "morocco": "ma",
    "algeria": "dz", "tunisia": "tn", "libya": "ly", "nigeria": "ng",
    "kenya": "ke", "south africa": "za", "new zealand": "nz", "chile": "cl",
    "colombia": "co", "peru": "pe", "uruguay": "uy", "venezuela": "ve",
    "ecuador": "ec", "cuba": "cu", "dominican": "do", "paraguay": "py",
    "bolivia": "bo", "uzbekistan": "uz", "kazakhstan": "kz",
    "azerbaijan": "az", "georgia": "ge", "armenia": "am", "bih": "ba",
    "kosovo": "xk", "luxembourg": "lu", "monaco": "mc", "malta": "mt",
    "hong kong": "hk", "macau": "mo", "macao": "mo", "liechtenstein": "li",
    "san marino": "sm", "vatican": "va", "gibraltar": "gi", "faroe": "fo",
    "greenland": "gl", "botswana": "bw", "namibia": "na", "zambia": "zm",
    "zimbabwe": "zw", "tanzania": "tz", "uganda": "ug", "ghana": "gh",
    "iraq": "iq", "iran": "ir", "syria": "sy", "lebanon": "lb", "jordan": "jo",
    "afghanistan": "af", "mongolia": "mn", "cambodia": "kh", "laos": "la",
    "myanmar": "mm", "burma": "mm",
}

# Bare country codes the catalogue writes as a word of their own:
# "Sky Sport 1 NZ", "Sky Sports F1 DE", "Polsat Sport 2 PL".
CODE_WORDS: Dict[str, str] = {
    "nz": "nz", "sk": "sk", "au": "au", "uk": "uk", "de": "de", "pk": "pk",
    "ca": "ca", "it": "it", "pl": "pl", "in": "in", "bd": "bd", "ar": "ar",
    "nl": "nl", "sw": "se", "gr": "gr", "cz": "cz", "fr": "fr", "es": "es",
    "br": "br", "mx": "mx", "us": "us", "ie": "ie", "at": "at", "ch": "ch",
    "be": "be", "dk": "dk", "no": "no", "fi": "fi", "ro": "ro", "hu": "hu",
    "tr": "tr", "ru": "ru", "ae": "ae", "qa": "qa", "za": "za", "eg": "eg",
    "ma": "ma", "il": "il", "cy": "cy", "rs": "rs", "hr": "hr", "si": "si",
    "bg": "bg", "ua": "ua", "md": "md", "lt": "lt", "lv": "lv", "ee": "ee",
    "cn": "cn", "jp": "jp", "kr": "kr", "tw": "tw", "vn": "vn", "th": "th",
    "sg": "sg", "id": "id", "ph": "ph", "lk": "lk", "np": "np", "sa": "sa",
    "kw": "kw", "bh": "bh", "om": "om", "jo": "jo", "lb": "lb", "iq": "iq",
    "ir": "ir", "sy": "sy", "af": "af", "mn": "mn", "kh": "kh", "la": "la",
    "mm": "mm", "uz": "uz", "kz": "kz", "az": "az", "ge": "ge", "am": "am",
    "cl": "cl", "co": "co", "pe": "pe", "uy": "uy", "ve": "ve", "ec": "ec",
    "cu": "cu", "do": "do", "py": "py", "bo": "bo", "nz2": "nz",
}


def country_of_id(source_id: str) -> Optional[str]:
    """The country an XMLTV id carries: its last dotted segment ("...us2" -> us)."""
    tail = source_id.rsplit(".", 1)[-1].lower()
    tail = "".join(ch for ch in tail if ch.isalpha())
    return tail or None


def country_phrase(name: str) -> Optional[Tuple[str, str]]:
    """``(code, phrase)`` for the country a catalogue name carries.

    "POLSAT SPORT POLAND" -> ``("pl", "poland")``.
    """
    words = [w for w in name.lower().replace("&", " ").split() if w]
    for i in range(len(words) - 1, -1, -1):
        for span in (3, 2, 1):
            if i - span + 1 < 0:
                continue
            phrase = " ".join(words[i - span + 1:i + 1])
            if phrase in COUNTRY_WORDS:
                return COUNTRY_WORDS[phrase], phrase
    # A bare country code as its own word: "Sky Sport 1 NZ" -> nz.
    for i in range(len(words) - 1, -1, -1):
        code = CODE_WORDS.get(words[i])
        if code:
            return code, words[i]
    return None


def country_hint(name: str) -> Optional[str]:
    """The country a catalogue name carries ("POLSAT SPORT POLAND" -> pl)."""
    found = country_phrase(name)
    return found[0] if found else None


def load_index() -> Dict[str, Dict[str, str]]:
    """``{source_id: {channel_id: display_name}}`` from the parsed cache."""
    out: Dict[str, Dict[str, str]] = {}
    if not CHINDEX_DIR.is_dir():
        return out
    for path in sorted(CHINDEX_DIR.glob("epg_ripper_*.xml.gz.json")):
        name = path.name[len("epg_ripper_"):-len(".xml.gz.json")]
        try:
            blob = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        channels = blob.get("channels")
        if isinstance(channels, dict) and channels:
            out[name] = channels
    return out


def build_candidates(index: Dict[str, Dict[str, str]]):
    """Prepared candidates, bucketed so a lookup is not a scan.

    ``by_first`` buckets by first token; ``by_display`` buckets by the whole
    normalised name, which is what the abbreviation lookup needs.
    """
    prepared = []
    by_first: Dict[str, List[Tuple[str, PreparedCandidate]]] = defaultdict(list)
    by_display: Dict[str, List[Tuple[str, PreparedCandidate]]] = defaultdict(list)
    for source, channels in index.items():
        if source in EXCLUDED_SOURCES:
            continue
        for cid, display in channels.items():
            cand = PreparedCandidate(cid, display)
            prepared.append((source, cand))
            if cand.tokens:
                by_first[cand.tokens[0]].append((source, cand))
            by_display[cand.normalised].append((source, cand))
    return prepared, by_first, by_display


def score_channel(name: str, by_first) -> List[Tuple[float, str, PreparedCandidate]]:
    """The scored candidates for one catalogue name."""
    query = PreparedQuery(name)
    seen = set()
    pool = []
    for token in query.tokens:
        for source, cand in by_first.get(token, []):
            key = (source, cand.channel_id)
            if key not in seen:
                seen.add(key)
                pool.append((source, cand))
    scored = [(score_prepared(query, cand).score, source, cand)
              for source, cand in pool]
    scored.sort(key=lambda t: (-t[0], t[1]))
    return scored


def abbreviated_variants(name: str) -> Set[str]:
    """The abbreviated spellings a feed might use for this name.

    The UK feed writes Sky Sports as "SkySp", so a token match alone never
    finds "Sky Sports Action UK" -> "SkySp.Action.uk":

        "Sky Sports Action" -> "sky sp action", "skysp action", ...

    The abbreviation is sometimes joined to the word before it, so both forms
    are produced. The country word is dropped first — the feed writes the
    country as the id suffix ("Polsat.Sport.pl"), not as a word.
    """
    words = [w for w in name.split() if w]
    found = country_phrase(name)
    base = list(words)
    if found:
        phrase = found[1]
        rest = [w for w in words if w.lower() != phrase]
        # Only drop the country word when something else is left to match on.
        if len(rest) >= 2:
            base = rest
    out = {normalise(" ".join(words)), normalise(" ".join(base))}
    for k in range(2, len(base) + 1):
        # The feed writes the words joined: "Nova Sports 1" -> "Novasports1",
        # "Nova Sports Start" -> "Novasports Start".
        out.add(normalise(" ".join(["".join(base[:k])] + base[k:])))
    for i, word in enumerate(base):
        low = word.lower()
        if len(low) < 4:
            continue
        for length in (2, 3, 4):
            short = low[:length]
            for join in (False, True):
                if join:
                    if i == 0:
                        continue
                    # "Sky Sports" -> "Skysp": merged into the word before it.
                    new = base[:i - 1] + [base[i - 1] + short] + base[i + 1:]
                else:
                    new = base[:i] + [short] + base[i + 1:]
                out.add(normalise(" ".join(new)))
    return out


def abbreviation_candidates(name: str, by_display) -> List[Tuple[str, PreparedCandidate]]:
    """The feed channels whose name is an abbreviation of ``name``."""
    out = []
    for variant in abbreviated_variants(name):
        for source, cand in by_display.get(variant, []):
            out.append((source, cand))
    return out


def unmapped_channels(mapping: Dict[str, dict]) -> List[str]:
    """The DLHD channel names that have no mapping yet, in catalogue order."""
    out = []
    for entry in json.loads(CHANNELS_JSON.read_text(encoding="utf-8")):
        raw = (entry.get("name") or "").strip()
        if raw and raw not in mapping:
            out.append(raw)
    return out


def propose(names: List[str], by_first, by_display) -> List[dict]:
    out = []
    for name in names:
        hint = country_hint(name)
        scored = score_channel(name, by_first)
        seen = {(source, cand.channel_id) for _, source, cand in scored}
        # An exact hit on an abbreviated spelling is stronger evidence than a
        # token score, so it goes first.
        for source, cand in abbreviation_candidates(name, by_display):
            key = (source, cand.channel_id)
            if key in seen:
                continue
            seen.add(key)
            scored.append((0.95, source, cand))
        scored.sort(key=lambda t: (-t[0], t[1]))
        candidates = []
        for score, source, cand in scored[:8]:
            candidates.append({
                "score": round(score, 3),
                "epg_id": cand.channel_id,
                "epg_source": source,
                "display": cand.display_name,
                "country": country_of_id(cand.channel_id),
                "country_ok": hint is None or country_of_id(cand.channel_id) == hint,
            })
        out.append({"key": name, "country_hint": hint, "candidates": candidates})
    return out


def validate(proposals: List[dict], index: Dict[str, Dict[str, str]],
             mapping: Dict[str, dict]) -> Tuple[List[dict], List[str]]:
    """Keep the proposals that are safe; return the reasons for the rest.

    Accepts either shape: a flat ``{"key", "epg_id", "epg_source"}`` entry (a
    hand-picked mapping) or this tool's own ``{"key", "candidates": [...]}``
    proposal (the first candidate that passes the checks wins).
    """
    good: List[dict] = []
    problems: List[str] = []
    used = {entry.get("epg_id") for entry in mapping.values()}
    for item in proposals:
        key = item.get("key")
        if item.get("epg_id"):
            candidates = [{"epg_id": item["epg_id"], "epg_source": item["epg_source"],
                           "country": country_of_id(item["epg_id"]),
                           "score": item.get("score", 1.0),
                           "display": item.get("display", "")}]
        else:
            candidates = item.get("candidates", [])
        hint = country_hint(key or "")
        picked = None
        for cand in candidates:
            if cand["epg_source"] in EXCLUDED_SOURCES:
                continue
            source_channels = index.get(cand["epg_source"]) or {}
            if cand["epg_id"] not in source_channels:
                problems.append("%s: %s is not in %s" % (key, cand["epg_id"], cand["epg_source"]))
                continue
            if hint and cand.get("country") and cand["country"] != hint:
                continue
            if cand["epg_id"] in used:
                problems.append("%s: %s is already mapped" % (key, cand["epg_id"]))
                continue
            picked = cand
            break
        if picked:
            used.add(picked["epg_id"])
            good.append({"key": key, "epg_id": picked["epg_id"],
                         "epg_source": picked["epg_source"],
                         "display": picked.get("display", ""),
                         "score": picked.get("score", 1.0)})
    return good, problems


def programme_counts() -> Dict[str, Dict[str, int]]:
    """``{source: {channel_id: n_programmes}}`` from the programme cache."""
    out: Dict[str, Dict[str, int]] = {}
    if not CHINDEX_DIR.is_dir():
        return out
    for path in sorted(CHINDEX_DIR.glob("epg_ripper_*.xml.gz.progs.json")):
        name = path.name[len("epg_ripper_"):-len(".xml.gz.progs.json")]
        try:
            blob = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        progs = blob.get("programmes")
        if isinstance(progs, dict):
            out[name] = {k: len(v) for k, v in progs.items()}
    return out


def apply(good: List[dict], mapping: Dict[str, dict], counts: Dict[str, Dict[str, int]]) -> int:
    added = 0
    for item in good:
        if item["key"] in mapping:
            continue
        entry = {
            "epg_id": item["epg_id"],
            "epg_source": item["epg_source"],
            "score": item.get("score", 1.0),
            "programs": counts.get(item["epg_source"], {}).get(item["epg_id"], 0),
            "display": item.get("display", ""),
            "country_match": True,
        }
        mapping[item["key"]] = entry
        added += 1
    return added


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--apply", metavar="PROPOSALS",
                    help="a proposals JSON to merge into dlhd_epg_mapping.json")
    ap.add_argument("--out", default="dlhd_mapping_proposals.json",
                    help="where to write the proposals (default: %(default)s)")
    args = ap.parse_args()

    if args.apply:
        proposals = json.loads(Path(args.apply).read_text(encoding="utf-8"))
        mapping = json.loads(MAPPING_JSON.read_text(encoding="utf-8"))
        index = load_index()
        good, problems = validate(proposals, index, mapping)
        added = apply(good, mapping, programme_counts())
        MAPPING_JSON.write_text(
            json.dumps(mapping, indent=1, ensure_ascii=False), encoding="utf-8")
        print("added %d entries to %s" % (added, MAPPING_JSON.name))
        for problem in problems:
            print("  skipped: " + problem)
        return 0

    index = load_index()
    if not index:
        print("no parsed channel index in %s — run the daily job first" % CHINDEX_DIR)
        return 1
    mapping = json.loads(MAPPING_JSON.read_text(encoding="utf-8"))
    names = unmapped_channels(mapping)
    _, by_first, by_display = build_candidates(index)
    proposals = propose(names, by_first, by_display)
    Path(args.out).write_text(json.dumps(proposals, indent=1, ensure_ascii=False),
                              encoding="utf-8")
    print("channels without a mapping: %d" % len(names))
    print("wrote %s" % args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
