"""preview_url is the GitHub frame shot (governor decision 2026-11-29).

Publishing a frame shot must therefore satisfy BOTH criteria from one upload:
  - frame_on_github: the frame path is in the farm-media-raw tree
  - three_urls:      preview_url is populated with a distinct http URL
"""

import json

import farm_media_frame_publish as pub


def _write(tmp_path, name, items, indent=2):
    p = tmp_path / name
    p.write_text(json.dumps({"items": items}, indent=indent), encoding="utf-8")
    return p


def test_preview_url_points_at_the_frame_shot():
    url = pub.preview_url_from_frame("cleide/frames/IMG_1_t4.500.jpg")
    assert url == (
        "https://raw.githubusercontent.com/TrueSightDAO/farm-media-raw"
        "/main/cleide/frames/IMG_1_t4.500.jpg"
    )


def test_frame_stem_recovers_the_video_stem():
    assert pub.frame_stem("cleide/frames/IMG_1234_t4.500.jpg") == "IMG_1234"
    assert pub.frame_stem("cleide/frames/IMG_9_t0.000.jpg") == "IMG_9"


def test_writeback_only_fills_empty_video_preview_url(tmp_path):
    _write(
        tmp_path,
        "cleide.json",
        [
            {"file": "IMG_1.MOV", "raw_url": "https://x/raw/IMG_1.MOV"},
            {"file": "IMG_2.MOV", "preview_url": "https://keep/me.jpg"},
            {"file": "IMG_3.HEIC"},  # image: must never be touched
        ],
    )
    changes = pub.apply_preview_urls(
        str(tmp_path),
        ["cleide/frames/IMG_1_t4.500.jpg", "cleide/frames/IMG_2_t1.000.jpg"],
    )
    assert list(changes) == ["IMG_1.MOV"], "only the empty video preview_url is filled"
    doc = json.loads((tmp_path / "cleide.json").read_text(encoding="utf-8"))
    by_file = {it["file"]: it for it in doc["items"]}
    assert by_file["IMG_1.MOV"]["preview_url"].endswith("IMG_1_t4.500.jpg")
    assert by_file["IMG_2.MOV"]["preview_url"] == "https://keep/me.jpg"
    assert "preview_url" not in by_file["IMG_3.HEIC"]


def test_writeback_never_clobbers_the_180_image_previews(tmp_path):
    """fazenda-clara-bahia-style HEIC items carry correct S3 preview URLs."""
    s3 = "https://s3.us-east-1.amazonaws.com/media.agroverse.shop/previews/f/IMG_9.jpg"
    _write(tmp_path, "f.json", [{"file": "IMG_9.HEIC", "preview_url": s3}])
    pub.apply_preview_urls(str(tmp_path), ["f/frames/IMG_9_t1.000.jpg"])
    doc = json.loads((tmp_path / "f.json").read_text(encoding="utf-8"))
    assert doc["items"][0]["preview_url"] == s3


def test_writeback_preserves_manifest_indentation(tmp_path):
    _write(tmp_path, "c.json", [{"file": "A.MOV"}], indent=4)
    pub.apply_preview_urls(str(tmp_path), ["c/frames/A_t1.000.jpg"])
    text = (tmp_path / "c.json").read_text(encoding="utf-8")
    assert '\n    "items"' in text, "4-space indent must be preserved, not reformatted"


def test_frame_index_json_is_never_rewritten(tmp_path):
    (tmp_path / "frame_index.json").write_text(
        json.dumps({"frame_index": [{"file": "A.MOV"}]}), encoding="utf-8"
    )
    changes = pub.apply_preview_urls(str(tmp_path), ["c/frames/A_t1.000.jpg"])
    assert changes == {}
    doc = json.loads((tmp_path / "frame_index.json").read_text(encoding="utf-8"))
    assert "preview_url" not in json.dumps(doc)


def test_writeback_is_idempotent(tmp_path):
    _write(tmp_path, "c.json", [{"file": "A.MOV"}])
    pub.apply_preview_urls(str(tmp_path), ["c/frames/A_t1.000.jpg"])
    second = pub.apply_preview_urls(str(tmp_path), ["c/frames/A_t1.000.jpg"])
    assert second == {}, "a second run must not rewrite an already-set preview_url"
