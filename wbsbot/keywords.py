"""Include/exclude keyword settings and filter summary lines."""
from __future__ import annotations

import html
import re

from .settings import DEFAULTS
from .ui import CHANCE_UI, DISTRICTS_UI, _num_out
from .users import user_paused
from .util import _fold


DEFAULT_EXCLUDE_KEYWORDS = tuple(DEFAULTS["filters"]["exclude_keywords"])


def _keyword_lists(cfg: dict) -> tuple[list[str], list[str]]:
    f = cfg.get("filters") or {}
    req = [str(k).strip() for k in (f.get("require_keywords") or [])
           if str(k).strip()]
    exc = [str(k).strip() for k in (f.get("exclude_keywords") or [])
           if str(k).strip()]
    return req, exc


def _custom_stop_words(exc: list[str]) -> list[str]:
    defaults = {_fold(w) for w in DEFAULT_EXCLUDE_KEYWORDS}
    return [w for w in exc if _fold(w) not in defaults]


def _parse_keywords(raw: str) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for part in re.split(r"[,;\n]+", raw or ""):
        word = re.sub(r"\s+", " ", part).strip(" .;,")
        if not word or len(word) > 40:
            continue
        fw = _fold(word)
        if not fw or fw in seen:
            continue
        seen.add(fw)
        out.append(word)
        if len(out) >= 20:
            break
    return out


def _save_keywords(ucfg: dict, raw: str, kind: str) -> tuple[list[str], list[str]]:
    """Add words from raw to the user's list. Returns (all words, new words)."""
    key = "require_keywords" if kind == "require" else "exclude_keywords"
    f = ucfg.setdefault("filters", {})
    cur = [str(x).strip() for x in (f.get(key) or []) if str(x).strip()]
    have = {_fold(x) for x in cur}
    new = [w for w in _parse_keywords(raw) if _fold(w) not in have]
    if len(cur) + len(new) > 60:
        new = new[:max(0, 60 - len(cur))]
    res = cur + new
    f[key] = res
    return res, new


def _filter_lines(cfg: dict) -> list[str]:
    f = cfg.get("filters") or {}
    price = f.get("max_rent_warm") or 0
    smin = f.get("min_size_m2") or 0
    smax = f.get("max_size_m2") or 0
    rmin = f.get("min_rooms") or 0
    rmax = f.get("max_rooms") or 0
    if rmin and rmax:
        rooms = (_num_out(rmin) if float(rmin) == float(rmax)
                 else f"{_num_out(rmin)}–{_num_out(rmax)}")
    elif rmax:
        rooms = f"до {_num_out(rmax)}"
    elif rmin:
        rooms = f"от {_num_out(rmin)}"
    else:
        rooms = "любое количество"
    dists = [str(d) for d in (f.get("districts") or []) if str(d).strip()]
    labels = {k: label for k, label in DISTRICTS_UI}
    if dists:
        dist_txt = ", ".join(labels.get(d, d) for d in dists)
    else:
        dist_txt = "весь Берлин"
    prio = [str(d) for d in (f.get("priority_districts") or []) if str(d).strip()]
    prio_txt = ", ".join(labels.get(d, d) for d in prio) if prio else ""
    walk = int(f.get("max_walk_min_to_metro") or 0)
    chance = str(f.get("min_jobcenter_chance") or "any").lower()
    chance_txt = dict(CHANCE_UI).get(chance, chance)
    h = int(cfg.get("household_size") or 1)
    lvl = int(cfg.get("wbs_level") or 100)
    if smin and smax:
        size_txt = f"{_num_out(smin)}–{_num_out(smax)} м²"
    elif smax:
        size_txt = f"до {_num_out(smax)} м²"
    elif smin:
        size_txt = f"от {_num_out(smin)} м²"
    else:
        size_txt = "любая"
    near = int(f.get("near_limit_pct") or 0)
    try:
        remind = int(cfg.get("apply_remind_hours", 12))
    except (TypeError, ValueError):
        remind = 12
    lines = [
        f"💶 Цена: до {price} € тёплыми" if price else "💶 Цена: без ограничения",
        f"📐 Площадь: {size_txt}",
        f"🚪 Комнаты: {rooms}",
        f"🗺 Районы: {html.escape(dist_txt)}",
        ("⭐ Приоритет: " + html.escape(prio_txt) + " (ищутся и другие районы)"
         if prio else "⭐ Приоритет: не выбран (ищутся все районы)"),
        (f"🚇 До метро: до {walk} мин пешком" if walk
         else "🚇 До метро: без ограничения"),
        f"🏛 Шанс Jobcenter: {chance_txt}",
        f"👤 Профиль: {h} чел., WBS {lvl} (квартиры под твой уровень WBS)",
        (f"🔎 Почти подходит: до +{near}% к цене" if near
         else "🔎 Почти подходит: выключено"),
        (f"⏰ Напоминание об отклике: через {remind} ч" if remind > 0
         else "⏰ Напоминание об отклике: выключено"),
    ]
    req, exc = _keyword_lists(cfg)
    custom_stop = _custom_stop_words(exc)
    word_bits = []
    if req:
        word_bits.append("обязательно: " + ", ".join(req[:6])
                         + (" …" if len(req) > 6 else ""))
    if custom_stop:
        word_bits.append("стоп: " + ", ".join(custom_stop[:6])
                         + (" …" if len(custom_stop) > 6 else ""))
    words_txt = (" · ".join(word_bits) if word_bits
                 else "не заданы (только стандартные стоп-слова)")
    lines.append(f"🔤 Слова: {html.escape(words_txt)}")
    return lines


def _search_text(cfg: dict, st: dict, chat_id=None) -> str:
    paused = user_paused(st, chat_id) if chat_id is not None else bool(st.get("paused"))
    lines = [
        "🏠 <b>Мой поиск</b>",
        f"Состояние: {'⏸ пауза' if paused else '▶️ идёт поиск'}",
        "",
    ] + _filter_lines(cfg)
    lines.append("")
    lines.append("Сначала показываются квартиры застройщиков (inberlinwohnen, HOWOGE, degewo и др.), потом частные.")
    lines.append("Нажми «⚙️ Изменить критерии», чтобы выбрать цену, площадь, комнаты, районы и метро.")
    return "\n".join(lines)
