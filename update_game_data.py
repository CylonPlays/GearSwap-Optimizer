#!/usr/bin/env python3
"""
update_game_data.py — One-command refresh of the FFXI game-data snapshots.

Downloads the latest item data from Windower/Resources (BSD-3-Clause) and
replaces this repo's local copies:

    items.lua              item definitions (ids, names, slots, jobs, ...)
    item_descriptions.lua  item description text (the source the stat parser reads)
    augments.lua           augment definitions (used by the extdata decoder)

Usage:
    python update_game_data.py               # download, replace, verify
    python update_game_data.py --dry-run     # report what would change, write nothing
    python update_game_data.py --no-verify   # skip the post-update DB-load check
    python update_game_data.py --backup      # also keep a local copy of the old files

The optimizer picks up new items automatically once these files are refreshed:
item_database.py parses the descriptions and the optimizers consume the result.

NOTE — brand-new stat lines:
    If a future FFXI patch adds stat text that the parser does not recognize
    yet, the items will load but the new stats will be ignored. To support them,
    add a regex to STAT_PATTERNS in item_database.py AND a matching field to the
    Stats dataclass in models.py (every stat name referenced by a pattern must
    exist on Stats or it is silently dropped). See DATA_UPDATE.md for details.
"""

import argparse
import hashlib
import shutil
import sys
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent

# Upstream source: Windower/Resources (https://github.com/Windower/Resources)
BASE_URL = "https://raw.githubusercontent.com/Windower/Resources/master/resources_data"
DATA_FILES = ("items.lua", "item_descriptions.lua", "augments.lua")

USER_AGENT = "GearSwap-Optimizer-data-refresh/1.0"


def fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=120) as resp:
        return resp.read()


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def verify_database() -> tuple:
    """Load the item database from the refreshed files and return (items, names)."""
    if str(SCRIPT_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPT_DIR))
    from item_database import ItemDatabase

    db = ItemDatabase()
    db.load_from_lua(
        str(SCRIPT_DIR / "items.lua"),
        str(SCRIPT_DIR / "item_descriptions.lua"),
    )
    return len(db.items), len(db.items_by_name)


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--dry-run", action="store_true",
                        help="Report what would change without writing anything.")
    parser.add_argument("--no-verify", action="store_true",
                        help="Skip the post-update database-load verification.")
    parser.add_argument("--backup", action="store_true",
                        help="Keep a local copy of the old files under data_backups/.")
    args = parser.parse_args()

    print("=" * 70)
    print("FFXI Game Data Refresh  (source: Windower/Resources)")
    print("=" * 70)

    backup_dir = SCRIPT_DIR / "data_backups" / datetime.now().strftime("%Y%m%d_%H%M%S")
    updated = []

    for fname in DATA_FILES:
        url = f"{BASE_URL}/{fname}"
        dest = SCRIPT_DIR / fname
        try:
            data = fetch(url)
        except (urllib.error.URLError, urllib.error.HTTPError, OSError, TimeoutError) as e:
            print(f"[ERROR]   {fname}: download failed ({e})")
            return 1

        old_hash = sha256(dest.read_bytes()) if dest.exists() else None
        new_hash = sha256(data)
        if old_hash == new_hash:
            status = "UNCHANGED"
        elif old_hash is None:
            status = "NEW      "
        else:
            status = "UPDATED  "
        print(f"[{status}] {fname:<24} {len(data):>10,} bytes")

        if status != "UNCHANGED" and not args.dry_run:
            if args.backup and dest.exists():
                backup_dir.mkdir(parents=True, exist_ok=True)
                shutil.copy2(dest, backup_dir / fname)
            dest.write_bytes(data)
            updated.append(fname)

    if args.dry_run:
        print("\nDry run complete — no files were written.")
        return 0

    if updated:
        print(f"\nUpdated {len(updated)} file(s): {', '.join(updated)}")
        if args.backup:
            print(f"Backups saved to: {backup_dir.relative_to(SCRIPT_DIR)}")
    else:
        print("\nAll data files are already up to date.")

    if not args.no_verify:
        print("\nVerifying the item database loads...")
        try:
            n_items, n_names = verify_database()
            print(f"  OK: loaded {n_items:,} items / {n_names:,} name entries.")
        except Exception as e:  # noqa: BLE001 - report any failure, keep it non-fatal
            print(f"  [WARN] Database verification failed: {e}")
            print("         The data files were still updated; investigate manually.")

    print("\nDone. Restart the server (python start_server.py) to use the new data.")
    return 0


if __name__ == "__main__":
    sys.exit(main())