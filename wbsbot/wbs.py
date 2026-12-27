"""WBS rules, Jobcenter limits and chance calculation."""
from __future__ import annotations

import re

from .ads import Ad
from .util import _num_fmt


WBS_LIMITS = {
    100: (12000, 18000, 4100, 500),
    140: (16800, 25200, 5740, 700),
    160: (19200, 28800, 6560, 800),
    180: (21600, 32400, 7380, 900),
    220: (26400, 39600, 9020, 1100),
}


JC_BASE = {1: 449.0, 2: 543.40, 3: 668.80, 4: 752.40, 5: 903.72}


JC_SOCIAL = {1: 494.0, 2: 598.0, 3: 736.0, 4: 828.0, 5: 994.50}


JC_HEAT = {1: 133.0, 2: 172.9, 3: 212.8, 4: 239.4, 5: 271.32}


JC_KLIMA = {1: 24.0, 2: 31.0, 3: 38.0, 4: 43.0, 5: 48.5}


JC_EXTRA = 106.32


JC_SOCIAL_EXTRA = 117.0


JC_HEAT_EXTRA = 31.0


JC_KLIMA_EXTRA = 5.5


CHANCE_LABELS = {"high": "высокий", "medium": "средний", "low": "низкий",
                 "no": "очень низкий", "unknown": "неизвестно"}


CHANCE_RANK = {"no": 0, "low": 1, "medium": 2, "high": 3, "unknown": 2}


_AGE_RE = re.compile(
    r"\bab\s+(?:50|55|60|65)\b|(?:50|55|60|65)\s*Jahre?\b"
    r"|Wohnen im Alter|WohnAktiv|Servicewohnen|betreutes Wohnen|Senioren(?:wohn|residenz|\b)",
    re.I,
)


_WG_RE = re.compile(
    r"(?<![a-zäöüß])wg(?![a-zäöüß])"
    r"|wohngemeinschaft|mitbewohner(?:in)?\b|flatmates?|roommates?"
    r"|\bshared\s+(?:flat|apartment|room)\b|\broom\s+in\b"
    r"|\bzimmer\s+in\s+(?:einer\s+)?(?:wg|wohngemeinschaft)\b"
    r"|wg[-\s]?(?:tauglich|geeignet|fähig|zimmer|wohnen)\b|\bco-?living\b",
    re.I,
)


def is_wg(ad: Ad) -> bool:
    txt = " ".join(filter(None, [ad.title, ad.district, ad.body]))
    return bool(_WG_RE.search(txt or ""))


def wbs_income_limit(level: int, household: int, children: int = 0) -> int:
    base1, base2, per_extra, per_child = WBS_LIMITS.get(level, WBS_LIMITS[100])
    h = max(1, int(household))
    lim = base1 if h == 1 else base2 + per_extra * (h - 2)
    return lim + per_child * max(0, int(children))


def parse_wbs_detail(txt: str) -> tuple[str, bool]:
    """WBS level label ("WBS 160–220") and special-needs flag from free text."""
    if not txt:
        return "", False
    special = bool(re.search(
        r"besonderem\s+wohnbedarf|besondere[nr]?\s+wohnbed(?:arf|ürfnis)",
        txt, re.I))
    vals: set[int] = set()
    for m in re.finditer(r"wbs[^.|]{0,45}", txt, re.I):
        for n in re.findall(r"\b(\d{3})\b", m.group(0)):
            v = int(n)
            if 100 <= v <= 220:
                vals.add(v)
    for m in re.finditer(r"\b(\d{3})\s*%?\s*wbs\b", txt, re.I):
        v = int(m.group(1))
        if 100 <= v <= 220:
            vals.add(v)
    label = ""
    if vals:
        lo, hi = min(vals), max(vals)
        label = f"WBS {lo}" if lo == hi else f"WBS {lo}–{hi}"
    return label, special


def _wbs_label_match(label: str, level: int) -> bool:
    """Chosen WBS level must match the level required by the listing.
    A single level is exact; a range (WBS 100–160) accepts levels inside it."""
    nums = [int(n) for n in re.findall(r"\b(\d{3})\b", label or "")
            if 100 <= int(n) <= 220]
    if not nums:
        return True
    if len(nums) == 1:
        return nums[0] == level
    return min(nums) <= level <= max(nums)


def wbs_fit(ad: Ad, level: int = 100) -> tuple[bool, str]:
    state = (ad.wbs or "").strip().lower()
    label = (ad.wbs_label or "").strip()
    try:
        level = int(level)
    except (TypeError, ValueError):
        level = 100
    if ad.wbs_special:
        return False, "особые требования (возраст / особый жилой спрос) — не подходит"
    if state == "none" and not label:
        return True, "не нужен"
    if label:
        if not _wbs_label_match(label, level):
            return False, f"нужен ({label}) — твой WBS {level} не подходит"
        return True, f"нужен ({label}) — твой WBS {level} подходит"
    if state in ("required", "erforderlich", "ja"):
        return True, f"нужен (уровень не указан) — уточнить у застройщика (твой WBS {level})"
    if state == "unknown":
        return True, "неизвестно (уточнить у застройщика)"
    return True, "не указан"


def jc_base(h: int, social: bool = False) -> float:
    h = max(1, int(h))
    table = JC_SOCIAL if social else JC_BASE
    if h <= 5:
        return table[h]
    extra = JC_SOCIAL_EXTRA if social else JC_EXTRA
    return table[5] + extra * (h - 5)


def jc_heat(h: int) -> float:
    h = max(1, int(h))
    if h <= 5:
        return JC_HEAT[h]
    return JC_HEAT[5] + JC_HEAT_EXTRA * (h - 5)


def jobcenter_chance(ad: Ad, cfg: dict | None = None) -> tuple[str, str]:
    """Estimate whether Jobcenter accepts the warm rent (AV-Wohnen 2026)."""
    cfg = cfg or {}
    h = max(1, int(cfg.get("household_size") or 1))
    if not ad.price:
        return "unknown", ""
    social = (ad.wbs or "").strip().lower() == "required"
    heat = jc_heat(h)
    limit = jc_base(h, social) + heat
    other = jc_base(h, not social) + heat
    soft = max(limit, other)
    warm = float(ad.price)
    if warm <= limit:
        level = "high"
    elif warm <= soft:
        level = "medium"
    elif warm <= soft * 1.05:
        level = "low"
    else:
        level = "no"
    note = f"лимит {round(limit)} €, {h} чел." + (", WBS-жильё" if social else "")
    if warm > limit:
        note += f", выше на {round(warm - limit)} €"
    if ad.size and ad.size > 50 * h:
        if level == "high":
            level = "medium"
        note += f"; площадь {_num_fmt(ad.size)} м² > {50 * h} м²"
    return level, note
