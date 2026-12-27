"""Small pure helpers shared by many modules: text folding, number formatting, priority lookup, dates and count formatting."""
from __future__ import annotations

from datetime import datetime
from datetime import timedelta
import re
import unicodedata

from .settings import BERLIN_TZ


def _fold(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "")
    s = s.encode("ascii", "ignore").decode("ascii")
    return re.sub(r"\s+", " ", s).lower()


def _num_fmt(v: float) -> str:
    return f"{v:g}".replace(".", ",")


def _priority_of(obj, cfg: dict | None) -> bool:
    names = [str(d).strip() for d in (((cfg or {}).get("filters") or {})
                                     .get("priority_districts") or []) if str(d).strip()]
    if not names:
        return False
    if isinstance(obj, dict):
        vals = [obj.get("district"), obj.get("body"), obj.get("title")]
    else:
        vals = [getattr(obj, "district", ""), getattr(obj, "body", ""),
                getattr(obj, "title", "")]
    loc = _fold(" ".join(str(x) for x in vals if x))
    return any(_fold(n) in loc for n in names)


_PRIVATE_SOURCES = {"kleinanzeigen", "immowelt", "ohne_makler",
                    "wggesucht", "immoscout"}


def _is_developer_ad(obj) -> bool:
    """State-owned landlords and their portals (inberlinwohnen, HOWOGE,
    degewo, Gewobag, GESOBAU, WBM, Stadt und Land, Berlinovo)."""
    src = (obj.get("source") if isinstance(obj, dict)
           else getattr(obj, "source", ""))
    return str(src or "") not in _PRIVATE_SOURCES


def _today_berlin() -> str:
    return datetime.now(BERLIN_TZ).strftime("%Y-%m-%d")


def _bump_day(st: dict, key: str, n: int = 1) -> None:
    ds = st.setdefault("day_stats", {})
    cur = ds.setdefault(_today_berlin(), {})
    cur[key] = int(cur.get(key) or 0) + n
    for old in sorted(ds)[:-14]:
        ds.pop(old, None)


def _bump_filter_stat(st: dict, reason: str) -> None:
    if not reason:
        return
    fs = st.setdefault("filter_stats", {})
    counts = fs.setdefault("counts", {})
    counts[reason] = int(counts.get(reason) or 0) + 1


def _fmt_posted(when: int | None, exact: bool = True) -> str:
    if not when:
        return ""
    try:
        dt = datetime.fromtimestamp(int(when), BERLIN_TZ)
    except (TypeError, ValueError, OSError, OverflowError):
        return ""
    today = datetime.now(BERLIN_TZ).date()
    day = dt.date()
    if day == today:
        txt = "сегодня"
    elif day == today - timedelta(days=1):
        txt = "вчера"
    else:
        txt = dt.strftime("%d.%m.%Y")
    if exact:
        txt += f" в {dt.strftime('%H:%M')}"
    return txt


def _fmt_age(sec: int) -> str:
    sec = max(0, int(sec))
    if sec < 60:
        return f"{sec} с"
    if sec < 3600:
        return f"{sec // 60} мин"
    h, m = divmod(sec // 60, 60)
    if h < 24:
        return f"{h} ч {m} мин"
    d, h = divmod(h, 24)
    return f"{d} д {h} ч"


def _real_seen_count(st: dict) -> int:
    return sum(1 for k in st.get("seen") or {}
               if not str(k).startswith(("u:", "fp:")))
