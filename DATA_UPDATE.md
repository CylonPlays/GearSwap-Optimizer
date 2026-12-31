# Updating the FFXI Game Data

The optimizer's behavior depends on three data snapshots vendored from
[Windower/Resources](https://github.com/Windower/Resources) (BSD-3-Clause). When
FFXI adds new items, these snapshots go stale and the new gear is invisible to
the optimizer. This document explains how to refresh them.

## The data files

| File | Source (in `resources_data/`) | Used by |
|------|-------------------------------|---------|
| `items.lua` | `items.lua` | `item_database.py` — ids, names, slots, jobs, item levels |
| `item_descriptions.lua` | `item_descriptions.lua` | `item_database.py` — the description text the stat parser reads |
| `augments.lua` | `augments.lua` | `extdata_decoder.py` — augment definitions |

## One-command refresh

From the repository root:

```bash
python update_game_data.py            # download, replace, verify
python update_game_data.py --dry-run  # show what would change, write nothing
```

The script downloads the latest files, replaces the local copies, and verifies
that the item database still loads (reporting the item count). Use `--backup`
to also keep a timestamped local copy of the previous files under `data_backups/`.

After refreshing, restart the server so the new data is picked up:

```bash
python start_server.py
```

## When new items need parser changes (new stats)

`item_database.py` turns the description text into numeric stats using the
regex table `STAT_PATTERNS`, and every stat is stored on the `Stats` dataclass
in `models.py`. Two rules matter:

1. **Every stat name a pattern writes to must exist on `Stats`.**
   `_parse_stats_from_text` silently drops a stat if `Stats` has no matching
   attribute, so a brand-new stat will be ignored until you add the field.
2. **Avoid overlapping patterns for the same stat.** Values are accumulated
   (`current + value`), so two patterns that both match one line will double-count.

To add a brand-new stat:

1. Find the exact stat line in `item_descriptions.lua` (search the item name).
2. Add a targeted regex to `STAT_PATTERNS` in `item_database.py`. Anchor it
   tightly (use lookarounds / word boundaries) so it can't match unrelated lines.
3. Add the field to the `Stats` dataclass in `models.py` with the right unit
   convention:
   - **Basis points** (multiplier 100) for percentage stats like haste, crit, DT.
   - **Integer percent** (multiplier 1) for proc-rate stats like Zanshin,
     Conserve TP, TP prevention.
4. If the stat should affect a gearset profile, wire it into the relevant
   profile builder in `models.py` (`create_dt_profile`, etc.) and into the
   optimizers that consume it (`wsdist_converter.py`, `beam_search_optimizer.py`,
   `greedy_optimizer.py`, `api.py`).
5. Add a case to `test_new_patterns.py` and run it:

   ```bash
   python test_new_patterns.py
   ```

## Verifying a refresh

- `python update_game_data.py` prints the loaded item/name counts; a healthy
  refresh increases the item count.
- `python test_new_patterns.py` checks the stat parser against known items.
- `python integration_test.py inventory_full_Example_20260119_184552.csv` runs
  the full inventory → beam search → wsdist pipeline end to end.

## Notes / known limitations

- **Instinct items** (`type = 30`) are not equippable gear and are out of scope.
- Some upstream `Set:` lines are truncated in the source data; the parser ignores
  them harmlessly.
- New unreleased weapons may intentionally carry no stats ("cannot currently be
  equipped"); those items are legitimately statless.
- `wsdist_beta-main/` is a vendored copy of the wsdist simulator. Do **not** add
  `item_database.py` / `optimizer_ui.py` there — those names would shadow the
  real root modules (see the import-path note below).

## Import-path note

`api.py`, `inventory_loader.py`, and `start_server.py` place `wsdist_beta-main/`
on `sys.path` so the simulator modules (`gear`, `create_player`, ...) are
importable. If a file in `wsdist_beta-main/` shares a name with a root module
(e.g. `item_database.py`), the vendored copy **shadows** the real one and the app
loads an empty/wrong database. Keep `wsdist_beta-main/` free of root module names.