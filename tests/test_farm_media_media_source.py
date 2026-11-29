"""Media-source resolution: URL first, then a VERIFIED unique local file.

Context (2026-11-29): 1,231 of 1,525 manifest items carried no raw_url or
preview_url, so the visual/frame-index pass bailed on every one -- 0 of 1,022
videos had ever been indexed. The originals were on local disk the whole time.

Footage is attributed to a farm plot, so a wrong match would put one grower's
cacao into another's lineage. These tests pin the refusal behaviour: ambiguous
or hash-mismatched files must NEVER be used.
"""

import hashlib

import farm_media_captions as c


def _write(p, data=b"video-bytes"):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return p


def test_url_is_preferred_over_disk(tmp_path):
    src, err = c.resolve_media_source(
        {"file": "X.MOV", "raw_url": "https://s3/x.mov"}, index={}
    )
    assert src == "https://s3/x.mov"
    assert err == ""


def test_preview_url_used_when_no_raw_url(tmp_path):
    src, err = c.resolve_media_source({"preview_url": "https://s3/p.mov"}, index={})
    assert src == "https://s3/p.mov"
    assert err == ""


def test_unique_local_file_resolves(tmp_path):
    f = _write(tmp_path / "a" / "X.MOV")
    src, err = c.resolve_media_source({"file": "X.MOV"}, index={"X.MOV": [str(f)]})
    assert src == str(f)
    assert err == ""


def test_missing_file_returns_error_not_silence():
    src, err = c.resolve_media_source({"file": "NOPE.MOV"}, index={})
    assert src == ""
    assert "not on disk" in err


def test_ambiguous_files_are_refused(tmp_path):
    a = _write(tmp_path / "a" / "X.MOV")
    b = _write(tmp_path / "b" / "X.MOV")
    src, err = c.resolve_media_source(
        {"file": "X.MOV"}, index={"X.MOV": [str(a), str(b)]}
    )
    assert src == "", "ambiguous basename must not be guessed"
    assert "ambiguous" in err


def test_sha256_mismatch_is_refused(tmp_path):
    f = _write(tmp_path / "X.MOV", b"real")
    src, err = c.resolve_media_source(
        {"file": "X.MOV", "sha256": "deadbeef"},
        index={"X.MOV": [str(f)]},
    )
    assert src == ""
    assert "sha256 mismatch" in err


def test_sha256_match_is_accepted(tmp_path):
    f = _write(tmp_path / "X.MOV", b"real")
    good = hashlib.sha256(b"real").hexdigest()
    src, err = c.resolve_media_source(
        {"file": "X.MOV", "sha256": good}, index={"X.MOV": [str(f)]}
    )
    assert src == str(f)
    assert err == ""


def test_no_file_and_no_url_errors():
    src, err = c.resolve_media_source({}, index={})
    assert src == ""
    assert err


def test_local_index_skips_duplicates_dir(tmp_path):
    _write(tmp_path / "keep" / "A.MOV")
    _write(tmp_path / "duplicates" / "A.MOV")
    idx = c._local_media_index(str(tmp_path))
    assert len(idx["A.MOV"]) == 1
    assert "duplicates" not in idx["A.MOV"][0]
