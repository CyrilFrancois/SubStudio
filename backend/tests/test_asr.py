# test_asr.py — ASR pieces that need no model: names prompt, AsrResult → cues, VAD on silence, no-audio error. Exports: none (pytest).
import numpy as np
import pytest

from core.asr_result import AsrResult, AsrSegment, AsrWord
from core.subtitles import to_srt
from core.transcriber import VideoTranscriber, names_prompt, speech_timeline


def test_names_prompt_dedups_caps_and_is_none_when_empty():
    assert names_prompt([]) is None
    assert names_prompt(["  ", ""]) is None
    assert names_prompt(["Sam", "sam", " Jay "]) == "Names: Sam, Jay."
    long = names_prompt([f"Name{i}" for i in range(200)])
    assert len(long) <= 300 + len("Names: .")


def _result(words):
    return AsrResult("turbo", "en", 0.97, 4000.0, [(0.0, 1.0)],
                     [AsrSegment(words[0].start, words[-1].end, "", -0.2, 0.01, 1.2, words)])


def test_to_cues_breaks_on_sentence_end_and_keeps_ms_timings():
    cues = _result([AsrWord(0.0, 0.4, " Hello", 0.9), AsrWord(0.5, 0.9, " there.", 0.9),
                    AsrWord(3600.2, 3601.5, " Late", 0.8)]).to_cues()
    assert [(c.id, c.start_ms, c.end_ms, c.text) for c in cues] == [
        (1, 0, 900, "Hello there."), (2, 3600200, 3601500, "Late")]
    assert "01:00:00,200 --> 01:00:01,500" in to_srt(cues)


def test_to_cues_splits_long_text_on_two_lines_and_skips_blank_words():
    words = [AsrWord(i * 0.3, i * 0.3 + 0.2, w, 0.9)
             for i, w in enumerate(" the quick brown fox jumps over the lazy dog".split(" "))]
    cues = _result(words).to_cues()
    assert len(cues) == 1 and cues[0].text.count("\n") == 1
    assert all(len(line) <= 30 for line in cues[0].text.split("\n"))


def test_a_cue_never_spans_a_silence_nor_outlasts_its_cap():
    # Fallout S01E01: the words of one sentence 11 minutes apart (music between) made a single 702 s cue.
    words = [AsrWord(1192.8, 1193.2, " One", 0.9), AsrWord(1193.3, 1193.6, " of", 0.9),
             AsrWord(1894.0, 1894.8, " choice.", 0.9),                       # 700 s later
             AsrWord(1900.0, 1960.0, " Ahh", 0.4),                           # one word stretched over music
             AsrWord(2000.0, 2000.5, " a", 0.9)]
    words += [AsrWord(2000.6 + i * 0.6, 2001.0 + i * 0.6, " word", 0.9) for i in range(14)]  # no pause, no full stop
    cues = _result(words).to_cues()
    assert [(c.start_ms, c.end_ms, c.text) for c in cues[:3]] == [
        (1192800, 1193600, "One of"), (1894000, 1894800, "choice."), (1900000, 1902000, "Ahh")]
    assert all(c.end_ms - c.start_ms <= 7000 for c in cues)
    assert sum(c.text.split().__len__() for c in cues[3:]) == 15   # every word kept, in order


def test_a_second_language_counts_only_when_sure_on_several_windows():
    from core.asr_result import spoken_languages
    iron_sky = [("en", 0.95)] * 9 + [("de", 0.9)] * 5 + [("de", 0.4), ("cy", 0.8)]
    assert spoken_languages(iron_sky, "de") == ["de", "en"]
    one_word_of_french = [("en", 0.97)] * 14 + [("fr", 0.8)] + [("de", 0.3)]   # one sure window is not a language
    assert spoken_languages(one_word_of_french, "en") == ["en"]
    assert spoken_languages([("en", 0.9)] * 20 + [("fr", 0.9)] * 2, "en") == ["en"]   # 2 of 22: under 15 %
    # Measured on Iron Sky 2026-12-24: its German windows are unsure (dialogue over music); found from either side.
    real = [("de", .63), ("en", .93), ("en", .82), ("en", 1.0), ("de", .61), ("en", .97), ("de", .55), ("en", .99),
            ("en", .99), ("en", .98), ("en", .87), ("en", .80), ("de", 1.0), ("en", .97), ("en", .99), ("en", .74)]
    assert spoken_languages(real, "de") == ["de", "en"] and spoken_languages(real, "en") == ["en", "de"]


def test_the_main_language_is_voted_across_the_film_not_from_its_opening_song():
    from core.asr_result import main_language
    # Measured on Serial Experiments Lain 03 (2026-12-24): its English opening song made Whisper say « en » at 52 %.
    lain = [("en", .50), ("ja", .96), ("ja", .93), ("ja", 1.0), ("ja", .98), ("ja", .96), ("ja", .96), ("ja", .94),
            ("ja", .91), ("ja", .91), ("ja", .96)]
    lang, p = main_language(lain)
    assert lang == "ja" and 0.85 < p < 0.9            # sure of Japanese, not sure enough to tag the audio (0.9)
    assert main_language([("en", .3), ("fr", .2)]) is None   # nothing sure: Whisper's own vote decides


def test_each_line_keeps_its_language_and_a_cue_never_mixes_two():
    from core.asr_result import label_languages
    segs = [AsrSegment(0.0, 2.0, "Where did you put the keys this morning?", -0.2, 0.01, 1.2,
                       [AsrWord(0.0, 0.5, " Where", 0.9), AsrWord(0.6, 1.9, " morning", 0.9)]),  # no full stop
            AsrSegment(2.2, 4.0, "Wo hast du heute Morgen die Schlüssel hingelegt?", -0.2, 0.01, 1.2,
                       [AsrWord(2.2, 2.6, " Wo", 0.9), AsrWord(2.7, 3.9, " hingelegt", 0.9)]),
            AsrSegment(4.1, 4.5, "Ja", -0.2, 0.01, 1.2, [AsrWord(4.1, 4.5, " Ja", 0.9)])]   # too short: as before
    label_languages(segs, ["de", "en"])
    assert [s.language for s in segs] == ["en", "de", "de"]
    r = AsrResult("turbo", "de", 0.67, 10.0, [(0.0, 5.0)], segs, languages=["de", "en"])
    assert [(c.text, c.lang) for c in r.to_cues()] == [("Where morning", "en"), ("Wo hingelegt Ja", "de")]
    assert all(c.lang is None for c in _result([AsrWord(0.0, 0.4, " Hello.", 0.9)]).to_cues())  # one language


def test_language_windows_are_30_s_of_speech_only_spread_over_the_film():
    sr = 16000
    audio = np.zeros(sr * 600, dtype=np.float32)
    speech = [(10.0 + 40 * k, 30.0 + 40 * k) for k in range(14)]        # 14 spans of 20 s: 280 s of speech
    for a, b in speech:
        audio[int(a * sr):int(b * sr)] = 1.0                            # speech is 1.0, silence 0.0
    seen = []

    class Model:
        def detect_language(self, chunk, language_detection_segments=1):
            seen.append(chunk)
            return "en", 0.9, []

    t = VideoTranscriber()
    t._get_model = lambda size: Model()
    assert t.sample_languages(audio, speech) == [("en", 0.9)] * 9      # 280 s → 9 windows, fewer than 16: all
    assert all(len(c) == 30 * sr and c.min() == 1.0 for c in seen)     # each straddles spans, never silence


def test_vad_finds_no_speech_in_silence():
    assert speech_timeline(np.zeros(16000 * 3, dtype=np.float32)) == []


def test_no_audio_track_is_a_named_error_before_any_model_loads(media):
    t = VideoTranscriber()
    with pytest.raises(Exception, match="audio track"):
        t.transcribe(str(media["no_audio"]), "id", lambda *a: None, 1, 1)
    assert t.model is None  # failed before loading 1.5 GB of Whisper
