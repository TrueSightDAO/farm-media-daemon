"""Tests for the preview_url backfill (three_urls remediation)."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import farm_media_backfill_preview_url as bf

BUCKET = "https://s3.us-east-1.amazonaws.com/media.agroverse.shop"


def _stems(*keys):
    idx = {}
    for k in keys:
        stem = os.path.splitext(os.path.basename(k))[0].lower()
        idx.setdefault(stem, []).append(k)
    return idx


def test_builds_url_from_previews_object():
    stems = _stems("previews/fazenda-dona-rosa/IMG_8539.jpg")
    url = bf.preview_url_for({"file": "IMG_8539.mp4"}, stems)

    assert url == f"{BUCKET}/previews/fazenda-dona-rosa/IMG_8539.jpg"


def test_case_insensitive_extension_match():
    # manifests mix .mp4/.MOV, preview object is always .jpg
    stems = _stems("previews/cvp/IMG_7833.jpg")

    assert bf.preview_url_for({"file": "IMG_7833.MOV"}, stems)


def test_prefers_same_farm_when_stems_collide():
    stems = _stems(
        "previews/other-farm/IMG_1.jpg",
        "previews/rancho-maranta-plot-2/IMG_1.jpg",
    )
    url = bf.preview_url_for(
        {"file": "IMG_1.mp4", "_farm": "rancho-maranta-plot-2"}, stems
    )

    assert "rancho-maranta-plot-2" in url


def test_returns_none_when_no_preview_object():
    stems = _stems("raw/cvp/IMG_7833.MOV")

    assert bf.preview_url_for({"file": "IMG_7833.MOV"}, stems) is None


def test_returns_none_for_empty_file():
    assert bf.preview_url_for({"file": ""}, {}) is None


def test_plan_skips_items_that_already_have_preview_url():
    stems = _stems("previews/x/IMG_2.jpg")
    manifests = [("x", [{"file": "IMG_2.mp4", "preview_url": "https://already/there"}])]

    assert bf.plan(manifests, stems) == []


def test_plan_does_not_mutate_input():
    stems = _stems("previews/x/IMG_3.jpg")
    item = {"file": "IMG_3.mp4"}
    manifests = [("x", [item])]

    bf.plan(manifests, stems)

    assert "preview_url" not in item
