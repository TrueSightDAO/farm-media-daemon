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
import sys
import time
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


def build_stem_index(s3_keys) -> dict:
    """Map lowercased basename-stem -> [s3 keys].

    A manifest entry with no ``raw_url`` cannot yield a key, yet the object is
    often present under an *other* extension or prefix (``IMG_7.MOV`` stored as
    ``IMG_7.mp4``). Deriving the key from the URL alone therefore reported
    ``on_s3=False`` -- i.e. "absent from S3" -- for objects that were sitting in
    the bucket. That is an absence-of-evidence read as evidence of absence.
    """
    if not s3_keys:
        return {}
    index: dict = {}
    for k in s3_keys:
        stem = os.path.splitext(os.path.basename(k))[0].lower()
        index.setdefault(stem, []).append(k)
    return index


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


def check_item(item: dict, tree_paths=None, s3_keys=None, s3_stems=None) -> dict:
    """Evaluate every ingest criterion for one manifest item."""
    name = basename_of(item)
    video = is_video(name)
    crit: dict[str, bool | None] = {}

    if video:
        raw = _present(item, "raw_url", "s3_url")
        key = s3_key_of(raw)
        if s3_keys is None:
            crit["on_s3"] = None
        elif key and key in s3_keys:
            crit["on_s3"] = True
        else:
            # No key derivable (usually a missing raw_url): fall back to the
            # basename stem before declaring the object absent.
            stem = os.path.splitext(name)[0].lower()
            crit["on_s3"] = bool(s3_stems and s3_stems.get(stem))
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


def _json_safe(obj):
    """Make ``summarise``'s output json-encodable.

    ``summarise`` keys its counters by ``(criterion, label)`` tuples so the text
    printer can unpack them. ``json.dumps`` rejects tuple keys outright, which
    made ``--json`` raise ``TypeError`` for every run. The internal shape is
    fine for the printer, so convert to ``"criterion:label"`` strings only on
    the way out rather than losing the structure everywhere.
    """
    if isinstance(obj, dict):
        return {
            (
                ":".join(str(part) for part in k) if isinstance(k, tuple) else k
            ): _json_safe(v)
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [_json_safe(v) for v in obj]
    return obj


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


DEFAULT_MAX_CACHE_AGE_S = 3600


def load_tree(
    cache_path: str | None,
    max_age_s: int = DEFAULT_MAX_CACHE_AGE_S,
    token: str | None = None,
    log=print,
) -> tuple[list | None, str]:
    """Resolve the repo path list, refusing to trust a stale cache.

    A cache older than ``max_age_s`` is treated as a hint, not ground truth: we
    re-fetch live and only fall back to the cache (with a noisy warning) if the
    network is unavailable.  This matters because a cache written *before* new
    frames were published made ``frame_on_github`` report those frames as
    absent -- a stale cache answering a question about the present.
    """
    cached = None
    cache_age = None
    if cache_path and os.path.exists(cache_path):
        try:
            with open(cache_path, encoding="utf-8") as fh:
                cached = json.load(fh)
            cache_age = time.time() - os.path.getmtime(cache_path)
        except (OSError, ValueError) as exc:
            log(f"tree cache unreadable ({exc}); ignoring it")

    fresh_enough = cache_age is not None and cache_age <= max_age_s
    if fresh_enough:
        return cached, f"cache (age {cache_age:.0f}s)"

    live = fetch_github_tree(token=token)
    if live is not None:
        if cache_age is not None:
            log(
                f"tree cache stale (age {cache_age:.0f}s > {max_age_s}s); used live tree"
            )
        return live, "live"

    if cached is not None:
        log(
            f"WARNING: live tree fetch failed and cache is stale "
            f"(age {cache_age:.0f}s); results depend on an out-of-date listing"
        )
        return cached, f"STALE cache (age {cache_age:.0f}s)"

    return None, "unavailable"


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


def _import_get_vault():
    """Import ``get_vault`` even when the autopilot root is not on sys.path.

    The vault lives beside the daemon root, not beside this script, so a plain
    ``from app.vault import get_vault`` only works when ``PYTHONPATH`` happens
    to include it. When it does not, the import raises and the checker silently
    degrades to ``on_s3=unknown`` for every video -- indistinguishable from a
    real auth failure at a glance. Resolve it explicitly instead of relying on
    the caller's environment.
    """
    try:
        from app.vault import get_vault  # noqa: PLC0415

        return get_vault
    except ImportError:
        pass

    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.environ.get("TRUESIGHT_AUTOPILOT_ROOT", ""),
        os.path.dirname(here),  # repo checked out inside the autopilot root
        "/opt/truesight_autopilot",
    ]
    for root in candidates:
        if not root:
            continue
        pkg = os.path.join(root, "app", "vault.py")
        if not os.path.exists(pkg):
            continue
        if root not in sys.path:
            sys.path.insert(0, root)
        from app.vault import get_vault  # noqa: PLC0415

        return get_vault

    raise ImportError("app.vault not found; set TRUESIGHT_AUTOPILOT_ROOT")


def _s3_credentials() -> dict:
    """Resolve S3 credentials from the vault.

    Uses the same keys as the daemon's own ``backfill_raw_url.py``. An earlier
    version probed ``vault.get_aws_credentials()``, which the vault does not
    implement -- so creds silently came back empty, the S3 client was
    anonymous, every listing failed, and all 1052 videos reported
    ``on_s3=unknown``. Never guess a vault method: use the keys the sibling
    tools actually use.
    """
    try:
        get_vault = _import_get_vault()
        vault = get_vault()
        ak = vault.get_value("aws_access_key_nelanco")
        sk = vault.get_value("aws_secret_key_nelanco")
        if ak and sk:
            return {
                "aws_access_key_id": str(ak).strip(),
                "aws_secret_access_key": str(sk).strip(),
            }
    except Exception:
        pass
    return {}


def fetch_s3_keys(bucket: str = DEFAULT_BUCKET, errors: list | None = None):
    """Return the set of S3 keys under raw/ and previews/, or None.

    ``errors`` (when given) collects a human-readable reason on failure, so an
    auth/network failure is never reported as the same ``unknown`` as an
    empty bucket. That conflation is what hid the bug for a whole session.
    """

    def _fail(msg):
        if errors is not None:
            errors.append(msg)
        return None

    try:
        import boto3  # noqa: PLC0415
    except Exception as exc:  # pragma: no cover - boto3 is a hard dep
        return _fail(f"boto3 unavailable: {exc}")

    creds = _s3_credentials()
    try:
        client = boto3.client("s3", **creds) if creds else boto3.client("s3")
    except Exception as exc:
        return _fail(f"S3 client construction failed: {exc}")

    keys = set()
    try:
        for prefix in ("raw/", "previews/"):
            pager = client.get_paginator("list_objects_v2")
            for page in pager.paginate(Bucket=bucket, Prefix=prefix):
                for obj in page.get("Contents") or []:
                    keys.add(obj["Key"])
    except Exception as exc:
        return _fail(f"S3 listing failed for bucket {bucket}: {exc}")
    return keys


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--manifest-dir", required=True)
    ap.add_argument("--farm", help="only this manifest (stem)")
    ap.add_argument("--tree-cache", help="file with a JSON list of repo paths")
    ap.add_argument(
        "--max-cache-age-s",
        type=int,
        default=DEFAULT_MAX_CACHE_AGE_S,
        help="re-fetch the tree when the cache is older than this (default 3600)",
    )
    ap.add_argument("--no-s3", action="store_true", help="skip the S3 listing")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--only-fail", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args(argv)

    tree, tree_source = load_tree(
        args.tree_cache, args.max_cache_age_s, token=os.environ.get("GITHUB_TOKEN")
    )
    if tree_source != "live":
        print(f"tree source: {tree_source}", file=sys.stderr)

    s3_errors: list = []
    s3_keys = None if args.no_s3 else fetch_s3_keys(errors=s3_errors)
    s3_stems = build_stem_index(s3_keys)

    rows = []
    for _name, items in load_manifests(args.manifest_dir, args.farm):
        for it in items:
            rows.append(check_item(it, tree, s3_keys, s3_stems))
    if args.limit:
        rows = rows[: args.limit]

    if args.json:
        print(
            json.dumps(_json_safe({"rows": rows, "summary": summarise(rows)}), indent=2)
        )
        return 0

    print(
        f"github tree : {'unavailable (unknown)' if tree is None else str(len(tree)) + ' paths'}"
    )
    if s3_keys is None:
        reason = f" -- {s3_errors[0]}" if s3_errors else ""
        print(f"s3 keys    : skipped (unknown){reason}")
    else:
        print(f"s3 keys    : {len(s3_keys)}")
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
