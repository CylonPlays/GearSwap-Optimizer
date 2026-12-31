#!/usr/bin/env python3
"""
build_augment_tables.py — Build / expand augment_tables.json from bg-wiki source pages.

This script parses rendered bg-wiki.com HTML pages and produces the path-augment
database consumed by ``path_augment_db.py`` (which resolves Path A/B/C/D stats for
items whose augments are rank-scaled rather than plain text).

Families built
--------------
- Divergence weapons  (Dynamis - Divergence; 3 tiers, paths A/B/C)   -> divergence_weapon
- JSE iL119 weapons   (Oboro "Rank 15 Augment" table; path A)        -> jse_weapon
- Unity accessories   (+1 accessories; per-rank tables / max)        -> unity_accessory
- Odyssey rewards     (Coiste Bodhar; per-rank table, path A)        -> odyssey_weapon

Only items in the build set are written; every other existing entry in
augment_tables.json is preserved untouched.

Conventions
-----------
- Stats are stored exactly as displayed in-game (UNSCALED). ``path_augment_db``
  scales percentage stats by x100 at load time for members of BASIS_POINT_STATS.
- Items that have a per-rank wiki table are parsed exactly (values are stepwise,
  never linear).  Items that only have a max-rank summary use
  ``ceil(rank * max / maxrank)`` interpolation (matching the existing DB).
- Stat names are chosen so ``path_augment_db._convert_to_stats`` either maps them
  onto a real ``models.Stats`` field or deliberately routes them to
  ``special_effects`` (pet/wyvern stats, Phantom Roll, resistances, etc.).

Usage
-----
    python augment_data/build_augment_tables.py            # build (uses cache, fetches missing)
    python augment_data/build_augment_tables.py --refresh  # re-fetch all source pages
    python augment_data/build_augment_tables.py --dry-run  # parse + report, do not write

Source pages are cached under ``augment_data/wiki_cache/`` (git-ignored).
Data source: bg-wiki.com (see source_url fields); Windower item data (BSD-3).
"""

import argparse
import html as html_mod
import json
import math
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent          # augment_data/
REPO_DIR = SCRIPT_DIR.parent                           # repo root
CACHE_DIR = Path(os.environ.get("AUGMENT_WIKI_CACHE", SCRIPT_DIR / "wiki_cache"))
DB_PATH = SCRIPT_DIR / "augment_tables.json"

UA = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
}

# ----------------------------------------------------------------------------
# Fetch + HTML helpers
# ----------------------------------------------------------------------------

def fetch(title: str, refresh: bool = False) -> str:
    """Fetch a bg-wiki page (rendered HTML), caching it on disk.

    The rendered /ffxi/<Title> page is used because ``action=raw`` returns 403
    and ``/w/api.php`` returns 404 for this wiki.
    """
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    fp = CACHE_DIR / (title.replace("/", "_").replace(" ", "_") + ".html")
    if fp.exists() and not refresh:
        return fp.read_text(encoding="utf-8")
    url = f"https://www.bg-wiki.com/ffxi/{urllib.parse.quote(title)}"
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=60) as r:
        body = r.read().decode("utf-8", "replace")
    fp.write_text(body, encoding="utf-8")
    time.sleep(0.4)  # be polite to the wiki
    return body


def strip(seg: str) -> str:
    """HTML fragment -> single-spaced plain text (entities decoded)."""
    seg = re.sub(r"<[^>]+>", " ", seg)
    seg = html_mod.unescape(seg)
    return re.sub(r"\s+", " ", seg).strip()


def table_segment(html: str, start: int) -> str:
    """Return the HTML of the <table> enclosing ``start``, accounting for nesting."""
    tstart = html.rfind("<table", 0, start)
    depth = 0
    for m in re.finditer(r"<table[^>]*>|</table>", html[tstart:tstart + 80000]):
        depth += 1 if m.group(0).startswith("<table") else -1
        if depth == 0:
            return html[tstart:tstart + m.end()]
    return html[tstart:tstart + 80000]


def rows_of(seg: str):
    """Yield list-of-cell-text for each <tr> in a table segment."""
    out = []
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", seg, re.S):
        cells = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S)
        out.append([strip(c) for c in cells])
    return out


# ----------------------------------------------------------------------------
# Augment-text -> stats parser
# ----------------------------------------------------------------------------
# Ordered list of (regex, handler).  Patterns are applied in order and each
# pattern's matches are blanked out before the next one runs, so specific
# phrases must precede the generic ones they contain (e.g. "Magic Accuracy"
# before "Accuracy", "Wyvern: HP" before "HP").
#
# handler is either:
#   - a str  : stat name; value taken from group(1)
#   - a tuple: (list_group, value_group) compound stat expanded across names
#   - a call : fn(match) -> dict of stats (for specials / irregular forms)

def _canon_primary(tok: str) -> str:
    t = tok.strip().upper()
    return {"STR": "STR", "DEX": "DEX", "VIT": "VIT", "AGI": "AGI",
            "INT": "INT", "MND": "MND", "CHR": "CHR", "HP": "HP", "MP": "MP",
            "ACCURACY": "accuracy", "ATTACK": "attack",
            "MAGIC ACCURACY": "magic_accuracy", "MAGIC ATTACK": "magic_attack",
            "MAGIC DAMAGE": "magic_damage", "RANGED ACCURACY": "ranged_accuracy",
            "RANGED ATTACK": "ranged_attack", "DEFENSE": "defense",
            "EVASION": "evasion", "MAGIC EVASION": "magic_evasion"}.get(t, t.lower())


def _compound_handler(names_map=None):
    """handler for (list_group=1, value_group=2): expand 'X/Y +N' to each stat."""
    def h(m):
        val = int(m.group(2))
        out = {}
        for part in re.split(r"\s*(?:/|&)\s*", m.group(1)):
            part = part.strip()
            if not part:
                continue
            key = (names_map or {}).get(part.upper(), _canon_primary(part))
            out[key] = out.get(key, 0) + val
        return out
    return h


def _pet_primary_handler(m):
    # Pet: <PRIMARY> +N  -> pet_<stat>  (lowercase; routed to special_effects)
    return {f"pet_{m.group(1).lower()}": int(m.group(2))}


def _primary_handler(m):
    # keep UPPERCASE: models.Stats uses STR/DEX/VIT/AGI/INT/MND/CHR/HP/MP
    return {m.group(1): int(m.group(2))}


# --- special-effect patterns (run BEFORE stat patterns so their inner words
# --- such as "HP"/"MP" inside a Phantom Roll clause are not mis-parsed) -----
SPECIAL_PATTERNS = [
    # "Phantom Roll" effect duration +45 / "Phantom Roll XI": Recover HP & MP +12% / "Phantom Roll"+7
    (re.compile(r'"Phantom Roll(?:\s+[A-Z0-9]+)?"[^+]*\+?\d+%?'), "phantom"),
    # "Resist Sleep" +15  (resist stats are not modeled by the optimizer)
    (re.compile(r'Resist\s+([A-Za-z]+(?:\s+[A-Za-z]+)*)\s*"?\s*\+?\s*([+-]?\d+)'), "resist"),
    # Hidden Effect: ... (kept verbatim; inner Pet:/Wyvern: stats still parse)
    (re.compile(r"Hidden Effect:\s*"), "hidden_label"),
]


# --- stat pattern table (order matters: specific before generic) -----------
PATTERNS = [
    # Divergence path A/B tier-wide stats
    (re.compile(r"Chance of double damage\s*\+?\s*([+-]?\d+)\s*%"), "chance_double_damage"),
    (re.compile(r'Chance of follow-up attack\s*\+?\s*([+-]?\d+)\s*%'), "fua"),

    # Wyvern / pet stats (before generic HP / Accuracy / Attack / Damage Taken)
    (re.compile(r"Wyvern:\s*HP\s*\+?\s*([+-]?\d+)"), "pet_hp"),
    (re.compile(r"Wyvern:\s*Damage Taken\s*([+-]?\d+)\s*%"), "pet_damage_taken"),
    (re.compile(r"Pet:\s*Accuracy\s*\+?\s*([+-]?\d+)"), "pet_accuracy"),
    (re.compile(r"Pet:\s*Magic Accuracy\s*\+?\s*([+-]?\d+)"), "pet_magic_accuracy"),
    (re.compile(r"Pet:\s*Ranged Accuracy\s*\+?\s*([+-]?\d+)"), "pet_ranged_accuracy"),
    (re.compile(r"Pet:\s*Ranged Attack\s*\+?\s*([+-]?\d+)"), "pet_ranged_attack"),
    (re.compile(r"Pet:\s*Attack\s*\+?\s*([+-]?\d+)"), "pet_attack"),
    (re.compile(r"Pet:\s*Double Attack\s*\+?\s*([+-]?\d+)\s*%"), "pet_double_attack"),
    (re.compile(r"Pet:\s*Haste\s*\+?\s*([+-]?\d+)\s*%"), "pet_haste"),
    (re.compile(r"Pet:\s*(STR|DEX|VIT|AGI|INT|MND|CHR|MP)\s*\+?\s*([+-]?\d+)"),
     _pet_primary_handler),

    # Multi-attack (before generic Attack) / crit / cast
    (re.compile(r"Double Attack\s*\+?\s*([+-]?\d+)\s*%"), "double_attack"),
    (re.compile(r"Triple Attack\s*\+?\s*([+-]?\d+)\s*%"), "triple_attack"),
    (re.compile(r"Critical Hit Rate\s*\+?\s*([+-]?\d+)\s*%"), "crit_rate"),
    (re.compile(r"Crit(?:ical)?\.?\s*Hit Rate\s*\+?\s*([+-]?\d+)\s*%"), "crit_rate"),
    (re.compile(r'"?Fast Cast"?\s*\+?\s*([+-]?\d+)\s*%'), "fast_cast"),

    # Accuracy / Attack / Magic attack (specific before generic)
    (re.compile(r"Magic Accuracy\s*\+?\s*([+-]?\d+)"), "magic_accuracy"),
    (re.compile(r"Ranged Accuracy\s*\+?\s*([+-]?\d+)"), "ranged_accuracy"),
    (re.compile(r'Magic Attack Bonus\s*\+?\s*([+-]?\d+)'), "magic_attack"),
    (re.compile(r'"?Mag\.Atk\.Bns\.?"?\s*\+?\s*([+-]?\d+)'), "magic_attack"),
    (re.compile(r"Ranged Attack\s*\+?\s*([+-]?\d+)"), "ranged_attack"),
    (re.compile(r"(?<![A-Za-z])Accuracy\s*\+?\s*([+-]?\d+)"), "accuracy"),
    (re.compile(r"(?<![A-Za-z])Attack\s*\+?\s*([+-]?\d+)"), "attack"),

    # Damage family
    (re.compile(r"Magic Damage\s*\+?\s*([+-]?\d+)"), "magic_damage"),
    (re.compile(r"Damage Taken\s*([+-]?\d+)\s*%"), "damage_taken"),
    (re.compile(r"Weapon Skill Damage\s*\+?\s*([+-]?\d+)\s*%"), "ws_damage"),
    (re.compile(r"Skillchain (?:dmg\.?|damage|Bonus)\s*\+?\s*([+-]?\d+)\s*%"), "skillchain_bonus"),
    (re.compile(r"Magic Burst Damage II\s*\+?\s*([+-]?\d+)\s*%"), "magic_burst_damage_ii"),
    (re.compile(r'Magic [Bb]urst (?:dmg\.?|damage|Bonus)\s*\+?\s*([+-]?\d+)'), "magic_burst_bonus"),
    (re.compile(r'"?DMG:?"?\s*:?\s*\+?\s*([+-]?\d+)'), "damage"),

    # TP / subtle blow
    (re.compile(r'"?Store TP"?\s*\+?\s*([+-]?\d+)'), "store_tp"),
    (re.compile(r'"?Subtle Blow II"?\s*\+?\s*([+-]?\d+)'), "subtle_blow_ii"),
    (re.compile(r'"?Subtle Blow"?\s*\+?\s*([+-]?\d+)'), "subtle_blow"),

    # Healing / regen potency
    (re.compile(r'"?Cure"?\s*potency\s*\+?\s*([+-]?\d+)\s*%'), "cure_potency"),
    (re.compile(r'Cure received\s*\+?\s*([+-]?\d+)\s*%'), "cure_potency_ii"),
    (re.compile(r'"?Regen"?\s*potency\s*\+?\s*([+-]?\d+)'), "regen_potency"),
    (re.compile(r'"?Regen"?\s*effect dur(?:ation)?\.?\s*\+?\s*([+-]?\d+)'), "regen_effect_duration"),

    # Defense / evasion / ranged utility
    (re.compile(r"Magic Evasion\s*\+?\s*([+-]?\d+)"), "magic_evasion"),
    (re.compile(r"(?<![A-Za-z])Evasion\s*\+?\s*([+-]?\d+)"), "evasion"),
    (re.compile(r"(?<![A-Za-z])(?:Defense|DEF)\s*[+:]?\s*([+-]?\d+)"), "defense"),
    (re.compile(r'"?Snapshot"?\s*\+?\s*([+-]?\d+)'), "snapshot"),
    (re.compile(r'(?<![A-Za-z])"?Counter"?\s*\+?\s*([+-]?\d+)'), "counter"),
    # Plain "Haste +N%" on gear IS gear haste (item_database maps it the same
    # way); negative lookbehinds avoid "Magic Haste"/"Gear Haste".  "Pet: Haste"
    # is captured earlier by the pet patterns.
    (re.compile(r'(?<!Magic\s)(?<!Magic)(?<!Gear\s)(?<!Gear)"?Haste"?\s*:?\s*\+?\s*([+-]?\d+)\s*%?'),
     "gear_haste"),

    # Compound stats (before primary stats)
    (re.compile(r"Accuracy\s*&\s*Magic Accuracy\s*\+?\s*([+-]?\d+)"),
     _compound_handler({"ACCURACY": "accuracy", "MAGIC ACCURACY": "magic_accuracy"})),
    (re.compile(r"\b([A-Z]{2,}(?:\s*/\s*[A-Z]{2,})+)\s*\+?\s*([+-]?\d+)"),
     _compound_handler()),

    # Primary stats (UPPERCASE preserved; tolerate "STR:+1" colon format)
    (re.compile(r"\b(STR|DEX|VIT|AGI|INT|MND|CHR|HP|MP)\s*:?\s*\+?\s*([+-]?\d+)"),
     _primary_handler),
]


def _phrase_to_stat(phrase):
    """Turn an unmappable effect phrase into (snake_case_key, int_value).

    The loader routes unknown stat names to ``special_effects`` as
    "key: value", so this preserves effects like Phantom Roll / resistances
    while keeping every stat value an integer (matching the existing DB).
    """
    m = re.search(r"([+-]?\d+)\s*%?\s*$", phrase)
    val = int(m.group(1)) if m else 1
    words = re.findall(r"[A-Za-z]+", phrase)
    key = "_".join(w.lower() for w in words[:5]) or "special"
    return key, val


def parse_augment_text(text: str):
    """Parse an augment-text string into (stats_dict, special_list).

    stats_dict values are UNSCALED in-game numbers.  Effects the optimizer does
    not model (Phantom Roll, resistances, etc.) are stored under descriptive
    snake_case keys so the loader degrades them into ``special_effects`` and the
    tier still resolves.  special_list holds the original phrases (for logs).
    """
    text = html_mod.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    # strip leading "Rank: N" and slot markers / empty-slot dashes
    text = re.sub(r"^Rank:\s*\d+\s*", "", text)
    text = re.sub(r"\[\d+\]", " ", text)
    text = re.sub(r"-{3,}", " ", text)

    stats = {}
    specials = []
    used_keys = set()

    def _unique(base):
        k, i = base, 2
        while k in used_keys or k in stats:
            k = f"{base}_{i}"
            i += 1
        used_keys.add(k)
        return k

    # 1) special-effect phrases first (blank them so their words don't parse,
    #    then re-add as numeric special-stats so the tier stays non-empty)
    for pat, kind in SPECIAL_PATTERNS:
        for m in pat.finditer(text):
            raw = re.sub(r"\s+", " ", m.group(0)).strip(" ;,")
            if kind == "phantom":
                specials.append(raw)
                key, val = _phrase_to_stat(raw)
                stats[_unique(key)] = val
            elif kind == "resist":
                name = re.sub(r"[^a-z0-9]+", "_", m.group(1).lower()).strip("_")
                specials.append(f"Resist {m.group(1).strip()} +{m.group(2)}")
                stats[_unique(f"resist_{name}")] = int(m.group(2))
            # 'hidden_label' is just removed (inner Pet:/Wyvern: stats parse below)
        text = pat.sub(" ", text)

    # 2) stat patterns
    for pat, handler in PATTERNS:
        matches = list(pat.finditer(text))
        if not matches:
            continue
        for m in matches:
            if callable(handler):
                for k, v in handler(m).items():
                    stats[k] = stats.get(k, 0) + v
            else:
                val = int(m.group(1))
                stats[handler] = stats.get(handler, 0) + val
        text = pat.sub(" ", text)

    # 3) generic leftover capture: unmodeled effect phrases (job-ability recasts,
    #    niche augments like "Afflatus Misery stored +150%") degrade to
    #    "effect_*" special stats so the tier still resolves and the information
    #    is preserved in special_effects.  The effect_ prefix guarantees they can
    #    never collide with a real models.Stats field (and thus never be applied
    #    with wrong semantics).
    for m in re.finditer(r'([A-Za-z][A-Za-z ."\']*)\s*([+-]?\d+)\s*%?', text):
        words = [w for w in re.split(r'[\s"\']+', m.group(1))
                 if w and w.lower() not in ('and', 'for', 'each', 'of', 'the', 'a', 'to', 'when')]
        if not words:
            continue
        key = 'effect_' + re.sub(r'[^a-z0-9]+', '_', ' '.join(words).lower()).strip('_')
        stats[_unique(key[:50])] = int(m.group(2))

    return stats, specials


def clean_description(aug_text: str) -> str:
    """Normalize a rank's augment text for the tier 'description' field."""
    t = html_mod.unescape(aug_text)
    t = re.sub(r"^Rank:\s*\d+\s*", "", t)
    t = re.sub(r"\[\d+\]", " ", t)
    t = re.sub(r"-{3,}", " ", t)
    t = re.sub(r"\s+", " ", t).strip(" ;,")
    return t


# ----------------------------------------------------------------------------
# Per-rank wiki table parser
# ----------------------------------------------------------------------------

def parse_per_rank_table(html: str):
    """Parse an item page's 'Augment Path X' / 'Rank: N' table.

    Returns {path_letter: {rank: (stats, special_list, description)}}.
    """
    i = html.find("Augment Path")
    if i < 0:
        return {}
    seg = table_segment(html, i)
    # Detect the path letter from the text right at the "Augment Path" label
    # (seg[:160] may not reach it because the enclosing <table> tag is long).
    header = strip(html[i:i + 80])
    m = re.search(r"Augment Path\s*([A-D])", header)
    path = m.group(1) if m else "A"

    text = strip(seg)
    result = {}
    for blk in re.split(r"(?=Rank:\s*\d+)", text):
        blk = blk.strip()
        rm = re.match(r"Rank:\s*(\d+)\s*(.*)", blk)
        if not rm:
            continue
        rank = int(rm.group(1))
        aug = rm.group(2)
        stats, specials = parse_augment_text(aug)
        result.setdefault(path, {})[rank] = (stats, specials, clean_description(aug))
    return result


# ----------------------------------------------------------------------------
# Interpolation
# ----------------------------------------------------------------------------

def interpolate_tiers(max_stats, max_rank):
    """Generate {rank: (stats, specials, description, interpolated)} for 1..max_rank.

    Uses ceil(rank * max / maxrank) per stat (the existing DB's formula).
    """
    tiers = {}
    for rank in range(1, max_rank + 1):
        if rank == max_rank:
            tiers[rank] = (dict(max_stats), [], f"R{max_rank} values", True)
        else:
            scaled = {k: math.ceil(v * rank / max_rank) for k, v in max_stats.items()}
            tiers[rank] = (scaled, [], f"Interpolated from R{max_rank} values", True)
    return tiers


def tiers_from_table(table):
    """Convert {rank: (stats, specials, desc)} parsed table to tier tuples.

    ``stats`` already contains the numeric special-stats (Phantom Roll etc.),
    and ``desc`` (clean_description) already carries the original phrases, so
    no extra folding is needed here.
    """
    out = {}
    for rank, (stats, specials, desc) in table.items():
        out[rank] = (stats, specials, desc, False)
    return out


# ----------------------------------------------------------------------------
# Item entry assembly
# ----------------------------------------------------------------------------

def make_entry(item_id, name, category, max_rank, source_url, paths,
               has_full_table, interpolation_applied):
    """Build the JSON entry dict for one item.

    paths: {letter: {rank: (stats, specials, description, interpolated)}}
    """
    paths_json = {}
    for letter, tiers in paths.items():
        tiers_json = {}
        for rank, (stats, specials, desc, interp) in tiers.items():
            tiers_json[str(rank)] = {
                "stats": stats,
                "description": desc,
                "interpolated": interp,
            }
        paths_json[letter] = {
            "tiers": tiers_json,
            "is_complete": bool(tiers) and min(tiers) == 1 and max(tiers) == max(tiers)
                           and len(tiers) == max(tiers),
        }
    return {
        "name": name,
        "item_type": category,
        "category": category,
        "max_rank": max_rank,
        "source_url": source_url,
        "has_full_wiki_table": has_full_table,
        "interpolation_applied": interpolation_applied,
        "paths": paths_json,
    }


# ----------------------------------------------------------------------------
# Item id resolution
# ----------------------------------------------------------------------------

_item_db = None


def get_item_db():
    global _item_db
    if _item_db is None:
        sys.path.insert(0, str(REPO_DIR))
        from item_database import load_database
        _item_db = load_database(str(REPO_DIR / "items.lua"),
                                 str(REPO_DIR / "item_descriptions.lua"))
    return _item_db


def resolve_id(name):
    """Resolve an in-game/wiki item name to its id, or None."""
    db = get_item_db()
    it = db.get_item_by_name(name)
    if it:
        return it.id
    # try a couple of harmless variants
    for variant in (name.replace(" +1", " +1"), name + " +1",
                    name.replace("'", "\u2019")):
        it = db.get_item_by_name(variant)
        if it:
            return it.id
    return None


# ----------------------------------------------------------------------------
# Family: Divergence weapons
# ----------------------------------------------------------------------------

def build_divergence(db, refresh, report):
    title = "Dynamis_Divergence_Weapon_Augments"
    html = fetch(title, refresh)
    page_url = f"https://www.bg-wiki.com/ffxi/{title}"

    # Real section headings live in <h2>/<h3>; match on STRIPPED text (the raw
    # heading contains an </a> inside "Superior Level</a> 4").  TOC entries are
    # in <li>, not headings, so they are naturally excluded.
    headings = []  # (tier_name, pos)
    for m in re.finditer(r"<h[23][^>]*>(.*?)</h[23]>", html, re.S):
        txt = strip(m.group(1))
        tm = re.match(r"Superior Level \d \| (NQ|HQ 1|HQ 2/3) Weapons", txt)
        if tm:
            headings.append((tm.group(1), m.start()))
    # keep first occurrence per tier; bound each window by the next heading
    seen = {}
    for name, pos in headings:
        seen.setdefault(name, pos)
    ordered = sorted(seen.items(), key=lambda x: x[1])
    bounds = {}
    for idx, (name, pos) in enumerate(ordered):
        end = ordered[idx + 1][1] if idx + 1 < len(ordered) else pos + 30000
        bounds[name] = (pos, end)

    def parse_route_headers(seg):
        """Tier-uniform Path A / Path B max stats from the 'Route A/B' header cells."""
        a_max, b_max = {}, {}
        ma = re.search(r"Route A\s*\(Main hand only\)(.*?)</th>", seg, re.S)
        if ma:
            a_max, _ = parse_augment_text(strip(ma.group(1)))
        mb = re.search(r"Route B\s*\(Main hand only\)(.*?)</th>", seg, re.S)
        if mb:
            b_max, _ = parse_augment_text(strip(mb.group(1)))
        return a_max, b_max

    count = 0
    for tier in ("NQ", "HQ 1", "HQ 2/3"):
        if tier not in bounds:
            report(f"  ! Divergence tier heading not found: {tier}")
            continue
        pos, end = bounds[tier]
        seg = html[pos:end]

        mr = re.search(r"Max Rank:\s*(\d+)", seg)
        max_rank = int(mr.group(1)) if mr else {"NQ": 15, "HQ 1": 20, "HQ 2/3": 25}[tier]

        a_max, b_max = parse_route_headers(seg)
        if not a_max and not b_max:
            report(f"  ! Divergence {tier}: route headers not parsed")

        # Weapon data rows use <td> cells (header/route-header rows use <th>),
        # so extract <td>-only cells directly from the tier window.  This avoids
        # the nested route-header table confusing table_segment().
        n_weapons = 0
        for row in re.findall(r"<tr[^>]*>(.*?)</tr>", seg, re.S):
            cells = [strip(c) for c in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)]
            if len(cells) < 5 or not cells[0]:
                continue
            name = cells[0]
            if len(cells) >= 6:      # HQ2/3: Item|Job|Type|Desc|Route A/B DMG|Route C
                md = re.search(r"DMG:\s*\+?\s*(\d+)", cells[4])
                dmg_ab = int(md.group(1)) if md else None
                aug_c = cells[5]
            else:                     # NQ/HQ1: Item|Job|Type|Desc|Route C
                dmg_ab = None
                aug_c = cells[4]
            n_weapons += 1

            item_id = resolve_id(name)
            if item_id is None:
                report(f"  ? Divergence [{tier}] '{name}': id not resolved (skipped)")
                continue

            a_stats = dict(a_max)
            b_stats = dict(b_max)
            if dmg_ab is not None:    # HQ2/3 per-weapon [3] DMG applies to all paths
                a_stats["damage"] = a_stats.get("damage", 0) + dmg_ab
                b_stats["damage"] = b_stats.get("damage", 0) + dmg_ab
            a_tiers = interpolate_tiers(a_stats, max_rank)
            b_tiers = interpolate_tiers(b_stats, max_rank)

            c_stats, _ = parse_augment_text(aug_c or "")
            c_tiers = interpolate_tiers(c_stats, max_rank) if c_stats else {}

            paths = {"A": a_tiers, "B": b_tiers}
            if c_tiers:
                paths["C"] = c_tiers
            db[str(item_id)] = make_entry(
                item_id, name, "divergence_weapon", max_rank, page_url,
                paths, has_full_table=False, interpolation_applied=True)
            count += 1
    report(f"  Divergence weapons: {count}")
    return count


# ----------------------------------------------------------------------------
# Family: JSE iL119 weapons (Oboro)
# ----------------------------------------------------------------------------

def build_jse(db, refresh, report):
    title = "Oboro"
    html = fetch(title, refresh)
    page_url = f"https://www.bg-wiki.com/ffxi/{title}"

    i = html.find('<th width="14%">Name')
    if i < 0:
        report("  ! Oboro: JSE table header not found")
        return 0
    seg = table_segment(html, i)
    count = 0
    for cells in rows_of(seg):
        if len(cells) != 7:
            continue
        name, aug = cells[0], cells[4]
        if not name or not aug or name == "Name":
            continue
        item_id = resolve_id(name)
        if item_id is None:
            report(f"  ? JSE '{name}': id not resolved (skipped)")
            continue
        max_stats, _ = parse_augment_text(aug)
        tiers = interpolate_tiers(max_stats, 15)
        db[str(item_id)] = make_entry(
            item_id, name, "jse_weapon", 15, page_url,
            {"A": tiers}, has_full_table=False, interpolation_applied=True)
        count += 1
    report(f"  JSE iL119 weapons: {count}")
    return count


# ----------------------------------------------------------------------------
# Family: Unity accessories
# ----------------------------------------------------------------------------

def build_unity(db, refresh, report):
    title = "Unity_Accessories"
    html = fetch(title, refresh)
    page_url = f"https://www.bg-wiki.com/ffxi/{title}"

    # roster: rows with a '+1' item name; augment stats live in a cell
    roster = []
    for cells in rows_of(html):
        if len(cells) < 4:
            continue
        name = cells[0]
        if "+1" not in name or name == "Item":
            continue
        # find the cell that looks like augment stats (contains '[1]' or '+' and a stat word)
        aug = None
        for c in cells[1:]:
            if ("[1]" in c) or re.search(r"(Accuracy|Attack|STR|DEX|INT|MND|DEF|Skillchain|Double Attack)", c):
                aug = c
                break
        if aug:
            roster.append((name, aug))

    # de-dupe by name
    seen = {}
    for name, aug in roster:
        seen.setdefault(name, aug)

    count, tabled = 0, 0
    for name, aug_max in seen.items():
        item_id = resolve_id(name)
        if item_id is None:
            report(f"  ? Unity '{name}': id not resolved (skipped)")
            continue
        # try the item page for a per-rank table
        item_html = fetch(name, refresh)
        per_rank = parse_per_rank_table(item_html)
        if per_rank and "A" in per_rank and len(per_rank["A"]) >= 15:
            tiers = tiers_from_table(per_rank["A"])
            has_table = True
            interp = False
            tabled += 1
        else:
            max_stats, _ = parse_augment_text(aug_max)
            tiers = interpolate_tiers(max_stats, 15)
            has_table = False
            interp = True
        db[str(item_id)] = make_entry(
            item_id, name, "unity_accessory", 15,
            f"https://www.bg-wiki.com/ffxi/{urllib.parse.quote(name)}",
            {"A": tiers}, has_full_table=has_table, interpolation_applied=interp)
        count += 1
    report(f"  Unity accessories: {count} ({tabled} from per-rank tables)")
    return count


# ----------------------------------------------------------------------------
# Family: Odyssey rewards (Coiste Bodhar)
# ----------------------------------------------------------------------------

def build_odyssey(db, refresh, report):
    # Coiste Bodhar: hand-to-hand weapon, Odyssey (Pilgrim Moogle) reward, R30 path A
    title = "Coiste Bodhar"
    item_html = fetch(title, refresh)
    per_rank = parse_per_rank_table(item_html)
    if "A" not in per_rank:
        report("  ! Coiste Bodhar: no per-rank table found")
        return 0
    item_id = resolve_id(title)
    if item_id is None:
        report("  ? Coiste Bodhar: id not resolved")
        return 0
    tiers = tiers_from_table(per_rank["A"])
    db[str(item_id)] = make_entry(
        item_id, title, "odyssey_weapon", max(tiers),
        f"https://www.bg-wiki.com/ffxi/{title}",
        {"A": tiers}, has_full_table=True, interpolation_applied=False)
    report(f"  Odyssey (Coiste Bodhar): 1")
    return 1


# ----------------------------------------------------------------------------
# Special-case: Lanun Knife path C from its per-rank table
# ----------------------------------------------------------------------------

def patch_lanun_knife(db, refresh, report):
    title = "Lanun Knife"
    item_html = fetch(title, refresh)
    per_rank = parse_per_rank_table(item_html)
    if "C" not in per_rank:
        report("  ! Lanun Knife: no path-C table")
        return
    item_id = resolve_id(title)
    entry = db.get(str(item_id))
    if not entry:
        report("  ! Lanun Knife: not in build set")
        return
    tiers = tiers_from_table(per_rank["C"])
    entry["paths"]["C"] = {"tiers": {
        str(r): {"stats": s, "description": d, "interpolated": it}
        for r, (s, sp, d, it) in tiers.items()}, "is_complete": True}
    entry["has_full_wiki_table"] = True
    report(f"  Lanun Knife path C: replaced with per-rank table (R{min(tiers)}-R{max(tiers)})")


# ----------------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--refresh", action="store_true", help="re-fetch all source pages")
    ap.add_argument("--dry-run", action="store_true", help="parse and report, do not write")
    ap.add_argument("--db", default=str(DB_PATH), help="path to augment_tables.json")
    args = ap.parse_args()

    def report(msg):
        print(msg)

    db_path = Path(args.db)
    data = json.loads(db_path.read_text(encoding="utf-8"))
    items = data.setdefault("items", {})
    before = len(items)

    report("Building path-augment families from bg-wiki ...")
    build_divergence(items, args.refresh, report)
    build_jse(items, args.refresh, report)
    build_unity(items, args.refresh, report)
    build_odyssey(items, args.refresh, report)
    patch_lanun_knife(items, args.refresh, report)

    # metadata
    meta = data.setdefault("metadata", {})
    meta["version"] = "2.1"
    meta["interpolation_note"] = ("Items with interpolation_applied=true have generated "
                                  "rank data based on max values (ceil scaling). "
                                  "Items with has_full_wiki_table=true use per-rank wiki data.")
    meta["built_families"] = ["divergence_weapon", "jse_weapon", "unity_accessory", "odyssey_weapon"]

    after = len(items)
    report(f"\nItems: {before} -> {after} (net +{after - before})")
    from collections import Counter
    report("Categories: " + str(dict(Counter(v.get('category', '?') for v in items.values()))))

    if args.dry_run:
        report("\n[dry-run] not writing.")
        return
    db_path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    report(f"\nWrote {db_path}")


if __name__ == "__main__":
    main()