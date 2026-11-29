"""Tests for raw_url backfill: resolve unambiguously, refuse to guess, stay idempotent."""

from __future__ import annotations

import backfill_raw_url as B


def _item(name, **kw):
    d = {"file": name}
    d.update(kw)
    return d


def test_single_candidate_resolves():
    idx = {"IMG_1.MOV": ["raw/farm-a/IMG_1.MOV"]}
    key, reason = B.resolve_key("IMG_1.MOV", "farm-a", idx)
    assert key == "raw/farm-a/IMG_1.MOV"
    assert reason == "single"


def test_absent_returns_none_and_refuses():
    key, reason = B.resolve_key("NOPE.MOV", "farm-a", {})
    assert key is None
    assert reason == "absent"


def test_ambiguous_without_farm_prefix_refuses():
    idx = {"IMG_1.MOV": ["raw/farm-a/IMG_1.MOV", "raw/farm-b/IMG_1.MOV"]}
    key, reason = B.resolve_key("IMG_1.MOV", "farm-c", idx)
    assert key is None
    assert reason == "ambiguous"


def test_ambiguous_resolved_by_farm_prefix():
    idx = {"IMG_1.MOV": ["raw/farm-a/IMG_1.MOV", "raw/farm-b/IMG_1.MOV"]}
    key, reason = B.resolve_key("IMG_1.MOV", "farm-b", idx)
    assert key == "raw/farm-b/IMG_1.MOV"
    assert reason == "farm-prefix"


def test_never_overwrites_existing_url():
    doc = {"items": [_item("IMG_1.MOV", raw_url="https://keep.me/x.mov")]}
    written, reasons = B.backfill(
        {"farm-a": doc}, {"IMG_1.MOV": ["raw/farm-a/IMG_1.MOV"]}, "bkt"
    )
    assert written == 0
    assert reasons["already-has-url"] == 1
    assert doc["items"][0]["raw_url"] == "https://keep.me/x.mov"


def test_preview_url_also_blocks_write():
    doc = {"items": [_item("IMG_1.MOV", preview_url="https://p/x.mov")]}
    written, _ = B.backfill(
        {"farm-a": doc}, {"IMG_1.MOV": ["raw/farm-a/IMG_1.MOV"]}, "bkt"
    )
    assert written == 0


def test_ignores_images():
    doc = {"items": [_item("IMG_1.HEIC")]}
    written, _ = B.backfill(
        {"farm-a": doc}, {"IMG_1.HEIC": ["raw/farm-a/IMG_1.HEIC"]}, "bkt"
    )
    assert written == 0
    assert "raw_url" not in doc["items"][0]


def test_writes_expected_url_shape():
    doc = {"items": [_item("IMG_1.MOV")]}
    B.backfill(
        {"farm-a": doc}, {"IMG_1.MOV": ["raw/farm-a/IMG_1.MOV"]}, "media.agroverse.shop"
    )
    assert doc["items"][0]["raw_url"] == (
        "https://s3.us-east-1.amazonaws.com/media.agroverse.shop/raw/farm-a/IMG_1.MOV"
    )


def test_idempotent_second_pass_writes_nothing():
    idx = {"IMG_1.MOV": ["raw/farm-a/IMG_1.MOV"]}
    doc = {"items": [_item("IMG_1.MOV")]}
    first, _ = B.backfill({"farm-a": doc}, idx, "bkt")
    second, reasons = B.backfill({"farm-a": doc}, idx, "bkt")
    assert first == 1
    assert second == 0
    assert reasons["already-has-url"] == 1


def test_missing_items_key_is_safe():
    written, _ = B.backfill({"farm-a": {}}, {"X.MOV": ["raw/farm-a/X.MOV"]}, "bkt")
    assert written == 0
