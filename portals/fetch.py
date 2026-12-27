"""Fetch one portal: render fallback, detail prices, retries and quick count."""
from __future__ import annotations

import asyncio
import httpx
import os
import random

from .page import _parse_page
from .store import BASE_HEADERS, Deadline, NULL_DL, PortalEmpty, PortalError, REQUEST_TIMEOUT, log
from .text import _html_text, _warm_from_text, _wbs_from_text


def _pw_render(url: str, p: dict) -> str:
    from playwright.sync_api import sync_playwright
    headers = dict(BASE_HEADERS)
    headers.update(p.get("headers") or {})
    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
        ctx = browser.new_context(
            user_agent=headers["User-Agent"],
            locale="de-DE",
            viewport={"width": 412, "height": 915},
        )
        page = ctx.new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(3500)
        html = page.content()
        browser.close()
        return html


async def _render(url: str, p: dict, dl: Deadline) -> str:
    if os.environ.get("PORTAL_PW", "0") != "1":
        raise PortalError("playwright disabled (set PORTAL_PW=1)")
    if dl.expired():
        raise PortalError("deadline hit before render")
    try:
        import playwright  # noqa: F401
    except ImportError as exc:
        raise PortalError("playwright not installed") from exc
    return await asyncio.to_thread(_pw_render, url, p)


async def _warmup(http, p: dict, dl: Deadline):
    home = p.get("home") or p.get("discover_from") or ""
    if not home:
        return
    try:
        await http.get(home, headers=BASE_HEADERS, timeout=dl.timeout(REQUEST_TIMEOUT),
                       follow_redirects=True)
    except httpx.HTTPError:
        log.info("warmup failed for %s", home)


async def _apply_detail_prices(http, name: str, ads: list[dict], p: dict,
                               dl: Deadline,
                               cache: dict | None = None) -> None:
    """Use the warm rent from each detail page (list APIs often give cold
    rent). If the warm rent cannot be read, the price stays empty.
    For portals with wbs_detail_text also read the WBS requirement from the
    same page (empty string when the page does not state it).
    cache[portal][url] = [cold_price, warm_price, wbs]: the detail page is
    opened again only for a new ad or when the cold price in the list changed."""
    headers = dict(BASE_HEADERS)
    headers.update(p.get("headers") or {})
    headers["Accept"] = ("text/html,application/xhtml+xml,application/xml;q=0.9,"
                         "*/*;q=0.8")
    pcache = None
    if isinstance(cache, dict):
        node = cache.get(name)
        pcache = node if isinstance(node, dict) else {}
        cache[name] = pcache
        current = {str(ad.get("url") or "") for ad in ads}
        for u in list(pcache):
            if u not in current:
                pcache.pop(u, None)
    sem = asyncio.Semaphore(5)
    want_wbs = bool(p.get("wbs_detail_text"))

    async def one(ad: dict) -> None:
        url = str(ad.get("url") or "")
        cold = ad.get("price")
        if pcache is not None and cold is not None:
            hit = pcache.get(url)
            if (isinstance(hit, (list, tuple)) and len(hit) == 3
                    and hit[0] == cold and isinstance(hit[1], int)
                    and hit[1] > 0):
                ad["price"] = hit[1]
                if want_wbs and hit[2]:
                    ad["wbs"] = hit[2]
                return
        warm = None
        wbs = ""
        async with sem:
            for attempt in range(2):
                if dl.expired():
                    break
                try:
                    await asyncio.sleep(0.1)
                    r = await http.get(url, headers=headers,
                                       timeout=dl.timeout(REQUEST_TIMEOUT),
                                       follow_redirects=True)
                    if r.status_code == 200:
                        text = _html_text(r.text)
                        warm = _warm_from_text(text)
                        if want_wbs:
                            wbs = _wbs_from_text(text)
                        if warm is not None:
                            break
                except httpx.HTTPError as exc:
                    log.info("%s detail price net: %s", ad.get("source"),
                             type(exc).__name__)
                await asyncio.sleep(0.8 + attempt)
        ad["price"] = warm
        if want_wbs and wbs:
            ad["wbs"] = wbs
        if pcache is not None and warm is not None and cold is not None:
            pcache[url] = [cold, warm, wbs]

    await asyncio.gather(*(one(ad) for ad in ads))


async def _fetch_one(http, name: str, base_url: str, p: dict,
                     dl=NULL_DL, cache: dict | None = None) -> list[dict]:
    headers = dict(BASE_HEADERS)
    headers["Referer"] = p.get("home") or base_url
    headers.update(p.get("headers") or {})
    if p.get("token_url"):
        turl = str(p["token_url"])
        try:
            tr = await http.get(turl,
                                 headers={**BASE_HEADERS, "Accept": "application/json",
                                          "Referer": p.get("home") or base_url},
                                 timeout=dl.timeout(REQUEST_TIMEOUT),
                                 follow_redirects=True)
        except httpx.HTTPError as exc:
            raise httpx.HTTPError(f"{name}: token {type(exc).__name__}") from exc
        if tr.status_code != 200:
            raise PortalError(f"{name}: token HTTP {tr.status_code}")
        try:
            token = str((tr.json() or {}).get("token") or "")
        except ValueError:
            token = ""
        if not token:
            raise PortalError(f"{name}: empty token")
        if p.get("token_header"):
            headers[str(p["token_header"])] = token
    pages = max(1, int(p.get("pages") or 1))
    out: list[dict] = []
    rendered = False
    for page in range(1, pages + 1):
        if dl.expired():
            raise PortalError(f"{name}: deadline before page {page}")
        if page == 1:
            url = base_url
        else:
            tpl = p.get("page_url") or ""
            if not tpl:
                break
            size = int(p.get("page_size") or 0)
            url = str(tpl).format(page=page,
                                  offset=(page - 1) * size if size else "")
        text = None
        try:
            if (p.get("method") or "GET").upper() == "POST":
                r = await http.post(url, headers=headers,
                                    json=p.get("post_json") or {},
                                    timeout=dl.timeout(REQUEST_TIMEOUT),
                                    follow_redirects=True)
            else:
                r = await http.get(url, headers=headers,
                                   timeout=dl.timeout(REQUEST_TIMEOUT),
                                   follow_redirects=True)
            if r.status_code != 200:
                raise PortalError(f"{name} HTTP {r.status_code} ({url})")
            text = r.text
        except httpx.HTTPError as exc:
            raise httpx.HTTPError(f"{name}: {type(exc).__name__} on {url}") from exc
        ads = _parse_page(name, text, url, p)
        if not ads and (p.get("kind") in ("auto", "pw")) and not rendered:
            rendered = True
            try:
                html = await _render(url, p, dl)
            except PortalError as exc:
                log.info("%s: render skipped (%s)", name, exc)
                html = None
            if html:
                ads = _parse_page(name, html, url, p)
        if page > 1 and not ads:
            break
        out.extend(ads)
        if page < pages:
            await asyncio.sleep(float(p.get("delay") or 1.2) + random.random() * 0.6)
    seen, uniq = set(), []
    for ad in out:
        if not isinstance(ad, dict) or not ad.get("key"):
            continue
        if ad["key"] in seen:
            continue
        seen.add(ad["key"])
        uniq.append(ad)
    if not uniq:
        raise PortalEmpty(f"{name}: 200 OK, zero listings ({base_url})")
    if p.get("detail_price"):
        await _apply_detail_prices(http, name, uniq, p, dl, cache)
    return uniq


async def _quick_count(http, name: str, url: str, p: dict, dl=NULL_DL) -> int:
    try:
        r = await http.get(url, headers=BASE_HEADERS, timeout=dl.timeout(REQUEST_TIMEOUT),
                           follow_redirects=True)
    except httpx.HTTPError:
        return -1
    if r.status_code != 200:
        return -2
    try:
        return len(_parse_page(name, r.text, url, p))
    except Exception:
        return -3
