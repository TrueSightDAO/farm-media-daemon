"""``on_s3`` must not call an object absent just because no key is derivable.

Regression: a video whose manifest entry has an empty ``raw_url`` cannot yield
an S3 key, so ``on_s3`` reported ``False`` -- "absent from S3" -- for objects
that were verifiably in the bucket (57/57 stems found). Absence of evidence was
being reported as evidence of absence.
"""

import farm_media_ingested as m

KEYS = [
    "previews/fazenda-dona-rosa/IMG_8539.jpg",
    "raw/rancho-maranta-plot-2/IMG_7672.MOV",
    "raw/cvp/IMG_7833.MOV",
]


def test_build_stem_index_groups_by_lowercased_stem():
    idx = m.build_stem_index(KEYS)

    assert idx["img_8539"] == ["previews/fazenda-dona-rosa/IMG_8539.jpg"]
    assert idx["img_7672"] == ["raw/rancho-maranta-plot-2/IMG_7672.MOV"]


def test_build_stem_index_handles_empty():
    assert m.build_stem_index(None) == {}
    assert m.build_stem_index([]) == {}


def test_on_s3_true_via_stem_when_raw_url_missing():
    """The bug: empty raw_url made this False even though the object exists."""
    item = {"file": "IMG_8539.mp4", "raw_url": ""}
    crit = m.check_item(item, s3_keys=KEYS, s3_stems=m.build_stem_index(KEYS))[
        "criteria"
    ]

    assert crit["on_s3"] is True


def test_on_s3_true_via_stem_across_extension(tmp_path):
    """A .MOV on S3 satisfies a manifest naming .mp4 -- same stem."""
    item = {"file": "IMG_7672.mp4", "raw_url": ""}
    crit = m.check_item(item, s3_keys=KEYS, s3_stems=m.build_stem_index(KEYS))[
        "criteria"
    ]

    assert crit["on_s3"] is True


def test_on_s3_false_when_stem_absent_everywhere():
    """A genuinely missing object must still fail."""
    item = {"file": "IMG_9999.mp4", "raw_url": ""}
    crit = m.check_item(item, s3_keys=KEYS, s3_stems=m.build_stem_index(KEYS))[
        "criteria"
    ]

    assert crit["on_s3"] is False


def test_on_s3_unknown_is_preserved_when_no_index():
    """No index means unknown -- never False. Unknown is not failure."""
    item = {"file": "IMG_8539.mp4", "raw_url": ""}
    crit = m.check_item(item, s3_keys=None)["criteria"]

    assert crit["on_s3"] is None


def test_exact_key_still_wins_without_index():
    """A derivable raw_url key must pass without any stem index."""
    item = {
        "file": "IMG_8539.mp4",
        "raw_url": "https://x.s3.amazonaws.com/previews/fazenda-dona-rosa/IMG_8539.jpg",
    }
    crit = m.check_item(item, s3_keys=KEYS)["criteria"]

    assert crit["on_s3"] is True
