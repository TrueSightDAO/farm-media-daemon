"""Tests for the frame publisher: planning, idempotency, source choice."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from farm_media_frame_publish import (
    FRAME_DIR,
    build_plan,
    choose_source,
    extract_frame,
    first_frame_by_file,
    frame_target_path,
    is_video,
    publish_one,
    s3_preview_key,
    stem_of,
)


def test_frame_target_path_uses_seconds():
    p = frame_target_path("farm-a", "IMG_1", 4.037)
    assert p == f"farm-a/{FRAME_DIR}/IMG_1_t4.037.jpg"


def test_frame_target_path_is_stable_for_int_ts():
    assert frame_target_path("f", "V", 12) == frame_target_path("f", "V", 12.0)


def test_target_path_matches_the_ingest_checker():
    """Publisher and checker must agree on the naming, or nothing is ever ingested."""
    import subprocess

    src = subprocess.run(
        ["git", "show", "origin/main:farm_media_ingested.py"],
        capture_output=True,
        text=True,
        cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    ).stdout
    assert src, "could not read committed checker"
    ns = {}
    exec(compile(src, "checker", "exec"), ns)
    path = frame_target_path("cacau-na-veia-pacaje", "IMG_9493", 4.037)
    assert ns["frame_on_github"]("IMG_9493", [path]) is True


def test_is_video_and_stem_case_insensitive():
    assert is_video("A.MOV") and is_video("a.mkv")
    assert not is_video("a.HEIC")
    assert stem_of("/x/y/IMG_1.MOV") == "IMG_1"


def test_first_frame_by_file_picks_earliest():
    entries = [
        {"farm_id": "f", "file": "V.MOV", "t_s": 9},
        {"farm_id": "f", "file": "V.MOV", "t_s": 2},
        {"farm_id": "f", "file": "V.MOV", "t_s": 5},
    ]
    assert first_frame_by_file(entries)[("f", "V.MOV")] == 2.0


def test_first_frame_by_file_drops_unusable_timestamps():
    entries = [
        {"farm_id": "f", "file": "A.MOV", "t_s": "n/a"},
        {"farm_id": "f", "file": "B.MOV"},
        {"farm_id": "f", "file": "C.MOV", "t_s": 3},
    ]
    got = first_frame_by_file(entries)
    assert list(got) == [("f", "C.MOV")], "must not fabricate a timestamp"


def test_choose_source_prefers_paid_preview():
    assert choose_source(True, True) == "preview"
    assert choose_source(True, False) == "preview"
    assert choose_source(False, True) == "extract"
    assert choose_source(False, False) is None


def test_build_plan_skips_already_published():
    entries = [{"farm_id": "f", "file": "V.MOV", "t_s": 1.0}]
    done = {frame_target_path("f", "V", 1.0)}
    plan = build_plan(entries, done, preview_keys=set(), raw_url_keys={("f", "V.MOV")})
    assert plan == [], "re-running must not re-upload"


def test_build_plan_uses_preview_when_available():
    entries = [{"farm_id": "f", "file": "V.MOV", "t_s": 1.0}]
    plan = build_plan(
        entries,
        set(),
        preview_keys={s3_preview_key("f", "V")},
        raw_url_keys={("f", "V.MOV")},
    )
    assert len(plan) == 1 and plan[0]["source"] == "preview"


def test_build_plan_skips_when_no_source():
    entries = [{"farm_id": "f", "file": "V.MOV", "t_s": 1.0}]
    assert build_plan(entries, set(), set(), set()) == []


def test_build_plan_ignores_non_video():
    entries = [{"farm_id": "f", "file": "P.HEIC", "t_s": 1.0}]
    assert build_plan(entries, set(), set(), {("f", "P.HEIC")}) == []


def test_build_plan_respects_limit():
    entries = [{"farm_id": "f", "file": f"V{i}.MOV", "t_s": 1.0} for i in range(5)]
    raws = {("f", f"V{i}.MOV") for i in range(5)}
    assert len(build_plan(entries, set(), set(), raws, limit=2)) == 2


def test_build_plan_reports_the_videos_it_cannot_source():
    """An unsourceable video must be counted, not silently dropped.

    The real manifests have videos with neither an S3 preview nor a raw_url.
    Those were skipped by a bare ``continue``, so a run that structurally could
    not cover 183 of 819 videos still exited 0 with a non-empty plan and read as
    complete. ``stats`` makes the shortfall reportable.
    """
    entries = [
        {"farm_id": "f", "file": "HAVE.MOV", "t_s": 1.0},
        {"farm_id": "f", "file": "ORPHAN.MOV", "t_s": 2.0},
        {"farm_id": "f", "file": "DONE.MOV", "t_s": 3.0},
    ]
    stats = {}
    plan = build_plan(
        entries,
        tree_paths={frame_target_path("f", "DONE", 3.0)},
        preview_keys=set(),
        raw_url_keys={("f", "HAVE.MOV"), ("f", "DONE.MOV")},
        stats=stats,
    )
    assert [p["file"] for p in plan] == ["HAVE.MOV"]
    assert stats["videos"] == 3
    assert stats["already_on_github"] == 1
    assert stats["no_image_source"] == 1


def test_build_plan_carries_manifest_raw_url_into_the_plan():
    """The extract branch must use the manifest's raw_url, not a constructed one.

    build_plan dropped raw_url, so publish_one fell back to
    f"{S3_BASE}/raw/{farm}/{file}". The farm id is not always the S3 prefix --
    "paulo-la-do-sitio-para" lives under raw/paulo-la-do-sitio/ -- so all 116
    extract entries returned 403 and were counted as no_image even though the
    correct URL was in the manifest all along.
    """
    entries = [{"farm_id": "f-para", "file": "A.MOV", "t_s": 1.0}]
    real = "https://s3.us-east-1.amazonaws.com/b/raw/f/A.MOV"
    plan = build_plan(
        entries,
        set(),
        set(),
        {("f-para", "A.MOV")},
        raw_url_map={("f-para", "A.MOV"): real},
    )
    assert plan[0]["raw_url"] == real


def test_publish_one_extracts_from_the_manifest_url(monkeypatch):
    """publish_one prefers entry['raw_url'] and never 403s on a wrong prefix."""
    seen = {}

    def fake_extract(url, t_s, timeout=180):
        seen["url"] = url
        return b"jpg"

    entry = {
        "farm_id": "f-para",
        "file": "A.MOV",
        "stem": "A",
        "t_s": 1.0,
        "path": "f-para/frames/A_t1.000.jpg",
        "source": "extract",
        "raw_url": "https://s3.us-east-1.amazonaws.com/b/raw/f/A.MOV",
    }
    status, _ = publish_one(
        entry,
        fetch_bytes=lambda u: None,
        extract=fake_extract,
        put=lambda *a, **k: (True, "sha"),
        repo="o/r",
        token="t",
    )
    assert status == "ok"
    assert seen["url"] == "https://s3.us-east-1.amazonaws.com/b/raw/f/A.MOV"


def test_build_plan_stats_optional_backwards_compatible():
    """Existing three-arg callers keep working."""
    entries = [{"farm_id": "f", "file": "V.MOV", "t_s": 1.0}]
    plan = build_plan(entries, set(), set(), {("f", "V.MOV")})
    assert len(plan) == 1


def test_publish_one_reports_no_image_without_uploading():
    calls = []
    status, _ = publish_one(
        {"farm_id": "f", "stem": "V", "t_s": 1.0, "path": "p", "source": "extract"},
        fetch_bytes=lambda k: b"x",
        extract=lambda u, t: None,
        put=lambda *a, **k: calls.append(1),
        repo="r",
        token="t",
    )
    assert status == "no_image" and not calls


def test_publish_one_uses_preview_bytes():
    seen = {}

    def put(repo, path, data, token, msg):
        seen["data"] = data
        return True, 201

    status, _ = publish_one(
        {"farm_id": "f", "stem": "V", "t_s": 1.0, "path": "p", "source": "preview"},
        fetch_bytes=lambda k: b"PREVIEW",
        extract=lambda u, t: b"EXTRACTED",
        put=put,
        repo="r",
        token="t",
    )
    assert status == "ok" and seen["data"] == b"PREVIEW"


def test_extract_frame_missing_url_returns_none():
    assert extract_frame("", 1.0, timeout=1) is None


def test_publish_one_builds_a_full_url_for_preview_sources():
    """A preview source must be fetched over HTTP, not as a bare S3 key.

    Regression: main() passed fetch_url as the preview fetcher but publish_one
    handed it the raw key ``previews/<farm>/<stem>.jpg``. urllib rejected the
    schemeless string, the fetch helper swallowed it and returned None, so every
    preview publish degraded to no_image and ok stayed 0.
    """
    seen = {}

    def fake_fetch(url):
        seen["url"] = url
        return b"JPEGDATA"

    entry = {
        "farm_id": "cacau-na-veia-pacaje",
        "stem": "IMG_9493",
        "t_s": 4.0,
        "source": "preview",
        "path": "cacau-na-veia-pacaje/frames/IMG_9493_t4.0.jpg",
    }
    status, _ = publish_one(
        entry, fake_fetch, lambda *a, **k: None, lambda *a, **k: (True, "ok"), "r", "t"
    )
    assert status == "ok"
    assert seen["url"].startswith("http"), seen["url"]
    assert seen["url"].endswith("previews/cacau-na-veia-pacaje/IMG_9493.jpg")
