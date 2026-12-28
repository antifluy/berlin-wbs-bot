"""Text commands: /set, /list, /wbs, /limit, /status."""
from __future__ import annotations

from datetime import datetime
import html
import json
import portals
import time

from .catalog import _send_catalog_page, _user_catalog
from .health import prune_disabled_sources
from .marks import _is_mark_alias
from .settings import BERLIN_TZ, SETTABLE, coerce, save_config, set_path
from .state_store import last_snapshot_ts
from .telegram import send
from .users import (PER_USER_KEYS, is_owner, save_user_value, user_cfg,
                    user_hidden, user_paused)
from .util import _fmt_age, _real_seen_count, _today_berlin
from .wbs import JC_KLIMA, JC_KLIMA_EXTRA, WBS_LIMITS, jc_base, jc_heat, wbs_income_limit


async def cmd_set(http, cfg, chat_id: int, rest: str, st: dict | None = None):
    parts = rest.split(None, 1)
    if len(parts) != 2:
        await send(http, cfg, chat_id, "Формат: /set filters.max_rent_warm 1200")
        return
    key, raw = parts
    kind = SETTABLE.get(key)
    if kind is None:
        await send(http, cfg, chat_id, "Можно: " + ", ".join(sorted(SETTABLE)))
        return
    try:
        value = coerce(raw, kind)
    except Exception as exc:
        await send(http, cfg, chat_id, f"Не понял значение: {exc}")
        return
    if st is not None and key in PER_USER_KEYS:
        # Personal setting: never touch the shared cfg (it may hold other
        # fields of this user, e.g. when /set is called with the global cfg).
        ucfg = user_cfg(st, cfg, chat_id)
        save_user_value(st, chat_id, ucfg, key, value)
        await send(http, ucfg, chat_id,
                   f"{key} = {json.dumps(value, ensure_ascii=False)} (только для тебя)")
        return
    if not is_owner(st or {}, chat_id, cfg):
        await send(http, cfg, chat_id,
                   "Это общая настройка бота — её меняет только владелец.\n"
                   "Личные фильтры меняй кнопкой «⚙️ Фильтры» или /set filters.*")
        return
    set_path(cfg, key, value)
    save_config(cfg)
    await send(http, cfg, chat_id, f"{key} = {json.dumps(value, ensure_ascii=False)}")


async def cmd_list(http, cfg, chat_id: int, st: dict, rest: str):
    try:
        limit = int(rest.strip()) if rest.strip() else 5
    except ValueError:
        limit = 5
    limit = max(1, min(limit, 20))
    prune_disabled_sources(st, cfg)
    if not _user_catalog(st, cfg, chat_id, 1):
        await send(http, cfg, chat_id,
                   "Пока пусто: бот ещё не нашёл квартир под твои фильтры.")
        return
    await _send_catalog_page(http, cfg, st, chat_id, 0, limit)


async def cmd_wbs(http, cfg, chat_id: int):
    h = max(1, int(cfg.get("household_size") or 1))
    level = int(cfg.get("wbs_level") or 100)
    if level not in WBS_LIMITS:
        level = 100
    lines = [f"Твой профиль: {h} чел., WBS {level}.", ""]
    lines.append("WBS (Berlin 2026), доход в год:")
    for lv in (100, 140, 160, 180, 220):
        mark = "  ← твой" if lv == level else ""
        lines.append(f"• WBS {lv}: до {wbs_income_limit(lv, h)} € на {h} чел.{mark}")
    lines.append("WBS 100: +4 100 € за каждого следующего, +500 € за ребёнка.")
    lines.append("")
    lines.append(f"Jobcenter Berlin (AV-Wohnen 2026), {h} чел.:")
    reg = jc_base(h, False) + jc_heat(h)
    soc = jc_base(h, True) + jc_heat(h)
    lines.append(f"• обычная квартира: {jc_base(h, False):.0f} € + отопление {jc_heat(h):.0f} € = {reg:.0f} €")
    lines.append(f"• соцжильё / WBS: {jc_base(h, True):.0f} € + отопление {jc_heat(h):.0f} € = {soc:.0f} €")
    klima = JC_KLIMA.get(min(h, 5), JC_KLIMA[5]) + max(0, h - 5) * JC_KLIMA_EXTRA
    lines.append(f"• климбонус (хороший дом): +{klima:.0f} €; с 07.2026 максимум 1,5× лимита")
    lines.append("Шанс: высокий — до лимита, средний — до лимита соцжилья, низкий — +5%.")
    lines.append("")
    lines.append(f"Бот показывает квартиры с требованием WBS {level} и квартиры без WBS.")
    lines.append("Квартиры с другим уровнем WBS (например, 140 при твоём 100) отклоняются.")
    lines.append("Особые требования (возраст, особый жилой спрос, студенты, WG) — тоже минус.")
    lines.append("Поменять: /set household_size 2")
    await send(http, cfg, chat_id, "<pre>" + html.escape("\n".join(lines)) + "</pre>")


async def cmd_limit(http, cfg, chat_id: int):
    h = max(1, int(cfg.get("household_size") or 1))
    heat = jc_heat(h)
    reg = jc_base(h, False) + heat
    soc = jc_base(h, True) + heat
    soft = max(reg, soc)
    f = cfg.get("filters") or {}
    lines = [
        f"Лимит Jobcenter, Берлин 2026, {h} чел.:",
        f"• обычная квартира: {jc_base(h, False):.0f} € + отопление {heat:.0f} € = {reg:.0f} €",
        f"• соцжильё / WBS: {jc_base(h, True):.0f} € + отопление {heat:.0f} € = {soc:.0f} €",
        f"• высокий шанс: до {reg:.0f} €",
        f"• средний шанс: до {soft:.0f} €",
        f"• низкий шанс: до {soft * 1.05:.0f} € (+5%)",
        f"• фильтр цены сейчас: до {f.get('max_rent_warm', '—')} € тёплыми",
        "",
        "В карточке видно, какой лимит применён и на сколько цена выше.",
    ]
    await send(http, cfg, chat_id, "<pre>" + html.escape("\n".join(lines)) + "</pre>")


async def cmd_status(http, cfg, chat_id: int, st: dict):
    now = int(time.time())
    last = int(st.get("last_run") or 0)
    when = (time.strftime("%d.%m %H:%M UTC", time.gmtime(last))
            if last else "ещё не было")
    ago = _fmt_age(now - last) + " назад" if last else "—"
    active = _user_catalog(st, cfg, chat_id)
    my_hidden = (sum(1 for k in user_hidden(st, chat_id)
                     if not _is_mark_alias(k))
                 + len(st.get("hidden") or {}))
    nxt = int(st.get("next_cycle_at") or 0)
    if nxt and nxt > now:
        eta = _fmt_age(nxt - now)
        local = datetime.fromtimestamp(nxt, BERLIN_TZ).strftime("%H:%M")
        next_txt = f"через {eta} (в {local} по Берлину)"
    elif last and now - last < 600:
        next_txt = "скоро — идёт проверка или она только что закончилась"
    else:
        next_txt = "по расписанию (опрос раз в ~1–2 мин, с приоритетом — чаще)"
    snap = last_snapshot_ts()
    snap_txt = _fmt_age(now - snap) + " назад" if snap else "нет данных"
    lines = [
        f"Цикл: {when} ({ago})",
        f"Следующий прогон: {next_txt}",
        "Новые настройки работают со следующего прогона.",
        f"Берлин сейчас: {datetime.now(BERLIN_TZ).strftime('%d.%m %H:%M')}",
        f"Состояние: {'пауза' if user_paused(st, chat_id) else 'работает'}",
        f"Снимок состояния: {snap_txt}",
        f"Подписчиков: {len(st.get('subs') or [])} · под твои фильтры: {len(active)} · "
        f"всего в базе: {_real_seen_count(st)} · скрыто тобой: {my_hidden}",
    ]
    ob = st.get("outbox")
    if isinstance(ob, list) and ob:
        lines.append(f"Очередь отправки (повтор при сбое): {len(ob)}")
    sources = cfg.get("sources") or {}
    enabled = [n for n, on in sources.items() if on]
    sstats = st.get("source_stats") or {}
    lines.append("")
    lines.append(f"Источники ({len(enabled)} вкл):")
    for n in enabled:
        s = sstats.get(n) or {}
        if s:
            tail = f"{s.get('count', 0)} шт · {s.get('status', '?')}"
            if s.get("error") and s.get("status") != "ok":
                tail += f" · {str(s['error'])[:70]}"
        else:
            tail = "ещё не опрашивался"
        lines.append(f"• {n}: {tail}")
    pen = portals.enabled_names()
    pstats = st.get("portal_stats") or {}
    okp = sum(1 for n in pen
              if (pstats.get(n) or {}).get("status") == "ok")
    lines.append("")
    lines.append(f"Площадки застройщиков: вкл {len(pen)}, ok {okp}")
    for n in pen:
        s = pstats.get(n) or {}
        if s:
            tail = f"{s.get('count', 0)} шт · {s.get('status', '?')}"
            if s.get("error") and s.get("status") != "ok":
                tail += f" · {str(s['error'])[:60]}"
        else:
            tail = "ещё не опрашивался"
        lines.append(f"• {n}: {tail}")
    ds = (st.get("day_stats") or {}).get(_today_berlin()) or {}
    lines.append("")
    lines.append(f"Сегодня: новых {int(ds.get('new') or 0)}")
    lines.append("Дневная сводка: " +
                 (f"в {int(cfg.get('daily_summary_hour', 20))}:00 по Берлину"
                  if int(cfg.get("daily_summary_hour", 20)) >= 0
                  else "выключена"))
    await send(http, cfg, chat_id, "<pre>" + html.escape("\n".join(lines)) + "</pre>")
