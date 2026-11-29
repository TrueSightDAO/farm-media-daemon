#!/usr/bin/env python3
"""farm-media-describe -- background transcription + per-frame object index.

Two passes, both driven by the committed manifests (farm_media_manifests):

  transcribe  video audio -> `transcription`, multilingual (EN/ZH/PT), and
              `transcription_status` / `transcription_language` / `_model` /
              `_at_utc`. Reuses farm_media_captions.transcribe_via_whisper when
              present; otherwise a local faster-whisper call with the same shape.

  frame-index vision pass -> reuses farm_media_captions.visual_one(force=True)
              so entries that already hold a `visual_description` (pre
              2026-11-26) still gain the `frame_index` rows. Then a GLOBAL,
              queryable `frame_index/` artifact is written: one row per sampled
              frame carrying the S3 URL, timestamp, cacao visibility/stage and
              observed objects, so footage can be retrieved by "which clip has a
              drying bed at 12s" without opening 1,022 manifests.

Design rules honored here (DESIGN.md / MEDIA_ARCHIVE_PIPELINE.md):
  * Idempotent -- re-runs never re-bill Gemini and never re-run whisper on a
    `done` row. Only absent/pending work is claimed.
  * Never writes to GitHub. Manifests are registry-only via the Contents API at
    promote time; this daemon writes local JSON and the index artifact only.
  * No partial sidecar mutation on error: failures are recorded and retried up
    to the existing attempt cap.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import farm_media_captions as caps  # noqa: E402

# Languages we expect in farm footage. "auto" lets whisper detect per clip,
# which is what we want now that EN / ZH / PT are all in the corpus.
DEFAULT_LANGS = "auto"
VIDEO_EXTS = (".mov", ".mp4", ".m4v", ".avi")
# Statuses that mean "nothing left to do" for the transcription pass.
TRANSCRIBE_TERMINAL = {"done", "no_speech", "silent", "missing"}
INDEX_ARTIFACT = "frame_index.json"


# --------------------------------------------------------------------------
# manifest IO
# --------------------------------------------------------------------------
def is_video(item: dict) -> bool:
    return str(item.get("file") or "").lower().endswith(VIDEO_EXTS)


def load_manifests(manifest_dir: str) -> dict:
    """farm_id -> parsed manifest. index.json is metadata, not a manifest."""
    out = {}
    for path in sorted(glob.glob(os.path.join(manifest_dir, "*.json"))):
        name = os.path.basename(path)
        if name in ("index.json", INDEX_ARTIFACT):
            continue
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError) as exc:
            print(f"  skip {name}: {exc}", file=sys.stderr)
            continue
        if isinstance(data.get("items"), list):
            out[name[: -len(".json")]] = data
    return out


def save_manifest(manifest_dir: str, farm_id: str, data: dict) -> None:
    path = os.path.join(manifest_dir, f"{farm_id}.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2, sort_keys=False)
        fh.write("\n")
    os.replace(tmp, path)


# --------------------------------------------------------------------------
# pass 1 -- transcription
# --------------------------------------------------------------------------
def needs_transcription(item: dict) -> bool:
    if not is_video(item):
        return False
    status = str(item.get("transcription_status") or "").lower()
    if status in TRANSCRIBE_TERMINAL:
        return False
    # A non-empty transcript is itself proof the work is done, even when the
    # status field was never backfilled.
    if (item.get("transcription") or "").strip():
        return False
    return True


_S3_CLIENT = None


def _env(name: str) -> str:
    """Read a var from the environment or the autopilot .env (no value logging)."""
    if os.environ.get(name):
        return os.environ[name]
    for candidate in ("/opt/truesight_autopilot/.env", os.path.join(HERE, ".env")):
        if not os.path.exists(candidate):
            continue
        with open(candidate, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                if k.strip() == name:
                    return v.strip().strip('"').strip("'")
    return ""


def _s3():
    global _S3_CLIENT
    if _S3_CLIENT is None:
        import boto3  # lazy

        _S3_CLIENT = boto3.client(
            "s3",
            aws_access_key_id=_env("AWS_ACCESS_KEY_ID_NELANCO"),
            aws_secret_access_key=_env("AWS_SECRET_ACCESS_KEY_NELANCO"),
            region_name=_env("AWS_DEFAULT_REGION_NELANCO") or "us-east-1",
        )
    return _S3_CLIENT


def _bucket() -> str:
    return _env("FARM_MEDIA_BUCKET") or "media.agroverse.shop"


def resolve_s3_url(item: dict, manifest_keys=None) -> str:
    """Best URL for an item's video: explicit field, else basename in raw/.

    Only ~10% of manifest items carry `raw_url`, so a basename lookup against
    raw/<namespace>/ is required for the rest. `manifest_keys` is an optional
    pre-built {basename -> key} map to avoid re-listing the bucket per item.
    """
    url = item.get("raw_url") or item.get("preview_url")
    if url:
        return url
    base = os.path.basename(str(item.get("file") or ""))
    if not base:
        return ""
    if manifest_keys is not None:
        key = manifest_keys.get(base)
        if key:
            return f"https://s3.amazonaws.com/{_bucket()}/{key}"
        return ""
    return ""


def build_key_map() -> dict:
    """{basename -> s3 key} over raw/ and previews/ (one bucket listing)."""
    s3, bucket, out = _s3(), _bucket(), {}
    paginator = s3.get_paginator("list_objects_v2")
    for prefix in ("raw/", "previews/"):
        for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
            for obj in page.get("Contents") or []:
                key = obj["Key"]
                base = os.path.basename(key)
                # raw/ wins over previews/ (previews are transcoded copies).
                if base not in out or key.startswith("raw/"):
                    out[base] = key
    return out


def transcribe_one(item: dict, model: str, language: str, manifest_keys=None) -> bool:
    """Transcribe one manifest item in place. True when the dict changed.

    Uses transcribe_bilingual so the ORIGINAL language survives: farm footage is
    a mix of English, Mandarin and Portuguese, and whisper's translate mode
    discards the source words. We keep the native script in `transcription` and
    the English rendering in `transcription_en`.
    """
    import tempfile

    url = resolve_s3_url(item, manifest_keys)
    if not url:
        item["transcription_status"] = "missing"
        item["transcription_error"] = "no raw_url/preview_url and no S3 basename match"
        return True

    tmp = ""
    try:
        import urllib.request

        suffix = os.path.splitext(str(item.get("file") or ""))[1] or ".mp4"
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as fh:
            tmp = fh.name
        urllib.request.urlretrieve(url, tmp)
        res = caps.transcribe_bilingual(tmp, model_name=model, language=language)
    except Exception as exc:  # noqa: BLE001 - one clip must never kill the run
        item["transcription_error"] = f"{type(exc).__name__}: {exc}"[:300]
        return True
    finally:
        if tmp and os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass

    native = (res.get("text_native") or "").strip()
    english = (res.get("text_en") or "").strip()
    detected = (res.get("lang") or "").lower() or None

    item["transcription"] = native or english
    if native and english and native != english:
        item["transcription_en"] = english
    else:
        item.pop("transcription_en", None)
    item["transcription_language"] = detected or caps.LANG_AUTO
    item["transcription_status"] = "done" if (native or english) else "no_speech"
    item["transcription_model"] = model
    item["transcribed_at_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    item.pop("transcription_error", None)
    return True


# --------------------------------------------------------------------------
# pass 2 -- per-frame object index
# --------------------------------------------------------------------------
def needs_frame_index(item: dict) -> bool:
    if not is_video(item):
        return False
    fi = item.get("frame_index")
    if isinstance(fi, list) and fi:
        return False
    if int(item.get("visual_attempts") or 0) >= caps.VISUAL_MAX_ATTEMPTS:
        return False
    return True


def build_frame_index(manifests: dict, farm_id_hint=None) -> dict:
    """Flatten every manifest's per-frame rows into one queryable artifact.

    Shape:
      {"generated_at_utc": ..., "clips": N, "frames": N,
       "frame_index": [ {farm_id, file, t_s, cacao_visible, cacao_stage,
                         objects[], caption, raw_url} ... ]}
    """
    rows = []
    for farm_id, data in sorted(manifests.items()):
        for item in data.get("items") or []:
            fi = item.get("frame_index")
            if not isinstance(fi, list) or not fi:
                continue
            url = item.get("raw_url") or item.get("preview_url")
            for row in fi:
                if not isinstance(row, dict):
                    continue
                rows.append(
                    {
                        "farm_id": farm_id,
                        "file": item.get("file"),
                        "t_s": row.get("t_s"),
                        "cacao_visible": bool(row.get("cacao_visible")),
                        "cacao_stage": row.get("cacao_stage")
                        or item.get("cacao_stage"),
                        "objects": row.get("objects") or [],
                        "caption": row.get("caption"),
                        "raw_url": url,
                    }
                )
    rows.sort(key=lambda r: (r["farm_id"], str(r["file"]), r["t_s"] or 0))
    return {
        "generated_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "clips": len({(r["farm_id"], r["file"]) for r in rows}),
        "frames": len(rows),
        "frame_index": rows,
    }


# --------------------------------------------------------------------------
# search helper -- the whole point of the index
# --------------------------------------------------------------------------
def search_frame_index(index: dict, term: str, farm_id=None, cacao_only=False) -> list:
    t = term.strip().lower()
    out = []
    for row in index.get("frame_index") or []:
        if farm_id and row.get("farm_id") != farm_id:
            continue
        if cacao_only and not row.get("cacao_visible"):
            continue
        hay = " ".join(
            [str(row.get("caption") or ""), " ".join(row.get("objects") or [])]
        ).lower()
        if t and t not in hay:
            continue
        out.append(row)
    return out


# --------------------------------------------------------------------------
# driver
# --------------------------------------------------------------------------
def run(
    manifest_dir: str,
    model: str,
    language: str,
    vision_model: str,
    limit: int,
    passes: str,
    dry_run: bool,
    index_path: str,
    max_usd: float = 0.0,
) -> dict:
    manifests = load_manifests(manifest_dir)

    # A missing/empty manifest dir used to yield a cheerful exit 0 with
    # "manifests": 0 -- the timer would then run forever doing nothing while
    # systemd reported success. That is exactly the silent-daemon failure this
    # unit exists to avoid, so treat it as a hard error instead.
    if not manifests:
        return {
            "manifests": 0,
            "error": f"no manifests found in {manifest_dir!r}",
        }
    report = {
        "manifests": len(manifests),
        "transcribed": 0,
        "transcribe_failed": 0,
        "indexed": 0,
        "index_failed": 0,
        "touched": [],
        "usd_estimated": 0.0,
        "usd_cap": float(max_usd or 0.0),
        "usd_cap_hit": False,
    }

    if "transcribe" in passes:
        manifest_keys = None
        if not dry_run:
            try:
                manifest_keys = build_key_map()
            except Exception as exc:  # noqa: BLE001
                print(f"  S3 key map unavailable: {exc}", file=sys.stderr)
        budget = limit
        for farm_id, data in manifests.items():
            changed = False
            for item in data.get("items") or []:
                if budget is not None and budget <= 0:
                    break
                if not needs_transcription(item):
                    continue
                label = f"{farm_id}/{item.get('file')}"
                if dry_run:
                    report["transcribed"] += 1
                    report.setdefault("would", []).append(label)
                else:
                    if transcribe_one(item, model, language, manifest_keys):
                        changed = True
                        ok = item.get("transcription_status") == "done"
                        report["transcribed" if ok else "transcribe_failed"] += 1
                        report["touched"].append(label)
                if budget is not None:
                    budget -= 1
            if changed:
                save_manifest(manifest_dir, farm_id, data)

    if "index" in passes:
        budget = limit
        # Hard spend ceiling. Cost was bounded by VISUAL_MAX_ATTEMPTS per clip,
        # but NOTHING bounded dollars: --limit caps clips per tick, not money.
        # Checked BEFORE the call, so the ceiling can never be blown by one
        # call's worth. Without this a mis-set --limit spends quietly.
        usd_cap = float(max_usd or 0.0)
        usd_spent = 0.0
        capped = False
        for farm_id, data in manifests.items():
            if capped:
                break
            changed = False
            for item in data.get("items") or []:
                if budget is not None and budget <= 0:
                    break
                if not needs_frame_index(item):
                    continue
                label = f"{farm_id}/{item.get('file')}"
                if dry_run:
                    report["indexed"] += 1
                    report.setdefault("would", []).append(f"{label} [index]")
                else:
                    if usd_cap > 0 and usd_spent + caps.INDEX_CALL_USD_EST > usd_cap:
                        report["usd_cap_hit"] = True
                        capped = True
                        print(
                            f"  usd cap reached: spent ${usd_spent:.4f} of "
                            f"${usd_cap:.4f}, stopping before {label}",
                            file=sys.stderr,
                        )
                        break
                    if caps.visual_one(item, vision_model, dense=True, force=True):
                        changed = True
                        ok = bool(item.get("frame_index"))
                        report["indexed" if ok else "index_failed"] += 1
                        report["touched"].append(f"{label} [index]")
                    usd_spent += caps.INDEX_CALL_USD_EST
                    report["usd_estimated"] = round(usd_spent, 6)
                if budget is not None:
                    budget -= 1
            if changed:
                save_manifest(manifest_dir, farm_id, data)

    if not dry_run:
        idx = build_frame_index(load_manifests(manifest_dir))
        os.makedirs(os.path.dirname(index_path) or ".", exist_ok=True)
        with open(index_path, "w", encoding="utf-8") as fh:
            json.dump(idx, fh, ensure_ascii=False)
            fh.write("\n")
        report["index_frames"] = idx["frames"]
        report["index_clips"] = idx["clips"]
        report["index_path"] = index_path

    return report


def _captions_cfg(config_path: str) -> dict:
    cfg = {}
    if config_path and os.path.exists(config_path):
        try:
            import yaml

            with open(config_path, encoding="utf-8") as fh:
                cfg = (yaml.safe_load(fh) or {}).get("captions") or {}
        except Exception:  # noqa: BLE001 - config is optional
            cfg = {}
    return cfg


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="transcribe + frame-index farm media")
    ap.add_argument(
        "--manifest-dir",
        default=os.environ.get(
            "FARM_MEDIA_MANIFEST_DIR", "/opt/truesight_autopilot/farm_media_manifests"
        ),
    )
    ap.add_argument("--config", default=os.environ.get("FARM_MEDIA_CONFIG", ""))
    ap.add_argument("--model", default="")
    ap.add_argument("--language", default="")
    ap.add_argument("--vision-model", default="")
    ap.add_argument("--passes", default="transcribe,index")
    ap.add_argument(
        "--limit", type=int, default=0, help="max items per pass (0 = no cap)"
    )
    ap.add_argument("--index-path", default="")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument(
        "--max-usd",
        type=float,
        default=float(os.environ.get("FARM_MEDIA_MAX_USD") or 0),
        help=(
            "Hard ceiling on ESTIMATED Gemini spend for the index pass, in USD. "
            "Checked before each call so it cannot be exceeded by one call's worth. "
            "0 (default) = no ceiling."
        ),
    )
    ap.add_argument("--search", default="", help="query the existing index and exit")
    ap.add_argument("--search-farm", default="")
    ap.add_argument("--cacao-only", action="store_true")
    args = ap.parse_args(argv)

    cfg = _captions_cfg(args.config)
    index_path = args.index_path or os.path.join(args.manifest_dir, INDEX_ARTIFACT)

    if args.search:
        if not os.path.exists(index_path):
            print(f"no index at {index_path}", file=sys.stderr)
            return 2
        with open(index_path, encoding="utf-8") as fh:
            idx = json.load(fh)
        hits = search_frame_index(
            idx, args.search, args.search_farm or None, args.cacao_only
        )
        for row in hits:
            print(
                f"{row['farm_id']}/{row['file']} @ {row['t_s']}s "
                f"stage={row['cacao_stage']} objects={','.join(row['objects'])} :: {row['caption']}"
            )
        print(f"\n{len(hits)} frame(s) matched")
        return 0

    # Guard at the entry point: an empty/missing manifest dir used to exit 0
    # with "manifests": 0, so the timer would tick forever doing nothing while
    # systemd reported success. Refuse to look healthy instead.
    if not args.dry_run and not load_manifests(args.manifest_dir):
        print(
            f"ERROR: no manifests found in {args.manifest_dir!r} -- refusing to "
            "report success. Check FARM_MEDIA_MANIFEST_DIR / mount.",
            file=sys.stderr,
        )
        return 2

    report = run(
        manifest_dir=args.manifest_dir,
        model=args.model or cfg.get("model") or "base",
        language=args.language or cfg.get("language") or DEFAULT_LANGS,
        vision_model=args.vision_model or cfg.get("vision_model") or "",
        limit=args.limit if args.limit > 0 else None,
        passes={p.strip() for p in args.passes.split(",") if p.strip()},
        dry_run=args.dry_run,
        index_path=index_path,
        max_usd=args.max_usd,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
