"""``--json`` must emit parseable JSON.

Regression: ``summarise`` keys its counters by ``(criterion, label)`` tuples.
``json.dumps`` rejects tuple keys, so ``--json`` raised
``TypeError: keys must be str, int, float, bool or None, not tuple`` on every
run. Nothing exercised the machine-readable path, so the breakage was invisible.
"""

import json


import farm_media_ingested as m


def _row(kind="video", name="a.MOV", ingested=False, **crit):
    return {
        "file": name,
        "kind": kind,
        "criteria": crit,
        "ingested": ingested,
    }


def test_json_safe_converts_tuple_keys_to_strings():
    """Tuple keys become 'criterion:label' so json can encode them."""
    out = m._json_safe({"video": {("on_s3", "pass"): 3}})

    assert out == {"video": {"on_s3:pass": 3}}


def test_json_safe_preserves_string_keys_and_lists():
    """It must not mangle ordinary dicts or list contents."""
    out = m._json_safe({"rows": [{"file": "a.MOV"}], "n": 2})

    assert out == {"rows": [{"file": "a.MOV"}], "n": 2}


def test_summarise_is_json_serialisable_with_all_labels():
    """pass / fail / unknown all round-trip through json.dumps."""
    rows = [
        _row(on_s3=True, transcribed=None, objects=False),
        _row(on_s3=None, transcribed=True, objects=True, ingested=False),
    ]

    payload = m._json_safe({"rows": rows, "summary": m.summarise(rows)})
    text = json.dumps(payload)  # must not raise
    back = json.loads(text)

    assert back["summary"]["criteria"]["video"]["on_s3:pass"] == 1
    assert back["summary"]["criteria"]["video"]["on_s3:unknown"] == 1
    assert back["summary"]["criteria"]["video"]["objects:pass"] == 1


def test_summarise_counts_ingested_totals():
    """Totals keep both the denominator and the ingested numerator."""
    rows = [_row(ingested=True, on_s3=True), _row(ingested=False, on_s3=False)]

    s = m.summarise(rows)

    assert s["totals"]["video"] == 2
    assert s["totals"]["video_ingested"] == 1


def test_json_flag_end_to_end_emits_parseable_json(tmp_path, monkeypatch, capsys):
    """The real ``--json`` path writes valid JSON, not an empty stdout."""
    manifest_dir = tmp_path / "manifests"
    manifest_dir.mkdir()
    (manifest_dir / "farm1.json").write_text(
        json.dumps(
            {
                "items": [
                    {
                        "file": "IMG_1.MOV",
                        "raw_url": "https://example.com/IMG_1.MOV",
                        "yt_id": "abc",
                        "preview_url": "https://example.com/IMG_1.jpg",
                        "transcription": "hi",
                        "objects": ["cacao"],
                    }
                ]
            }
        )
    )
    tree_cache = tmp_path / "tree.json"
    tree_cache.write_text(json.dumps([]))

    monkeypatch.setattr(
        "sys.argv",
        [
            "farm_media_ingested.py",
            "--manifest-dir",
            str(manifest_dir),
            "--tree-cache",
            str(tree_cache),
            "--no-s3",
            "--json",
        ],
    )

    rc = m.main()
    captured = capsys.readouterr()

    assert rc == 0
    parsed = json.loads(captured.out)  # the actual regression
    assert len(parsed["rows"]) == 1
    assert parsed["summary"]["totals"]["video"] == 1
    assert parsed["rows"][0]["kind"] == "video"
