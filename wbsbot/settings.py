"""Paths, tunable constants, config.json loading and saving."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
STATE_DIR = Path(os.environ.get("STATE_DIR") or ROOT)
CONFIG_PATH = Path(os.environ.get("CONFIG_PATH") or ROOT / "config.json")
STATE_PATH = STATE_DIR / "state.json"
STATE_BACKUP_PATH = STATE_DIR / "state.backup.json"

# GitHub Actions: one run lasts up to 6h; the loop stops before that so state
# is committed and the next run starts without a gap.
LOOP_MAX_SEC = int(os.environ.get("LOOP_MAX_SEC") or 5 * 3600 + 25 * 60)
LOOP_POLL_WAIT = 25
LOOP_STALL_SEC = 600

REQUEST_TIMEOUT = 25
RUN_BUDGET_SEC = 170  # one scan cycle stops taking new work after ~3 min

HISTORY_DAYS = 45
MAX_LISTINGS = 5000
MAX_SEEN = 30000
STATE_KEEP_DAYS = 45
GEO_KEEP_DAYS = 180

STATE_SIZE_WARN_BYTES = 4 * 1024 * 1024
STATE_SIZE_COOLDOWN = 24 * 3600

ALERT_COOLDOWN = 6 * 3600
JOB_ALERT_COOLDOWN = 30 * 60
PORTAL_MISS_LIMIT = 2

WBS_CACHE_MAX = 3000
WBS_KEEP_DAYS = 60

SILENCE_WARN_SEC = 3 * 3600

# Generic sources: how many full scans in a row a listing may be missing.
SOURCE_MISS_LIMIT = {
    "kleinanzeigen": 3,
    "immowelt": 3,
    "ohne_makler": 3,
    "wggesucht": 3,
    "immoscout": 3,
}

ALIVE_PERIOD_PRIO = 6 * 3600
ALIVE_PERIOD_OTHER = 24 * 3600
ALIVE_CHECK_MAX = 40
ALIVE_TIMEOUT = 12

BERLIN_TZ = ZoneInfo("Europe/Berlin")

WGG_STREETS = Path(__file__).resolve().parent.parent / "data" / "wgg_streets.json"

log = logging.getLogger("flatbot")

DEFAULTS = {
    "bot_token": "",
    "poll_interval_sec": 120,
    "apply_remind_hours": 12,
    "daily_summary_hour": 20,
    "household_size": 1,
    "wbs_level": 100,
    "night_pause_hours": 6,
    "sources": {
        "wggesucht": True,
        "kleinanzeigen": True,
        "immoscout": False,
        "immowelt": True,
        "ohne_makler": True,
    },
    "filters": {
        "max_rent_warm": 650,
        "min_rent_warm": 0,
        "min_rooms": 1.0,
        "max_rooms": 3.0,
        "min_size_m2": 20.0,
        "max_size_m2": 50.0,
        "require_price": True,
        "districts": [],
        "priority_districts": [],
        "priority_settle_hours": 24,
        "max_walk_min_to_metro": 0,
        "exclude_wg": True,
        "wbs_ok_only": False,
        "min_jobcenter_chance": "medium",
        "exclude_keywords": [],
        "require_keywords": [],
        "near_limit_pct": 0,
    },
}

# Keys accepted by /set: "str", "flag", "int", "float", "json" or a list.
SETTABLE = {
    "poll_interval_sec": "int",
    "apply_remind_hours": "int",
    "daily_summary_hour": "int",
    "night_pause_hours": "int",
    "household_size": "int",
    "wbs_level": "int",
    "sources.wggesucht": "flag",
    "sources.kleinanzeigen": "flag",
    "sources.immoscout": "flag",
    "sources.immowelt": "flag",
    "sources.ohne_makler": "flag",
    "filters.max_rent_warm": "int",
    "filters.min_rent_warm": "int",
    "filters.min_rooms": "float",
    "filters.max_rooms": "float",
    "filters.min_size_m2": "float",
    "filters.max_size_m2": "float",
    "filters.require_price": "flag",
    "filters.exclude_wg": "flag",
    "filters.wbs_ok_only": "flag",
    "filters.districts": "json",
    "filters.priority_districts": "json",
    "filters.priority_settle_hours": "int",
    "filters.max_walk_min_to_metro": "int",
    "filters.min_jobcenter_chance": ["any", "low", "medium", "high"],
    "filters.exclude_keywords": "json",
    "filters.require_keywords": "json",
    "filters.near_limit_pct": "int",
}


def coerce(raw: str, kind):
    raw = raw.strip()
    if isinstance(kind, list):
        val = raw.lower()
        if val not in kind:
            raise ValueError("одно из: " + ", ".join(kind))
        return val
    if kind == "int":
        return int(raw)
    if kind == "float":
        return float(raw.replace(",", "."))
    if kind == "flag":
        val = raw.lower()
        if val in ("1", "true", "yes", "on", "да", "вкл", "y"):
            return True
        if val in ("0", "false", "no", "off", "нет", "выкл", "n"):
            return False
        raise ValueError("true или false")
    if kind == "json":
        return json.loads(raw)
    return raw


def set_path(cfg: dict, key: str, value) -> None:
    parts = key.split(".")
    node = cfg
    for part in parts[:-1]:
        nxt = node.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            node[part] = nxt
        node = nxt
    node[parts[-1]] = value


STR_KEYS = {
    "poll_interval_sec": (60, 3600),
    "apply_remind_hours": (0, 168),
    "daily_summary_hour": (-1, 23),
    "night_pause_hours": (0, 12),
    "household_size": (1, 5),
    "wbs_level": (100, 220),
    "filters.max_rent_warm": (200, 3000),
    "filters.min_rent_warm": (0, 3000),
    "filters.min_rooms": (0.5, 10.0),
    "filters.max_rooms": (0.5, 10.0),
    "filters.min_size_m2": (5.0, 200.0),
    "filters.max_size_m2": (5.0, 200.0),
    "filters.priority_settle_hours": (0, 168),
    "filters.max_walk_min_to_metro": (0, 60),
    "filters.near_limit_pct": (0, 50),
}
WBS_LEVELS = (100, 140, 160, 180, 220)
BOOL_KEYS = {
    "sources.wggesucht", "sources.kleinanzeigen", "sources.immoscout",
    "sources.immowelt", "sources.ohne_makler", "filters.require_price",
    "filters.exclude_wg", "filters.wbs_ok_only",
}
LIST_KEYS = {
    "filters.districts", "filters.priority_districts",
    "filters.exclude_keywords", "filters.require_keywords",
}
STR_LIST_KEYS = {
    "filters.districts", "filters.priority_districts",
    "filters.exclude_keywords", "filters.require_keywords",
}
CHANCE_KEYS = {"filters.min_jobcenter_chance"}


def _bad_value(key: str, value) -> bool:
    if key in BOOL_KEYS:
        return not isinstance(value, bool)
    if key in LIST_KEYS:
        if not isinstance(value, list):
            return True
        if key in STR_LIST_KEYS and any(not isinstance(x, str) for x in value):
            return True
        return False
    if key in CHANCE_KEYS:
        return value not in ("any", "low", "medium", "high")
    if key in STR_KEYS:
        lo, hi = STR_KEYS[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return True
        if isinstance(value, float) and value != value:
            return True
        if not (lo <= value <= hi):
            return True
        if key == "wbs_level":
            return int(value) not in WBS_LEVELS
        return False
    return False


def sanitize_cfg(cfg: dict) -> dict:
    """Fix broken values in config.json: replace them with defaults and log."""
    out = json.loads(json.dumps(DEFAULTS))
    if not isinstance(cfg, dict):
        log.warning("config.json is not an object, using defaults")
        return out
    for key, default in DEFAULTS.items():
        if isinstance(default, dict):
            node = cfg.get(key)
            if not isinstance(node, dict):
                if key in cfg:
                    log.warning("config.json: %s is not an object, using defaults", key)
                continue
            for sub, sub_default in default.items():
                full = f"{key}.{sub}"
                if sub not in node:
                    continue
                val = node[sub]
                if _bad_value(full, val):
                    log.warning("config.json: bad value for %s, using default %r",
                                full, sub_default)
                    continue
                out[key][sub] = val
            for sub, val in node.items():
                if sub not in default:
                    out[key][sub] = val
        else:
            if key not in cfg:
                continue
            val = cfg[key]
            if key in SETTABLE and _bad_value(key, val):
                log.warning("config.json: bad value for %s, using default %r",
                            key, default)
                continue
            if key == "bot_token" and not isinstance(val, str):
                log.warning("config.json: bot_token is not a string, ignored")
                continue
            out[key] = val
    # Ranges that depend on each other.
    f = out["filters"]
    if f["min_rent_warm"] > f["max_rent_warm"]:
        log.warning("config.json: min_rent_warm > max_rent_warm, reset")
        f["min_rent_warm"] = DEFAULTS["filters"]["min_rent_warm"]
    if f["min_rooms"] > f["max_rooms"]:
        log.warning("config.json: min_rooms > max_rooms, reset")
        f["min_rooms"] = DEFAULTS["filters"]["min_rooms"]
    if f["min_size_m2"] > f["max_size_m2"]:
        log.warning("config.json: min_size_m2 > max_size_m2, reset")
        f["min_size_m2"] = DEFAULTS["filters"]["min_size_m2"]
    return out


def load_config() -> dict:
    cfg: dict = {}
    if CONFIG_PATH.exists():
        try:
            cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.warning("config.json unreadable (%s), using defaults", exc)
            cfg = {}
    out = sanitize_cfg(cfg)
    token = str(os.environ.get("BOT_TOKEN") or "").strip()
    if token:
        out["bot_token"] = token
    return out


def save_config(cfg: dict) -> None:
    data = json.loads(json.dumps(cfg))
    data.pop("bot_token", None)
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n",
                   encoding="utf-8")
    tmp.replace(CONFIG_PATH)
