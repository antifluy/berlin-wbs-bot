"""Kleinanzeigen strict filters: rules, seller type and rent parsing."""
from __future__ import annotations

import re

from ..ads import Ad, _ad_is_berlin
from ..util import _fold
from ..wbs import is_wg


_KA_SWAP_RE = re.compile(
    r"\btauschwohnung\w*|\bwohnungss?wap\w*|\bwohnungstausch\w*"
    r"|\btauschangebot\w*|\btausch\b|\btausche\b|\bzum\s+tausch\b"
    r"|\bwohnung\s+zu\s+tauschen\b",
    re.I,
)


_KA_NO_SWAP_RE = re.compile(
    r"\bkein(?:en)?\s+tausch\w*|\bnicht\s+zum\s+tausch\b|\btausch\s+nicht\b",
    re.I,
)


KA_CACHE_VERSION = 2


_KA_NO_SHORT_RE = re.compile(
    r"\bunbefristet\w*|\bnicht\s+befristet\w*|\bkeine\s+befristung\b"
    r"|\bkein(?:e|en)?\s+(?:zwischenmiete|untermiete|kurzzeit\w*)\b",
    re.I,
)


_KA_SHORT_TERM_RE = re.compile(
    r"\bzwischenmiete\w*|\bzwischenvermietung\w*|\bzwischennutzung\w*"
    r"|\buntermiete\w*|\buntervermietung\w*|\buntervermiet\w*"
    r"|\bkurzzeit\w*|\bkurzfristig\w*|\bferienwohnung\w*|\bferienapartment\w*"
    r"|\bmonteurzimmer\b|\bmonteurwohnung\w*|\bairbnb\b|\bbefristet\w*"
    r"|\btemporar\w*|\btemporary\b|\bprobe-?wohnen\b|\bzeitlich\s+begrenzt\w*"
    r"|\bsublet\w*|\bsublease\w*|\bshort[-\s]?term\w*|\binterim\w*"
    r"|\bholiday\s+(?:flat|apartment|home)\w*|\bmonths?\s+stays?\b"
    r"|\bfor\s+\d+\s*(?:months?|weeks?|nights?)\b"
    r"|\b\d+\s*[-–]\s*\d+\s*months?\b|\b\d+\s*nights?\b"
    r"|\b(?:fur|auf)\s+(?:max\.?\s*|maximal\s*|ca\.?\s*|circa\s*)?"
    r"(?:\d+|ein(?:e[smn]?)?|zwei|drei|vier|funf|sechs|sieben|acht|neun|zehn|zwolf)"
    r"\s*(?:monate|monaten|wochen|jahre|jahren)\b"
    r"|\b\d{1,2}\.\d{1,2}\.\s*(?:-|–|—|bis)\s*\d{1,2}\.\d{1,2}\."
    r"|\b(?:januar|februar|marz|april|mai|juni|juli|august|september|oktober|november|dezember)"
    r"\s*(?:-|–|—|bis)\s*(?:\d{1,2}\.?\s*)?(?:januar|februar|marz|april|mai|juni|juli|august|september|oktober|november|dezember)\b"
    r"|\b\d{1,2}\.\s*(?:januar|februar|marz|april|mai|juni|juli|august|september|oktober|november|dezember)"
    r"\s*(?:-|–|—|bis)\s*\d{1,2}\.",
    re.I,
)


_KA_FURNISHED_RE = re.compile(
    r"\b(?:teil|voll|teils|halb)?mobl\w*|\bmobel\w*|\b(?:innen)?einrichtung\b"
    r"|\beingerichtet\w*|\binventar\w*|\bfurnished\w*|\bfurniture\w*"
    r"|\bwith\s+furniture\b|\bablose\w*|\bablosung\w*"
    r"|\babstandszahlung\w*|\bgegen\s+(?:abschlag|abstand|ablose)\w*"
    r"|\b(?:mobel|kuchen|inventar)\w*\s*(?:abschlag|abstand|ablose)\w*"
    r"|\b(?:abschlag|abstand|ablose)\w*\s+(?:fur|von)\s+(?:mobel|kuchen|inventar)\w*",
    re.I,
)


_KA_TITLE_FEES_RE = re.compile(
    r"\b(?:gegen\s+abschlag|gegen\s+abstand|mit\s+abstand(?!\s*(?:zur|zum|zu|von))"
    r"|abschlag|abstandszahlung|ablose|ablosung)\b",
    re.I,
)


_KA_UNFURNISHED_RE = re.compile(
    r"\b(?:unmobliert\w*|nicht\s+mobliert\w*|kein(?:e|en)?\s+mobliert\w*"
    r"|ohne\s+(?:mobel|mobeln|(?:innen)?einrichtung|inventar)\w*"
    r"|kein(?:e|en)?\s+(?:mobel|mobeln|(?:innen)?einrichtung|inventar)\w*"
    r"|nicht\s+eingerichtet\w*|ohne\s+eingerichtet\w*"
    r"|unfurnished|not\s+furnished|without\s+furniture)\b",
    re.I,
)


_KA_JC_REJECT_RE = re.compile(
    r"\bkein(?:e|en|er)?\s+(?:jobcenter|jc|hartz(?:\s*(?:iv|4))?|alg\s*(?:i+|2|ii)"
    r"|burger(?:geld)?|sozialhilfe|sozialleistungen|sozialamt"
    r"|staatliche\w*\s+unterstutzung|transferleistungen|mieter\s+mit\s+jobcenter"
    r"|mietubernahme|ubernahme\s+der\s+miete)\b"
    r"|\bjobcenter\s+(?:wird\s+)?(?:nicht|abgelehnt|ubernimmt\s+nicht)\b"
    r"|\bnicht\s+(?:an\s+)?(?:uber\s+)?(?:das\s+)?jobcenter\b"
    r"|\bhartz\s*(?:iv|4)\s+(?:nicht|nein|unerwunscht|verboten)\b"
    r"|\b(?:jobcenter|amt)\b[^.|]{0,25}\bnein\b"
    r"|\bkeine\s+anfragen?\s+(?:ob|zu|wegen)\s+jobcenter\b"
    r"|\bselbstzahler\w*\b"
    r"|\bnur\s+(?:an\s+)?(?:berufstatig\w*|arbeitstatig\w*)\b"
    r"|\bberufstatige\w*\s+(?:person|mieter\w*|menschen)\b"
    r"|\b(?:suche|suchen)\s+(?:ab\s*sofort\s+)?(?:eine\s+)?berufstatig\w*\b"
    r"|\bfestanstellung\s+(?:erforderlich|notwendig|voraussetzung)\b"
    r"|\bnur\s+mit\s+festanstellung\b|\bfestes\s+einkommen\b"
    r"|\beinkommensnachweis\w*\s+(?:erforderlich|notwendig|voraussetzung)\b"
    r"|\bkeine\s+anmeldung\b|\bohne\s+anmeldung\b"
    r"|\banmeldung\s+(?:ist\s+)?(?:leider\s+)?nicht\b"
    r"|\banmeldung\s+(?:gibt'?s?|gibt\s+es)\s+nicht\b"
    r"|\bnicht\s+anmeldbar\w*|\bnicht\s+angemeldet\b",
    re.I,
)


_KA_ROOM_RE = re.compile(
    r"^(?:[a-z]+\s+){0,2}zimmer\b(?!\s*-?\s*wohnung)", re.I)


_KA_DEV_RE = re.compile(
    r"(?<![a-z0-9])(?:vonovia|deutsche\s+wohnen|degewo|howoge|gewobag|gesobau"
    r"|wbm|wgf|stadt\s+und\s+land|berlinovo|adler\s+group)(?![a-z0-9])"
    r"|\b(?:genossenschaft|wohnungsbaugesellschaft|wohnungsgenossenschaft"
    r"|baugenossenschaft|bautrager|projektentwickl\w*|wohnungsbau\w*)\b",
    re.I,
)


_KA_RENT_RE = re.compile(
    r"(?:warmmiete|gesamtmiete|miete\s+warm|kaltmiete|nettokaltmiete|nettomiete|kalt\s+miete|miete)"
    r"\s*[:\-]?\s*(?:ca\.?\s*|circa\s*)?(\d{1,3}(?:\.\d{3})+|\d+)(?:,\d{1,2})?\s*(?:€|EUR)"
    r"|(\d{1,3}(?:\.\d{3})+|\d+)(?:,\d{1,2})?\s*(?:€|EUR)?\s*"
    r"(?:warm\w*|gesamtmiete|kalt\w*\s*miete|nettokaltmiete|nettomiete"
    r"|inkl\.?\s*(?:nebenkosten|nk|heizung|betriebskosten|aller\s+kosten))\b"
    r"|(?:warm|inkl\.?\s*(?:nebenkosten|nk|heizung|betriebskosten|aller\s+kosten))"
    r"\s*[:\-]?\s*(\d{1,3}(?:\.\d{3})+|\d+)(?:,\d{1,2})?\s*(?:€|EUR)",
    re.I,
)


def _ka_reject_reason(ad: Ad, checked: bool = False) -> str:
    """Reason why a Kleinanzeigen ad is not a long-term empty flat for
    Jobcenter from a private person or developer, or '' when it fits."""
    if ad.seller_type == "commercial" and (checked or ad.seller_name):
        dev = _fold(" ".join(filter(None, [ad.seller_name, ad.title, ad.body])))
        if not _KA_DEV_RE.search(dev):
            return "advertiser"
    raw = " ".join(filter(None, [ad.title, ad.body, ad.district]))
    raw = raw.replace("–", "-").replace("—", "-")
    hay = _fold(raw)
    if not hay:
        return ""
    if not _ad_is_berlin(ad):
        return "not_berlin"
    if _KA_SWAP_RE.search(_KA_NO_SWAP_RE.sub(" ", hay)):
        return "swap"
    if _KA_SHORT_TERM_RE.search(_KA_NO_SHORT_RE.sub(" ", hay)):
        return "short_term"
    if _KA_JC_REJECT_RE.search(hay):
        return "jobcenter"
    title_f = _fold(ad.title)
    if is_wg(ad) or _KA_ROOM_RE.search(title_f):
        return "wg"
    if ad.wbs_special:
        return "wbs"
    if _KA_TITLE_FEES_RE.search(title_f):
        return "furnished"
    clean = _KA_UNFURNISHED_RE.sub(" ", hay)
    if _KA_FURNISHED_RE.search(clean):
        return "furnished"
    return ""


def _ka_eligible(ad: Ad) -> bool:
    """Kleinanzeigen: only long-term, unfurnished/empty flats from a private
    person or developer that Jobcenter can rent."""
    return not _ka_reject_reason(ad)


def _ka_seller_types(html: str) -> dict[str, str]:
    """adid -> 'private' | 'commercial' from the search-page analytics."""
    out: dict[str, str] = {}
    for m in re.finditer(r"items\.push\(\{(.*?)\}\);", html or "", re.S):
        block = m.group(1)
        mid = re.search(r"item_id:\s*['\"](\d+)['\"]", block)
        mty = re.search(r"ad_seller_type:\s*SELLER_TYPE_MAP\[['\"]([A-Z]+)['\"]", block)
        if not mid or not mty:
            continue
        v = mty.group(1).upper()
        if v == "PRIVATE":
            out[mid.group(1)] = "private"
        elif v in ("COMMERCIAL", "TRADE", "GEWERBLICH"):
            out[mid.group(1)] = "commercial"
    return out


def _ka_detail_price(detail: str) -> int | None:
    """Highest named rent (warm or cold) in the full description."""
    vals: list[int] = []
    for m in _KA_RENT_RE.finditer(detail or ""):
        for g in m.groups():
            if not g:
                continue
            try:
                v = int(g.replace(".", ""))
            except ValueError:
                continue
            if 80 <= v <= 10000:
                vals.append(v)
    return max(vals) if vals else None


def _ka_postertype(text: str) -> str:
    t = _fold(text)
    if "gewerblich" in t:
        return "commercial"
    if "privat" in t:
        return "private"
    return ""
