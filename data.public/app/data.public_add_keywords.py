#!/usr/bin/env python3
"""
data.public_add_keywords.py – add/remove keywords (tags) on data.public.lu
datasets from a CSV file. Thin command-line front-end over
``datapublic_client.py`` (the same API client the GUI uses).

CSV format (delimiter ``|``)::

    ID|keyword
    6a7498f01798b758f5884ce9|DWC-OCCURRENCE,OCCURRENCE
    6a7498f01798b758f5884ce9|-OLD-TAG          <- prefix "-" removes the tag

Usage::

    python data.public_add_keywords.py FILE.csv [--api-key KEY] [--yes]

The API key can also be given via the environment variable
``DATAPUBLIC_API_KEY``. Without ``--yes`` the tool runs in dry-run mode: it
validates everything against the API (dataset exists, tag suggestions from
GET /tags/suggest/, …) and prints the planned changes without writing.

Writes use PUT /datasets/{id}/ with the merged tag list (existing tags are
kept; duplicates are detected case-insensitively).
"""

import argparse
import csv
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from datapublic_client import (  # noqa: E402
    ApiError,
    DataPublicClient,
    clean,
    merge_tags,
    normalise_tags,
    parse_keywords,
)


def read_csv(path):
    """Read the ID|keyword CSV; returns [(dataset_id, [keywords...])]."""
    with open(path, encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh, delimiter="|")
        if not reader.fieldnames or not {"ID", "keyword"} <= {
                (h or "").strip() for h in reader.fieldnames}:
            raise SystemExit("ERROR: the CSV needs the header:  ID|keyword")
        rows = []
        for row in reader:
            ds_id = clean(row.get("ID"))
            if ds_id:
                rows.append((ds_id, parse_keywords(row.get("keyword") or "")))
    return rows


def main():
    parser = argparse.ArgumentParser(
        description="Add/remove keywords (tags) on data.public.lu datasets.")
    parser.add_argument("csv", help="CSV file with columns: ID|keyword "
                                    "(prefix a keyword with - to remove it)")
    parser.add_argument("--api-key", default=os.environ.get("DATAPUBLIC_API_KEY", ""),
                        help="data.public.lu API key (or env DATAPUBLIC_API_KEY)")
    parser.add_argument("--yes", action="store_true",
                        help="actually write the changes (default: dry run)")
    args = parser.parse_args()

    if not args.api_key:
        print("NOTE: no API key given – only the dry-run validation works; "
              "writes need --api-key or DATAPUBLIC_API_KEY.")
    if not args.yes:
        print("DRY RUN – no changes will be written (use --yes to apply).\n")

    rows = read_csv(args.csv)
    if not rows:
        raise SystemExit("ERROR: the CSV contains no data rows.")
    print(f"Read {len(rows)} row(s) from {args.csv}\n")

    client = DataPublicClient(api_key=args.api_key)

    if args.api_key:
        try:
            me = client.me()
            name = f"{me.get('first_name', '')} {me.get('last_name', '')}".strip()
            print(f"Authenticated as {name or me.get('slug', '?')}.\n")
        except ApiError as exc:
            raise SystemExit(f"ERROR: API key rejected ({exc.status}): {exc.body[:200]}")

    cache = {}  # dataset id -> tag list
    plan = []   # (ds_id, adds, rems)
    failed = 0
    for row_number, (ds_id, keywords) in enumerate(rows, start=2):
        adds = [k for k in keywords if not k.startswith("-")]
        rems = [k[1:].strip() for k in keywords
                if k.startswith("-") and k[1:].strip()]
        if not adds and not rems:
            print(f"Row {row_number}: {ds_id} – no keywords, skipped.")
            continue
        if ds_id not in cache:
            try:
                cache[ds_id] = normalise_tags(client.get_dataset(ds_id).get("tags"))
            except ApiError as exc:
                print(f"Row {row_number}: ERROR – cannot fetch dataset {ds_id} "
                      f"(HTTP {exc.status}).")
                failed += 1
                continue
        current = cache[ds_id]
        _, actually_added = merge_tags(current, adds)
        rem_keys = {t.casefold() for t in rems}
        actually_removed = [t for t in current if t.casefold() in rem_keys]
        # soft validation: is the tag known on the platform?
        for kw in actually_added:
            try:
                known = [s.get("text", "").casefold() for s in client.suggest_tags(kw)]
            except ApiError:
                known = []
            if known and kw.casefold() not in known:
                print(f"  note: '{kw}' is not a known tag on the platform "
                      f"(similar: {', '.join(known[:3])})")
        if not actually_added and not actually_removed:
            print(f"Row {row_number}: {ds_id} – nothing to change.")
            continue
        plan.append((ds_id, actually_added, actually_removed))
        print(f"Row {row_number}: {ds_id}  +{actually_added}  -{actually_removed}")

    print("\n" + "=" * 70)
    print(f"Planned changes on {len(plan)} dataset(s), {failed} fetch error(s).")
    print("=" * 70)

    if not args.yes:
        print("Dry run finished – nothing was written. Re-run with --yes to apply.")
        return

    ok = unchanged = failed = 0
    for ds_id, adds, rems in plan:
        try:
            added, removed, new_tags = client.update_tags(
                ds_id, add=adds, remove=rems, session_tags=cache.get(ds_id))
            cache[ds_id] = new_tags
            if added or removed:
                ok += 1
                print(f"OK {ds_id}: added {added}, removed {removed}")
            else:
                unchanged += 1
                print(f"UNCHANGED {ds_id}")
        except ApiError as exc:
            failed += 1
            print(f"FAILED {ds_id}: HTTP {exc.status} {exc.body[:200]}")

    print("\n" + "=" * 70)
    print(f"SUMMARY – rows: {len(rows)}, updated: {ok}, unchanged: {unchanged}, "
          f"failed: {failed}")
    print("=" * 70)
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
