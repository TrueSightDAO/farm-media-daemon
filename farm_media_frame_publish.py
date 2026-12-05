"""Publish one frame shot per video from the frame index into GitHub.

The daemon extracts its Gemini frame samples into a temp dir and then deletes
them (``shutil.rmtree`` in farm_media_captions), so no frame image has ever
been retained.  The ingest checker requires a frame shot on GitHub for a video
to count as ingested, so every video currently fails that gate.

This tool closes the gap.  For each video with a recorded frame time it writes
one JPEG to ``<farm>/frames/<stem>_t<seconds>.jpg`` in ``farm-media-raw``.
Image source, cheapest first:

  1. the existing S3 thumbnail ``previews/<farm>/<stem>.jpg`` when present --
     already paid for, needs no ffmpeg and no Gemini call
  2. otherwise ffmpeg extracts the frame at the recorded ``t_s`` from ``raw_url``

Neither path calls Gemini, so publishing costs egress only.

Idempotent and resumable: a frame already present in the GitHub tree is
skipped, so re-running continues where it stopped.  ``--apply`` is required to
write anything.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request

GITHUB_RAW_REPO = "TrueSightDAO/farm-media-raw"
DEFAULT_BUCKET = "media.agroverse.shop"
S3_BASE = f"https://s3.us-east-1.amazonaws.com/{DEFAULT_BUCKET}"
FRAME_DIR = "frames"
VIDEO_EXTS = {".mov", ".mp4", ".m4v", ".avi", ".mkv", ".webm"}


def is_video(name: str) -> bool:
    return os.path.splitext(name)[1].lower() in VIDEO_EXTS


def stem_of(name: str) -> str:
    return os.path.splitext(os.path.basename(name))[0]


def frame_target_path(farm_id: str, stem: str, t_s: float) -> str:
    """Path inside farm-media-raw. ``_t<seconds>`` is what the checker matches."""
    return f"{farm_id}/{FRAME_DIR}/{stem}_t{float(t_s):.3f}.jpg"


def s3_preview_key(farm_id: str, stem: str) -> str:
    return f"previews/{farm_id}/{stem}.jpg"


def choose_source(has_preview: bool, has_raw_url: bool):
    """Cheapest usable source, or None when neither is available."""
    if has_preview:
        return "preview"
    if has_raw_url:
        return "extract"
    return None


def first_frame_by_file(frame_index_entries):
    """Earliest recorded frame time per ``(farm_id, file)``.

    Entries with a missing/non-numeric ``t_s`` are dropped rather than guessed --
    extracting at a fabricated timestamp would publish a wrong frame.
    """
    best = {}
    for e in frame_index_entries or []:
        farm = e.get("farm_id")
        name = e.get("file")
        t = e.get("t_s")
        if not farm or not name or t is None:
            continue
        try:
            t = float(t)
        except (TypeError, ValueError):
            continue
        key = (farm, os.path.basename(str(name)))
        if key not in best or t < best[key]:
            best[key] = t
    return best


def build_plan(
    frame_index_entries,
    tree_paths,
    preview_keys,
    raw_url_keys,
    limit=None,
    stats=None,
    raw_url_map=None,
):
    """Return the frames that still need publishing, never re-doing a done one.

    ``stats`` (an optional dict) is filled in with the reason each entry was
    dropped. Dropping them silently made a run that could not source any image
    for 183 of 819 videos look complete: the plan was non-empty, the exit code
    was 0, and the only trace of the gap was arithmetic in the caller's head.
    A caller can now say how many videos this tool structurally cannot cover.
    """
    plan = []
    if stats is not None:
        stats.update(
            {"videos": 0, "already_on_github": 0, "no_image_source": 0, "not_video": 0}
        )
    for (farm, fname), t_s in sorted(first_frame_by_file(frame_index_entries).items()):
        if stats is not None:
            stats["videos"] += 1
        if not is_video(fname):
            if stats is not None:
                stats["not_video"] += 1
            continue
        stem = stem_of(fname)
        path = frame_target_path(farm, stem, t_s)
        if path in tree_paths:
            if stats is not None:
                stats["already_on_github"] += 1
            continue
        source = choose_source(
            s3_preview_key(farm, stem) in preview_keys,
            (farm, fname) in raw_url_keys,
        )
        if source is None:
            if stats is not None:
                stats["no_image_source"] += 1
            continue
        plan.append(
            {
                "farm_id": farm,
                "file": fname,
                "stem": stem,
                "t_s": t_s,
                "path": path,
                "source": source,
                # Carry the manifest's own raw_url through to publish_one. It
                # used to be dropped here, so the extract branch fell back to a
                # constructed f"{S3_BASE}/raw/{farm}/{file}" -- and the farm id
                # is not always the S3 prefix ("paulo-la-do-sitio-para" lives
                # under raw/paulo-la-do-sitio/), so all 116 extract entries
                # 403'd and reported no_image. The URL was in the manifest the
                # whole time.
                "raw_url": (raw_url_map or {}).get((farm, fname), ""),
            }
        )
        if limit and len(plan) >= limit:
            break
    return plan


def fetch_url(url: str, timeout: int = 120) -> bytes | None:
    try:
        req = urllib.request.Request(
            url, headers={"User-Agent": "sophia-frame-publish"}
        )
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read()
    except Exception:
        return None


def extract_frame(raw_url: str, t_s: float, timeout: int = 180) -> bytes | None:
    """ffmpeg the frame at ``t_s`` into a temp jpg and return its bytes."""
    tmp = tempfile.mkdtemp(prefix="fm_frame_")
    jpg = os.path.join(tmp, "f.jpg")
    try:
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-y",
                "-ss",
                f"{float(t_s):.3f}",
                "-i",
                raw_url,
                "-frames:v",
                "1",
                "-q:v",
                "3",
                jpg,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
        if not os.path.exists(jpg) or os.path.getsize(jpg) == 0:
            return None
        with open(jpg, "rb") as fh:
            return fh.read()
    except Exception:
        return None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def put_github(
    repo: str, path: str, data: bytes, token: str, message: str, timeout: int = 90
):
    """Create/update one file via the contents API. Returns (ok, detail)."""
    url = f"https://api.github.com/repos/{repo}/contents/{path}"
    body = json.dumps(
        {
            "message": message,
            "content": base64.b64encode(data).decode(),
            "branch": "main",
        }
    ).encode()
    req = urllib.request.Request(
        url,
        data=body,
        method="PUT",
        headers={
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "sophia-frame-publish",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return True, r.status
    except Exception as e:
        detail = ""
        if hasattr(e, "read"):
            try:
                detail = e.read()[:200].decode(errors="replace")
            except Exception:
                detail = ""
        return False, f"{type(e).__name__}: {detail}"


def fetch_github_tree(repo: str = GITHUB_RAW_REPO, token: str | None = None):
    url = f"https://api.github.com/repos/{repo}/git/trees/main?recursive=1"
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "sophia-frame-publish",
        },
    )
    if token:
        req.add_header("Authorization", f"token {token}")
    with urllib.request.urlopen(req, timeout=60) as r:
        return [
            e["path"] for e in json.load(r).get("tree", []) if e.get("type") == "blob"
        ]


def preview_url_from_frame(path: str, repo: str = GITHUB_RAW_REPO) -> str:
    """Raw GitHub URL for a published frame shot.

    A video's ``preview_url`` is its frame shot on GitHub (governor decision
    2026-11-29), so publishing one frame satisfies BOTH the
    ``frame_on_github`` criterion and the ``preview_url`` leg of
    ``three_urls`` from a single upload.
    """
    return f"https://raw.githubusercontent.com/{repo}/main/{path}"


def frame_stem(path: str) -> str:
    """Recover the video stem from a frame path ``<farm>/frames/<stem>_t<sec>.jpg``."""
    base = os.path.basename(path)
    return base.rsplit("_t", 1)[0]


def apply_preview_urls(manifest_dir, published_paths, repo=GITHUB_RAW_REPO):
    """Write ``preview_url`` = the GitHub frame shot onto each published video.

    Only *empty* ``preview_url`` values are written, and only for video items
    (``is_video``).  Image manifests already carry 180 S3 preview URLs that are
    correct for images and must not be clobbered.

    Each manifest's original indentation is detected and reused so the diff is
    a one-line-per-item change instead of a whole-file reformat.

    Returns ``{file: url}`` describing what changed.
    """
    by_stem = {}
    for p in published_paths:
        by_stem.setdefault(frame_stem(p).lower(), preview_url_from_frame(p, repo))

    changes = {}
    for name in sorted(os.listdir(manifest_dir)):
        if not name.endswith(".json") or name == "frame_index.json":
            continue
        fp = os.path.join(manifest_dir, name)
        try:
            with open(fp, encoding="utf-8") as fh:
                raw = fh.read()
            doc = json.loads(raw)
        except Exception:
            continue
        touched = False
        for it in doc.get("items") or []:
            fn = str(it.get("file") or "")
            if not is_video(fn):
                continue
            if str(it.get("preview_url") or "").strip():
                continue
            url = by_stem.get(stem_of(fn).lower())
            if not url:
                continue
            it["preview_url"] = url
            changes[fn] = url
            touched = True
        if not touched:
            continue
        m = re.search(r"\n( +)\"", raw)
        indent = len(m.group(1)) if m else 2
        with open(fp, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=indent, ensure_ascii=False)
            fh.write("\n")
    return changes


def publish_one(
    entry, fetch_bytes, extract, put, repo, token, message="Add frame shot"
):
    """Fetch/extract one frame then upload it. Returns (status, detail)."""
    farm, stem, t_s = entry["farm_id"], entry["stem"], entry["t_s"]
    if entry["source"] == "preview":
        key = s3_preview_key(farm, stem)
        url = key if key.startswith("http") else f"{S3_BASE}/{key}"
        data = fetch_bytes(url)
    else:
        raw_url = entry.get("raw_url") or (
            f"{S3_BASE}/raw/{farm}/{entry['file']}" if entry.get("file") else ""
        )
        data = extract(raw_url, t_s)
    if not data:
        return "no_image", entry["path"]
    ok, detail = put(repo, entry["path"], data, token, f"{message}: {entry['path']}")
    return ("ok" if ok else "failed"), detail


def main(argv=None):
    ap = argparse.ArgumentParser(description="Publish video frame shots to GitHub.")
    ap.add_argument(
        "--manifest-dir", default="/opt/truesight_autopilot/farm_media_manifests"
    )
    ap.add_argument("--frame-index", default=None)
    ap.add_argument("--repo", default=GITHUB_RAW_REPO)
    ap.add_argument("--token-env", default="TRUESIGHT_DAO_AUTOPILOT")
    ap.add_argument("--bucket", default=DEFAULT_BUCKET)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument(
        "--apply", action="store_true", help="write to GitHub (default: plan only)"
    )
    args = ap.parse_args(argv)

    fidx = args.frame_index or os.path.join(args.manifest_dir, "frame_index.json")
    with open(fidx, encoding="utf-8") as fh:
        entries = json.load(fh).get("frame_index") or []

    token = os.environ.get(args.token_env, "")
    tree = set(fetch_github_tree(args.repo, token or None))

    raw_url_keys = set()
    raw_url_map = {}
    for name in os.listdir(args.manifest_dir):
        if not name.endswith(".json") or name == "frame_index.json":
            continue
        farm = os.path.splitext(name)[0]
        try:
            with open(os.path.join(args.manifest_dir, name), encoding="utf-8") as fh:
                items = json.load(fh).get("items") or []
        except Exception:
            continue
        for it in items:
            url = (it.get("raw_url") or "").strip()
            if url:
                key = (farm, os.path.basename(str(it.get("file", ""))))
                raw_url_keys.add(key)
                raw_url_map[key] = url

    # previews are enumerated from S3 when creds are available
    preview_keys = set()
    try:
        sys.path.insert(0, "/opt/truesight_autopilot")
        from app.vault import get_vault  # type: ignore
        import boto3  # type: ignore

        v = get_vault()
        s3 = boto3.client(
            "s3",
            region_name="us-east-1",
            aws_access_key_id=str(v.get_value("aws_access_key_nelanco")).strip(),
            aws_secret_access_key=str(v.get_value("aws_secret_key_nelanco")).strip(),
        )
        for page in s3.get_paginator("list_objects_v2").paginate(
            Bucket=args.bucket, Prefix="previews/"
        ):
            for o in page.get("Contents", []):
                preview_keys.add(o["Key"])
    except Exception as e:
        print(
            f"WARN: no S3 preview listing ({type(e).__name__}) — will extract via ffmpeg"
        )

    stats = {}
    plan = build_plan(
        entries,
        tree,
        preview_keys,
        raw_url_keys,
        args.limit or None,
        stats,
        raw_url_map,
    )
    by_src = {}
    for p in plan:
        by_src[p["source"]] = by_src.get(p["source"], 0) + 1
    print(f"frame_index entries: {len(entries)}")
    print(f"already on GitHub : {len(tree)} paths")
    print(f"videos in index   : {stats.get('videos', 0)}")
    print(f"  already framed  : {stats.get('already_on_github', 0)}")
    print(f"  to publish      : {len(plan)}  {by_src}")
    unsourced = stats.get("no_image_source", 0)
    if unsourced:
        print(
            f"  UNPUBLISHABLE   : {unsourced} video(s) have neither an S3 preview nor "
            "a raw_url, so no frame can be sourced for them and this run can never "
            "cover them -- they need a raw_url backfill (backfill_raw_url.py) first",
            file=sys.stderr,
        )

    if not plan:
        return 0
    if not args.apply:
        for p in plan[:10]:
            print(f"  would publish {p['path']}  (from {p['source']})")
        print("dry-run: pass --apply to upload")
        return 0
    if not token:
        print(f"ERROR: {args.token_env} not set", file=sys.stderr)
        return 2

    counts = {"ok": 0, "failed": 0, "no_image": 0}
    published = []
    problems = []
    for i, entry in enumerate(plan, 1):
        status, detail = publish_one(
            entry, fetch_url, extract_frame, put_github, args.repo, token
        )
        counts[status] = counts.get(status, 0) + 1
        if status == "ok":
            published.append(entry["path"])
        else:
            # Keep the reason. publish_one already returned it; discarding it
            # left "failed=5 no_image=116" on the last bulk run with no way to
            # tell which files they were or why, so the tail was untriageable
            # without re-running the whole plan.
            problems.append((status, entry["path"], entry.get("source", ""), detail))
        if i % 25 == 0 or status != "ok":
            print(f"  ...{i}/{len(plan)} {counts}")
    print(
        f"published ok={counts['ok']} failed={counts['failed']} no_image={counts['no_image']}"
    )
    if problems:
        print(
            f"\nUNRESOLVED ({len(problems)}) -- re-run with --limit/--apply to retry:"
        )
        for status, path, source, detail in problems:
            print(f"  {status:<9} {path}  [source={source or 'n/a'}]  {detail}")
    # One upload satisfies two criteria: the frame shot IS this video's
    # preview_url, so record it on the manifest immediately after publishing.
    changes = apply_preview_urls(args.manifest_dir, published, args.repo)
    print(f"preview_url written on {len(changes)} manifest items")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
