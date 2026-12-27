import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from split_code import split

groups = {
 "store": "fcntl log PORTALS_PATH PORTALS_LOCK DEFAULTS BASE_HEADERS SIGNAL SEARCH_HINTS SKIP_HINTS HASH_RE MAX_BODY REQUEST_TIMEOUT AUTODISCOVER_MAX PortalError PortalEmpty Deadline NullDeadline NULL_DL load save get names enabled_names toggle_intent apply_toggles",
 "text": "_sels _pick _fold _euro _WARM_RE _WARM_BEFORE_RE _warm_from_text _html_text _SUFFIX_RE _STANDALONE _WORD _HOUSE _STREET_RE _STREET_NAME_RE extract_street _num _size_rooms _BEZIRK_PLZ BERLIN_PLZ_BEZIRK bezirk_for_plz district_from_plz _has_bezirk _district _wbs_from_text _is_listing_href _card_href _detail_from_tpl _fallback_pairs _extract_cards",
 "page": "_make_key _parse_html _walk _next_data _candidates _json_ads _parse_page",
 "fetch": "_pw_render _render _warmup _apply_detail_prices _fetch_one _quick_count",
 "api": "autodiscover fetch probe probe_all doctor",
}
docs = {
 "store": "portals.json load/save, portal list, toggles and the Deadline helper.",
 "text": "Shared text parsing for portal pages: prices, street, district, WBS and card links.",
 "page": "Portal page parsing: cards, embedded JSON and listing objects.",
 "fetch": "Fetch one portal: render fallback, detail prices, retries and quick count.",
 "api": "Public portal API: autodiscover, fetch, probe, probe_all, doctor.",
}
report, nodes = split("/tmp/portals_orig.py", "portals", groups, docs,
    fixups={"store": [("PORTALS_PATH = Path(__file__).resolve().with_name(\"portals.json\")\n",
                       "PORTALS_PATH = Path(__file__).resolve().parent.parent / \"portals.json\"\n")]})
for m, sz in report.items():
    print(f"{m:8s} {sz:6d} B" + ("  <-- BIG" if sz > 14000 else ""))
