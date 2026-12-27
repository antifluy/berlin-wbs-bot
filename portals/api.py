"""Public portal API: autodiscover, discover, fetch, probe, probe_all, doctor."""
from __future__ import annotations

from bs4 import BeautifulSoup
from urllib.parse import urljoin
from urllib.parse import urlparse
import asyncio
import httpx
import re

from .fetch import _fetch_one, _quick_count, _warmup
from .page import _candidates
from .store import AUTODISCOVER_MAX, BASE_HEADERS, Deadline, NULL_DL, PortalEmpty, PortalError, REQUEST_TIMEOUT, SEARCH_HINTS, SKIP_HINTS, enabled_names, get, load, log, names, save
from .text import _extract_cards


async def autodiscover(http, name: str, p: dict, dl: Deadline) -> str | None:
    """Crawl the homepage for search-looking links, test each, return the first
    that yields cards. Used when every configured candidate is dead."""
    home = p.get("home") or p.get("discover_from") or ""
    if not home:
        return None
    try:
        r = await http.get(home, headers=BASE_HEADERS, timeout=dl.timeout(REQUEST_TIMEOUT),
                           follow_redirects=True)
    except httpx.HTTPError as exc:
        log.warning("%s autodiscover home failed: %s", name, exc)
        return None
    if r.status_code != 200:
        return None
    soup = BeautifulSoup(r.text, "html.parser")
    host = urlparse(str(r.url)).netloc
    cands, seen = [], set()
    for a in soup.select("a[href]"):
        href = a.get("href") or ""
        txt = a.get_text(" ", strip=True)
        if not href or href.startswith("#"):
            continue
        if not (SEARCH_HINTS.search(href) or SEARCH_HINTS.search(txt)):
            continue
        if SKIP_HINTS.search(href) or SKIP_HINTS.search(txt):
            continue
        url = urljoin(str(r.url), href)
        if urlparse(url).netloc != host or url in seen:
            continue
        seen.add(url)
        cands.append(url)
    log.info("%s autodiscover: %d candidates from %s", name, len(cands), home)
    tested = 0
    for url in cands:
        if dl.expired() or tested >= AUTODISCOVER_MAX:
            break
        tested += 1
        n = await _quick_count(http, name, url, p, dl)
        log.info("%s autodiscover: %s -> %s cards", name, url, n)
        if n > 0:
            return url
        await asyncio.sleep(0.6)
    return None


async def discover(name: str, save_result: bool = True) -> str | None:
    """Find a working listing URL for one portal (autodiscover) and, when
    found, store it as the portal's url in portals.json."""
    p = get(name)
    async with httpx.AsyncClient(follow_redirects=True,
                                 timeout=REQUEST_TIMEOUT) as http:
        found = await autodiscover(http, name, p, NULL_DL)
    print(f"=== {name} :: discover -> {found or 'ничего не нашлось'}")
    if found and save_result:
        data = load()
        if isinstance(data.get(name), dict):
            data[name]["url"] = found
            save(data)
            print(f"  сохранено в portals.json: {name}.url = {found}")
    return found


async def discover_all(save_result: bool = True) -> dict:
    """Run discover for every enabled portal. Errors of one portal do not
    stop the others. Returns {portal: found url or None}."""
    out: dict[str, str | None] = {}
    for name in enabled_names():
        try:
            out[name] = await discover(name, save_result=save_result)
        except Exception as exc:
            print(f"=== {name} :: ERROR {exc}")
            out[name] = None
    return out


async def fetch(http, name: str, p: dict | None = None,
                cached_url: str | None = None,
                dl=NULL_DL, cache: dict | None = None) -> tuple[list[dict], str]:
    p = p or get(name)
    cands = _candidates(p, cached_url)
    if not cands and not (p.get("home") or p.get("discover_from")):
        raise PortalError(f"{name}: no url and no home in portals.json")
    errors: list[str] = []
    empty_hit = False
    retries = max(1, int(p.get("retries") or 2))
    await _warmup(http, p, dl)
    for base_url in cands:
        if dl.expired():
            errors.append("deadline hit")
            break
        for attempt in range(retries):
            try:
                ads = await _fetch_one(http, name, base_url, p, dl, cache)
                return ads, base_url
            except PortalEmpty as exc:
                empty_hit = True
                errors.append(str(exc))
                break
            except httpx.HTTPError as exc:
                errors.append(f"{base_url}: {type(exc).__name__}")
            except PortalError as exc:
                msg = str(exc)
                errors.append(msg)
                if re.search(r"HTTP 5\d\d", msg):
                    await asyncio.sleep(1.0 + attempt * 1.5)
                    continue
                break
            await asyncio.sleep(1.0 + attempt * 1.5)
    if not dl.expired():
        found = await autodiscover(http, name, p, dl)
        if found:
            try:
                ads = await _fetch_one(http, name, found, p, dl, cache)
                return ads, found
            except (PortalError, PortalEmpty, httpx.HTTPError) as exc:
                errors.append(f"autodiscover {found}: {exc}")
    detail = " | ".join(errors[:5])
    if empty_hit:
        raise PortalEmpty(f"{name}: all candidates empty: {detail}")
    raise PortalError(f"{name}: all candidates failed: {detail}")


async def probe(name: str, show: int = 2):
    p = get(name)
    print(f"=== {name} :: kind={p.get('kind')} home={p.get('home')}")
    if not _candidates(p):
        print("  нет ни url, ни url_candidates")
        return
    headers = dict(BASE_HEADERS)
    headers.update(p.get("headers") or {})
    async with httpx.AsyncClient(follow_redirects=True, timeout=REQUEST_TIMEOUT) as http:
        r = None
        for cand in _candidates(p):
            try:
                r = await http.get(cand, headers=headers, follow_redirects=True)
            except httpx.HTTPError as exc:
                print(f"  {cand} -> HTTPError {type(exc).__name__}")
                continue
            print(f"  {cand} -> HTTP {r.status_code} final={r.url}")
            if r.status_code == 200:
                break
        if r is None or r.status_code != 200:
            print("  ни один кандидат не отдал 200 — пробую autodiscover")
            found = await autodiscover(http, name, p, NULL_DL)
            print("  autodiscover:", found or "ничего не нашлось")
            return
    soup = BeautifulSoup(r.text, "html.parser")
    pairs = _extract_cards(soup, p)
    print(f"  карточек: {len(pairs)}   ссылок: {len({h for _, h in pairs})}")
    for _, href in pairs[:20]:
        print("    " + href[:140])
    for card, href in pairs[:show]:
        print(f"  --- {href}")
        print("  " + card.get_text(" ", strip=True)[:400])


async def probe_all():
    for name in names():
        try:
            await probe(name, show=0)
        except Exception as exc:
            print(f"=== {name} :: ERROR {exc}")
        print()


async def doctor():
    """One screen per portal: candidates, statuses, autodiscover result."""
    async with httpx.AsyncClient(follow_redirects=True, timeout=REQUEST_TIMEOUT) as http:
        for name in names():
            p = get(name)
            if not p.get("enabled"):
                print(f"--- {name} (выкл)")
                continue
            print(f"--- {name} kind={p.get('kind')}")
            for cand in _candidates(p):
                n = await _quick_count(http, name, cand, p, NULL_DL)
                print(f"    {cand} -> {n}")
            found = await autodiscover(http, name, p, NULL_DL)
            print(f"    autodiscover -> {found or 'нет'}")
