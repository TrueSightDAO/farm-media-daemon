#!/usr/bin/env python3
"""Farm Media Captions -- pt->en transcripts, WebVTT captions & descriptions (MAP).

Per governor directive (2026-09-07): before a farm video ships to YouTube,
transcribe its (typically Portuguese) audio and translate to English with
faster-whisper (task="translate"), write a WebVTT caption file beside the MP4,
and make the English translation the video description. After upload the .vtt
is attached as a real YouTube caption track (toggleable, searchable -- no
burned pixels). Already-uploaded videos get the same treatment via backfill.

When the sidecar carries GPS the description gains a 3rd location line
("\U0001f4cd Place, Region") reverse-geocoded from the Google Geocoding API
(see farm_media_geo.py); the resolved place is stored back in the sidecar as
place_name / place_address / place_id. Runs only when a Maps key is present.

Design notes
------------
* This worker is deliberately separate from the upload daemon, mirroring how
  farm_media_archive.py sits apart: whisper is CPU/memory-heavy per file and
  the daemon stays dumb (DESIGN.md principles 1 & 7). It ENRICHES sidecars in
  place; the dumb daemon then just uploads whatever the sidecar says.
* Heavy imports (faster_whisper, googleapiclient) are lazy -- the pure helpers
  (VTT building, description assembly) stay importable/testable anywhere.
* Resume-safe: a sidecar that already has `transcript_en` / `caption_track` is
  skipped, so re-runs and interrupted backfills are cheap.
"""

from __future__ import annotations

import argparse
import base64
import json
import logging
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

import yaml

try:
    import farm_media_geo as geo
except Exception:  # pragma: no cover - importable standalone
    geo = None

LOG = logging.getLogger("farm_media_captions")

DESC_MAX_CHARS = 4400  # YouTube description cap is 5000; keep margin.

# --- media source resolution (2026-11-29) ---------------------------------
# 1,231 of 1,525 manifest items carry no raw_url/preview_url, so the visual /
# frame-index pass bailed with "no raw_url/preview_url" on every one of them:
# 0 of 1,022 videos had ever been indexed. The originals are nonetheless on
# local disk (/media), so resolve there as a fallback.
#
# Safety: a basename is only trusted when it is UNIQUE under the media root AND
# its sha256 matches the manifest. Footage is attributed to a farm plot, so a
# wrong match would put one grower's cacao in another's lineage -- ambiguous or
# mismatched files are refused, never guessed.
MEDIA_LOCAL_ROOT = os.environ.get("FARM_MEDIA_LOCAL_ROOT", "/media")
_MEDIA_SKIP_DIRS = ("duplicates",)
_media_index_cache = {}


def _local_media_index(root=None):
    """basename -> [absolute paths], built once per process."""
    root = root or MEDIA_LOCAL_ROOT
    if root in _media_index_cache:
        return _media_index_cache[root]
    idx = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _MEDIA_SKIP_DIRS]
        for fn in filenames:
            idx.setdefault(fn, []).append(os.path.join(dirpath, fn))
    _media_index_cache[root] = idx
    return idx


def _sha256_file(path, chunk=1 << 20):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(chunk), b""):
            h.update(block)
    return h.hexdigest()


def resolve_media_source(entry, index=None):
    """Return (source, error). source is a URL or a verified local path.

    Precedence: raw_url -> preview_url -> unique on-disk basename. An error
    string is returned (and no source) when the file cannot be resolved
    unambiguously, so the caller records why instead of silently skipping.
    """
    url = entry.get("raw_url") or entry.get("preview_url")
    if url:
        return url, ""
    name = (entry.get("file") or "").strip()
    if not name:
        return "", "no raw_url/preview_url and no file name"
    idx = index if index is not None else _local_media_index()
    hits = idx.get(name) or []
    if not hits:
        return "", f"no raw_url/preview_url and {name!r} not on disk"
    if len(hits) > 1:
        # Never guess: attribution would be arbitrary.
        return "", f"ambiguous: {len(hits)} local copies of {name!r}"
    path = hits[0]
    want = (entry.get("sha256") or "").strip().lower()
    if want:
        try:
            got = _sha256_file(path).lower()
        except OSError as exc:
            return "", f"local read failed for {name!r}: {exc}"
        if got != want:
            return "", f"sha256 mismatch for local {name!r}"
    return path, ""


DEFAULT_LANG = "pt"  # legacy forced default; "auto" = let whisper detect
LANG_AUTO = "auto"
# Per-language cap inside the description. Both tracks must survive: the old
# single [:DESC_MAX_CHARS] truncation would cut the English away entirely when
# the native transcript was long, defeating the point of keeping both.
TRANSCRIPT_BLOCK_MAX = 1600

LANG_NAMES = {
    "zh": "Chinese",
    "cmn": "Chinese",
    "yue": "Cantonese",
    "pt": "Portuguese",
    "en": "English",
    "es": "Spanish",
    "fr": "French",
    "de": "German",
    "it": "Italian",
    "ja": "Japanese",
    "ko": "Korean",
    "ru": "Russian",
    "ar": "Arabic",
    "hi": "Hindi",
    "id": "Indonesian",
    "nl": "Dutch",
}
BACKOFF_S = 30


# --------------------------------------------------------------------------- pure helpers
def _clip_block(text, limit: int = TRANSCRIPT_BLOCK_MAX) -> str:
    """Trim one language's transcript to its own budget, with a visible marker.

    Per-block (not one global) so a long Chinese transcript cannot evict the
    English one -- both are the point.
    """
    t = (text or "").strip()
    if not t or len(t) <= limit:
        return t
    return t[:limit].rstrip() + " \u2026"


def _ts(seconds: float) -> str:
    """Format seconds as WebVTT cue timestamp (HH:MM:SS.mmm)."""
    ms = int(round(seconds * 1000))
    h, rem = divmod(ms, 3600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def build_vtt(segments) -> str:
    """Render whisper segments to a WebVTT document. Segments must be objects
    with .start/.end/.text (faster-whisper) or dicts with the same keys."""
    cues = []
    for seg in segments:
        start = seg.start if hasattr(seg, "start") else seg["start"]
        end = seg.end if hasattr(seg, "end") else seg["end"]
        text = (seg.text if hasattr(seg, "text") else seg["text"]).strip()
        if not text:
            continue
        cues.append(f"{_ts(start)} --> {_ts(end)}\n{text}")
    if not cues:
        return "WEBVTT\n\n"  # no speech
    return "WEBVTT\n\n" + "\n\n".join(cues) + "\n"


def build_description(
    transcript: str,
    existing: str = "",
    place: str = "",
    visual: str = "",
    native: str = "",
    native_lang: str = "",
    native_langs=None,
) -> str:
    """The video description is the English translation (governor directive).

    Layout (governor, 2026-09-07; visual line added 2026-10-25): context intro,
    then a place line, then the visual gist, then the English translation. The
    place and visual lines are omitted when absent; the context intro is kept
    when the transcript is empty (no speech / instrumental clip). A non-English
    spoken language is kept verbatim, labelled, ahead of the English translation
    (governor, 2026-11-26) -- index both languages, don't discard the source. Visual sits
    before the transcript because it is scene-setting -- for a silent clip it
    IS the description.
    """
    t = _clip_block(transcript)
    nat = _clip_block(native)
    ex = (existing or "").strip()
    pl = (place or "").strip()
    vi = (visual or "").strip()
    parts = []
    if ex:
        parts.append(ex)
    if pl:
        # Pin location when a farm video actually has one (fallback: no line).
        parts.append("\U0001f4cd " + pl)  # U+1F4CD location pin
    if vi:
        parts.append(vi)
    if nat:
        # The spoken language comes BEFORE the English translation: a reader of
        # that language should not have to scroll past a translation of their
        # own words, and this keeps the source legible for retrieval.
        names = []
        for code in native_langs or [native_lang]:
            nm = LANG_NAMES.get((code or "").lower(), (code or "").upper())
            if nm and nm not in names:
                names.append(nm)
        if len(names) > 1:
            # Code-switched clip: say so, rather than labelling a mix as one
            # language and misrepresenting what the speaker actually said.
            label = "\u2014 mixed transcript (" + ", ".join(names) + ") \u2014\n"
        else:
            label = ("\u2014 " + names[0] + " transcript \u2014\n") if names else ""
        parts.append(label + nat)
    if t:
        parts.append(t)
    if not parts:
        return ""
    return "\n\n".join(parts)[:DESC_MAX_CHARS]


# --------------------------------------------------------------- vision stage
# Governor directive (2026-10-25): a video's description should carry what is
# VISIBLE, not only what is said. Many farm clips carry no speech at all, so a
# transcript-only description left them effectively uncaptioned.
#
# Gemini Flash reads ~3 frames sampled across the clip; ffmpeg pulls those
# frames straight from the S3 URL (no full download). Results land in the
# sidecar as `visual_description` plus structured shot-list fields, and the
# composed `description` gains the visual gist.
#
# IDEMPOTENCE IS THE POINT: a clip that already has `visual_description` is
# skipped, so restarts and re-runs never re-bill. Failures bump
# `visual_attempts` and stop after VISUAL_MAX_ATTEMPTS so one broken clip
# cannot burn budget forever.
#
# MODEL NOTES (learned the hard way against the live API):
#   * gemini-2.5-flash is 404 for new project keys -- do not "fix" this by
#     reverting to it.
#   * The 3.x thinking models SILENTLY TRUNCATE the caption because
#     thoughtsTokenCount eats the output budget, while still reporting
#     finishReason=STOP. Hence thinkingBudget=0 below; without it you get
#     half-sentences that look like success.
VISION_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models"
VISION_MODEL = os.environ.get("FARM_MEDIA_GEMINI_MODEL", "gemini-3-flash-preview")
VISUAL_FRAME_FRACS = (0.15, 0.50, 0.85)

# --- spend accounting ------------------------------------------------------
# Measured on this box 2026-11-29 via the FREE countTokens endpoint: one dense
# 12-frame index call is 13,239 input tokens (12 x 1,100 image + 39 prompt) and
# produces ~1,200 tokens of per-frame JSON. Priced at Gemini 3 Flash Preview
# $0.50/M input, $3.00/M output (the conservative end of quoted pricing).
# These are ESTIMATES used only to enforce a ceiling -- they are deliberately
# rounded up so the cap errs toward stopping early, never toward overspending.
INDEX_INPUT_TOKENS = 13239
INDEX_OUTPUT_TOKENS_EST = 1200
USD_PER_MTOK_INPUT = 0.50
USD_PER_MTOK_OUTPUT = 3.00
INDEX_CALL_USD_EST = round(
    INDEX_INPUT_TOKENS * USD_PER_MTOK_INPUT / 1_000_000
    + INDEX_OUTPUT_TOKENS_EST * USD_PER_MTOK_OUTPUT / 1_000_000,
    6,
)
VISUAL_MAX_ATTEMPTS = 3
VIDEO_EXTS = (".mp4", ".mov", ".m4v")

# Dense sampling for the frame index (2026-11-26): the three fracs above give a
# gist but are far too sparse to answer "which frames have cacao in frame" --
# a 3s pan of a drying bed and a 30s talking-head clip both collapse to one
# boolean. We now sample enough frames to cover the clip and keep a per-frame
# verdict bound to its real timestamp.
FRAME_INDEX_FPS = 1.0
FRAME_INDEX_MAX_FRAMES = 12
FRAME_INDEX_MIN_GAP_S = 0.5

# Observable stage -- what a camera can actually see. Deliberately NOT a
# commercial grade: bulk vs gourmet is assigned at fermentation/drying from bean
# size, fermentation index, defect count and moisture (a hand cut test) and is
# not visible in footage. Grade belongs to the LOT in the ledger
# (Agroverse Cacao Category Pricing); media points at the lot, never restates it.
CACAO_STAGES = (
    "whole_pod",
    "wet_beans",
    "fermenting",
    "drying",
    "dried_beans",
    "roasted",
    "nibs",
    "liquor",
    "bar",
    "powder",
)
VISUAL_PROMPT = (
    "These are {n} frames sampled in order from ONE short handheld video. "
    "Frames are numbered from 0 in the order given. Describe only what is "
    "visibly true in the frames. Do not "
    "speculate about intent, emotion, off-screen activity, or names.\n\n"
    "Return JSON with:\n"
    '- "description": one or two plain sentences giving the visual gist.\n'
    '- "framing": "wide" | "medium" | "close" | "mixed"\n'
    '- "setting": "indoor" | "outdoor" | "mixed"\n'
    '- "subjects": short lowercase tags for who/what is visible.\n'
    '- "product_in_frame": true only if cacao product (beans, nibs, bars, '
    "pouches, bags or boxes of product) is identifiable; false if only "
    "people, environment or generic packaging.\n"
    '- "frame_index": one entry per sampled frame, in the order given, each '
    'with "index" (0-based), "cacao_visible" (true only if cacao beans or a '
    'cacao product are actually visible in THAT frame), "cacao_stage" '
    '(the observable stage in that frame), "objects" (short lowercase '
    "tags for the countable things actually visible in THAT frame -- e.g. "
    "person, machete, fermentation_box, drying_bed, jute_sack, truck, "
    "cacao_pod, cacao_bean, scale, notebook; [] if nothing identifiable) and "
    "caption (one short plain sentence for that single frame).\n"
    '- "cacao_stage": the stage for the clip as a whole -- observable only: '
    "whole_pod|wet_beans|fermenting|drying|dried_beans|roasted|nibs|liquor|bar"
    '|powder, else "none". Never a grade (bulk/gourmet): that is not visible '
    "in footage and must not be guessed.\n"
    '- "camera": "handheld" | "static" | "unclear"'
)
VISUAL_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "description": {"type": "STRING"},
        "framing": {"type": "STRING"},
        "setting": {"type": "STRING"},
        "subjects": {"type": "ARRAY", "items": {"type": "STRING"}},
        "product_in_frame": {"type": "BOOLEAN"},
        "camera": {"type": "STRING"},
        "cacao_stage": {"type": "STRING"},
        "frame_index": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "index": {"type": "INTEGER"},
                    "cacao_visible": {"type": "BOOLEAN"},
                    "cacao_stage": {"type": "STRING"},
                    # Per-frame object inventory (2026-11-26). The question
                    # "which frames show a fermentation box?" needs objects
                    # bound to THIS frame, not a clip-wide tag list. Kept as
                    # free-form tags rather than an enum: footage legitimately
                    # contains machetes, sacks, trucks, scales -- enumerating
                    # cacao vocabulary only would make every frame "[]".
                    "objects": {"type": "ARRAY", "items": {"type": "STRING"}},
                    "caption": {"type": "STRING"},
                },
                "required": [
                    "index",
                    "cacao_visible",
                    "cacao_stage",
                    "objects",
                    "caption",
                ],
            },
        },
    },
    # cacao_stage / frame_index are required, not optional: while they sat in
    # `properties` only, the model was free to omit them and every sidecar kept
    # an empty value. If a clip has no cacao the model must say "none", not
    # nothing.
    "required": [
        "description",
        "framing",
        "setting",
        "subjects",
        "product_in_frame",
        "camera",
        "cacao_stage",
        "frame_index",
    ],
}


def visual_frame_times(duration_s, fracs=VISUAL_FRAME_FRACS) -> list:
    """Timestamps (seconds) to sample -- [] when the duration is unusable."""
    try:
        dur = float(duration_s or 0)
    except (TypeError, ValueError):
        return []
    if dur <= 0:
        return []
    return [round(dur * f, 3) for f in fracs]


def visual_frame_times_dense(
    duration_s,
    fps: float = FRAME_INDEX_FPS,
    max_frames: int = FRAME_INDEX_MAX_FRAMES,
    min_gap_s: float = FRAME_INDEX_MIN_GAP_S,
) -> list:
    """Evenly spaced timestamps covering the WHOLE clip, capped at `max_frames`.

    The cap matters more than the rate: these frames go in ONE Gemini call per
    clip, so uncapped 1 fps over a 6-minute clip would be 360 images. Cost is
    then flat per clip regardless of length, which is what a frame index needs.

    Short clip -> walk at ~`fps` (up to the cap).
    Long clip  -> spread `max_frames` evenly across the full duration. Without
    that branch a 6-minute clip gets 12 frames from its first 12 seconds only,
    which is coverage of nothing.
    """
    try:
        dur = float(duration_s or 0)
    except (TypeError, ValueError):
        return []
    if dur <= 0:
        return []
    step = max(1.0 / fps if fps > 0 else 1.0, min_gap_s)
    if dur <= max_frames * step:
        times = []
        t = step / 2.0  # off t=0: frame 0 is often black or a flash frame
        while t < dur and len(times) < max_frames:
            times.append(round(t, 3))
            t += step
        return times or [round(dur / 2.0, 3)]
    span = dur / max_frames
    return [round(span * (i + 0.5), 3) for i in range(max_frames)]


def _ffmpeg_frame(url: str, ts: float, out: str, timeout: int = 180) -> bool:
    """Grab one frame at `ts` seconds straight from a URL into `out` (JPEG)."""
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-loglevel",
        "error",
        "-ss",
        f"{ts:.3f}",
        "-i",
        url,
        "-frames:v",
        "1",
        "-q:v",
        "3",
        "-y",
        out,
    ]
    try:
        run = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        LOG.warning("ffmpeg failed for %s @%.2fs: %s", url, ts, exc)
        return False
    if run.returncode != 0 or not os.path.exists(out) or not os.path.getsize(out):
        LOG.warning(
            "ffmpeg produced no frame for %s @%.2fs: %s",
            url,
            ts,
            (run.stderr or b"")[:200],
        )
        return False
    return True


def describe_clip(
    raw_url: str,
    duration_s,
    model: str = "",
    fracs=VISUAL_FRAME_FRACS,
    dense: bool = False,
) -> dict:
    """Sample frames and ask Gemini what is visible. {"error": ...} on failure.

    `dense=True` samples the whole clip (visual_frame_times_dense) instead of the
    three legacy fracs, and returns a per-frame verdict with its timestamp --
    that is the frame index. Default stays on the legacy fracs so existing
    callers and tests are unaffected.
    """
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        return {"error": "GEMINI_API_KEY not set"}
    times = (
        visual_frame_times_dense(duration_s)
        if dense
        else visual_frame_times(duration_s, fracs)
    )
    if not times:
        return {"error": f"no usable duration ({duration_s!r})"}
    use_model = model or VISION_MODEL
    tmp = tempfile.mkdtemp(prefix="fm_visual_")
    try:
        parts = []
        for i, ts in enumerate(times):
            jpg = os.path.join(tmp, f"f{i}.jpg")
            if not _ffmpeg_frame(raw_url, ts, jpg):
                continue
            with open(jpg, "rb") as fh:
                parts.append(
                    {
                        "inline_data": {
                            "mime_type": "image/jpeg",
                            "data": base64.b64encode(fh.read()).decode(),
                        }
                    }
                )
        if not parts:
            return {"error": "no frames extracted"}
        body = {
            "contents": [
                {"parts": parts + [{"text": VISUAL_PROMPT.format(n=len(parts))}]}
            ],
            "generationConfig": {
                "temperature": 0.2,
                # Up to 12 frames x 3 fields of JSON when dense; 600
                # truncates the response silently (finishReason stays STOP).
                "maxOutputTokens": 1200 if dense else 600,
                # See MODEL NOTES above: without this the caption truncates.
                "thinkingConfig": {"thinkingBudget": 0},
                "responseMimeType": "application/json",
                "responseSchema": VISUAL_SCHEMA,
            },
        }
        req = urllib.request.Request(
            f"{VISION_ENDPOINT}/{use_model}:generateContent",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "x-goog-api-key": key},
        )
        with urllib.request.urlopen(req, timeout=180) as resp:
            payload = json.load(resp)
        cand = (payload.get("candidates") or [{}])[0]
        text = "".join(
            p.get("text", "") for p in (cand.get("content", {}).get("parts") or [])
        ).strip()
        if not text:
            return {"error": f"empty response (finish={cand.get('finishReason')})"}
        try:
            out = json.loads(text)
        except json.JSONDecodeError:
            return {"error": f"non-JSON response: {text[:120]}"}
        out["model"] = use_model
        out["frames"] = len(parts)
        # Bind each verdict to the real timestamp it was sampled at. A frame
        # verdict without its time is unqueryable -- "beans at index 4" says
        # nothing, "beans at 4.5s" is a citation.
        out["frame_times"] = list(times)
        fi = out.get("frame_index")
        if isinstance(fi, list):
            for row in fi:
                if isinstance(row, dict):
                    i = row.get("index")
                    if isinstance(i, int) and 0 <= i < len(times):
                        row["t_s"] = times[i]
        return out
    except urllib.error.HTTPError as exc:
        return {"error": f"HTTP {exc.code}: {(exc.read() or b'')[:160]}"}
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def visual_one(
    entry: dict,
    model: str = "",
    fracs=VISUAL_FRAME_FRACS,
    dense: bool = False,
    force: bool = False,
) -> bool:
    """Describe ONE sidecar entry in place. True when the dict changed.

    Idempotent: an entry that already has `visual_description` is left alone, so
    re-runs and restarts cost nothing.

    Note on ordering: an archived entry stores ONE already-composed
    `description` string (its transcript is not separable here), so the gist is
    appended to it. build_description() is the function that puts the visual
    line BEFORE the transcript, and it is what the enrich path uses.
    """
    if not isinstance(entry, dict):
        return False
    # `force` exists for the frame-index backfill: an entry can carry a
    # visual_description from the pre-2026-11-26 era yet no frame_index, and the
    # plain idempotency guard would then skip it forever.
    if not force and (entry.get("visual_description") or "").strip():
        return False
    if int(entry.get("visual_attempts") or 0) >= VISUAL_MAX_ATTEMPTS:
        return False
    url, _why = resolve_media_source(entry)
    if not url:
        entry["visual_error"] = _why
        return True
    out = describe_clip(url, entry.get("duration_s"), model, fracs, dense=dense)
    entry["visual_attempts"] = int(entry.get("visual_attempts") or 0) + 1
    if out.get("error"):
        entry["visual_error"] = out["error"]
        return True
    gist = (out.get("description") or "").strip()
    if gist:
        entry["visual_description"] = gist
        desc = (entry.get("description") or "").strip()
        if gist not in desc:
            entry["description"] = (
                f"{desc}\n\n{gist}"[:DESC_MAX_CHARS] if desc else gist[:DESC_MAX_CHARS]
            )
    entry["visual_framing"] = out.get("framing")
    entry["visual_setting"] = out.get("setting")
    entry["visual_subjects"] = out.get("subjects") or []
    entry["product_in_frame"] = out.get("product_in_frame")
    entry["visual_camera"] = out.get("camera")
    # Frame index (2026-11-26): the prompt has asked for cacao_stage/frame_index
    # since the dense sampler landed, but visual_one never wrote them back, so
    # every sidecar reported an empty stage. Grade is deliberately absent: bulk
    # vs gourmet is a LOT attribute (Agroverse Cacao Category Pricing), not
    # something footage can show -- media points at the lot, never restates it.
    stage = (out.get("cacao_stage") or "").strip()
    entry["cacao_stage"] = stage if stage in CACAO_STAGES else "none"
    fi = out.get("frame_index")
    if isinstance(fi, list):
        rows = [r for r in fi if isinstance(r, dict)]
        entry["frame_index"] = rows
        # Queryable form: the timestamps where cacao was actually visible.
        entry["cacao_visible_frames"] = [
            r.get("t_s")
            for r in rows
            if r.get("cacao_visible") and r.get("t_s") is not None
        ]
    ft = out.get("frame_times")
    if isinstance(ft, list):
        entry["frame_times"] = ft
    entry["visual_model"] = out.get("model")
    entry["visual_recorded_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    entry.pop("visual_error", None)
    return True


def _iter_archive_sidecars(cfg: dict):
    """Yield (path, data) for every <zip>.archive.json under archive roots."""
    roots = (cfg.get("archive") or {}).get("roots") or []
    seen = set()
    for root in roots:
        for key in ("zip_dir", "processed_dir"):
            d = root.get(key)
            if not d or d in seen or not os.path.isdir(d):
                continue
            seen.add(d)
            for name in sorted(os.listdir(d)):
                if not name.endswith(".archive.json"):
                    continue
                path = os.path.join(d, name)
                try:
                    with open(path, encoding="utf-8") as fh:
                        yield path, json.load(fh)
                except (OSError, json.JSONDecodeError) as exc:
                    LOG.warning("unreadable %s: %s", path, exc)


def _write_json_atomic(path: str, data: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def run_visual(
    cfg: dict,
    model: str = "",
    limit: int = 0,
    dry_run: bool = False,
    archive: str = "",
    dense: bool = False,
) -> int:
    """LLM-caption archived clips still missing `visual_description`.

    `archive` narrows the sweep to sidecars whose filename contains that
    substring (e.g. "ilheus_warehouse"), so a targeted backfill does not bill
    for every clip in the estate.
    """
    fracs = tuple(
        (cfg.get("captions") or {}).get("visual_frame_fracs") or VISUAL_FRAME_FRACS
    )
    done = skipped = failed = 0
    for path, data in _iter_archive_sidecars(cfg):
        if archive and archive not in os.path.basename(path):
            continue
        entries = data.get("entries") or {}
        changed = False
        for name in sorted(entries):
            if not name.lower().endswith(VIDEO_EXTS):
                continue
            entry = entries[name]
            if not isinstance(entry, dict):
                continue
            if (entry.get("visual_description") or "").strip():
                skipped += 1
                continue
            if int(entry.get("visual_attempts") or 0) >= VISUAL_MAX_ATTEMPTS:
                LOG.warning("%s: gave up after %d attempts", name, VISUAL_MAX_ATTEMPTS)
                skipped += 1
                continue
            if limit and (done + failed) >= limit:
                break
            if dry_run:
                LOG.info(
                    "[dry-run] would describe %s (%ss)", name, entry.get("duration_s")
                )
                done += 1
                continue
            LOG.info("describing %s (%ss)", name, entry.get("duration_s"))
            if visual_one(entry, model, fracs, dense=dense):
                changed = True
                if (entry.get("visual_description") or "").strip():
                    done += 1
                else:
                    failed += 1
                    LOG.warning("%s: %s", name, entry.get("visual_error"))
        if changed and not dry_run:
            _write_json_atomic(path, data)
            LOG.info("wrote %s", path)
    LOG.info("visual done: %d described, %d skipped, %d failed", done, skipped, failed)
    return done


# --------------------------------------------------------------------------- whisper
def _join(segments) -> str:
    return " ".join(s.text.strip() for s in segments).strip()


def _is_english_like(lang: str) -> bool:
    """True for English or an unknown detection -- nothing extra to index."""
    return not lang or lang.lower().startswith("en")


def _label_vtt(vtt: str, lang: str) -> str:
    """Stamp the language into the WebVTT header line.

    attach_one hardcodes lang="en", so without this a bilingual upload would
    publish the source-language track labelled English. The header keeps the
    FILE honest; per-cue language still needs a captions.list update (quota
    -costing) and is deliberately left out of this change.
    """
    name = LANG_NAMES.get((lang or "").lower(), (lang or "").upper())
    if not name:
        return vtt
    return vtt.replace("WEBVTT", "WEBVTT - " + name, 1)


CODE_SWITCH_MIN_RUN_S = 8.0  # runs shorter than this are folded into a neighbour
PROBE_WINDOW_S = 30.0  # matches whisper's own 30s encoder window
PROBE_MAX_WINDOWS = 40  # cap the probe cost; windows are strided past this
MAX_LANG_RUNS = 12  # beyond this the probe is too fragmented to trust


def probe_languages(model, mp4, window_s=PROBE_WINDOW_S, max_windows=PROBE_MAX_WINDOWS):
    """Detect the language of each ~30s window. Encoder-only, no decoding.

    A single `language=None` detect looks at the OPENING window only and then
    applies that language to the whole file -- so a speaker who starts in
    Mandarin and switches to English midway gets the English forced through a
    Mandarin tokenizer. Probing first tells us *whether* the clip is
    code-switched before we commit to how to decode it.

    Returns {"windows": [...], "duration": float}, or {} on any failure so the
    caller can fall back to whisper's own detection.
    """
    from faster_whisper.audio import decode_audio

    try:
        audio = decode_audio(mp4, sampling_rate=16000)
    except Exception as exc:  # never let a probe failure drop the transcript
        LOG.warning(
            "language probe could not decode %s: %s", os.path.basename(mp4), exc
        )
        return {}
    sr = 16000
    duration = len(audio) / float(sr)
    if duration <= 0:
        return {}

    n = int(duration // window_s) + (1 if duration % window_s else 0)
    idxs = list(range(n))
    if n > max_windows:
        # Stride rather than truncate: keep coverage of the tail, where a
        # mid-clip language switch is most likely to show up.
        step = n / float(max_windows)
        idxs = sorted({min(n - 1, int(i * step)) for i in range(max_windows)} | {n - 1})

    windows = []
    for i in idxs:
        start = i * window_s
        end = min(duration, start + window_s)
        if end - start < 2.0:  # slivers probe unreliably
            continue
        chunk = audio[int(start * sr) : int(end * sr)]
        try:
            lang, prob, _all = model.detect_language(audio=chunk)
        except Exception as exc:
            LOG.warning(
                "language probe failed at %.0fs of %s: %s",
                start,
                os.path.basename(mp4),
                exc,
            )
            continue
        windows.append(
            {
                "start": round(start, 2),
                "end": round(end, 2),
                "lang": (lang or "").lower(),
                "prob": round(float(prob), 3),
            }
        )
    return {"windows": windows, "duration": round(duration, 2)}


def language_runs(windows, min_run_s=CODE_SWITCH_MIN_RUN_S):
    """Merge equal-language windows into contiguous runs.

    A run shorter than `min_run_s` is usually a brief pause mis-detected as a
    different language; fold it into the longer neighbour instead of paying for
    a separate decode of a three-second blip.
    """

    def _coalesce(items):
        """Merge adjacent runs that ended up sharing a language.

        Folding a short blip into its neighbour can leave two touching runs of
        the same language; without this they would be decoded separately for no
        reason and the span list would misreport two language segments.
        """
        out = []
        for r in items:
            if out and out[-1]["lang"] == r["lang"]:
                out[-1]["end"] = max(out[-1]["end"], r["end"])
            else:
                out.append(dict(r))
        return out

    runs = []
    for w in windows:
        lang = w.get("lang")
        if not lang:
            continue
        if runs and runs[-1]["lang"] == lang:
            runs[-1]["end"] = max(runs[-1]["end"], w["end"])
        else:
            runs.append({"start": w["start"], "end": w["end"], "lang": lang})
    if len(runs) <= 1:
        return runs

    changed = True
    while changed and len(runs) > 1:
        changed = False
        for i, r in enumerate(runs):
            if r["end"] - r["start"] >= min_run_s:
                continue
            prev = runs[i - 1] if i > 0 else None
            nxt = runs[i + 1] if i + 1 < len(runs) else None
            if prev is None and nxt is None:
                break
            if prev is None:
                host = nxt
            elif nxt is None:
                host = prev
            else:
                host = (
                    prev
                    if (prev["end"] - prev["start"]) >= (nxt["end"] - nxt["start"])
                    else nxt
                )
            host["start"] = min(host["start"], r["start"])
            host["end"] = max(host["end"], r["end"])
            runs.pop(i)
            changed = True
            break
    return _coalesce(runs)


def _bilingual_single_pass(model, mp4, lang, multilingual=False):
    """One transcription pass over the whole file (the pre-code-switch path)."""
    seg_it, info = model.transcribe(
        mp4,
        task="transcribe",
        vad_filter=True,
        language=lang,
        multilingual=multilingual,
    )
    native_segments = [s for s in seg_it if s.text.strip()]
    text_native = _join(native_segments)
    detected = (getattr(info, "language", "") or "").lower() or (lang or "").lower()

    if _is_english_like(detected):
        return {
            "lang": detected or "en",
            "langs": [detected or "en"],
            "lang_spans": [],
            "code_switched": False,
            "text_native": "",
            "segments": [],
            "text_en": text_native,
            "en_segments": native_segments,
        }

    en_it, _info = model.transcribe(
        mp4, task="translate", vad_filter=True, language=detected or lang
    )
    en_segments = [s for s in en_it if s.text.strip()]
    return {
        "lang": detected,
        "langs": [detected],
        "lang_spans": [],
        "code_switched": False,
        "text_native": text_native,
        "segments": native_segments,
        "text_en": _join(en_segments),
        "en_segments": en_segments,
    }


def _bilingual_runs(model, mp4, runs):
    """Decode each language run in its OWN language, keeping time order.

    This is what makes a code-switched clip usable: the Mandarin stretch is
    decoded as Mandarin and the English stretch as English, instead of one
    tokenizer being forced across both. `lang_spans` records the attribution so
    a sidecar says which language was spoken when.
    """
    native_segments = []
    en_segments = []
    good_runs = []
    for run in runs:
        clip = "%.2f,%.2f" % (run["start"], run["end"])
        try:
            it, _info = model.transcribe(
                mp4,
                task="transcribe",
                vad_filter=True,
                language=run["lang"],
                clip_timestamps=clip,
                condition_on_previous_text=False,
            )
            segs = [s for s in it if s.text.strip()]
        except Exception as exc:
            LOG.warning(
                "native run %s of %s failed: %s", clip, os.path.basename(mp4), exc
            )
            segs = []
        native_segments.extend(segs)
        try:
            eit, _einfo = model.transcribe(
                mp4,
                task="translate",
                vad_filter=True,
                language=run["lang"],
                clip_timestamps=clip,
                condition_on_previous_text=False,
            )
            en_segments.extend([s for s in eit if s.text.strip()])
        except Exception as exc:
            LOG.warning(
                "translate run %s of %s failed: %s", clip, os.path.basename(mp4), exc
            )
        if segs:
            good_runs.append(run)

    spans = good_runs or runs
    return {
        "lang": spans[0]["lang"],
        "langs": [r["lang"] for r in spans],
        "lang_spans": spans,
        "code_switched": True,
        "text_native": _join(native_segments),
        "segments": native_segments,
        "text_en": _join(en_segments),
        "en_segments": en_segments,
    }


def transcribe_bilingual(
    mp4: str, model_name: str = "base", language: str = LANG_AUTO
) -> dict:
    """Transcribe the spoken language verbatim AND translate it to English.

    whisper's task="translate" emits English only -- it throws the source words
    away. That is wrong for a Chinese (or any non-English) talk: the original
    speech is itself indexable content, and a Chinese viewer or search should be
    able to match it. So the model runs twice per language stretch:

      pass 1  task="transcribe" -> native script
      pass 2  task="translate"  -> English

    CODE SWITCHING (governor, 2026-11-26: "I might switch between the three
    languages"): a single detect samples the opening 30s and then applies that
    language to the WHOLE file, so a clip that opens in Mandarin and continues
    in English is force-decoded as Mandarin throughout. So when the language is
    auto-detected we first PROBE every ~30s window (encoder-only, cheap), merge
    equal-language windows into runs, and decode each run in its own language.
    `lang_spans` then records what was spoken when.

    Costs ~2x CPU per clip versus translate-only, plus the probe (no YouTube
    quota either way). For English or undetectable audio this collapses to a
    single pass with no native track. Returns dict: lang, langs, lang_spans,
    code_switched, text_native, segments, text_en, en_segments.
    """
    from faster_whisper import WhisperModel  # lazy: heavy dep

    model = WhisperModel(model_name, device="cpu", compute_type="int8")
    want = (language or LANG_AUTO).lower()
    if want in ("", LANG_AUTO):
        want = None  # let whisper detect

    if want is not None:
        # An explicit language is a governor override: honour it, no probing.
        return _bilingual_single_pass(model, mp4, want, multilingual=False)

    try:
        probe = probe_languages(model, mp4)
        runs = language_runs(probe.get("windows") or []) if probe else []
    except Exception as exc:  # a probe must never cost us the transcript
        LOG.warning("language probe unavailable for %s: %s", os.path.basename(mp4), exc)
        probe, runs = {}, []

    if len(runs) > MAX_LANG_RUNS:
        # Too fragmented to trust (noise, music, crosstalk). One multilingual
        # pass still re-detects per window and beats forcing a single language.
        LOG.info(
            "%s probed %d language runs (>%d); using one multilingual pass",
            os.path.basename(mp4),
            len(runs),
            MAX_LANG_RUNS,
        )
        return _bilingual_single_pass(model, mp4, None, multilingual=True)

    if len(runs) > 1:
        LOG.info(
            "code-switched %s: %s",
            os.path.basename(mp4),
            ", ".join(
                "%s %.0f-%.0fs" % (r["lang"], r["start"], r["end"]) for r in runs
            ),
        )
        return _bilingual_runs(model, mp4, runs)

    if probe and not runs:
        # Probed fine but found no speech; let whisper's own path handle it.
        return _bilingual_single_pass(model, mp4, None, multilingual=False)

    # Single language confirmed by the probe: pin it. Pinning matters because an
    # unpinned pass re-guesses per window and can translate the wrong source.
    return _bilingual_single_pass(
        model, mp4, runs[0]["lang"] if runs else None, multilingual=False
    )


def transcribe_en(mp4: str, model_name: str = "base", language: str = DEFAULT_LANG):
    """Legacy English-only path. Kept for callers that want translation alone.

    Returns (plain_text, segments_list) as before. New code should use
    transcribe_bilingual so the spoken language is not lost.
    """
    res = transcribe_bilingual(mp4, model_name=model_name, language=language)
    return res["text_en"], res["en_segments"]


# --------------------------------------------------------------------------- youtube
def _youtube(token_path: str):
    from google.auth.transport.requests import Request  # lazy
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    creds = Credentials.from_authorized_user_file(token_path, None)
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
        with open(token_path, "w", encoding="utf-8") as fh:
            fh.write(creds.to_json())
    return build("youtube", "v3", credentials=creds)


def attach_caption(yt, video_id: str, vtt_path: str, lang: str = "en") -> str:
    """Upload a .vtt as the video's caption track. Returns the caption id."""
    from googleapiclient.http import MediaFileUpload  # lazy

    body = {
        "snippet": {
            "videoId": video_id,
            "language": lang,
            "name": "English",
            "isDraft": False,
        }
    }
    media = MediaFileUpload(vtt_path, mimetype="text/vtt", resumable=False)
    resp = yt.captions().insert(part="snippet", body=body, media_body=media).execute()
    return resp.get("id", "")


def set_description(yt, video_id: str, description: str) -> None:
    """Update only the description, preserving the rest of the snippet."""
    got = yt.videos().list(part="snippet", id=video_id).execute().get("items", [])
    if not got:
        raise RuntimeError(f"video {video_id} not found")
    snip = dict(got[0]["snippet"])
    snip["description"] = description
    yt.videos().update(
        part="snippet",
        body={"id": video_id, "snippet": snip},
    ).execute()


# --------------------------------------------------------------------------- sidecar io
def _iter_inbox_videos(inboxes: list[dict]):
    for inbox in inboxes:
        path = inbox.get("path", "")
        if not os.path.isdir(path):
            continue
        for name in sorted(os.listdir(path)):
            if not name.lower().endswith((".mp4", ".mov", ".m4v")):
                continue
            mp4 = os.path.join(path, name)
            sc = mp4 + ".json"
            if not os.path.exists(sc):
                LOG.warning("missing sidecar for %s", mp4)
                continue
            with open(sc, encoding="utf-8") as fh:
                sidecar = json.load(fh)
            yield mp4, sc, sidecar


def _write_sidecar(sc: str, sidecar: dict) -> None:
    tmp = sc + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(sidecar, fh, indent=2, ensure_ascii=False)
    os.replace(tmp, sc)


_GEO_CACHE = None


def _load_geo_key(env_name: str) -> None:
    """Pull the Maps key from a named env var (config geo.api_key_env)."""
    if not env_name:
        return
    val = os.environ.get(env_name)
    if val and val.startswith("AIza") and not os.environ.get("GOOGLE_MAPS_API_KEY"):
        os.environ["GOOGLE_MAPS_API_KEY"] = val


def _geo_cache():
    """Process-wide dedupe cache for reverse geocoding (farms share points)."""
    global _GEO_CACHE
    if _GEO_CACHE is None and geo is not None:
        _GEO_CACHE = geo.GeoCache(
            path=os.environ.get(
                "FARM_MEDIA_GEO_CACHE", "/tmp/farm_media_geo_cache.json"
            )
        )
    return _GEO_CACHE


# --------------------------------------------------------------------------- actions
def _write_native_vtt(mp4: str, res: dict) -> str:
    """Write <file>.<lang>.vtt from the native segments; return its path."""
    tag = "mixed" if res.get("code_switched") else (res.get("lang") or "und").lower()
    path = mp4 + "." + tag + ".vtt"
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(_label_vtt(build_vtt(res.get("segments") or []), tag))
    return path


def enrich_one(mp4: str, sc: str, sidecar: dict, model: str, lang: str) -> bool:
    """Transcribe+translate to English; write .vtt; set sidecar description.
    Returns True if the sidecar was modified. Skips if already enriched."""
    if sidecar.get("transcript_en") is not None and sidecar.get("vtt"):
        return False
    LOG.info("transcribing %s", os.path.basename(mp4))
    res = transcribe_bilingual(mp4, model_name=model, language=lang)
    text = res["text_en"]
    segments = res["en_segments"]
    lang_spoken = res.get("lang") or ""
    text_native = res.get("text_native") or ""

    vtt_path = mp4 + ".en.vtt"
    with open(vtt_path, "w", encoding="utf-8") as fh:
        # Label the EN track "en": it holds the translation, so stamping it with
        # the source language (as this did) mislabels a Chinese clip's English
        # subtitles as Chinese.
        fh.write(_label_vtt(build_vtt(segments), "en"))
    sidecar["transcript_en"] = text
    sidecar["vtt"] = os.path.basename(vtt_path)
    sidecar["lang"] = lang_spoken or None
    # Which languages were spoken, and when. `langs` keeps a code-switched clip
    # retrievable under EACH language it was spoken in, not just the opening one.
    langs_spoken = list(res.get("langs") or ([lang_spoken] if lang_spoken else []))
    sidecar["langs"] = langs_spoken or None
    sidecar["code_switched"] = bool(res.get("code_switched"))
    if res.get("lang_spans"):
        sidecar["lang_spans"] = res["lang_spans"]
    else:
        sidecar.pop("lang_spans", None)
    if text_native:
        # The spoken language, verbatim -- indexable on its own terms instead
        # of only surviving as an English paraphrase.
        sidecar["transcript_native"] = text_native
        sidecar["vtt_native"] = os.path.basename(_write_native_vtt(mp4, res))
    else:
        # English or undetectable: nothing separate to keep. Clearing any stale
        # value keeps a re-run from advertising a native track that isn't there.
        sidecar.pop("transcript_native", None)
        sidecar.pop("vtt_native", None)
    # Preserve any hand-written summary for reference, then make the EN
    # translation the live description (governor directive).
    if sidecar.get("description"):
        sidecar.setdefault("description_original", sidecar["description"])
    # Reverse-geocode GPS -> place label when present (never raises; no key or
    # no GPS => no place line, description falls back gracefully).
    place = ""
    if geo is not None:
        gps = sidecar.get("gps")
        lat, lon, _raw = geo.parse_gps(gps)
        if lat is not None and lon is not None:
            cache = _geo_cache()
            res = cache.reverse(lat, lon)
            if res:
                place = geo.place_label(lat, lon, cache) or ""
                sidecar["place_name"] = res.get("place_name")
                sidecar["place_address"] = res.get("formatted_address")
                sidecar["place_id"] = res.get("place_id")
    sidecar["description"] = build_description(
        text,
        sidecar.get("description_original", ""),
        place,
        native=text_native,
        native_lang=lang_spoken,
        native_langs=langs_spoken,
    )
    _write_sidecar(sc, sidecar)
    return True


def attach_one(yt, sc: str, sidecar: dict, inbox_path: str) -> bool:
    """Attach caption track + push EN description for an uploaded video."""
    yt_id = sidecar.get("yt_id")
    if not yt_id:
        return False
    if sidecar.get("caption_track"):
        return False
    vtt_rel = sidecar.get("vtt")
    if not vtt_rel:
        return False
    vtt_path = os.path.join(inbox_path, vtt_rel)
    if not os.path.exists(vtt_path):
        LOG.warning("vtt missing for %s (%s)", yt_id, vtt_path)
        return False
    cid = attach_caption(yt, yt_id, vtt_path)
    sidecar["caption_track"] = cid
    if sidecar.get("description") and not sidecar.get("description_uploaded"):
        # Already-uploaded video: push the EN description too.
        set_description(yt, yt_id, sidecar["description"])
        sidecar["description_uploaded"] = True
    _write_sidecar(sc, sidecar)
    LOG.info("captions attached to %s (id %s)", yt_id, cid)
    return True


def run_enrich(cfg: dict, model: str, lang: str) -> int:
    changed = 0
    for mp4, sc, sidecar in _iter_inbox_videos(cfg.get("inboxes", [])):
        try:
            if enrich_one(mp4, sc, sidecar, model, lang):
                changed += 1
        except Exception as exc:  # keep the pass going
            LOG.error("enrich failed for %s: %s", os.path.basename(mp4), exc)
    return changed


def run_backfill(cfg: dict, token_path: str, model: str, lang: str) -> int:
    """Enrich every inbox video missing a transcript, then attach captions +
    description to every already-uploaded one. Resume-safe + quota-aware:
    YouTube's daily caption quota is a hard wall, so on quotaExceeded the pass
    stops (re-run after the reset picks up where it left off) instead of
    spinning in a retry loop until the quota window rolls over."""
    yt = _youtube(token_path)
    done = 0
    for inbox in cfg.get("inboxes", []):
        path = inbox.get("path", "")
        for mp4, sc, sidecar in _iter_inbox_videos([inbox]):
            try:
                enrich_one(mp4, sc, sidecar, model, lang)
                if sidecar.get("yt_id") and not sidecar.get("caption_track"):
                    # Silent videos transcribe to an empty transcript; attaching
                    # an empty VTT wastes scarce daily quota, so skip them.
                    if not (sidecar.get("transcript_en") or "").strip():
                        LOG.info("skipping attach for silent %s", os.path.basename(mp4))
                        continue
                    retries = 0
                    while True:
                        try:
                            if attach_one(yt, sc, sidecar, path):
                                done += 1
                            break
                        except Exception as exc:  # 429 / rate-limit / quota
                            low = str(exc).lower()
                            if (
                                "quota" not in low
                                and "429" not in low
                                and "ratelimit" not in low
                            ):
                                LOG.error(
                                    "attach failed %s: %s", os.path.basename(mp4), exc
                                )
                                break
                            if "quota" in low:
                                # Hard daily wall; spinning only burns the pass.
                                # Stop here - resume-safe, re-run after reset.
                                LOG.warning(
                                    "daily quota exhausted on %s - stopping pass "
                                    "(resume-safe; re-run after reset)",
                                    os.path.basename(mp4),
                                )
                                return done
                            retries += 1
                            if retries > 10:
                                LOG.error(
                                    "giving up on %s after %d rate-limit retries",
                                    os.path.basename(mp4),
                                    retries,
                                )
                                break
                            LOG.warning(
                                "rate limited; sleeping %ss: %s", BACKOFF_S, exc
                            )
                            time.sleep(BACKOFF_S)
                time.sleep(1)  # gentle pacing between videos
            except Exception as exc:
                LOG.error("backfill failed for %s: %s", os.path.basename(mp4), exc)
    return done


def load_config(path: str) -> dict:
    with open(path, encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def main() -> int:
    ap = argparse.ArgumentParser(description="Farm Media Captions (pt->en)")
    ap.add_argument(
        "--config",
        default="/opt/truesight_autopilot/farm_media_daemon/media_archive_daemon_config.yaml",
    )
    ap.add_argument(
        "--token", default="/opt/truesight_autopilot/config/youtube/youtube_token.json"
    )
    ap.add_argument("--model", default="base")
    ap.add_argument("--lang", default=DEFAULT_LANG)
    ap.add_argument("--log-file", default="/tmp/farm_media_captions.log")
    sub = ap.add_subparsers(dest="action", required=True)
    sub.add_parser(
        "enrich", help="transcribe+translate all sidecars missing a transcript"
    )
    sub.add_parser(
        "backfill", help="enrich, then attach captions+descriptions to uploaded videos"
    )
    p_vis = sub.add_parser(
        "visual",
        help="LLM vision-caption archived clips still missing a visual_description",
    )
    p_vis.add_argument("--limit", type=int, default=0, help="max clips (0 = all)")
    p_vis.add_argument(
        "--dense",
        action="store_true",
        help="sample frames across the whole clip and keep a per-frame cacao index",
    )
    p_vis.add_argument(
        "--dry-run", action="store_true", help="list what would be described"
    )
    p_vis.add_argument(
        "--archive",
        default="",
        help="only <zip>.archive.json whose name contains this (e.g. ilheus_warehouse)",
    )
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            logging.FileHandler(args.log_file),
            logging.StreamHandler(sys.stderr),
        ],
    )
    cfg = load_config(args.config)
    cap = cfg.get("captions") or {}
    model = args.model or cap.get("model", "base")
    lang = args.lang or cap.get("language", DEFAULT_LANG)
    gcfg = cfg.get("geo") or {}
    if gcfg.get("cache_path"):
        os.environ["FARM_MEDIA_GEO_CACHE"] = gcfg["cache_path"]
    if gcfg.get("api_key_env"):
        _load_geo_key(gcfg["api_key_env"])
    if args.action == "visual":
        run_visual(
            cfg,
            cap.get("vision_model", ""),
            args.limit,
            args.dry_run,
            getattr(args, "archive", "") or "",
            dense=getattr(args, "dense", False),
        )
    elif args.action == "enrich":
        run_enrich(cfg, model, lang)
    else:
        run_backfill(cfg, args.token, model, lang)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
