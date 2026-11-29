"""Bilingual transcription: keep the spoken language AND translate to English.

The bug this locks down: whisper's task="translate" was the only mode used, so
the spoken words were discarded and only an English paraphrase survived. For a
Chinese talk the original speech is itself indexable content.
"""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import farm_media_captions as fc


class _Seg:
    def __init__(self, s, e, t):
        self.start, self.end, self.text = s, e, t


class _Info:
    def __init__(self, language):
        self.language = language


class _FakeModel:
    """Stand-in for WhisperModel: records the passes it was asked for."""

    calls = []

    def __init__(self, *a, **k):
        pass

    def transcribe(
        self,
        path,
        task="transcribe",
        vad_filter=True,
        language=None,
        multilingual=False,
    ):
        _FakeModel.calls.append(
            {"task": task, "language": language, "multilingual": multilingual}
        )
        if task == "transcribe":
            return iter([_Seg(0.0, 2.0, "今天我们从云南来")]), _Info("zh")
        return iter([_Seg(0.0, 2.0, "Today we come from Yunnan")]), _Info("zh")


def _install(monkeypatch):
    import faster_whisper

    _FakeModel.calls = []
    monkeypatch.setattr(faster_whisper, "WhisperModel", _FakeModel)


def test_chinese_audio_keeps_native_and_english(monkeypatch):
    _install(monkeypatch)
    res = fc.transcribe_bilingual("/fake.mp4", "base", "auto")
    assert res["lang"] == "zh"
    assert "今天" in res["text_native"]
    assert "Yunnan" in res["text_en"]
    # Both passes actually ran, in the right order.
    assert [c["task"] for c in _FakeModel.calls] == ["transcribe", "translate"]


def test_second_pass_is_pinned_to_the_detected_language(monkeypatch):
    """An unpinned translate pass can re-guess and translate the wrong source."""
    _install(monkeypatch)
    fc.transcribe_bilingual("/fake.mp4", "base", "auto")
    assert _FakeModel.calls[1]["language"] == "zh"


def test_english_audio_does_not_duplicate_itself(monkeypatch):
    class EngModel(_FakeModel):
        def transcribe(
            self,
            path,
            task="transcribe",
            vad_filter=True,
            language=None,
            multilingual=False,
        ):
            _FakeModel.calls.append(
                {"task": task, "language": language, "multilingual": multilingual}
            )
            return iter([_Seg(0, 1, "hello there")]), _Info("en")

    import faster_whisper

    _FakeModel.calls = []
    monkeypatch.setattr(faster_whisper, "WhisperModel", EngModel)
    res = fc.transcribe_bilingual("/fake.mp4", "base", "auto")
    assert res["text_en"] == "hello there"
    assert res["text_native"] == ""  # same words; not stored twice
    assert [c["task"] for c in _FakeModel.calls] == ["transcribe"]  # 1 pass only


def test_description_shows_native_before_english():
    d = fc.build_description(
        "Today we come from Yunnan",
        "Puyuan organic farm",
        "",
        native="今天我们从云南来",
        native_lang="zh",
    )
    nat_at = d.index("今天")
    en_at = d.index("Today we come")
    assert nat_at < en_at, "spoken language must precede its translation"
    assert "Chinese transcript" in d
    assert d.startswith("Puyuan organic farm")


def test_description_without_native_is_unchanged():
    assert fc.build_description("Hi there.") == "Hi there."


def test_long_native_cannot_evict_the_english_track():
    """The old single [:DESC_MAX_CHARS] slice would drop EN entirely."""
    d = fc.build_description(
        "english side " * 400,
        "",
        "",
        native="\u4e2d\u6587" * 5000,
        native_lang="zh",
    )
    assert "english side" in d, "English track must survive a huge native track"
    assert len(d) < 6000


def test_vtt_header_carries_the_language():
    vtt = fc._label_vtt(fc.build_vtt([_Seg(0, 1, "hello")]), "zh")
    assert vtt.splitlines()[0].startswith("WEBVTT")
    assert "Chinese" in vtt.splitlines()[0]


def test_enrich_one_persists_native_track(tmp_path, monkeypatch):
    mp4 = tmp_path / "clip.mp4"
    mp4.write_bytes(b"fake")
    sc = tmp_path / "clip.mp4.json"
    sidecar = {"file": "clip.mp4", "description": "orig ctx"}
    json.dump(sidecar, open(sc, "w"))

    def fake_bi(path, model_name="base", language="auto"):
        return {
            "lang": "zh",
            "text_native": "\u4eca\u5929\u6211\u4eec\u4ece\u4e91\u5357\u6765",
            "segments": [
                _Seg(0, 2, "\u4eca\u5929\u6211\u4eec\u4ece\u4e91\u5357\u6765")
            ],
            "text_en": "Today we come from Yunnan",
            "en_segments": [_Seg(0, 2, "Today we come from Yunnan")],
        }

    monkeypatch.setattr(fc, "transcribe_bilingual", fake_bi)
    assert fc.enrich_one(str(mp4), str(sc), sidecar, "base", "auto") is True

    out = json.load(open(sc))
    assert out["lang"] == "zh"
    assert "\u4eca\u5929" in out["transcript_native"]
    assert out["vtt_native"] == "clip.mp4.zh.vtt"
    assert out["transcript_en"] == "Today we come from Yunnan"
    assert (tmp_path / "clip.mp4.zh.vtt").exists()
    assert "\u4eca\u5929" in open(tmp_path / "clip.mp4.zh.vtt", encoding="utf-8").read()
    # The .en.vtt holds the translation, so it must be labelled English -- the
    # Chinese label belongs on the native track, which is asserted above.
    assert "English" in open(tmp_path / "clip.mp4.en.vtt", encoding="utf-8").readline()


def test_enrich_one_clears_stale_native_on_english_clip(tmp_path, monkeypatch):
    mp4 = tmp_path / "clip.mp4"
    mp4.write_bytes(b"fake")
    sc = tmp_path / "clip.mp4.json"
    sidecar = {"file": "clip.mp4", "transcript_native": "stale", "vtt_native": "x.vtt"}
    json.dump(sidecar, open(sc, "w"))

    def fake_bi(path, model_name="base", language="auto"):
        return {
            "lang": "en",
            "text_native": "",
            "segments": [],
            "text_en": "hello",
            "en_segments": [_Seg(0, 1, "hello")],
        }

    monkeypatch.setattr(fc, "transcribe_bilingual", fake_bi)
    fc.enrich_one(str(mp4), str(sc), sidecar, "base", "auto")
    out = json.load(open(sc))
    assert "transcript_native" not in out
    assert "vtt_native" not in out


def test_transcribe_en_legacy_shim_still_returns_two_tuple(monkeypatch):
    _install(monkeypatch)
    text, segs = fc.transcribe_en("/fake.mp4", "base", "auto")
    assert "Yunnan" in text
    assert isinstance(segs, list)
