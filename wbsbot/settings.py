"""Paths, tunable constants, default config, help text and config.json load/save."""
from __future__ import annotations

from datetime import timezone
from pathlib import Path
from zoneinfo import ZoneInfo
import json
import logging
import os
import sys

from .config_check import sanitize_config as _sanitize_config


ROOT = Path(__file__).resolve().parent.parent


CONFIG_PATH = ROOT / "config.json"


STATE_DIR = Path(os.environ.get("STATE_DIR") or ROOT)


STATE_PATH = STATE_DIR / "state.json"


STATE_BACKUP_PATH = STATE_DIR / "state.backup.json"


try:
    BERLIN_TZ = ZoneInfo("Europe/Berlin")
except Exception:
    BERLIN_TZ = timezone.utc


log = logging.getLogger("flatbot")


MAX_PUSH_PER_RUN = 25


MAX_PRIORITY_PUSH_PER_RUN = 10


RUN_BUDGET_SEC = 420


STATE_KEEP_DAYS = 45


MAX_SEEN = 20000


MAX_LISTINGS = 150


REQUEST_TIMEOUT = 15


LOOP_MAX_SEC = int(os.environ.get("LOOP_MAX_SEC", "19500"))


LOOP_POLL_WAIT = 15


ALERT_COOLDOWN = 6 * 3600


QUALITY_VERSION = 2


GEO_KEEP_DAYS = 180


WBS_KEEP_DAYS = 60


WBS_CACHE_MAX = 3000


STATE_SIZE_WARN_BYTES = 4 * 1024 * 1024


OUTBOX_MAX = 150


OUTBOX_TTL = 3 * 86400


OUTBOX_MAX_TRIES = 20


OUTBOX_DRAIN_MAX = 25


JOB_ALERT_COOLDOWN = 30 * 60


PORTAL_MISS_LIMIT = 2


LOOP_STALL_SEC = 600


SOURCE_MISS_LIMIT = {"inberlinwohnen": 2, "kleinanzeigen": 3, "immowelt": 3,
                     "ohne_makler": 3, "wggesucht": 3, "immoscout": 3}


IBW_FULL_SCAN_PERIOD = 2 * 3600


ALIVE_TIMEOUT = 6.0


ALIVE_PERIOD_PRIO = 20 * 60


ALIVE_CHECK_MAX = 8


ALIVE_GONE_MARKERS = (
    "anzeige ist nicht mehr verfugbar",
    "anzeige wurde geloscht",
    "anzeige nicht gefunden",
    "anzeige ist leider nicht mehr",
    "diese anzeige ist nicht mehr",
    "inserat ist nicht mehr verfugbar",
    "inserat nicht mehr verfugbar",
    "wohnung ist nicht mehr verfugbar",
    "wohnung nicht mehr verfugbar",
    "objekt nicht mehr verfugbar",
    "angebot ist nicht mehr verfugbar",
    "nicht mehr online",
)


DEFAULTS = {
    "bot_token": "",
    "poll_interval_sec": 120,
    "silent_first_run": True,
    "apply_remind_hours": 12,
    "radius_km": 10,
    "household_size": 1,
    "wbs_level": 100,
    "daily_summary_hour": 20,
    "pages": {"inberlinwohnen": 4, "kleinanzeigen": 3, "wggesucht": 1},
    "sources": {"inberlinwohnen": True, "kleinanzeigen": True,
                "wggesucht": False, "immoscout": False,
                "immowelt": True, "ohne_makler": True},
    "filters": {
        "min_rent_warm": 0,
        "max_rent_warm": 650,
        "min_rooms": 1.0,
        "max_rooms": 3.0,
        "min_size_m2": 20,
        "max_size_m2": 50,
        "require_price": True,
        "districts": [],
        "priority_districts": [],
        "near_limit_pct": 10,
        "max_walk_min_to_metro": 0,
        "exclude_wg": True,
        "wbs_ok_only": True,
        "min_jobcenter_chance": "medium",
        "exclude_keywords": ["WG-Zimmer", "Wohngemeinschaft", "Tauschwohnung",
                             "Wohnungsswap", "Wohnungswap", "Wohnungstausch",
                             "Untermiete", "Zwischenmiete", "nur an Frauen",
                             "Seniorenwohnung", "Seniorenresidenz", "Senioren",
                             "ältere Menschen", "WohnAktiv", "Ruhestand",
                             "ab 50", "ab 55", "ab 60", "ab 65",
                             "Studentenwohnheim", "Studierendenwohnheim",
                             "Wohnheim", "Studis", "Azubis", "Studierende",
                             "Studenten", "Auszubildende", "besonderem Wohnbedarf",
                             "möbliertes Zimmer"],
        "require_keywords": [],
    },
}


SETTABLE = {
    "poll_interval_sec": int,
    "silent_first_run": bool,
    "radius_km": float,
    "household_size": int,
    "wbs_level": int,
    "daily_summary_hour": int,
    "apply_remind_hours": int,
    "pages.inberlinwohnen": int,
    "pages.kleinanzeigen": int,
    "pages.wggesucht": int,
    "filters.max_rent_warm": int,
    "filters.min_rent_warm": int,
    "filters.min_rooms": float,
    "filters.max_rooms": float,
    "filters.min_size_m2": float,
    "filters.max_size_m2": float,
    "filters.require_price": bool,
    "filters.exclude_wg": bool,
    "filters.wbs_ok_only": bool,
    "filters.min_jobcenter_chance": str,
    "filters.districts": list,
    "filters.priority_districts": list,
    "filters.max_walk_min_to_metro": int,
    "filters.near_limit_pct": int,
    "filters.exclude_keywords": list,
    "filters.require_keywords": list,
}


HELP = (
    "Команды:\n"
    "/filters — текущие фильтры (у каждого подписчика свои)\n"
    "/set filters.max_rent_warm 650 — поменять значение (только у тебя)\n"
    "/set filters.districts Mitte,Kreuzberg — районы (пусто = весь Берлин)\n"
    "/set filters.exclude_keywords WG-Zimmer,Tauschwohnung\n"
    "/set filters.require_keywords Balkon,Aufzug — обязательные слова (любое из них)\n"
    "/sources — какие источники включены\n"
    "/portals — площадки застройщиков и их статус\n"
    "/portal degewo off — включить/выключить площадку (только владелец)\n"
    "/portal degewo reset — забыть запомненный URL площадки (только владелец)\n"
    "Напоминание: нажми «✅ Откликнулся» под квартирой — напоминать не буду.\n"
    "/now — прогнать проверку сразу\n"
    "/list — список найденных квартир (кнопки «Скрыть», «Откликнулся», «Письмо» и «Ещё»)\n"
    "/list 25 — показать больше квартир из списка\n"
    "/wbs — требования WBS 100 и лимиты Jobcenter\n"
    "/limit — лимиты Jobcenter и текущий порог цены\n"
    "/apply — готовый текст письма и список документов\n"
    "/apply 2 — то же письмо под квартиру №2 из /list\n"
    "/status — что делает бот и статус всех источников\n"
    "/menu — меню: мой поиск и критерии\n"
    "Меню — в синей кнопке «Меню» рядом с полем ввода: «🏠 Мой поиск», «⚙️ Фильтры», «📋 Список квартир», «📝 Письмо», «📊 Статус», «❓ Помощь»\n"
    "⚙️ Фильтры — меню: цена, площадь, комнаты, районы, метро, WBS, слова\n"
    "⭐ Приоритетные районы — кнопки с названиями в «⚙️ Фильтры → ⭐ Приоритетные районы»\n"
    "/set filters.max_walk_min_to_metro 10 — отсев дальше N минут пешком до метро\n"
    "/set filters.priority_districts Mitte,Pankow — приоритетные районы (⭐ и быстрый пинг)\n"
    "/set filters.near_limit_pct 10 — «почти подходит»: до +10% к цене (0 = выкл)\n"
    "/set apply_remind_hours 12 — напоминание об отклике через N часов (0 = выкл)\n"
    "/pause, /resume\n"
    "/stats\n"
    "/admin — админ-панель: подписчики и их Telegram-аккаунты (только владелец)\n"
    "/stop — отписаться"
)


def deep_merge(base: dict, override: dict) -> dict:
    # Copy nested dicts of base too, so sanitizing cfg never mutates DEFAULTS.
    out = {k: (dict(v) if isinstance(v, dict) else v) for k, v in base.items()}
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def sanitize_config(cfg: dict) -> tuple[dict, list[str]]:
    """Reset broken config values to DEFAULTS; rules live in config_check.py."""
    return _sanitize_config(cfg, DEFAULTS)


def load_config() -> dict:
    raw: dict = {}
    if CONFIG_PATH.exists():
        try:
            loaded = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            log.warning("config.json unreadable (%s); using defaults", exc)
            loaded = None
        if isinstance(loaded, dict):
            raw = loaded
        elif loaded is not None:
            log.warning("config.json must be a JSON object; using defaults")
    cfg = deep_merge(DEFAULTS, raw)
    cfg, bad = sanitize_config(cfg)
    if bad:
        log.warning("config.json: bad values reset to defaults: %s",
                    ", ".join(bad))
    env_token = os.environ.get("BOT_TOKEN") or ""
    file_token = cfg.get("bot_token") if isinstance(cfg.get("bot_token"), str) else ""
    cfg["bot_token"] = (env_token or file_token or "").strip()
    if not cfg["bot_token"] or ":" not in cfg["bot_token"]:
        sys.exit("BOT_TOKEN missing: set the Actions secret or put it in config.json")
    return cfg


def save_config(cfg: dict):
    """Write user settings to config.json. The env BOT_TOKEN is never written,
    so /set never stores the token in config.json (the file lives in the
    private state repo at runtime)."""
    out = {k: v for k, v in cfg.items() if k != "bot_token"}
    disk_token = ""
    if CONFIG_PATH.exists():
        try:
            disk_token = str(json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                             .get("bot_token") or "")
        except (json.JSONDecodeError, OSError):
            disk_token = ""
    out["bot_token"] = disk_token
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(CONFIG_PATH)


def set_path(cfg: dict, dotted: str, value):
    parts = dotted.split(".")
    node = cfg
    for p in parts[:-1]:
        node = node.setdefault(p, {})
    node[parts[-1]] = value


def coerce(raw: str, kind):
    if kind is bool:
        return raw.strip().lower() in ("1", "true", "yes", "on", "да", "y")
    if kind is int:
        return int(float(raw.replace(",", ".")))
    if kind is float:
        return float(raw.replace(",", "."))
    if kind is list:
        return [p.strip() for p in raw.split(",") if p.strip()]
    return raw
