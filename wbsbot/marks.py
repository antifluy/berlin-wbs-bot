"""Per-user hidden/applied marks and mark aliases."""
from __future__ import annotations

from .ads import Ad
from .dedup import _canon_url, _fp_key, _mark_same_row, _url_id_key
from .geo import _to_ads
from .settings import log


MARK_ALIAS_VERSION = 1


def _is_mark_alias(key) -> bool:
    return str(key).startswith("~")


def _flat_alias_keys(ad: Ad) -> list[str]:
    """Flat identities stored next to the listing key in per-user marks,
    so a mark still works when the listing gets a new key or its row is gone."""
    out: list[str] = []
    u = _canon_url(ad.url)
    if u:
        out.append("~u:" + u)
    uid = _url_id_key(ad.url)
    if uid:
        out.append("~id:" + uid)
    fp = _fp_key(ad)
    if fp:
        out.append("~" + fp)
    return out


def _marks_for(st: dict, field: str, chat_id) -> dict:
    node = (st.get(field) or {}).get(str(chat_id))
    return node if isinstance(node, dict) else {}


def _flat_marked(st: dict, chat_id, ad: Ad, field: str) -> bool:
    """True when this user hid or applied to this flat in any form: the same
    listing key, a saved alias, or another copy of the same flat."""
    marks = _marks_for(st, field, chat_id)
    if not marks:
        return False
    if ad.key in marks:
        return True
    if any(a in marks for a in _flat_alias_keys(ad)):
        return True
    rows = st.get("listings")
    if not isinstance(rows, dict):
        return False
    for mk in marks:
        if _is_mark_alias(mk):
            continue
        row = rows.get(mk)
        if isinstance(row, dict) and _mark_same_row(ad, row):
            return True
    return False


def _ad_marked(st: dict, chat_id, ad: Ad) -> bool:
    return (_flat_marked(st, chat_id, ad, "hidden_by_user")
            or _flat_marked(st, chat_id, ad, "applied_by_user"))


def _key_flat_marked(st: dict, chat_id, key: str, field: str) -> bool:
    marks = _marks_for(st, field, chat_id)
    if str(key) in marks:
        return True
    rows = st.get("listings")
    row = rows.get(str(key)) if isinstance(rows, dict) else None
    if not isinstance(row, dict):
        return False
    ads = _to_ads([row])
    return bool(ads) and _flat_marked(st, chat_id, ads[0], field)


def _row_flat_marked(st: dict, chat_id, row: dict, field: str) -> bool:
    if not _marks_for(st, field, chat_id):
        return False
    ads = _to_ads([row])
    return bool(ads) and _flat_marked(st, chat_id, ads[0], field)


def _add_flat_mark(marks: dict, key: str, row: dict | None, now: int) -> None:
    marks[key] = now
    ads = _to_ads([row]) if isinstance(row, dict) else []
    if ads:
        for a in _flat_alias_keys(ads[0]):
            marks.setdefault(a, now)


def _clear_flat_mark(st: dict, marks: dict, key: str, row: dict | None) -> None:
    """Remove the mark of this flat: its key, its aliases, and any mark on
    another copy of the same flat."""
    drop = {key}
    ads = _to_ads([row]) if isinstance(row, dict) else []
    ad = ads[0] if ads else None
    rows = st.get("listings") if isinstance(st.get("listings"), dict) else {}
    if ad:
        for a in _flat_alias_keys(ad):
            if a in marks:
                drop.add(a)
        for mk in list(marks):
            if _is_mark_alias(mk):
                continue
            mrow = rows.get(mk)
            if isinstance(mrow, dict) and _mark_same_row(ad, mrow):
                drop.add(mk)
                mads = _to_ads([mrow])
                if mads:
                    for a in _flat_alias_keys(mads[0]):
                        if a in marks:
                            drop.add(a)
    for d in drop:
        marks.pop(d, None)


def attach_mark_aliases(st: dict) -> int:
    """One-time: add flat aliases to marks made before aliases existed."""
    if int(st.get("mark_aliases") or 0) >= MARK_ALIAS_VERSION:
        return 0
    rows = st.get("listings") if isinstance(st.get("listings"), dict) else {}
    n = 0
    for field in ("hidden_by_user", "applied_by_user"):
        for marks in (st.get(field) or {}).values():
            if not isinstance(marks, dict):
                continue
            for k, ts in list(marks.items()):
                if _is_mark_alias(k):
                    continue
                row = rows.get(k)
                ads = _to_ads([row]) if isinstance(row, dict) else []
                if not ads:
                    continue
                for a in _flat_alias_keys(ads[0]):
                    if a not in marks:
                        marks[a] = ts
                        n += 1
    st["mark_aliases"] = MARK_ALIAS_VERSION
    if n:
        log.info("mark aliases added: %d", n)
    return n
