"""Tests for the ingest checker (governor Gary Teh's ingest definition)."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import farm_media_ingested as fi  # noqa: E402


TREE = [
    "cacau-na-veia-pacaje/photos/IMG_9494.HEIC",
    "cacau-na-veia-pacaje/photos/IMG_9500.HEIC",
    "cacau-na-veia-pacaje/frames/IMG_9493_t4.0.jpg",
    "cacau-na-veia-pacaje/frames/IMG_9493.jpg",
]


class TestFrameOnGithub:
    def test_matches_time_suffixed_frame(self):
        # A frame shot is published as <stem>_t<seconds>.jpg, so an exact stem
        # match alone would never find it.
        assert fi.frame_on_github("IMG_9493", TREE) is True

    def test_matches_exact_stem(self):
        assert fi.frame_on_github("IMG_9493", TREE) is True

    def test_rejects_unrelated_stem(self):
        assert fi.frame_on_github("IMG_9999", TREE) is False

    def test_unknown_without_tree(self):
        assert fi.frame_on_github("IMG_9493", None) is None

    def test_empty_stem_is_false(self):
        assert fi.frame_on_github("", TREE) is False


class TestOnGithubImage:
    def test_finds_photo(self):
        assert fi.on_github_image("IMG_9494.HEIC", TREE) is True

    def test_missing_photo(self):
        assert fi.on_github_image("IMG_0001.HEIC", TREE) is False

    def test_unknown_without_tree(self):
        assert fi.on_github_image("IMG_9494.HEIC", None) is None


class TestThreeUrls:
    ITEM = {
        "file": "IMG_9493.MOV",
        "raw_url": "https://s3.us-east-1.amazonaws.com/media.agroverse.shop/raw/f/IMG_9493.MOV",
        "preview_url": "https://s3.us-east-1.amazonaws.com/media.agroverse.shop/previews/f/IMG_9493.jpg",
        "yt_id": "abc123",
    }

    def _crit(self, **over):
        item = dict(self.ITEM)
        item.update(over)
        return fi.check_item(item, tree_paths=TREE, s3_keys=None)["criteria"]

    def test_three_distinct_locators_pass(self):
        assert self._crit()["three_urls"] is True

    def test_preview_equal_to_raw_fails(self):
        # Counting the same URL twice must not fake a pass.
        crit = self._crit(preview_url=self.ITEM["raw_url"])
        assert crit["three_urls"] is False

    def test_non_http_raw_fails(self):
        assert self._crit(raw_url="raw/f/IMG_9493.MOV")["three_urls"] is False

    def test_missing_yt_id_fails(self):
        assert self._crit(yt_id=None)["three_urls"] is False


class TestCheckItem:
    def test_video_unknown_s3_not_counted_as_pass(self):
        item = {
            "file": "IMG_9493.MOV",
            "raw_url": "https://s3.us-east-1.amazonaws.com/media.agroverse.shop/raw/f/IMG_9493.MOV",
            "preview_url": "https://s3.us-east-1.amazonaws.com/media.agroverse.shop/previews/f/IMG_9493.jpg",
            "yt_id": "abc",
            "transcription": "texto",
            "objects": ["cacao"],
        }
        row = fi.check_item(item, tree_paths=TREE, s3_keys=None)
        assert row["criteria"]["on_s3"] is None
        assert row["ingested"] is False, "unknown must not count as ingested"

    def test_fully_ingested_video(self):
        item = {
            "file": "IMG_9493.MOV",
            "raw_url": "https://s3.us-east-1.amazonaws.com/media.agroverse.shop/raw/f/IMG_9493.MOV",
            "preview_url": "https://s3.us-east-1.amazonaws.com/media.agroverse.shop/previews/f/IMG_9493.jpg",
            "yt_id": "abc",
            "transcription": "texto",
            "objects": ["cacao"],
        }
        row = fi.check_item(item, tree_paths=TREE, s3_keys={"raw/f/IMG_9493.MOV"})
        assert row["ingested"] is True

    def test_ingested_image(self):
        item = {
            "file": "IMG_9494.HEIC",
            "raw_url": "https://raw.githubusercontent.com/TrueSightDAO/farm-media-raw/main/f/photos/IMG_9494.HEIC",
            "objects": ["cacao"],
        }
        row = fi.check_item(item, tree_paths=TREE, s3_keys=None)
        assert row["ingested"] is True

    def test_image_without_objects_is_not_ingested(self):
        item = {
            "file": "IMG_9494.HEIC",
            "raw_url": "https://raw.githubusercontent.com/x/f/photos/IMG_9494.HEIC",
        }
        assert fi.check_item(item, tree_paths=TREE, s3_keys=None)["ingested"] is False


class TestKindDetection:
    def test_video_exts(self):
        assert fi.is_video("A.MOV") is True
        assert fi.is_video("a.mp4") is True

    def test_image_exts(self):
        assert fi.is_video("A.HEIC") is False
        assert fi.is_video("a.jpg") is False


class TestS3Key:
    def test_extracts_raw_key(self):
        url = "https://s3.us-east-1.amazonaws.com/media.agroverse.shop/raw/f/a.MOV"
        assert fi.s3_key_of(url) == "raw/f/a.MOV"

    def test_extracts_previews_key(self):
        url = "https://s3.us-east-1.amazonaws.com/media.agroverse.shop/previews/f/a.jpg"
        assert fi.s3_key_of(url) == "previews/f/a.jpg"

    def test_none_for_unrelated(self):
        assert fi.s3_key_of("https://example.com/a.MOV") is None
