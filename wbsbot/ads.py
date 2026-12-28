"""The Ad object, source names and shared Berlin/price/date/room parsing helpers."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from datetime import timedelta
import re
import time

from .settings import BERLIN_TZ
from .util import _fold


KA_BASE = "https://www.kleinanzeigen.de"


WGG_BASE = "https://www.wg-gesucht.de"


IS24_API = "https://api.mobile.immobilienscout24.de/search/list"


BASE_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36"),
    "Accept-Language": "de-DE,de;q=0.9,en;q=0.6",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}


class SourceError(RuntimeError):
    pass


@dataclass
class Ad:
    key: str
    source: str
    title: str
    url: str
    price: int | None = None
    size: float | None = None
    rooms: float | None = None
    district: str | None = None
    body: str = ""
    street: str | None = None
    developer: str | None = None
    cold: float | None = None
    extras: float | None = None
    wbs: str = ""            # "none" | "required" | "unknown" | ""
    wbs_label: str = ""      # e.g. "WBS 160–220"
    wbs_special: bool = False
    metro_min: int | None = None
    metro_station: str = ""
    posted: int | None = None     # unix ts when the listing was published
    posted_exact: bool = False    # True when the source gave date and time
    seller_type: str = ""          # "private" | "commercial" | ""
    seller_name: str = ""          # advertiser name, e.g. Kleinanzeigen profile


SOURCE_NAMES = {
    "kleinanzeigen": "Kleinanzeigen",
    "wggesucht": "WG-Gesucht",
    "immoscout": "ImmobilienScout24",
    "immowelt": "Immowelt",
    "ohne_makler": "Ohne-Makler",
}


def _euro(text: str) -> int | None:
    """German price -> int. Handles 1.326,12 € / 894,48 € / 1200 €."""
    if not text:
        return None
    t = text.replace("\xa0", " ")
    pat = r"(\d{1,3}(?:\.\d{3})+|\d+)(?:,\d{1,2})?"
    m = re.search(pat + r"\s*(?:€|EUR)", t)
    if not m:
        m = re.search(r"(?:€|EUR)\s*" + pat, t)
    if not m:
        return None
    try:
        return int(float(m.group(1).replace(".", "")))
    except ValueError:
        return None


def _size_rooms(text: str) -> tuple[float | None, float | None]:
    size = rooms = None
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*m²", text)
    if m:
        size = float(m.group(1).replace(",", "."))
    m = (re.search(r"(\d+(?:[.,]\d+)?)\s*-?\s*(?:Zimmer|Zi\.)", text, re.I)
         or re.search(r"Zimmer\s*:?\s*(\d+(?:[.,]\d+)?)", text, re.I))
    if m:
        rooms = float(m.group(1).replace(",", "."))
    if size is None:
        m = re.search(r"\b(\d+)\s+(\d+(?:[.,]\d+)?)\s*m²", text)
        if m:
            rooms = rooms if rooms is not None else float(m.group(1))
            size = float(m.group(2).replace(",", "."))
    return size, rooms


def _parse_posted(text: str | None, now: int | None = None) -> tuple[int, bool] | None:
    """German listing date -> (unix ts, time_known), Berlin time.
    Understands 'Heute, 15:30', 'Gestern, 23:20' and '21.12.2026'."""
    if not text:
        return None
    t = str(text)
    base = int(now) if now is not None else int(time.time())
    now_dt = datetime.fromtimestamp(base, BERLIN_TZ)
    m = re.search(r"\b(heute|gestern),?\s*(\d{1,2}):(\d{2})\b", t, re.I)
    if m:
        day = now_dt.date()
        if m.group(1).lower() == "gestern":
            day -= timedelta(days=1)
        try:
            dt = datetime(day.year, day.month, day.day,
                          int(m.group(2)), int(m.group(3)), tzinfo=BERLIN_TZ)
        except ValueError:
            return None
        return int(dt.timestamp()), True
    m = re.search(r"\b(\d{1,2})\.(\d{1,2})\.(\d{2,4})\b"
                  r"(?:[,\s]+(\d{1,2}):(\d{2}))?", t)
    if m:
        day, mon, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if year < 100:
            year += 2000
        hh = int(m.group(4)) if m.group(4) is not None else 0
        mm = int(m.group(5)) if m.group(5) is not None else 0
        try:
            dt = datetime(year, mon, day, hh, mm, tzinfo=BERLIN_TZ)
        except ValueError:
            return None
        return int(dt.timestamp()), m.group(4) is not None
    return None


def _district(text: str) -> str | None:
    m = re.search(r"Berlin\s*\(([^)]{2,40})\)", text)
    if m:
        return "Berlin " + m.group(1).strip()
    m = re.search(r"\b(1\d{4})\s+Berlin(?:\s+([A-ZÄÖÜ][\wÄÖÜäöüß-]+))?", text)
    if m:
        return " ".join(p for p in m.groups() if p)
    return _district_from_text(text)


_BERLIN_BEZIRKE = (
    "Mitte", "Friedrichshain-Kreuzberg", "Pankow",
    "Charlottenburg-Wilmersdorf", "Spandau", "Steglitz-Zehlendorf",
    "Tempelhof-Schöneberg", "Neukölln", "Treptow-Köpenick",
    "Marzahn-Hellersdorf", "Lichtenberg", "Reinickendorf",
)


_BERLIN_ORTS_TEILE = {
    "Mitte": ["Moabit", "Wedding", "Tiergarten", "Hansaviertel",
              "Alexanderplatz", "Rosenthaler Platz"],
    "Friedrichshain-Kreuzberg": ["Friedrichshain", "Kreuzberg",
                                "Boxhagener Platz", "Hermannplatz",
                                "Warschauer Straße"],
    "Pankow": ["Pankow", "Prenzlauer Berg", "Weißensee", "Heinersdorf",
               "Blankenburg", "Karow", "Französisch Buchholz", "Rosenthal",
               "Niederschönhausen", "Wilhelmsruh", "Blankenfelde",
               "Kollwitzplatz", "Schönhauser Allee"],
    "Charlottenburg-Wilmersdorf": ["Charlottenburg-Nord", "Charlottenburg",
                                   "Wilmersdorf", "Westend", "Grunewald",
                                   "Halensee", "Schmargendorf",
                                   "Kurfürstendamm", "Savignyplatz"],
    "Spandau": ["Spandau", "Staaken", "Gatow", "Kladow", "Hakenfelde",
                "Falkenhagener Feld", "Haselhorst", "Siemensstadt",
                "Wilhelmstadt"],
    "Steglitz-Zehlendorf": ["Steglitz", "Zehlendorf", "Lankwitz",
                            "Lichterfelde", "Dahlem", "Nikolassee", "Wannsee",
                            "Schlachtensee"],
    "Tempelhof-Schöneberg": ["Tempelhof", "Schöneberg", "Mariendorf",
                             "Marienfelde", "Lichtenrade", "Friedenau"],
    "Neukölln": ["Neukölln", "Britz", "Buckow", "Rudow", "Gropiusstadt"],
    "Treptow-Köpenick": ["Treptow", "Köpenick", "Adlershof", "Altglienicke",
                         "Bohnsdorf", "Grünau", "Müggelheim", "Rahnsdorf",
                         "Friedrichshagen", "Schmöckwitz", "Oberschöneweide",
                         "Niederschöneweide", "Johannisthal"],
    "Marzahn-Hellersdorf": ["Marzahn", "Hellersdorf", "Biesdorf", "Kaulsdorf",
                            "Mahlsdorf"],
    "Lichtenberg": ["Lichtenberg", "Friedrichsfelde", "Karlshorst", "Rummelsburg",
                    "Fennpfuhl", "Hohenschönhausen", "Alt-Hohenschönhausen",
                    "Neu-Hohenschönhausen", "Wartenberg", "Falkenberg",
                    "Frankfurter Allee"],
    "Reinickendorf": ["Reinickendorf", "Tegel", "Heiligensee", "Hermsdorf",
                      "Frohnau", "Waidmannslust", "Wittenau",
                      "Märkisches Viertel", "Lübars", "Borsigwalde",
                      "Konradshöhe"],
}


_PLACE_PATTERNS: list[tuple[re.Pattern, str]] | None = None


def _place_patterns() -> list[tuple[re.Pattern, str]]:
    global _PLACE_PATTERNS
    if _PLACE_PATTERNS is None:
        pats: list[tuple[re.Pattern, str]] = []
        for bez, places in _BERLIN_ORTS_TEILE.items():
            names = list(places) + ([bez] if bez != "Mitte" else [])
            for name in sorted(set(names), key=len, reverse=True):
                f = _fold(name)
                if f:
                    pats.append((re.compile(
                        r"(?<![a-z0-9])" + re.escape(f) + r"(?![a-z0-9])"), bez))
        pats.sort(key=lambda x: -len(x[0].pattern))
        _PLACE_PATTERNS = pats
    return _PLACE_PATTERNS


def _district_from_text(text: str) -> str | None:
    """Berlin Bezirk from a district or Ortsteil name in free text."""
    low = _fold(text)
    if not low:
        return None
    for pat, bez in _place_patterns():
        if pat.search(low):
            return bez
    if re.search(r"(?:berlin[\s-]+mitte\b|\bmitte\s*[,/()\-–]|\(\s*mitte\s*\)"
                 r"|\bin\s+mitte\b|\bmitte\s+berlin\b)", low):
        return "Mitte"
    return None


def _bezirk_name(raw: str) -> str:
    """Canonical Bezirk name for an OSM address part."""
    f = _fold(raw or "")
    if not f:
        return ""
    for bez in _BERLIN_BEZIRKE:
        if _fold(bez) == f:
            return bez
    for bez, places in _BERLIN_ORTS_TEILE.items():
        for pl in places:
            if _fold(pl) == f:
                return bez
    return ""


def _berlin_plz(text: str) -> str:
    m = re.search(r"\b(1[0-4]\d{3})\b", text or "")
    return m.group(1) if m else ""


_BERLIN_WORD_RE = re.compile(r"\bberlin\b", re.I)


_BERLIN_PLZ_RE = re.compile(r"^(?:1[0-3]\d{3}|14[01]\d{2})$")


def _ad_is_berlin(obj) -> bool:
    """True when the ad is in Berlin. Explicit non-Berlin cities/PLZ are
    rejected; Berlin-only sources stay trusted when no location is present."""
    if isinstance(obj, dict):
        vals = [obj.get(k) for k in ("title", "district", "body", "street")]
        src = str(obj.get("source") or "")
    else:
        vals = [getattr(obj, k, None) for k in ("title", "district", "body", "street")]
        src = str(getattr(obj, "source", "") or "")
    txt = " ".join(str(v) for v in vals if v)
    if _BERLIN_WORD_RE.search(txt):
        return True
    plzs = re.findall(r"\b(\d{5})\b", txt)
    if any(_BERLIN_PLZ_RE.match(p) for p in plzs):
        return True
    if plzs:
        return False
    return src != "kleinanzeigen"
