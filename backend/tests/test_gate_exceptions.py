# test_gate_exceptions.py — A person's per-video gate decision applies to that video only, with its reason. Exports: none (pytest).
import json

import pytest

from core.gate.exceptions import limits_for, record


def test_a_recorded_exception_applies_to_its_video_only(tmp_path):
    path = tmp_path / "gate_exceptions.json"
    record("fp-dune", {"min_speech_covered": 0.85}, "Chakobsa shown as burned-in subtitles", "STEWARD for Cyril",
           "2026-12-24", "Dune.Part.Two.mkv", path=path)
    assert limits_for(lambda: "fp-dune", path) == {"min_speech_covered": 0.85}
    assert limits_for(lambda: "fp-other", path) is None
    assert json.loads(path.read_text(encoding="utf-8"))["fp-dune"]["reason"].startswith("Chakobsa")


def test_no_table_never_hashes_the_audio_and_a_bad_entry_is_refused(tmp_path):
    def boom():
        raise AssertionError("the fingerprint is computed only when an exception exists")
    assert limits_for(boom, tmp_path / "none.json") is None
    with pytest.raises(ValueError):
        record("fp", {"min_speech_coverd": 0.8}, "typo in the limit", "x", "2026-12-24", "v", path=tmp_path / "e.json")
    with pytest.raises(ValueError):
        record("fp", {"min_speech_covered": 0.8}, " ", "x", "2026-12-24", "v", path=tmp_path / "e.json")
    (tmp_path / "bad.json").write_text("{not json", encoding="utf-8")
    assert limits_for(lambda: "fp", tmp_path / "bad.json") is None          # unreadable: the general limits judge
