#!/usr/bin/env python3
"""Backfill ``preview_url`` on farm-media manifest items from existing S3 objects.

The ``three_urls`` ingest criterion wants raw/preview/YouTube URLs present on an
item. 1,018 videos fail it, and every one of them already has a paid
``previews/<farm>/<stem>.jpg`` object sitting in the bucket -- the URL is simply
never written onto the item. So this backfills a pointer to media we already own:
no new S3 writes, no vision spend, fully idempotent.

Dry-run by default. ``--apply`` writes the manifests back.

Usage:
  python3 farm_media_backfill_preview_url.py --manifest-dir DIR [--apply]
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import farm_media_ingested as ingest


def preview_url_for(item: dict, s3_stems: dict[str, list[str]]) -> str | None:
    """Return an S3 URL for this item's ``previews/`` object, or None.

    Matches on basename stem, case-insensitively, because the manifests mix
    ``.mp4``/``.MOV`` while the preview object is always ``<stem>.jpg``.
    Prefers a same-farm preview when several stems collide.
    """
    stem = os.path.splitext(os.path.basename(item.get("file") or ""))[0].lower()
    if not stem:
        return None
    candidates = [k for k in s3_stems.get(stem) or [] if k.startswith("previews/")]
    if not candidates:
        return None

    farm = (item.get("_farm") or "").strip()
    if farm:
        for key in candidates:
            if key.split("/")[1:2] == [farm]:
                return (
                    f"https://s3.us-east-1.amazonaws.com/{ingest.DEFAULT_BUCKET}/{key}"
                )
    key = sorted(candidates)[0]
    return f"https://s3.us-east-1.amazonaws.com/{ingest.DEFAULT_BUCKET}/{key}"


def plan(manifests: dict, s3_stems: dict[str, list[str]]) -> list[dict]:
    """Build the proposals. Never mutates the input."""
    proposals = []
    for farm, items in manifests:
        for item in items:
            if ingest._present(item, "preview_url"):
                continue
            url = preview_url_for(item, s3_stems)
            if url:
                proposals.append(
                    {"farm": farm, "file": item.get("file"), "preview_url": url}
                )
    return proposals


def apply_plan(manifest_dir: str, s3_stems: dict[str, list[str]]) -> dict[str, int]:
    """Write ``preview_url`` back where it is missing. Idempotent."""
    stats = {"files_scanned": 0, "items_added": 0}
    for path in sorted(glob.glob(os.path.join(manifest_dir, "*.json"))):
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
        items = doc.get("items")
        if not isinstance(items, list):
            continue
        stats["files_scanned"] += 1
        farm = doc.get("farm_id") or os.path.splitext(os.path.basename(path))[0]
        changed = False
        for item in items:
            if ingest._present(item, "preview_url"):
                continue
            url = preview_url_for({**item, "_farm": farm}, s3_stems)
            if url:
                item["preview_url"] = url
                stats["items_added"] += 1
                changed = True
        if changed:
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(doc, fh, indent=2, ensure_ascii=False)
                fh.write("\n")
    return stats


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--manifest-dir", required=True)
    ap.add_argument("--apply", action="store_true", help="write (default: dry-run)")
    args = ap.parse_args()

    s3_keys = ingest.fetch_s3_keys()
    s3_stems = ingest.build_stem_index(s3_keys)
    print(f"s3 keys: {len(s3_keys)}  stems: {len(s3_stems)}")

    manifests = ingest.load_manifests(args.manifest_dir)
    proposals = plan(manifests, s3_stems)
    videos = sum(1 for p in proposals)
    print(f"items missing preview_url with an S3 preview available: {videos}")
    for p in proposals[:5]:
        print(f"  {p['file']:20s} -> {p['preview_url']}")

    if not args.apply:
        print("\nDRY RUN -- nothing written. Re-run with --apply to persist.")
        return 0

    stats = apply_plan(args.manifest_dir, s3_stems)
    print(f"\napplied: {stats}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
