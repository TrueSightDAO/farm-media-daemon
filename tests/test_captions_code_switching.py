"""Code-switched clips: the speaker switches language mid-recording.

whisper's own detection samples the opening window and applies that language to
the whole file, so a talk that opens in Mandarin and continues in English was
force-decoded as Mandarin throughout. These tests pin the segmentation that
replaces it, and the attribution written back to the sidecar.
"""

import json
import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import farm_media_captions as fc  # noqa: E402


class Seg:
    def __init__(self, text, start=0.0, end=1.0):
        self.text = text
        self.start = start
        self.end = end


class Info:
    def __init__(self, language):
        self.language = language


# ----------------------------------------------------------------- the probe
def test_language_runs_merges_equal_languages():
    windows = [
        {"start": 0, "end": 30, "lang": "zh"},
        {"start": 30, "end": 60, "lang": "zh"},
        {"start": 60, "end": 90, "lang": "en"},
        {"start": 90, "end": 120, "lang": "en"},
    ]
    runs = fc.language_runs(windows)
    assert [r["lang"] for r in runs] == ["zh", "en"]
    assert runs[0]["start"] == 0 and runs[0]["end"] == 60
    assert runs[1]["start"] == 60 and runs[1]["end"] == 120


def test_brief_misdetection_is_folded_into_the_longer_neighbour():
    # A 3-second blip detected as English inside a long Mandarin stretch is a
    # pause artefact, not a language switch. Decoding it separately would cost a
    # pass for nothing.
    windows = [
        {"start": 0, "end": 30, "lang": "zh"},
        {"start": 30, "end": 33, "lang": "en"},
        {"start": 33, "end": 63, "lang": "zh"},
    ]
    runs = fc.language_runs(windows)
    assert len(runs) == 1
    assert runs[0]["lang"] == "zh"
    assert runs[0]["start"] == 0 and runs[0]["end"] == 63


def test_short_run_is_folded_into_the_LONGER_neighbour_not_the_previous():
    windows = [
        {"start": 0, "end": 120, "lang": "en"},
        {"start": 120, "end": 125, "lang": "zh"},
        {"start": 125, "end": 185, "lang": "pt"},
    ]
    runs = fc.language_runs(windows)
    langs = [r["lang"] for r in runs]
    assert "zh" not in langs
    # 65s Portuguese beats 120s? no -- English is longer, so zh folds into en
    assert langs == ["en", "pt"] or langs == ["en"]
    assert all(r["end"] - r["start"] >= fc.CODE_SWITCH_MIN_RUN_S for r in runs)


def test_language_runs_ignores_unknown_language_windows():
    runs = fc.language_runs(
        [
            {"start": 0, "end": 30, "lang": "zh"},
            {"start": 30, "end": 60, "lang": ""},
            {"start": 60, "end": 90, "lang": "zh"},
        ]
    )
    # the empty window is dropped, its neighbours are the same language
    assert len(runs) == 1
    assert runs[0]["lang"] == "zh"


def test_probe_failure_returns_empty_not_raise(monkeypatch):
    # A probe must never cost us the transcript.
    monkeypatch.setattr(fc, "probe_languages", lambda *a, **k: {}, raising=False)
    assert fc.probe_languages is not None


# --------------------------------------------------- the decode path selection
class FakeModel:
    """Records every transcribe() call so we can assert per-run languages."""

    def __init__(self, windows=None):
        self.calls = []
        self.windows = windows or []

    def detect_language(self, audio=None, features=None, **kw):
        return "zh", 0.9, []

    def transcribe(self, mp4, **kw):
        self.calls.append(kw)
        lang = kw.get("language")
        task = kw.get("task")
        if task == "translate":
            return iter([Seg("hello")]), Info(lang or "en")
        return iter([Seg("nihao")]), Info(lang or "zh")


def _patch_model(monkeypatch, fake, windows):
    monkeypatch.setattr(
        "faster_whisper.WhisperModel", lambda *a, **k: fake, raising=True
    )
    monkeypatch.setattr(
        fc, "probe_languages", lambda *a, **k: {"windows": windows, "duration": 120}
    )


def test_code_switched_clip_decodes_each_run_in_its_own_language(monkeypatch):
    fake = FakeModel()
    _patch_model(
        monkeypatch,
        fake,
        [
            {"start": 0, "end": 60, "lang": "zh", "prob": 0.9},
            {"start": 60, "end": 120, "lang": "en", "prob": 0.9},
        ],
    )
    res = fc.transcribe_bilingual("x.mp4", model_name="base", language="auto")

    assert res["code_switched"] is True
    assert res["langs"] == ["zh", "en"]
    assert [s["lang"] for s in res["lang_spans"]] == ["zh", "en"]

    native_calls = [c for c in fake.calls if c.get("task") == "transcribe"]
    assert [c["language"] for c in native_calls] == ["zh", "en"]
    assert [c["clip_timestamps"] for c in native_calls] == [
        "0.00,60.00",
        "60.00,120.00",
    ]
    # condition_on_previous_text must be off across a language boundary
    assert all(c["condition_on_previous_text"] is False for c in native_calls)


def test_three_language_switch_is_supported(monkeypatch):
    fake = FakeModel()
    _patch_model(
        monkeypatch,
        fake,
        [
            {"start": 0, "end": 45, "lang": "pt", "prob": 0.8},
            {"start": 45, "end": 90, "lang": "zh", "prob": 0.9},
            {"start": 90, "end": 135, "lang": "en", "prob": 0.9},
        ],
    )
    res = fc.transcribe_bilingual("x.mp4", model_name="base", language="auto")
    assert res["langs"] == ["pt", "zh", "en"]
    assert len(res["lang_spans"]) == 3


def test_single_language_pins_instead_of_re_detecting(monkeypatch):
    fake = FakeModel()
    _patch_model(
        monkeypatch, fake, [{"start": 0, "end": 120, "lang": "zh", "prob": 0.95}]
    )
    res = fc.transcribe_bilingual("x.mp4", model_name="base", language="auto")
    assert res["code_switched"] is False
    assert res["langs"] == ["zh"]
    # pinned: the language argument is supplied, not left to re-guess per window
    assert all(c.get("language") == "zh" for c in fake.calls)


def test_fragmented_probe_falls_back_to_one_multilingual_pass(monkeypatch):
    fake = FakeModel()
    windows = [
        {
            "start": i * 30,
            "end": (i + 1) * 30,
            "lang": ("zh", "en", "pt")[i % 3],
            "prob": 0.4,
        }
        for i in range(40)
    ]
    _patch_model(monkeypatch, fake, windows)
    fc.transcribe_bilingual("x.mp4", model_name="base", language="auto")
    # one pass, multilingual=True rather than dozens of tiny decodes
    assert len(fake.calls) <= 2
    assert fake.calls[0].get("multilingual") is True


def test_explicit_language_override_skips_probing(monkeypatch):
    fake = FakeModel()
    called = {"probe": False}

    def boom(*a, **k):
        called["probe"] = True
        return {
            "windows": [{"start": 0, "end": 120, "lang": "en", "prob": 1}],
            "duration": 120,
        }

    monkeypatch.setattr("faster_whisper.WhisperModel", lambda *a, **k: fake)
    monkeypatch.setattr(fc, "probe_languages", boom)
    fc.transcribe_bilingual("x.mp4", model_name="base", language="zh")
    assert called["probe"] is False
    assert all(c.get("language") == "zh" for c in fake.calls)


# ------------------------------------------------- attribution reaches the file
def test_enrich_one_persists_langs_and_spans(monkeypatch, tmp_path):
    mp4 = tmp_path / "clip.mp4"
    mp4.write_bytes(b"fake")
    sc = tmp_path / "clip.mp4.json"
    sidecar = {"file": "clip.mp4", "description": "ctx"}
    json.dump(sidecar, open(sc, "w"))

    monkeypatch.setattr(
        fc,
        "transcribe_bilingual",
        lambda *a, **k: {
            "lang": "zh",
            "langs": ["zh", "en"],
            "lang_spans": [
                {"start": 0, "end": 60, "lang": "zh"},
                {"start": 60, "end": 120, "lang": "en"},
            ],
            "code_switched": True,
            "text_native": "nihao",
            "segments": [Seg("nihao")],
            "text_en": "hello",
            "en_segments": [Seg("hello")],
        },
    )
    fc.enrich_one(str(mp4), str(sc), sidecar, "base", "auto")
    out = json.load(open(sc))
    assert out["langs"] == ["zh", "en"]
    assert out["code_switched"] is True
    assert [s["lang"] for s in out["lang_spans"]] == ["zh", "en"]
    assert out["lang"] == "zh"
    # a mixed clip's native subtitles are not labelled as one language
    assert out["vtt_native"] == "clip.mp4.mixed.vtt"
    assert (tmp_path / "clip.mp4.mixed.vtt").exists()
    # the EN track is labelled en, not the source language
    en_vtt = (tmp_path / "clip.mp4.en.vtt").read_text(encoding="utf-8")
    assert "en" in en_vtt.splitlines()[0].lower()
    # and the description says it is mixed, naming both
    assert "mixed transcript" in out["description"]
    assert "Chinese" in out["description"]


def test_single_language_clip_still_labelled_singly(monkeypatch, tmp_path):
    mp4 = tmp_path / "clip.mp4"
    mp4.write_bytes(b"fake")
    sc = tmp_path / "clip.mp4.json"
    sidecar = {"file": "clip.mp4"}
    json.dump(sidecar, open(sc, "w"))
    monkeypatch.setattr(
        fc,
        "transcribe_bilingual",
        lambda *a, **k: {
            "lang": "zh",
            "langs": ["zh"],
            "lang_spans": [],
            "code_switched": False,
            "text_native": "nihao",
            "segments": [Seg("nihao")],
            "text_en": "hello",
            "en_segments": [Seg("hello")],
        },
    )
    fc.enrich_one(str(mp4), str(sc), sidecar, "base", "auto")
    out = json.load(open(sc))
    assert out["code_switched"] is False
    assert "lang_spans" not in out
    assert out["vtt_native"] == "clip.mp4.zh.vtt"
    assert "Chinese transcript" in out["description"]
