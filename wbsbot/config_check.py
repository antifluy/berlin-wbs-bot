"""Config validation: reset broken values from config.json to defaults.

config.json at runtime comes from the private state repo, where it can be
changed by the bot. A bad value must never stop the bot: sanitize_config()
puts the default back and returns the dotted names of the reset values.
"""
from __future__ import annotations


CONFIG_RANGES = {
    "poll_interval_sec": (15, 3600),
    "radius_km": (0.5, 50),
    "household_size": (1, 10),
    "daily_summary_hour": (-1, 23),
    "apply_remind_hours": (0, 240),
    "filters.min_rent_warm": (0, 5000),
    "filters.max_rent_warm": (0, 10000),
    "filters.min_rooms": (0, 10),
    "filters.max_rooms": (0, 10),
    "filters.min_size_m2": (0, 300),
    "filters.max_size_m2": (0, 500),
    "filters.max_walk_min_to_metro": (0, 120),
    "filters.near_limit_pct": (0, 50),
}


CONFIG_BOOL_KEYS = ("silent_first_run", "filters.require_price",
                    "filters.exclude_wg", "filters.wbs_ok_only")


CONFIG_LIST_KEYS = ("filters.districts", "filters.priority_districts",
                    "filters.exclude_keywords", "filters.require_keywords")


CONFIG_PAIRS = (("filters.min_rent_warm", "filters.max_rent_warm"),
                ("filters.min_rooms", "filters.max_rooms"),
                ("filters.min_size_m2", "filters.max_size_m2"))


WBS_LEVELS = (100, 140, 160, 180, 220)


CHANCE_VALUES = ("any", "no", "low", "medium", "high")


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _path_get(node, dotted: str):
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def _path_set(node: dict, dotted: str, value) -> None:
    parts = dotted.split(".")
    for part in parts[:-1]:
        if not isinstance(node.get(part), dict):
            node[part] = {}
        node = node[part]
    node[parts[-1]] = value


def sanitize_config(cfg: dict, defaults: dict) -> tuple[dict, list[str]]:
    """Reset broken cfg values to defaults. Returns (cfg, bad dotted names)."""
    bad: list[str] = []

    def reset(dotted: str) -> None:
        bad.append(dotted)
        _path_set(cfg, dotted, _path_get(defaults, dotted))

    for dotted, (lo, hi) in CONFIG_RANGES.items():
        value = _path_get(cfg, dotted)
        if not _is_number(value) or not (lo <= value <= hi):
            reset(dotted)
    for dotted in CONFIG_BOOL_KEYS:
        if not isinstance(_path_get(cfg, dotted), bool):
            reset(dotted)
    for dotted in CONFIG_LIST_KEYS:
        value = _path_get(cfg, dotted)
        if not isinstance(value, list) or any(
                isinstance(x, (dict, list)) or x is None for x in value):
            reset(dotted)
        elif any(not isinstance(x, str) for x in value):
            _path_set(cfg, dotted, [str(x) for x in value])
    level = cfg.get("wbs_level")
    if isinstance(level, bool) or level not in WBS_LEVELS:
        reset("wbs_level")
    chance = _path_get(cfg, "filters.min_jobcenter_chance")
    if not isinstance(chance, str) or chance.strip().lower() not in CHANCE_VALUES:
        reset("filters.min_jobcenter_chance")
    else:
        _path_set(cfg, "filters.min_jobcenter_chance", chance.strip().lower())
    for low, high in CONFIG_PAIRS:
        vlow, vhigh = _path_get(cfg, low), _path_get(cfg, high)
        if _is_number(vlow) and _is_number(vhigh) and vlow > vhigh:
            _path_set(cfg, low, _path_get(defaults, low))
            _path_set(cfg, high, _path_get(defaults, high))
            bad.extend([low, high])
    pages = cfg.get("pages")
    if not isinstance(pages, dict):
        reset("pages")
    else:
        for name, value in list(pages.items()):
            if (isinstance(value, bool) or not isinstance(value, int)
                    or not (1 <= value <= 20)):
                pages[name] = int((defaults["pages"] or {}).get(name, 4))
                bad.append(f"pages.{name}")
    sources = cfg.get("sources")
    if not isinstance(sources, dict):
        reset("sources")
    else:
        for name, value in list(sources.items()):
            if not isinstance(value, bool):
                sources[name] = bool(_path_get(defaults, f"sources.{name}"))
                bad.append(f"sources.{name}")
    return cfg, sorted(set(bad))
