"""Subscriber records, per-user settings, recipients and owner checks."""
from __future__ import annotations

import hashlib
import json
import os

from .ads import Ad
from .filters import matches, near_miss
from .marks import _ad_marked
from .settings import SETTABLE, set_path
from .util import _priority_of


PER_USER_KEYS = {
    k for k in SETTABLE
    if k.startswith("filters.") or k in ("household_size", "wbs_level",
                                         "daily_summary_hour",
                                         "apply_remind_hours")
}


def user_cfg(st: dict, cfg: dict, chat_id) -> dict:
    """Global config with this user's personal overrides on top."""
    users = st.get("users") if isinstance(st, dict) else None
    u = (users or {}).get(str(chat_id)) if chat_id is not None else None
    if not isinstance(u, dict):
        u = {}
    out = dict(cfg)
    for k in ("household_size", "wbs_level", "daily_summary_hour",
              "apply_remind_hours"):
        if k in u:
            out[k] = u[k]
    f = dict(cfg.get("filters") or {})
    uf = u.get("filters")
    if isinstance(uf, dict):
        f.update(uf)
    out["filters"] = f
    return out


def save_user_value(st: dict, chat_id, cfg: dict, key: str, value) -> None:
    """Store a personal setting in state and keep the passed user cfg in sync."""
    users = st.setdefault("users", {})
    u = users.setdefault(str(chat_id), {})
    if key.startswith("filters."):
        f = u.setdefault("filters", {})
        f[key.split(".", 1)[1]] = value
    else:
        u[key] = value
    set_path(cfg, key, value)


def user_paused(st: dict, chat_id) -> bool:
    u = (st.get("users") or {}).get(str(chat_id))
    if isinstance(u, dict) and "paused" in u:
        return bool(u.get("paused"))
    return bool(st.get("paused"))


def set_user_paused(st: dict, chat_id, flag: bool) -> None:
    users = st.setdefault("users", {})
    users.setdefault(str(chat_id), {})["paused"] = bool(flag)


def ensure_subscribed(st: dict, chat_id) -> None:
    """Add a user to subs unless they pressed /stop."""
    try:
        cid = int(chat_id)
    except (TypeError, ValueError):
        return
    u = (st.get("users") or {}).get(str(cid))
    if isinstance(u, dict) and u.get("unsubscribed"):
        return
    subs = st.setdefault("subs", [])
    if cid not in subs:
        subs.append(cid)


def _save_tg_user(st: dict, chat_id, frm: dict | None) -> None:
    """Remember the Telegram account (username and name) of the user."""
    if not isinstance(frm, dict) or not frm:
        return
    try:
        cid = str(int(chat_id))
    except (TypeError, ValueError):
        return
    u = st.setdefault("users", {}).setdefault(cid, {})
    info = {"username": str(frm.get("username") or ""),
            "first_name": str(frm.get("first_name") or ""),
            "last_name": str(frm.get("last_name") or "")}
    if u.get("tg") != info:
        u["tg"] = info


def _anyone_active(st: dict) -> bool:
    subs = list(st.get("subs") or [])
    if not subs:
        return not bool(st.get("paused"))
    return any(not user_paused(st, c) for c in subs)


def user_hidden(st: dict, chat_id) -> dict:
    return _user_key_map(st, "hidden_by_user", chat_id)


def user_applied(st: dict, chat_id) -> dict:
    return _user_key_map(st, "applied_by_user", chat_id)


def user_reminded(st: dict, chat_id) -> dict:
    return _user_key_map(st, "reminded_by_user", chat_id)


def _user_key_map(st: dict, field: str, chat_id) -> dict:
    hb = st.setdefault(field, {})
    node = hb.setdefault(str(chat_id), {})
    if not isinstance(node, dict):
        node = {}
        hb[str(chat_id)] = node
    return node


def is_owner(st: dict, chat_id, cfg: dict | None = None) -> bool:
    if chat_id is None:
        return False
    ids: set[str] = set()
    for env_key in ("OWNER_ID", "OWNER_IDS"):
        for part in str(os.environ.get(env_key) or "").replace(";", ",").split(","):
            if part.strip():
                ids.add(part.strip())
    for key in ("owner_id", "owner_ids"):
        val = (cfg or {}).get(key)
        if isinstance(val, (list, tuple)):
            ids.update(str(x).strip() for x in val if str(x).strip())
        elif val is not None and str(val).strip():
            ids.add(str(val).strip())
    if st.get("owner_id") not in (None, ""):
        ids.add(str(st.get("owner_id")))
    return str(chat_id) in ids


def _users_sig(st: dict) -> str:
    raw = json.dumps({"u": st.get("users") or {},
                      "h": st.get("hidden_by_user") or {},
                      "a": st.get("applied_by_user") or {},
                      "r": st.get("reminded_by_user") or {}},
                     sort_keys=True, ensure_ascii=False)
    return hashlib.sha1(raw.encode()).hexdigest()


def _recipients(st: dict, cfg: dict, ad: Ad, pre: bool = False) -> list:
    """Subscribers whose personal filters match this ad; [None] when there
    are no subscribers yet (listing is still stored in the catalog)."""
    subs = list(st.get("subs") or [])
    if not subs:
        return [None] if matches(ad, cfg.get("filters") or {}, cfg, pre=pre) else []
    out = []
    for cid in subs:
        if user_paused(st, cid) or _ad_marked(st, cid, ad):
            continue
        ucfg = user_cfg(st, cfg, cid)
        if matches(ad, ucfg.get("filters") or {}, ucfg, pre=pre):
            out.append(cid)
    return out


def _near_recipients(st: dict, cfg: dict, ad: Ad,
                     pre: bool = False) -> list[tuple[int, str]]:
    """Subscribers whose personal filters the ad almost matches."""
    subs = list(st.get("subs") or [])
    out: list[tuple[int, str]] = []
    for cid in subs:
        if user_paused(st, cid) or _ad_marked(st, cid, ad):
            continue
        ucfg = user_cfg(st, cfg, cid)
        f = ucfg.get("filters") or {}
        try:
            pct = int(f.get("near_limit_pct") or 0)
        except (TypeError, ValueError):
            pct = 0
        if pct <= 0:
            continue
        if pre:
            if matches(ad, f, ucfg, pre=True):
                continue
        if near_miss(ad, f, ucfg, pct):
            out.append((cid, "" if pre else near_miss(ad, f, ucfg, pct)))
    return out


def _any_priority(st: dict, cfg: dict, ad: Ad) -> bool:
    for cid in list(st.get("subs") or []):
        ucfg = user_cfg(st, cfg, cid)
        if _priority_of(ad, ucfg):
            return True
    return False


def _has_priority_users(st: dict, cfg: dict) -> bool:
    for cid in list(st.get("subs") or []):
        if user_paused(st, cid):
            continue
        ucfg = user_cfg(st, cfg, cid)
        prio = (ucfg.get("filters") or {}).get("priority_districts") or []
        if any(str(d).strip() for d in prio):
            return True
    return False
