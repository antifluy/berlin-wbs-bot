"""Shared text parsing for portal pages: prices, street, district, WBS and card links."""
from __future__ import annotations

from bs4 import BeautifulSoup
import re
import unicodedata

from .store import SIGNAL


def _sels(spec: str) -> list[str]:
    return [s.strip() for s in (spec or "").split("|") if s.strip()]


def _pick(node, spec: str) -> str | None:
    for sel in _sels(spec):
        try:
            el = node.select_one(sel)
        except Exception:
            continue
        if el is not None:
            txt = el.get_text(" ", strip=True)
            if txt:
                return txt
    return None


def _fold(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "")
    s = s.encode("ascii", "ignore").decode("ascii")
    return re.sub(r"\s+", " ", s).lower()


def _euro(text) -> int | None:
    """German price -> int. Handles 1.326,12 € / 894,48 € / 1200 €."""
    if not text:
        return None
    t = str(text).replace("\xa0", " ")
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


_WARM_RE = re.compile(
    r"(?:Warmmiete|Gesamtmiete|Miete\s+inkl\.?\s*NK)\s*:?\s*"
    r"((?:\d{1,3}(?:\.\d{3})+|\d+)(?:,\d{1,2})?)\s*(?:€|EUR)", re.I)


_WARM_BEFORE_RE = re.compile(
    r"((?:\d{1,3}(?:\.\d{3})+|\d+)(?:,\d{1,2})?)\s*(?:€|EUR)\s*"
    r"(?:Warmmiete|Gesamtmiete)\b", re.I)


def _warm_from_text(text: str) -> int | None:
    """Warm rent only: Warmmiete / Gesamtmiete / Miete inkl. NK."""
    t = (text or "").replace("\xa0", " ")
    m = _WARM_RE.search(t) or _WARM_BEFORE_RE.search(t)
    if not m:
        return None
    try:
        return int(float(m.group(1).replace(".", "").replace(",", ".")))
    except ValueError:
        return None


def _html_text(raw: str) -> str:
    soup = BeautifulSoup(raw or "", "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    return re.sub(r"\s+", " ", soup.get_text(" ", strip=True))


_SUFFIX_RE = (
    r"(?i:straße|strasse|str\.|weg|allee|damm|platz|ring|gasse|ufer|chaussee|"
    r"steig|pfad|zeile|anger|promenade|brücke|bruecke|berg|feld|kamp|blick|"
    r"siedlung|viertel|tor|wall|deich|garten)"
)


_STANDALONE = (
    r"(?:Straße|Strasse|Weg|Allee|Damm|Platz|Ring|Gasse|Ufer|Chaussee|Steig|"
    r"Pfad|Zeile|Anger|Promenade|Brücke|Berg|Feld|Kamp|Blick|Siedlung|"
    r"Viertel|Tor|Wall|Deich|Garten)"
)


_WORD = r"[A-ZÄÖÜ][A-Za-zÄÖÜäöüß.-]*"


_HOUSE = r"(\d{1,4}(?:\s?[a-zA-Z](?![A-Za-z]))?(?:\s?[-–/]\s?\d{1,4}(?:\s?[a-zA-Z](?![A-Za-z]))?)?)"


_STREET_RE = re.compile(
    rf"\b((?:{_WORD}{_SUFFIX_RE}|(?:{_WORD}\s+)?{_STANDALONE}))\s+{_HOUSE}(?!\d)"
)


_STREET_NAME_RE = re.compile(rf"\b((?:{_WORD}{_SUFFIX_RE}|(?:{_WORD}\s+)?{_STANDALONE}))\b")


def extract_street(text: str, with_number: bool = True) -> str | None:
    """Pull a German street out of free text ("Stendaler Straße 73").
    with_number=False returns just the street name when no house number exists."""
    if not text:
        return None
    if with_number:
        m = _STREET_RE.search(text)
        if m:
            name = re.sub(r"\s+", " ", m.group(1)).strip()
            num = re.sub(r"\s+", " ", m.group(2)).strip()
            return f"{name} {num}"
        return None
    m = _STREET_NAME_RE.search(text)
    if not m:
        return None
    return re.sub(r"\s+", " ", m.group(1)).strip()


def _num(v, kind=float):
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return kind(v)
    s = re.sub(r"[^\d.,]", "", str(v))
    if not s:
        return None
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"\d{1,3}(\.\d{3})+", s):
        s = s.replace(".", "")
    try:
        return kind(float(s))
    except ValueError:
        return None


def _size_rooms(text) -> tuple[float | None, float | None]:
    t = text or ""
    size = rooms = None
    m = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:m²|qm|m2)", t, re.I)
    if m:
        size = _num(m.group(1))
    m = (re.search(r"(\d+(?:[.,]\d+)?)\s*-?\s*(?:Zimmer|Zi\.)", t, re.I)
         or re.search(r"Zimmer\s*:?\s*(\d+(?:[.,]\d+)?)", t, re.I))
    if m:
        rooms = _num(m.group(1))
    if size is None:
        m = re.search(r"\b(\d+)\s+(\d+(?:[.,]\d+)?)\s*(?:m²|qm|m2)", t, re.I)
        if m:
            rooms = rooms if rooms is not None else _num(m.group(1))
            size = _num(m.group(2))
    return size, rooms


_BEZIRK_PLZ = {
    "Mitte": "10115 10117 10119 10178 10179 10551 10553 10555 10557 10559 "
             "10785 10787 13347 13349 13351 13353 13355 13357 13359",
    "Friedrichshain-Kreuzberg": "10243 10245 10247 10249 10961 10963 10965 "
                                "10967 10969 10997 10999",
    "Pankow": "10405 10407 10409 10435 10437 10439 13086 13088 13089 13125 "
              "13127 13129 13156 13158 13159 13187 13189",
    "Charlottenburg-Wilmersdorf": "10585 10587 10589 10623 10625 10627 10629 "
                                  "10707 10709 10711 10713 10715 10717 10719 "
                                  "10789 13627 14050 14052 14053 14055 14057 "
                                  "14059 14193 14197 14199",
    "Spandau": "13581 13583 13585 13587 13589 13591 13593 13595 13597 13599 "
               "13629 14089",
    "Steglitz-Zehlendorf": "12163 12165 12167 12169 12203 12205 12207 12209 "
                           "12247 12249 14109 14129 14163 14165 14167 14169 "
                           "14195",
    "Tempelhof-Schöneberg": "10777 10779 10781 10783 10823 10825 10827 10829 "
                            "12099 12101 12103 12105 12107 12109 12157 12159 "
                            "12161 12277 12279 12305 12307 12309",
    "Neukölln": "12043 12045 12047 12049 12051 12053 12055 12057 12059 12347 "
                "12349 12351 12353 12355 12357 12359",
    "Treptow-Köpenick": "12435 12437 12439 12459 12487 12489 12524 12526 "
                        "12527 12555 12557 12559 12587 12589",
    "Marzahn-Hellersdorf": "12619 12621 12623 12627 12629 12679 12681 12683 "
                           "12685 12687 12689",
    "Lichtenberg": "10315 10317 10318 10319 10365 10367 10369 13051 13053 "
                   "13055 13057 13059",
    "Reinickendorf": "13403 13405 13407 13409 13435 13437 13439 13465 13467 "
                     "13469 13503 13505 13507 13509",
}


BERLIN_PLZ_BEZIRK = {plz: name for name, plzs in _BEZIRK_PLZ.items()
                     for plz in plzs.split()}


def bezirk_for_plz(plz: str) -> str:
    return BERLIN_PLZ_BEZIRK.get(str(plz or "").strip(), "")


def district_from_plz(text) -> str:
    """PLZ -> Berlin Bezirk, e.g. "13125 Pankow"."""
    m = re.search(r"\b(1\d{4})\b", text or "")
    if not m:
        return ""
    bezirk = bezirk_for_plz(m.group(1))
    return f"{m.group(1)} {bezirk}" if bezirk else ""


def _has_bezirk(text: str) -> bool:
    f = _fold(text)
    return any(_fold(b) in f for b in _BEZIRK_PLZ)


def _district(text) -> str | None:
    t = text or ""
    m = re.search(r"\b(1\d{4})\s+Berlin(?:\s+([A-ZÄÖÜ][\wÄÖÜäöüß-]+))?", t)
    if m:
        plz = m.group(1)
        parts = [plz]
        extra = (m.group(2) or "").strip()
        bezirk = bezirk_for_plz(plz)
        if extra and extra in _BEZIRK_PLZ:
            parts.append(extra)
        elif bezirk:
            parts.append(bezirk)
        elif extra:
            parts.append(extra)
        return " ".join(parts)
    mapped = district_from_plz(t)
    return mapped or None


def _wbs_from_text(text) -> str:
    """WBS state from free text: "none", "required" or ""."""
    low = (text or "").lower()
    if not low:
        return ""
    if re.search(r"ohne\s+(?:wbs|wohnberechtigungsschein)|"
                 r"(?:kein|keinen|keiner)\s+(?:wbs|wohnberechtigungsschein)", low):
        return "none"
    if re.search(r"(?:wbs|wohnberechtigungsschein)[^.|]{0,30}"
                 r"(?:nicht erforderlich|nicht nötig|nicht notwendig|\bnein\b)", low):
        return "none"
    if re.search(r"\b(?:wbs|wohnberechtigungsschein)\b", low):
        return "required"
    return ""


def _is_listing_href(href: str, p: dict) -> bool:
    ig = p.get("ignore_href_re") or ""
    if ig and re.search(ig, href or ""):
        return True
    return False


def _card_href(card, p: dict) -> str | None:
    for attr in ("data-href", "data-url", "data-link", "data-detail-url"):
        try:
            v = card.get(attr)
        except Exception:
            v = None
        if v and str(v).startswith(("/", "http")):
            if not _is_listing_href(str(v), p):
                return str(v)
    href_re = re.compile(p.get("href_re") or ".", re.I)
    loose = None
    sels = _sels(p.get("link") or "a[href]")
    for sel in sels:
        try:
            els = card.select(sel)
        except Exception:
            continue
        for el in els:
            h = el.get("href")
            if not h or h.startswith("#") or h.startswith("javascript:"):
                continue
            if _is_listing_href(h, p):
                continue
            if href_re.search(h):
                return h
            if loose is None:
                loose = h
    return loose


def _detail_from_tpl(href: str, body: str, p: dict) -> str | None:
    tpl = p.get("detail_url_tpl") or ""
    if not tpl:
        return None
    m = re.search(p.get("id_re") or r"([0-9]{4,})", href or "")
    if not m:
        m = re.search(p.get("id_re") or r"([0-9]{4,})", body or "")
    if not m:
        return None
    try:
        return str(tpl).format(id=m.group(1))
    except (KeyError, IndexError, ValueError):
        return None


def _fallback_pairs(soup, p: dict) -> list[tuple]:
    href_re = p.get("href_re") or ""
    if not href_re:
        return []
    out, seen = [], set()
    rx = re.compile(href_re, re.I)
    for a in soup.select("a[href]"):
        href = a.get("href") or ""
        if href.startswith("#") or _is_listing_href(href, p):
            continue
        if not rx.search(href) or href in seen:
            continue
        node, best = a, None
        for _ in range(5):
            parent = node.parent
            if parent is None:
                break
            txt = parent.get_text(" ", strip=True)
            if len(txt) > 900:
                break
            if SIGNAL.search(txt):
                best = parent
            node = parent
        if best is None:
            continue
        seen.add(href)
        out.append((best, href))
    return out


def _extract_cards(soup, p: dict) -> list[tuple]:
    cards = []
    for sel in _sels(p.get("card") or ""):
        try:
            nodes = soup.select(sel)
        except Exception:
            continue
        if nodes:
            cards = nodes
            break
    pairs = []
    if cards:
        for card in cards:
            href = _card_href(card, p)
            if href:
                pairs.append((card, href))
        if pairs:
            return pairs
    return _fallback_pairs(soup, p)
