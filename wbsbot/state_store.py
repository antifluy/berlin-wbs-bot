"""state.json load/save, migration and catalog trimming."""
from __future__ import annotations

import json
import portals
import re
import subprocess
import time

from .dedup import _canon_url, _fp_key
from .geo import _to_ads
from .settings import (GEO_KEEP_DAYS, MAX_LISTINGS, MAX_SEEN, ROOT, STATE_BACKUP_PATH,
                       STATE_DIR, STATE_KEEP_DAYS, STATE_PATH, WBS_CACHE_MAX,
                       WBS_KEEP_DAYS, log)
from .state_sanitize import sanitize_state, to_int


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
    st = sanitize_state(st)
    if not st.get("owner_id") and st["subs"]:
        st["owner_id"] = st["subs"][0]
    if not st.get("subs_healed"):
        subs = st["subs"]
        known = set(subs)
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
        st["subs_healed"] = True
        if restored:
            log.info("restored %d subscriber(s) with personal filters", restored)
    normalize_portal_rows(st)
    prune_portal_state(st)
    return st


def state_problems() -> list[str]:
    """Unreadable state.json when even the backup cannot help. A missing file
    is a fresh start and is not a problem."""
    if not STATE_PATH.exists():
        return []
    try:
        _read_state_file(STATE_PATH)
        return []
    except (json.JSONDecodeError, OSError, ValueError) as exc:
        err = exc
    try:
        _read_state_file(STATE_BACKUP_PATH)
        return []
    except (json.JSONDecodeError, OSError, ValueError):
        pass
    return [f"state.json unreadable ({err}) and backup is missing or unreadable"]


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
        return (0 if row.get("removed") else 1, to_int(row.get("ts")))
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


def _trim_wbs_cache(st: dict, now: int) -> None:
    """Drop old WBS cache entries and keep the newest WBS_CACHE_MAX ones."""
    wc = st.get("wbs_cache")
    if not isinstance(wc, dict):
        st["wbs_cache"] = {}
        return
    cutoff = now - WBS_KEEP_DAYS * 86400
    kept = []
    for key, node in wc.items():
        if not isinstance(node, dict):
            continue
        ts = to_int(node.get("ts"))
        if ts >= cutoff:
            kept.append((ts, str(key), node))
    if len(kept) > WBS_CACHE_MAX:
        kept.sort(key=lambda t: t[0], reverse=True)
        kept = kept[:WBS_CACHE_MAX]
    st["wbs_cache"] = {key: node for _, key, node in kept}


def save_state(st: dict):
    prune_portal_state(st)
    now = int(time.time())
    cutoff = now - STATE_KEEP_DAYS * 86400
    seen = {k: v for k, v in list(st["seen"].items()) if to_int(v) >= cutoff}
    if len(seen) > MAX_SEEN:
        newest = sorted(seen.items(), key=lambda kv: to_int(kv[1]),
                        reverse=True)[:MAX_SEEN]
        seen = dict(newest)
    st["seen"] = seen
    _trim_catalog(st)
    _trim_wbs_cache(st, now)
    gc = st.get("geo_cache")
    if isinstance(gc, dict):
        gcut = now - GEO_KEEP_DAYS * 86400
        st["geo_cache"] = {k: v for k, v in gc.items()
                           if isinstance(v, dict)
                           and to_int(v.get("ts")) >= gcut}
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


def last_snapshot_ts() -> int:
    """Unix time of the last state.json commit in the state repo, 0 = unknown."""
    try:
        cwd = STATE_DIR if (STATE_DIR / ".git").exists() else ROOT
        out = subprocess.run(
            ["git", "log", "-1", "--format=%ct", "--", "state.json"],
            cwd=str(cwd), capture_output=True, text=True, timeout=10)
        return int((out.stdout or "").strip() or 0)
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0
