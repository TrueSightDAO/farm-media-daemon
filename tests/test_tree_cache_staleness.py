"""A stale tree cache must not be able to answer a question about the present."""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import farm_media_ingested as ing


def _write_cache(path, paths):
    path.write_text(json.dumps(paths), encoding="utf-8")
    return str(path)


def test_fresh_cache_is_used_without_refetch(tmp_path, monkeypatch):
    cache = _write_cache(tmp_path / "tree.json", ["a/photos/X.jpg"])
    monkeypatch.setattr(
        ing, "fetch_github_tree", lambda **kw: ["live/should-not-be-used"]
    )

    tree, source = ing.load_tree(cache, max_age_s=3600, log=lambda *a: None)

    assert tree == ["a/photos/X.jpg"]
    assert source.startswith("cache")


def test_stale_cache_is_refetched(tmp_path, monkeypatch):
    cache = _write_cache(tmp_path / "tree.json", ["a/photos/X.jpg"])
    os.utime(cache, (0, 0))  # epoch -> enormously stale
    monkeypatch.setattr(ing, "fetch_github_tree", lambda **kw: ["a/frames/X_t1.0.jpg"])

    tree, source = ing.load_tree(cache, max_age_s=3600, log=lambda *a: None)

    assert tree == ["a/frames/X_t1.0.jpg"]
    assert source == "live"


def test_stale_cache_used_loudly_when_fetch_fails(tmp_path, monkeypatch):
    cache = _write_cache(tmp_path / "tree.json", ["a/photos/X.jpg"])
    os.utime(cache, (0, 0))
    monkeypatch.setattr(ing, "fetch_github_tree", lambda **kw: None)
    messages = []

    tree, source = ing.load_tree(cache, max_age_s=3600, log=messages.append)

    assert tree == ["a/photos/X.jpg"]
    assert "STALE" in source
    assert any("WARNING" in m for m in messages), "stale fallback must be loud"


def test_stale_cache_frame_is_visible_after_refetch(tmp_path, monkeypatch):
    # the regression: frame published AFTER the cache was written
    cache = _write_cache(tmp_path / "tree.json", ["farm/photos/IMG_1.HEIC"])
    os.utime(cache, (0, 0))
    monkeypatch.setattr(
        ing,
        "fetch_github_tree",
        lambda **kw: ["farm/photos/IMG_1.HEIC", "farm/frames/IMG_1_t1.0.jpg"],
    )

    tree, _ = ing.load_tree(cache, max_age_s=3600, log=lambda *a: None)

    assert "farm/frames/IMG_1_t1.0.jpg" in tree


def test_no_cache_and_no_network_is_unavailable(tmp_path, monkeypatch):
    monkeypatch.setattr(ing, "fetch_github_tree", lambda **kw: None)

    tree, source = ing.load_tree(None, log=lambda *a: None)

    assert tree is None
    assert source == "unavailable"
