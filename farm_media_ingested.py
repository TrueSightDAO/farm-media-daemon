"""Classify farm-media manifest items as INGESTED per the DAO ingest definition.

Two deliberately different definitions (Governor Gary Teh):

  IMAGE ingested  <=>  on GitHub (farm-media-raw/<farm>/photos/<file>)
                       AND a url recorded in the manifest
                       AND objects/scene recorded

  VIDEO ingested  <=>  on S3 (raw/ object exists)
                       AND on YouTube (yt_id)
                       AND a frame shot on GitHub
                       AND three locators in the manifest
                           (raw_url, preview_url, yt_id)
                       AND transcribed
                       AND objects/frame_index recorded

Every criterion is reported per item, so a failure never hides behind one
boolean. A criterion that cannot be evaluated (no GitHub token, no S3 listing)
is reported as ``unknown`` -- never silently counted as a pass.

Usage:
    python farm_media_ingested.py --manifest-dir DIR --tree-cache tree.json
    python farm_media_ingested.py --manifest-dir DIR --farm cleide --only-fail
    python farm_media_ingested.py --manifest-dir DIR --json
"""

from __future__ import annotations

import argparse
import json
import os
import urllib.request
from collections import Counter, defaultdict

VIDEO_EXTS = {".mov", ".mp4", ".m4v", ".avi", ".mkv", ".webm"}
IMAGE_EXTS = {".heic", ".heif", ".jpg", ".jpeg", ".png", ".tif", ".tiff", ".webp"}
GITHUB_RAW_REPO = "TrueSightDAO/farm-media-raw"
DEFAULT_BUCKET = "media.agroverse.shop"

# criteria names per kind, in report order
VIDEO_CRITERIA = (
    "on_s3",
    "on_youtube",
    "frame_on_github",
    "three_urls",
    "transcribed",
    "objects",
)
IMAGE_CRITERIA = ("on_github", "url", "objects")


def basename_of(item: dict) -> str:
    """Return the item's filename, tolerating either ``file`` or ``basename``."""
    return os.path.basename(str(item.get("file") or item.get("basename") or ""))


def is_video(name: str) -> bool:
    """True when ``name`` has a video extension."""
    ext = os.path.splitext(name.lower())[1]
    if ext in VIDEO_EXTS:
        return True
    if ext in IMAGE_EXTS:
        return False
    return False


def _present(item: dict, *keys: str):
    """First non-empty value among ``keys`` (strings stripped, containers bool)."""
    for k in keys:
        v = item.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
        if isinstance(v, (list, dict, tuple)) and v:
            return v
    return None


def s3_key_of(url: str | None) -> str | None:
    """Extract the S3 key (``raw/...`` or ``previews/...``) from a URL."""
    if not url:
        return None
    u = str(url)
    for marker in ("/raw/", "/previews/"):
        i = u.find(marker)
        if i >= 0:
            return u[i + 1 :]
    return None


def on_github_image(name: str, tree_paths) -> bool | None:
    """True when the still exists on GitHub under a ``photos/`` directory."""
    if tree_paths is None:
        return None
    if not name:
        return False
    suffix = "/photos/" + name
    return any(p.endswith(suffix) for p in tree_paths)


def frame_on_github(stem: str, tree_paths) -> bool | None:
    """True when a frame shot for ``stem`` exists on GitHub under ``frames/``.

    Frames are named ``<stem>_t<seconds>.<ext>``, so an exact stem match is not
    enough: a ``stem + separator`` prefix must also count.  Without this, a
    published ``IMG_1234_t4.0.jpg`` would never satisfy the criterion and no
    video could ever be reported as ingested.
    """
    if tree_paths is None:
        return None
    if not stem:
        return False
    prefixes = (stem + "_", stem + "-", stem + ".")
    for p in tree_paths:
        if "/frames/" not in p:
            continue
        base = os.path.basename(p)
        s, e = os.path.splitext(base)
        if e.lower() not in IMAGE_EXTS:
            continue
        if s == stem or s.startswith(prefixes):
            return True
    return False


def check_item(item: dict, tree_paths=None, s3_keys=None) -> dict:
    """Evaluate every ingest criterion for one manifest item."""
    name = basename_of(item)
    video = is_video(name)
    crit: dict[str, bool | None] = {}

    if video:
        raw = _present(item, "raw_url", "s3_url")
        key = s3_key_of(raw)
        if s3_keys is None:
            crit["on_s3"] = None
        else:
            crit["on_s3"] = bool(key and key in s3_keys)
        crit["on_youtube"] = bool(_present(item, "yt_id"))
        crit["frame_on_github"] = frame_on_github(os.path.splitext(name)[0], tree_paths)
        preview = _present(item, "preview_url")
        # Three DISTINCT locators: S3 raw object, S3 preview image, YouTube id.
        # Counting one URL twice must not fake a pass.
        crit["three_urls"] = bool(
            raw
            and preview
            and _present(item, "yt_id")
            and str(preview) != str(raw)
            and str(raw).startswith("http")
            and str(preview).startswith("http")
        )
        crit["transcribed"] = bool(
            _present(
                item,
                "transcription",
                "transcript",
                "vtt",
                "transcription_en",
                "transcript_en",
            )
        )
        crit["objects"] = bool(
            _present(item, "objects", "frame_index", "visual_subjects")
        )
    else:
        crit["on_github"] = on_github_image(name, tree_paths)
        crit["url"] = bool(_present(item, "raw_url", "preview_url", "s3_url"))
        crit["objects"] = bool(
            _present(item, "objects", "scene", "caption_en", "transcription")
        )

    ingested = all(v is True for v in crit.values())
    return {
        "file": name,
        "kind": "video" if video else "image",
        "criteria": crit,
        "ingested": ingested,
    }


def load_manifests(manifest_dir: str, farm: str | None = None):
    """Yield ``(manifest_name, items)`` for each manifest JSON in the directory."""
    for path in sorted(os.listdir(manifest_dir)):
        if not path.endswith(".json") or path == "frame_index.json":
            continue
        if farm and path != f"{farm}.json":
            continue
        with open(os.path.join(manifest_dir, path), encoding="utf-8") as fh:
            try:
                data = json.load(fh)
            except (OSError, ValueError):
                continue
        # Only manifest-shaped documents carry an ``items`` list; skip any other
        # JSON sitting in the directory (caches, indexes, tree listings).
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            continue
        yield path[: -len(".json")], data["items"]


def summarise(rows) -> dict:
    """Aggregate per-criterion pass/fail/unknown counts plus a failure histogram."""
    per = defaultdict(Counter)
    totals = Counter()
    for row in rows:
        totals[row["kind"]] += 1
        if row["ingested"]:
            totals[row["kind"] + "_ingested"] += 1
        for k, v in row["criteria"].items():
            label = "unknown" if v is None else ("pass" if v else "fail")
            per[row["kind"]][(k, label)] += 1
    return {"totals": dict(totals), "criteria": {k: dict(v) for k, v in per.items()}}


def fetch_github_tree(repo: str = GITHUB_RAW_REPO, token: str | None = None):
    """Return the repo's full path list, or None when it cannot be fetched."""
    url = f"https://api.github.com/repos/{repo}/git/trees/main?recursive=1"
    req = urllib.request.Request(url)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("User-Agent", "farm-media-ingested")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.load(resp)
    except Exception:
        return None
    return [e["path"] for e in data.get("tree") or [] if e.get("type") == "blob"]


def fetch_s3_keys(bucket: str = DEFAULT_BUCKET):
    """Return the set of S3 keys under raw/ and previews/, or None."""
    try:
        import boto3  # noqa: PLC0415

        try:
            from app.vault import get_vault  # noqa: PLC0415

            vault = get_vault()
            creds = (
                vault.get_aws_credentials()
                if hasattr(vault, "get_aws_credentials")
                else {}
            )
        except Exception:
            creds = {}
        client = boto3.client("s3", **creds) if creds else boto3.client("s3")
        keys = set()
        for prefix in ("raw/", "previews/"):
            pager = client.get_paginator("list_objects_v2")
            for page in pager.paginate(Bucket=bucket, Prefix=prefix):
                for obj in page.get("Contents") or []:
                    keys.add(obj["Key"])
        return keys
    except Exception:
        return None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--manifest-dir", required=True)
    ap.add_argument("--farm", help="only this manifest (stem)")
    ap.add_argument("--tree-cache", help="file with a JSON list of repo paths")
    ap.add_argument("--no-s3", action="store_true", help="skip the S3 listing")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--only-fail", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args(argv)

    tree = None
    if args.tree_cache and os.path.exists(args.tree_cache):
        with open(args.tree_cache, encoding="utf-8") as fh:
            tree = json.load(fh)
    if tree is None:
        tree = fetch_github_tree(token=os.environ.get("GITHUB_TOKEN"))

    s3_keys = None if args.no_s3 else fetch_s3_keys()

    rows = []
    for _name, items in load_manifests(args.manifest_dir, args.farm):
        for it in items:
            rows.append(check_item(it, tree, s3_keys))
    if args.limit:
        rows = rows[: args.limit]

    if args.json:
        print(json.dumps({"rows": rows, "summary": summarise(rows)}, indent=2))
        return 0

    print(
        f"github tree : {'unavailable (unknown)' if tree is None else str(len(tree)) + ' paths'}"
    )
    print(f"s3 keys    : {'skipped (unknown)' if s3_keys is None else len(s3_keys)}")
    print()
    shown = [r for r in rows if (not args.only_fail) or not r["ingested"]]
    for r in shown:
        flags = " ".join(
            f"{k}={'-' if v is None else ('Y' if v else 'N')}"
            for k, v in r["criteria"].items()
        )
        mark = "INGESTED" if r["ingested"] else "not"
        print(f"{mark:8} {r['kind']:5} {r['file'][:44]:44} {flags}")
    print()
    s = summarise(rows)
    for kind in ("image", "video"):
        tot = s["totals"].get(kind, 0)
        ing = s["totals"].get(kind + "_ingested", 0)
        if tot:
            print(f"{kind:5} ingested {ing}/{tot}")
    print()
    for kind, crit in s["criteria"].items():
        for (name, label), n in sorted(crit.items()):
            if label != "pass":
                print(f"  {kind:5} {name:18} {label:7} {n}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
