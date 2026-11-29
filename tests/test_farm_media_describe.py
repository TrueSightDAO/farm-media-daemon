"""Tests for farm_media_describe — the transcription + frame-index daemon.

These lock the behaviours that make a background daemon safe to leave running:
idempotency (never re-bill Gemini / re-run whisper), the multilingual contract
(native script kept for zh/pt, English rendering kept alongside), and the
queryability of the flattened frame index.
"""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import farm_media_describe as fd  # noqa: E402


# ---------------------------------------------------------------- selection
def test_only_videos_are_considered():
    assert fd.is_video({"file": "a.MOV"})
    assert fd.is_video({"file": "b.mp4"})
    assert not fd.is_video({"file": "c.jpg"})
    assert not fd.is_video({})


def test_needs_transcription_skips_terminal_statuses():
    for status in ("done", "no_speech", "silent", "missing"):
        assert not fd.needs_transcription(
            {"file": "a.mp4", "transcription_status": status}
        )
    assert fd.needs_transcription({"file": "a.mp4", "transcription_status": "pending"})
    assert fd.needs_transcription({"file": "a.mp4"})


def test_needs_transcription_treats_existing_text_as_done():
    """513 legacy items carry no status key; a non-empty transcript means done."""
    assert not fd.needs_transcription({"file": "a.mp4", "transcription": "texto"})


def test_needs_frame_index_backfills_legacy_visual_entries():
    """Pre-2026-11-26 entries have a description but no frame_index."""
    legacy = {"file": "a.mp4", "visual_description": "beans drying"}
    assert fd.needs_frame_index(legacy)
    assert not fd.needs_frame_index({"file": "a.mp4", "frame_index": [{"t_s": 1}]})


def test_needs_frame_index_respects_attempt_cap():
    capped = {"file": "a.mp4", "visual_attempts": fd.caps.VISUAL_MAX_ATTEMPTS}
    assert not fd.needs_frame_index(capped)


# ---------------------------------------------------------------- index build
def _manifest(items):
    return {"farm-x": {"items": items}}


def test_build_frame_index_flattens_and_counts():
    m = _manifest(
        [
            {
                "file": "a.mp4",
                "raw_url": "https://s3/a.mp4",
                "frame_index": [
                    {
                        "t_s": 0.5,
                        "cacao_visible": True,
                        "cacao_stage": "drying",
                        "objects": ["drying bed"],
                        "caption": "beans on bed",
                    },
                    {
                        "t_s": 4.0,
                        "cacao_visible": False,
                        "objects": ["person"],
                        "caption": "talking",
                    },
                ],
            },
            {"file": "b.mp4"},  # no frame_index -> ignored
        ]
    )
    idx = fd.build_frame_index(m)
    assert idx["frames"] == 2
    assert idx["clips"] == 1
    assert idx["frame_index"][0]["farm_id"] == "farm-x"
    assert idx["frame_index"][0]["raw_url"] == "https://s3/a.mp4"


def test_build_frame_index_is_stable_sorted():
    m = _manifest(
        [
            {"file": "b.mp4", "frame_index": [{"t_s": 2}, {"t_s": 1}]},
            {"file": "a.mp4", "frame_index": [{"t_s": 9}]},
        ]
    )
    rows = fd.build_frame_index(m)["frame_index"]
    assert [(r["file"], r["t_s"]) for r in rows] == [
        ("a.mp4", 9),
        ("b.mp4", 1),
        ("b.mp4", 2),
    ]


# ---------------------------------------------------------------- search
def _index():
    return {
        "frame_index": [
            {
                "farm_id": "f1",
                "file": "a.mp4",
                "t_s": 1,
                "cacao_visible": True,
                "objects": ["drying bed"],
                "caption": "beans drying",
            },
            {
                "farm_id": "f2",
                "file": "b.mp4",
                "t_s": 2,
                "cacao_visible": False,
                "objects": ["truck"],
                "caption": "a truck arrives",
            },
        ]
    }


def test_search_matches_caption_and_objects():
    assert len(fd.search_frame_index(_index(), "drying")) == 1
    assert len(fd.search_frame_index(_index(), "truck")) == 1
    assert len(fd.search_frame_index(_index(), "nothing")) == 0


def test_search_filters_by_farm_and_cacao():
    assert len(fd.search_frame_index(_index(), "", farm_id="f2")) == 1
    assert len(fd.search_frame_index(_index(), "", cacao_only=True)) == 1


# ---------------------------------------------------------------- io
def test_load_and_save_manifest_roundtrip(tmp_path):
    (tmp_path / "farm-y.json").write_text(
        json.dumps({"items": [{"file": "a.mp4"}]}), encoding="utf-8"
    )
    (tmp_path / "index.json").write_text(
        json.dumps({"manifests": []}), encoding="utf-8"
    )
    m = fd.load_manifests(str(tmp_path))
    assert list(m) == ["farm-y"]  # index.json is not a manifest

    m["farm-y"]["items"][0]["transcription_status"] = "done"
    fd.save_manifest(str(tmp_path), "farm-y", m["farm-y"])
    assert (
        json.loads((tmp_path / "farm-y.json").read_text())["items"][0][
            "transcription_status"
        ]
        == "done"
    )


def test_save_manifest_is_atomic(tmp_path):
    fd.save_manifest(str(tmp_path), "f", {"items": []})
    assert not (tmp_path / "f.json.tmp").exists()


# ---------------------------------------------------------------- drive
def test_dry_run_touches_nothing_on_disk(tmp_path, monkeypatch):
    (tmp_path / "farm-z.json").write_text(
        json.dumps({"items": [{"file": "a.mp4"}]}), encoding="utf-8"
    )
    before = (tmp_path / "farm-z.json").read_text()

    def boom(*a, **k):
        raise AssertionError("dry run must not transcribe")

    monkeypatch.setattr(fd, "transcribe_one", boom)
    rep = fd.run(
        manifest_dir=str(tmp_path),
        model="base",
        language="auto",
        vision_model="",
        limit=None,
        passes={"transcribe"},
        dry_run=True,
        index_path=str(tmp_path / "frame_index.json"),
    )
    assert rep["transcribed"] == 1
    assert (tmp_path / "farm-z.json").read_text() == before
    assert not (tmp_path / "frame_index.json").exists()


def test_run_records_missing_when_no_source(tmp_path, monkeypatch):
    (tmp_path / "farm-w.json").write_text(
        json.dumps({"items": [{"file": "a.mp4"}]}), encoding="utf-8"
    )
    monkeypatch.setattr(fd, "build_key_map", lambda: {})
    rep = fd.run(
        manifest_dir=str(tmp_path),
        model="base",
        language="auto",
        vision_model="",
        limit=None,
        passes={"transcribe"},
        dry_run=False,
        index_path=str(tmp_path / "frame_index.json"),
    )
    assert rep["transcribe_failed"] == 1
    item = json.loads((tmp_path / "farm-w.json").read_text())["items"][0]
    assert item["transcription_status"] == "missing"


def test_transcribe_one_keeps_native_and_english(tmp_path, monkeypatch):
    """Mandarin/Portuguese sources must not lose their original script."""
    item = {"file": "a.mp4", "raw_url": "https://s3/a.mp4"}

    monkeypatch.setattr(
        fd.caps,
        "transcribe_bilingual",
        lambda *a, **k: {
            "lang": "zh",
            "text_native": "你好世界",
            "segments": [],
            "text_en": "hello world",
            "en_segments": [],
        },
    )
    monkeypatch.setattr(
        "urllib.request.urlretrieve", lambda u, p: open(p, "wb").close()
    )
    assert fd.transcribe_one(item, "base", "auto") is True
    assert item["transcription"] == "你好世界"
    assert item["transcription_en"] == "hello world"
    assert item["transcription_language"] == "zh"
    assert item["transcription_status"] == "done"
    assert item["transcribed_at_utc"].endswith("Z")


def test_transcribe_one_english_does_not_duplicate(tmp_path, monkeypatch):
    item = {"file": "a.mp4", "raw_url": "https://s3/a.mp4"}
    monkeypatch.setattr(
        fd.caps,
        "transcribe_bilingual",
        lambda *a, **k: {
            "lang": "en",
            "text_native": "",
            "segments": [],
            "text_en": "just english",
            "en_segments": [],
        },
    )
    monkeypatch.setattr(
        "urllib.request.urlretrieve", lambda u, p: open(p, "wb").close()
    )
    fd.transcribe_one(item, "base", "auto")
    assert item["transcription"] == "just english"
    assert "transcription_en" not in item
    assert item["transcription_language"] == "en"


def test_transcribe_one_marks_no_speech(tmp_path, monkeypatch):
    item = {"file": "a.mp4", "raw_url": "https://s3/a.mp4"}
    monkeypatch.setattr(
        fd.caps,
        "transcribe_bilingual",
        lambda *a, **k: {
            "lang": "pt",
            "text_native": "",
            "segments": [],
            "text_en": "",
            "en_segments": [],
        },
    )
    monkeypatch.setattr(
        "urllib.request.urlretrieve", lambda u, p: open(p, "wb").close()
    )
    fd.transcribe_one(item, "base", "auto")
    assert item["transcription_status"] == "no_speech"


def test_transcribe_one_survives_download_failure():
    item = {"file": "a.mp4", "raw_url": "https://s3/a.mp4"}
    orig = fd.caps.transcribe_bilingual
    try:
        fd.caps.transcribe_bilingual = lambda *a, **k: (_ for _ in ()).throw(
            RuntimeError("net")
        )
        fd.transcribe_one(item, "base", "auto")
    finally:
        fd.caps.transcribe_bilingual = orig
    assert "transcription_error" in item


def test_resolve_s3_url_prefers_explicit_then_basename():
    assert fd.resolve_s3_url({"file": "x.mp4", "raw_url": "https://u"}) == "https://u"
    got = fd.resolve_s3_url({"file": "dir/x.mp4"}, {"x.mp4": "raw/ns/x.mp4"})
    assert got.endswith("/raw/ns/x.mp4")
    assert fd.resolve_s3_url({"file": "y.mp4"}, {}) == ""
    assert fd.resolve_s3_url({"file": "y.mp4"}) == ""


# --- regression: silent no-op guard (2026-11-29) ---------------------------
# A missing/empty manifest dir used to return exit 0 with "manifests": 0, so
# the systemd timer would tick forever doing nothing while reporting success.
# That is the exact silent-daemon failure this unit was created to prevent.


def test_missing_manifest_dir_exits_nonzero(tmp_path):
    import farm_media_describe as d

    rc = d.main(["--manifest-dir", str(tmp_path / "nope"), "--limit", "1"])
    assert rc == 2, "empty manifest dir must NOT exit 0"


def test_empty_manifest_dir_exits_nonzero(tmp_path):
    import farm_media_describe as d

    rc = d.main(["--manifest-dir", str(tmp_path), "--limit", "1"])
    assert rc == 2


def test_default_manifest_dir_is_not_tmp(monkeypatch):
    """Default must not be /tmp: the unit sets PrivateTmp=true, so anything
    under /tmp is invisible to the service."""
    import farm_media_describe as d

    monkeypatch.delenv("FARM_MEDIA_MANIFEST_DIR", raising=False)
    captured = {}

    def _fake_run(**kw):
        captured.update(kw)
        return {"manifests": 1}

    monkeypatch.setattr(d, "run", _fake_run)
    monkeypatch.setattr(d, "load_manifests", lambda p: {"x": {}})
    d.main(["--limit", "1"])
    assert not captured["manifest_dir"].startswith("/tmp/")


def test_run_reports_dict_when_no_manifests(tmp_path):
    """run() returns a report dict, never a bare int that json.dumps prints."""
    import farm_media_describe as d

    rep = d.run(
        manifest_dir=str(tmp_path),
        model="",
        language="",
        vision_model="",
        limit=1,
        passes="transcribe",
        dry_run=True,
        index_path="",
    )
    assert isinstance(rep, dict)
    assert rep["manifests"] == 0
    assert "error" in rep


# ---------------------------------------------------------------- usd ceiling
def _index_manifest(tmp_path, n=3):
    items = []
    for i in range(n):
        it = {"file": f"v{i}.mp4", "duration_s": 60.0}
        items.append(it)
    (tmp_path / "farm-usd.json").write_text(
        json.dumps({"items": items}), encoding="utf-8"
    )
    return items


def _stub_visual_with_frames(monkeypatch, calls):
    """visual_one records each call and succeeds with a non-empty frame_index."""

    def fake(entry, model=None, fracs=None, dense=False, force=False):
        calls.append(entry.get("file"))
        entry["frame_index"] = [{"ts": 0.5, "objects": ["cacao"]}]
        return True

    monkeypatch.setattr(fd.caps, "visual_one", fake)


def test_index_pass_respects_usd_cap_and_stops_early(tmp_path, monkeypatch):
    """A dollar ceiling must stop the pass BEFORE it can be exceeded."""
    _index_manifest(tmp_path, n=10)
    calls = []
    _stub_visual_with_frames(monkeypatch, calls)
    rep = fd.run(
        manifest_dir=str(tmp_path),
        model="base",
        language="auto",
        vision_model="",
        limit=None,
        passes={"index"},
        dry_run=False,
        index_path=str(tmp_path / "frame_index.json"),
        max_usd=fd.caps.INDEX_CALL_USD_EST * 2.5,
    )
    assert rep["usd_cap_hit"] is True
    assert len(calls) == 2, f"expected 2 calls under cap, got {len(calls)}"
    assert rep["usd_estimated"] <= 2.5 * fd.caps.INDEX_CALL_USD_EST


def test_index_pass_no_cap_by_default(tmp_path, monkeypatch):
    """max_usd=0 means no ceiling -- the prior behaviour is preserved."""
    _index_manifest(tmp_path, n=4)
    calls = []
    _stub_visual_with_frames(monkeypatch, calls)
    rep = fd.run(
        manifest_dir=str(tmp_path),
        model="base",
        language="auto",
        vision_model="",
        limit=None,
        passes={"index"},
        dry_run=False,
        index_path=str(tmp_path / "frame_index.json"),
        max_usd=0,
    )
    assert rep["usd_cap_hit"] is False
    assert len(calls) == 4
    assert rep["indexed"] == 4


def test_usd_cap_is_before_the_call_not_after(tmp_path, monkeypatch):
    """Cap smaller than one call -> zero calls. Never overspend to discover the cap."""
    _index_manifest(tmp_path, n=5)
    calls = []
    _stub_visual_with_frames(monkeypatch, calls)
    rep = fd.run(
        manifest_dir=str(tmp_path),
        model="base",
        language="auto",
        vision_model="",
        limit=None,
        passes={"index"},
        dry_run=False,
        index_path=str(tmp_path / "frame_index.json"),
        max_usd=fd.caps.INDEX_CALL_USD_EST / 2,
    )
    assert calls == [], "cap below one call must make zero paid calls"
    assert rep["usd_cap_hit"] is True
    assert rep["indexed"] == 0


def test_index_call_usd_constant_matches_measured_tokens():
    """Guard the priced-in number so a silent edit can't make the cap a lie."""
    est = (
        fd.caps.INDEX_INPUT_TOKENS * fd.caps.USD_PER_MTOK_INPUT / 1_000_000
        + fd.caps.INDEX_OUTPUT_TOKENS_EST * fd.caps.USD_PER_MTOK_OUTPUT / 1_000_000
    )
    assert abs(est - fd.caps.INDEX_CALL_USD_EST) < 1e-6
    # measured 2026-11-29: 12 dense frames x 1100 tokens + 39 prompt
    assert fd.caps.INDEX_INPUT_TOKENS == 13239
