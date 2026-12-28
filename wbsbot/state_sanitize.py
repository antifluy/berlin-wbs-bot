"""Make any loaded state.json safe: fill missing keys, fix wrong types.

state.json lives in a private repo and can be edited or half-written by
mistake. load_state() runs every loaded object through sanitize_state(), so
save_state() and the scan cycle never crash on a bad value.
"""
from __future__ import annotations


def to_int(value, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _to_num(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return value
    try:
        f = float(str(value).strip().replace(",", "."))
    except (TypeError, ValueError, OverflowError):
        return None
    if f != f or f in (float("inf"), float("-inf")):
        return None
    return int(f) if f.is_integer() else f


def _ts(value) -> int | None:
    """Positive timestamp or None."""
    if isinstance(value, bool):
        return None
    try:
        ts = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return ts if ts > 0 else None


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _dicts(value) -> dict:
    if not isinstance(value, dict):
        return {}
    return {str(k): v for k, v in value.items() if isinstance(v, dict)}


def _ts_map(value) -> dict:
    if not isinstance(value, dict):
        return {}
    out = {}
    for k, v in value.items():
        ts = _ts(v)
        if ts is not None:
            out[str(k)] = ts
    return out


def _nested_ts_map(value) -> dict:
    if not isinstance(value, dict):
        return {}
    out = {}
    for k, node in value.items():
        if isinstance(node, dict):
            out[str(k)] = _ts_map(node)
    return out


def _int_list(value) -> list[int]:
    if not isinstance(value, list):
        return []
    out = []
    for item in value:
        if isinstance(item, bool):
            continue
        try:
            out.append(int(item))
        except (TypeError, ValueError):
            continue
    return out


def _bool(value, default: bool = False) -> bool:
    return value if isinstance(value, bool) else default


_STR_FIELDS = ("key", "source", "title", "url", "body", "district", "street",
               "developer", "wbs", "wbs_label", "metro_station")


def _row(value) -> dict | None:
    if not isinstance(value, dict):
        return None
    key = value.get("key")
    url = value.get("url")
    if not isinstance(key, str) or not key:
        return None
    if not isinstance(url, str) or not url.startswith("http"):
        return None
    out = dict(value)
    for f in _STR_FIELDS:
        v = out.get(f)
        out[f] = "" if v is None else str(v)
    price = _to_num(out.get("price"))
    out["price"] = int(price) if price is not None else None
    for f in ("size", "rooms"):
        num = _to_num(out.get(f))
        out[f] = float(num) if num is not None else None
    out["ts"] = to_int(out.get("ts"))
    out["added"] = to_int(out.get("added")) or out["ts"]
    out["posted"] = to_int(out.get("posted"))
    out["alive_ts"] = to_int(out.get("alive_ts"))
    out["miss"] = to_int(out.get("miss"))
    out["posted_exact"] = bool(out.get("posted_exact"))
    out["wbs_special"] = bool(out.get("wbs_special"))
    removed = _ts(out.get("removed"))
    if removed:
        out["removed"] = removed
    else:
        out.pop("removed", None)
    return out


def _listings(value) -> dict:
    if not isinstance(value, dict):
        return {}
    out = {}
    for k, row in value.items():
        clean = _row(row)
        if clean is not None:
            out[str(k)] = clean
    return out


def _cache(value) -> dict:
    if not isinstance(value, dict):
        return {}
    out = {}
    for k, node in value.items():
        if not isinstance(node, dict):
            continue
        node = dict(node)
        node["ts"] = to_int(node.get("ts"))
        out[str(k)] = node
    return out


def _geo_cache(value) -> dict:
    out = _cache(value)
    for node in out.values():
        m = _to_num(node.get("min"))
        node["min"] = int(m) if m is not None else None
        node["station"] = str(node.get("station") or "")
        node["district"] = str(node.get("district") or "")
    return out


def _outbox(value) -> list:
    if not isinstance(value, list):
        return []
    out = []
    for item in value:
        if not isinstance(item, dict):
            continue
        text = item.get("text")
        cid = to_int(item.get("cid"))
        if not cid or not isinstance(text, str) or not text:
            continue
        out.append({
            "cid": cid, "text": text, "key": str(item.get("key") or ""),
            "kind": str(item.get("kind") or ""), "prio": _bool(item.get("prio")),
            "ts": to_int(item.get("ts")), "tries": to_int(item.get("tries")),
        })
    return out


def _users(value) -> dict:
    if not isinstance(value, dict):
        return {}
    out = {}
    for uid, u in value.items():
        if not isinstance(u, dict):
            continue
        node = dict(u)
        if "filters" in node and not isinstance(node["filters"], dict):
            node.pop("filters")
        if isinstance(node.get("tg"), dict):
            node["tg"] = {str(k): str(v or "") for k, v in node["tg"].items()}
        out[str(uid)] = node
    return out


def _portal_stats(value) -> dict:
    out = {}
    for name, node in _dicts(value).items():
        node = dict(node)
        node["count"] = to_int(node.get("count"))
        node["ts"] = to_int(node.get("ts"))
        node["status"] = str(node.get("status") or "")
        node["error"] = str(node.get("error") or "")
        node["url"] = str(node.get("url") or "")
        q = _dict(node.get("quality"))
        node["quality"] = ({str(k): to_int(v) for k, v in q.items()}
                           if q else {})
        out[name] = node
    return out


def _source_stats(value) -> dict:
    out = {}
    for name, node in _dicts(value).items():
        node = dict(node)
        node["count"] = to_int(node.get("count"))
        node["ts"] = to_int(node.get("ts"))
        node["status"] = str(node.get("status") or "")
        node["error"] = str(node.get("error") or "")
        out[name] = node
    return out


def sanitize_state(st) -> dict:
    """Fill missing state keys and fix wrong value types in place."""
    if not isinstance(st, dict):
        st = {}
    st["seen"] = _ts_map(st.get("seen"))
    st["subs"] = _int_list(st.get("subs"))
    st["offset"] = to_int(st.get("offset"))
    st["paused"] = _bool(st.get("paused"))
    st["portal_stats"] = _portal_stats(st.get("portal_stats"))
    toggles = _dict(st.get("portal_toggles"))
    st["portal_toggles"] = {str(k): v for k, v in toggles.items()
                            if isinstance(v, bool)}
    urls = _dict(st.get("portal_urls"))
    st["portal_urls"] = {str(k): str(v) for k, v in urls.items()
                         if isinstance(v, str)}
    st["listings"] = _listings(st.get("listings"))
    st["wbs_cache"] = _cache(st.get("wbs_cache"))
    st["warm_cache"] = _dicts(st.get("warm_cache"))
    st["outbox"] = _outbox(st.get("outbox"))
    st["ibw_full_ts"] = to_int(st.get("ibw_full_ts"))
    st["geo_cache"] = _geo_cache(st.get("geo_cache"))
    st["alerts"] = _ts_map(st.get("alerts"))
    hidden = _dict(st.get("hidden"))
    st["hidden"] = {str(k): v for k, v in hidden.items()}
    st["users"] = _users(st.get("users"))
    st["hidden_by_user"] = _nested_ts_map(st.get("hidden_by_user"))
    st["applied_by_user"] = _nested_ts_map(st.get("applied_by_user"))
    st["reminded_by_user"] = _nested_ts_map(st.get("reminded_by_user"))
    owner = st.get("owner_id")
    st["owner_id"] = (to_int(owner, 0) or None) if owner not in (None, "") else None
    st["last_catalog_count"] = to_int(st.get("last_catalog_count"))
    st["source_stats"] = _source_stats(st.get("source_stats"))
    st["day_stats"] = {
        str(day): {str(k): to_int(v) for k, v in node.items()}
        for day, node in _dicts(st.get("day_stats")).items()}
    st["daily_summary_day"] = (st.get("daily_summary_day")
                               if isinstance(st.get("daily_summary_day"), str)
                               else "")
    st["last_run"] = to_int(st.get("last_run"))
    st["heartbeat"] = to_int(st.get("heartbeat"))
    st["next_cycle_at"] = to_int(st.get("next_cycle_at"))
    st["ibw_full_scan"] = _bool(st.get("ibw_full_scan"))
    st["ibw_digest_sent"] = _bool(st.get("ibw_digest_sent"))
    st["subs_healed"] = _bool(st.get("subs_healed"))
    fs = _dict(st.get("filter_stats"))
    counts = _dict(fs.get("counts"))
    st["filter_stats"] = {
        "ts": to_int(fs.get("ts")),
        "counts": {str(k): to_int(v) for k, v in counts.items()},
    }
    ka = _dict(st.get("ka_filter_stats"))
    st["ka_filter_stats"] = {str(k): to_int(v) for k, v in ka.items()}
    st["ka_detail_cache"] = _cache(st.get("ka_detail_cache"))
    st["portal_quality"] = _dict(st.get("portal_quality"))
    return st
