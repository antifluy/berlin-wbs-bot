"""Portal page parsing: cards, embedded JSON and listing objects."""
from __future__ import annotations

from bs4 import BeautifulSoup
from urllib.parse import quote
from urllib.parse import urljoin
import hashlib
import json
import re

from .store import MAX_BODY, PortalError
from .text import _district, _euro, _extract_cards, _has_bezirk, _num, _pick, _size_rooms, _wbs_from_text, extract_street


def _make_key(name: str, href: str, p: dict) -> str:
    m = re.search(p.get("id_re") or r"([0-9]{4,})", href)
    if m:
        return f"portal:{name}:{m.group(1)}"
    return f"portal:{name}:{hashlib.sha1(href.encode()).hexdigest()[:12]}"


def _parse_html(name: str, text: str, page_url: str, p: dict) -> list[dict]:
    soup = BeautifulSoup(text, "html.parser")
    out = []
    for card, href in _extract_cards(soup, p):
        if href.startswith("#"):
            continue
        absolute = urljoin(page_url, href)
        if not absolute.startswith("http"):
            continue
        if absolute.split("#")[0].rstrip("/") == page_url.split("#")[0].rstrip("/"):
            continue
        body = card.get_text(" ", strip=True)
        if len(body) < 15:
            continue
        title = _pick(card, p.get("title") or "")
        if not title:
            anchor = card if getattr(card, "name", "") == "a" else card.select_one("a[href]")
            title = (anchor.get_text(" ", strip=True) if anchor is not None else "") or body[:80]
        size, rooms = _size_rooms(" ".join(filter(None, [
            _pick(card, p.get("size") or ""),
            _pick(card, p.get("rooms") or ""),
            body,
        ])))
        price = _euro(_pick(card, p.get("price") or "") or "") or _euro(body)
        district = _pick(card, p.get("district") or "") or _district(body)
        if not district:
            plzs = re.findall(r"\b(\d{5})\b", body)
            berlin_plz = any(re.match(r"^(?:1[0-3]\d{3}|14[01]\d{2})$", z)
                             for z in plzs)
            district = "" if plzs and not berlin_plz else "Berlin"
        street = extract_street(" ".join(filter(None, [title, district, body])))
        wbs = _wbs_from_text(body) or str(p.get("wbs_default") or "")
        out.append({
            "key": _make_key(name, href, p),
            "source": name,
            "title": title[:180],
            "url": absolute,
            "price": price,
            "size": size,
            "rooms": rooms,
            "district": district[:80],
            "body": body[:MAX_BODY],
            "street": street,
            "developer": p.get("developer") or name,
            "wbs": wbs,
        })
    return out


def _walk(obj, path: str):
    cur = obj
    for part in (path or "").split("."):
        if not part:
            continue
        m = re.match(r"([^\[\]]+)((?:\[\d+\])*)$", part)
        if not m:
            return None
        key, idx = m.group(1), m.group(2)
        cur = cur.get(key) if isinstance(cur, dict) else None
        for i in re.findall(r"\[(\d+)\]", idx):
            if not isinstance(cur, list):
                return None
            n = int(i)
            cur = cur[n] if n < len(cur) else None
        if cur is None:
            return None
    return cur


def _next_data(text: str):
    tag = BeautifulSoup(text, "html.parser").find("script", id="__NEXT_DATA__")
    if not tag or not tag.string:
        return None
    try:
        return json.loads(tag.string)
    except json.JSONDecodeError:
        return None


def _candidates(p: dict, cached_url: str | None = None) -> list[str]:
    out: list[str] = []
    for u in [p.get("url"), cached_url, *(p.get("url_candidates") or [])]:
        if u and str(u) not in out:
            out.append(str(u))
    return out


def _json_ads(name: str, items: list, p: dict, page_url: str) -> list[dict]:
    """Map API items to ad dicts using p["map"] (field -> dotted path in item)."""
    m = p.get("map") or {}
    out: list[dict] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        if any(_walk(it, f) for f in (p.get("skip_flags") or []) if f):
            continue

        def g(field):
            path = m.get(field) or ""
            return _walk(it, path) if path else None

        ident = g("id")
        link = g("url")
        tpl = p.get("url_tpl") or ""
        if not link and tpl and ident not in (None, ""):
            try:
                link = str(tpl).format(
                    id=quote(str(ident), safe=""),
                    slug=quote(str(g("slug") or ident), safe=""))
            except (KeyError, IndexError, ValueError):
                link = ""
        if not link:
            continue
        url = urljoin(page_url, str(link))
        if not url.startswith("http"):
            continue
        title = str(g("title") or "Immobilie")
        body = str(g("body") or "")
        extra = []
        for f in p.get("body_extra") or []:
            val = _walk(it, f) if f else None
            if val not in (None, ""):
                extra.append(f"{f.split('.')[-1]}: {val}")
        if extra:
            body = (body + " " + " ".join(extra)).strip()
        text = f"{title} {body}"
        district = str(g("district") or "").strip()
        if re.fullmatch(r"\d{5}", district):
            district = _district(district) or district
        elif district and not _has_bezirk(district):
            mapped = _district(text)
            if mapped:
                district = f"{district}, {mapped}"
        if not district:
            district = _district(text) or "Berlin"
        raw_price = g("price")
        price = _num(raw_price, int) if raw_price is not None else None
        if price is None:
            price = _euro(str(raw_price or ""))
        if ident in (None, ""):
            ident = hashlib.sha1(url.encode()).hexdigest()[:12]
        wbs = ""
        wbs_raw = g("wbs")
        if isinstance(wbs_raw, bool):
            wbs = "required" if wbs_raw else "none"
        elif wbs_raw not in (None, ""):
            ws = str(wbs_raw).strip().lower()
            if ws in ("1", "true", "ja", "yes", "required", "erforderlich"):
                wbs = "required"
            elif ws in ("0", "false", "nein", "no", "none"):
                wbs = "none"
            else:
                wbs = "unknown"
        if not wbs:
            wbs = _wbs_from_text(text) or str(p.get("wbs_default") or "")
        street = str(g("street") or "").strip() if m.get("street") else ""
        if not street:
            street = extract_street(text)
        out.append({
            "key": f"portal:{name}:{ident}",
            "source": name,
            "title": title[:180],
            "url": url,
            "price": price,
            "size": _num(g("size")),
            "rooms": _num(g("rooms")),
            "district": district[:80],
            "body": body[:MAX_BODY],
            "street": street,
            "developer": p.get("developer") or name,
            "wbs": wbs,
        })
    return out


def _parse_page(name: str, text: str, url: str, p: dict) -> list[dict]:
    kind = p.get("kind") or "html"
    if kind == "html" or kind == "auto" or kind == "pw":
        return _parse_html(name, text, url, p)
    if kind == "json":
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise PortalError(f"{name}: response is not JSON") from exc
    else:
        data = _next_data(text)
        if data is None:
            raise PortalError(f"{name}: no __NEXT_DATA__")
    items = _walk(data, p.get("items") or "") or []
    if not isinstance(items, list):
        return []
    if p.get("map"):
        return _json_ads(name, items, p, url)
    return items
