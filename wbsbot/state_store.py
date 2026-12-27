"""state.json load/save, migration and catalog trimming."""
from __future__ import annotations

import json
import portals
import re
import time

from .dedup import _canon_url, _fp_key
from .geo import _to_ads
from .settings import GEO_KEEP_DAYS, MAX_LISTINGS, MAX_SEEN, STATE_BACKUP_PATH, STATE_KEEP_DAYS, STATE_PATH, log


def _read_state_file(path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("state file is not a JSON object")
    return data


def load_state() -> dict:
    st: dict = {}
    if STATE_PATH.exists():
        try:
            st = _read_state_file(STATE_PATH)
        except (json.JSONDecodeError, OSError, ValueError) as exc:
            log.warning("state.json unreadable (%s), trying backup", exc)
            st = {}
            try:
                if STATE_BACKUP_PATH.exists():
                    st = _read_state_file(STATE_BACKUP_PATH)
                    log.warning("state restored from backup")
            except (json.JSONDecodeError, OSError, ValueError) as exc2:
                log.warning("state backup unreadable (%s), starting empty", exc2)
                st = {}
    st.setdefault("seen", {})
    st.setdefault("subs", [])
    st.setdefault("offset", 0)
    st.setdefault("paused", False)
    st.setdefault("portal_stats", {})
    st.setdefault("portal_toggles", {})
    st.setdefault("portal_urls", {})
    st.setdefault("listings", {})
    st.setdefault("wbs_cache", {})
    st.setdefault("warm_cache", {})
    st.setdefault("outbox", [])
    st.setdefault("ibw_full_ts", 0)
    st.setdefault("geo_cache", {})
    st.setdefault("alerts", {})
    st.setdefault("hidden", {})
    st.setdefault("users", {})
    st.setdefault("hidden_by_user", {})
    st.setdefault("applied_by_user", {})
    st.setdefault("reminded_by_user", {})
    st.setdefault("owner_id", None)
    st.setdefault("last_catalog_count", 0)
    st.setdefault("source_stats", {})
    st.setdefault("day_stats", {})
    st.setdefault("daily_summary_day", "")
    st.setdefault("last_run", 0)
    st.setdefault("next_cycle_at", 0)
    if not isinstance(st["seen"], dict):
        st["seen"] = {}
    if not isinstance(st["listings"], dict):
        st["listings"] = {}
    if not isinstance(st["wbs_cache"], dict):
        st["wbs_cache"] = {}
    if not isinstance(st["warm_cache"], dict):
        st["warm_cache"] = {}
    if not isinstance(st["outbox"], list):
        st["outbox"] = []
    if not isinstance(st["geo_cache"], dict):
        st["geo_cache"] = {}
    if not isinstance(st["alerts"], dict):
        st["alerts"] = {}
    if not isinstance(st["hidden"], dict):
        st["hidden"] = {}
    if not isinstance(st["users"], dict):
        st["users"] = {}
    if not isinstance(st["hidden_by_user"], dict):
        st["hidden_by_user"] = {}
    if not isinstance(st["applied_by_user"], dict):
        st["applied_by_user"] = {}
    if not isinstance(st["reminded_by_user"], dict):
        st["reminded_by_user"] = {}
    if not isinstance(st["source_stats"], dict):
        st["source_stats"] = {}
    if not isinstance(st["day_stats"], dict):
        st["day_stats"] = {}
    if not st.get("owner_id") and isinstance(st.get("subs"), list) and st["subs"]:
        try:
            st["owner_id"] = int(st["subs"][0])
        except (TypeError, ValueError) as exc:
            log.debug("owner_id from first subscriber failed: %s", exc)
    if not st.get("subs_healed"):
        subs = st.get("subs")
        if not isinstance(subs, list):
            subs = []
        known = set()
        for c in subs:
            try:
                known.add(int(c))
            except (TypeError, ValueError) as exc:
                log.debug("skip non-numeric subscriber %r: %s", c, exc)
        restored = 0
        for uid, u in (st.get("users") or {}).items():
            if not isinstance(u, dict) or u.get("unsubscribed"):
                continue
            if not isinstance(u.get("filters"), dict) or not u.get("filters"):
                continue
            try:
                cid = int(uid)
            except (TypeError, ValueError):
                continue
            if cid not in known:
                subs.append(cid)
                known.add(cid)
                restored += 1
        st["subs"] = subs
        st["subs_healed"] = True
        if restored:
            log.info("restored %d subscriber(s) with personal filters", restored)
    normalize_portal_rows(st)
    prune_portal_state(st)
    return st


def normalize_portal_rows(st: dict) -> None:
    """Fix stored rows from portals whose district/WBS parsing changed."""
    rows = st.get("listings") or {}
    if not isinstance(rows, dict):
        return
    pdata = portals.load()
    for row in rows.values():
        if not isinstance(row, dict):
            continue
        src = row.get("source")
        if src == "adler":
            dist = str(row.get("district") or "").strip()
            if not dist or dist == "Berlin" or re.fullmatch(r"\d{5}", dist):
                fixed = portals._district(row.get("body") or "")
                if fixed:
                    row["district"] = fixed
        if src not in pdata:
            continue
        if not row.get("wbs"):
            txt = " ".join(filter(None, [str(row.get("title") or ""),
                                         str(row.get("body") or "")]))
            wbs = portals._wbs_from_text(txt)
            if not wbs:
                wbs = str((pdata.get(src) or {}).get("wbs_default") or "")
            if wbs:
                row["wbs"] = wbs


def prune_portal_state(st: dict) -> None:
    """Forget cached status/URL/seen/listing data of portals switched off."""
    data = portals.load()
    off = {n for n, p in data.items() if not (p or {}).get("enabled")}
    if not off:
        return
    for key in ("portal_stats", "portal_urls", "warm_cache"):
        node = st.get(key)
        if isinstance(node, dict):
            for n in list(node):
                if n in off:
                    node.pop(n, None)
    for key in ("seen", "listings"):
        node = st.get(key)
        if isinstance(node, dict):
            for k in list(node):
                if k.startswith("portal:"):
                    parts = k.split(":", 2)
                    if len(parts) >= 2 and parts[1] in off:
                        node.pop(k, None)


def _row_seen_keys(row) -> set[str]:
    """Keys that a catalog row and its duplicate checks put into seen."""
    out: set[str] = set()
    if not isinstance(row, dict):
        return out
    if row.get("key"):
        out.add(str(row["key"]))
    url = str(row.get("url") or "")
    if url:
        out.add("u:" + _canon_url(url))
    ads = _to_ads([row])
    if ads:
        fp = _fp_key(ads[0])
        if fp:
            out.add(fp)
    return out


def _trim_catalog(st: dict) -> None:
    """Keep the catalog within MAX_LISTINGS: removed rows go first, then the
    oldest ones. Forget seen keys of dropped rows, so a flat that is still on
    its site is checked again and returns to the catalog instead of being
    ignored forever."""
    cat = st.get("listings")
    if not isinstance(cat, dict) or len(cat) <= MAX_LISTINGS:
        return
    def rank(kv):
        row = kv[1] if isinstance(kv[1], dict) else {}
        return (0 if row.get("removed") else 1, int(row.get("ts") or 0))
    keep = dict(sorted(cat.items(), key=rank, reverse=True)[:MAX_LISTINGS])
    dropped = [row for key, row in cat.items() if key not in keep]
    st["listings"] = keep
    seen = st.get("seen")
    if not isinstance(seen, dict):
        return
    used: set[str] = set()
    for row in keep.values():
        used.update(_row_seen_keys(row))
    for row in dropped:
        for key in _row_seen_keys(row):
            if key not in used:
                seen.pop(key, None)


def save_state(st: dict):
    prune_portal_state(st)
    cutoff = int(time.time()) - STATE_KEEP_DAYS * 86400
    seen = {k: v for k, v in list(st["seen"].items()) if int(v) >= cutoff}
    if len(seen) > MAX_SEEN:
        newest = sorted(seen.items(), key=lambda kv: kv[1], reverse=True)[:MAX_SEEN]
        seen = dict(newest)
    st["seen"] = seen
    _trim_catalog(st)
    gc = st.get("geo_cache")
    if isinstance(gc, dict):
        gcut = int(time.time()) - GEO_KEEP_DAYS * 86400
        st["geo_cache"] = {k: v for k, v in gc.items()
                           if int((v or {}).get("ts") or 0) >= gcut}
    try:
        if STATE_PATH.exists():
            old_text = STATE_PATH.read_text(encoding="utf-8")
            json.loads(old_text)
            btmp = STATE_BACKUP_PATH.with_suffix(".json.tmp")
            btmp.write_text(old_text, encoding="utf-8")
            btmp.replace(STATE_BACKUP_PATH)
    except (json.JSONDecodeError, OSError) as exc:
        log.debug("state backup not updated: %s", exc)
    tmp = STATE_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, separators=(",", ":")),
                   encoding="utf-8")
    tmp.replace(STATE_PATH)
