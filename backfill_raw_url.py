#!/usr/bin/env python3
"""Backfill ``raw_url`` on manifest video items from the canonical S3 bucket.

Why this exists
---------------
Manifests historically recorded only a ``yt_id`` for farm videos, so nothing
pointed at the canonical media object. The describe daemon therefore fell back
to guessing local disk paths (see PR #47). This tool writes the canonical S3 URL
so the asset location is explicit and resolvable without a local download.

Safety contract
---------------
* Only fills items whose ``raw_url`` AND ``preview_url`` are both empty.
  Existing URLs are never overwritten (idempotent: a second run is a no-op).
* Only writes when resolution is UNAMBIGUOUS: exactly one S3 key shares the
  basename, or exactly one survives a farm-prefix filter.
* Ambiguous/absent matches are reported and left untouched. Refusing to guess
  is the point -- a wrong URL would silently mis-attribute a plot's media.
* Dry-run by default; ``--apply`` is required to write.
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import sys
from typing import Dict, Iterable, List, Tuple

URL_TMPL = "https://s3.us-east-1.amazonaws.com/{bucket}/{key}"
VIDEO_EXTS = (".mov", ".mp4", ".mkv")


def is_video(name: str) -> bool:
    return str(name).lower().endswith(VIDEO_EXTS)


def basename_of(item: dict) -> str:
    return os.path.basename(str(item.get("file", "")))


def resolve_key(
    basename: str, farm_id: str, index: Dict[str, List[str]]
) -> Tuple[str | None, str]:
    """Resolve one basename to a single S3 key.

    Returns (key, reason) where key is None when resolution would be a guess.
    """
    candidates = index.get(basename) or []
    if not candidates:
        return None, "absent"
    if len(candidates) == 1:
        return candidates[0], "single"
    # Ambiguous by basename alone -- a farm-prefix match can disambiguate.
    prefixed = [k for k in candidates if k.split("/")[1:2] == [farm_id]]
    if len(prefixed) == 1:
        return prefixed[0], "farm-prefix"
    return None, "ambiguous"


def backfill(
    manifests: Dict[str, dict], index: Dict[str, List[str]], bucket: str
) -> Tuple[int, collections.Counter]:
    """Mutate manifests in place. Returns (number written, reason counts)."""
    written = 0
    reasons: collections.Counter = collections.Counter()
    for farm_id, doc in manifests.items():
        for item in doc.get("items") or []:
            if not is_video(item.get("file", "")):
                continue
            if item.get("raw_url") or item.get("preview_url"):
                reasons["already-has-url"] += 1
                continue
            key, reason = resolve_key(basename_of(item), farm_id, index)
            reasons[reason] += 1
            if key is None:
                continue
            item["raw_url"] = URL_TMPL.format(bucket=bucket, key=key)
            written += 1
    return written, reasons


def build_s3_index(client, bucket: str, prefix: str = "raw/") -> Dict[str, List[str]]:
    index: Dict[str, List[str]] = collections.defaultdict(list)
    paginator = client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        for obj in page.get("Contents", []):
            index[os.path.basename(obj["Key"])].append(obj["Key"])
    return dict(index)


def load_manifests(directory: str) -> Dict[str, dict]:
    out: Dict[str, dict] = {}
    for name in sorted(os.listdir(directory)):
        if not name.endswith(".json") or name.startswith(("frame_index", "_")):
            continue
        with open(os.path.join(directory, name), "r", encoding="utf-8") as fh:
            out[name[:-5]] = json.load(fh)
    return out


def save_manifests(manifests: Dict[str, dict], directory: str) -> None:
    for farm_id, doc in manifests.items():
        path = os.path.join(directory, f"{farm_id}.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=2, ensure_ascii=False)
            fh.write("\n")


def main(argv: Iterable[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--manifests-dir", default="/opt/truesight_autopilot/farm_media_manifests"
    )
    ap.add_argument("--bucket", default="media.agroverse.shop")
    ap.add_argument(
        "--apply", action="store_true", help="write changes (default: dry run)"
    )
    args = ap.parse_args(list(argv) if argv is not None else None)

    sys.path.insert(0, "/opt/truesight_autopilot")
    from app.vault import get_vault  # local import: only needed for the live path

    vault = get_vault()
    import boto3

    client = boto3.client(
        "s3",
        region_name="us-east-1",
        aws_access_key_id=str(vault.get_value("aws_access_key_nelanco")).strip(),
        aws_secret_access_key=str(vault.get_value("aws_secret_key_nelanco")).strip(),
    )
    index = build_s3_index(client, args.bucket)
    manifests = load_manifests(args.manifests_dir)
    written, reasons = backfill(manifests, index, args.bucket)

    print(
        json.dumps(
            {
                "mode": "apply" if args.apply else "dry-run",
                "s3_objects": sum(len(v) for v in index.values()),
                "distinct_basenames": len(index),
                "would_write": written,
                "reasons": dict(reasons),
            },
            indent=2,
        )
    )
    if args.apply and written:
        save_manifests(manifests, args.manifests_dir)
        print(f"applied: {written} raw_url values written", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
