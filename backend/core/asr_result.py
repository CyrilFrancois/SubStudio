# asr_result.py — Typed ASR output (language + confidence, VAD speech, scored segments) and its cue list, plus the rules for a film that speaks several languages. Exports: AsrWord, AsrSegment, AsrResult, spoken_languages, label_languages.
"""
The quality gate (doc/user-process.md §3) and the rung-4 correction pass need more than cue text: the detected
language with its probability, where the speech is (VAD), and how sure the model was of each segment. Times here
are float seconds from the start of the audio, as Whisper gives them; to_cues() turns them into the pipeline's
integer-millisecond Cue list (core/subtitles/cues.py is the only place that writes a timestamp as text).
"""
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .subtitles import Cue

MAX_CHARS_TOTAL = 70  # characters before a cue is forced to break
MAX_CHARS_LINE = 35   # target characters per line (two lines per cue at most)
# A cue never spans a silence: the VAD drops music, but word times stay absolute, so two words of one sentence can be
# minutes apart (Fallout S01E01, 2026-12-23: « One of life's children offer » … « your choice » made one 702 s cue,
# and the transcript failed the gate at 33 % on speech). Times come from the words; these only decide where to cut.
MAX_PAUSE_S = 1.0     # a longer pause between two words starts a new cue
MAX_CUE_S = 7.0       # a cue ends before it would last longer than this
MAX_WORD_S = 2.0      # one word's own span, clamped: a word Whisper stretched over music never holds the screen
# Several languages in one film (Iron Sky, English and German, Cyril 2026-12-24: « OV mixed, as spoken; detected
# automatically »). A second language counts only when Whisper is sure of it on several sample windows.
SAMPLE_WINDOWS = 16    # speech windows of 30 s sampled across the film
# A window's language counts at this probability. Measured 2026-12-24: Iron Sky's German windows read 55-100 %
# (dialogue over music), Fallout S01E01's 16 English windows 88-100 %; 0.7 would have missed Iron Sky's German.
SURE_WINDOW = 0.5
MIN_WINDOWS = 2        # a second language needs at least this many sure windows ...
MIN_WINDOW_SHARE = 0.15  # ... and this share of the sure ones
MAX_LANGUAGES = 3
SURE_TEXT = 0.8        # a segment's text names its language at this langdetect probability


@dataclass
class AsrWord:
    start: float
    end: float
    text: str
    probability: float


@dataclass
class AsrSegment:
    start: float
    end: float
    text: str
    avg_logprob: float         # mean token log-probability; Whisper itself retries a segment below -1.0
    no_speech_prob: float      # probability the window held no speech; high + text = likely hallucination
    compression_ratio: float   # gzip ratio of the text; > 2.4 = repetitive loop (Whisper's own threshold)
    words: List[AsrWord] = field(default_factory=list)
    language: Optional[str] = None  # set only when the film speaks several languages (label_languages)


@dataclass
class AsrResult:
    model: str
    language: str                      # ISO 639-1 as Whisper names it ("en", "fr")
    language_probability: float        # 0..1; 1.0 when the language was given, not detected
    duration: float                    # whole audio track, seconds
    speech: List[Tuple[float, float]]  # VAD speech spans over the whole track (the gate's "synced/complete" base)
    segments: List[AsrSegment]
    # Every language spoken when there are several (main first), else empty: one language for the whole film.
    languages: List[str] = field(default_factory=list)

    def to_cues(self) -> List[Cue]:
        """Cues built from word timestamps: break on sentence end, past MAX_CHARS_TOTAL, at a pause over MAX_PAUSE_S,
        before a cue would pass MAX_CUE_S, or where the language changes; ids 1..n. Each cue carries its segment's
        language when the film speaks several (Cue.lang), else None."""
        words = [(AsrWord(w.start, min(w.end, w.start + MAX_WORD_S), w.text, w.probability), s.language)
                 for s in self.segments for w in s.words if w.text.strip()]
        groups, chunk, chars = [], [], 0
        for w, lang in words:
            t = w.text.strip()
            if chunk and (w.start - chunk[-1][0].end > MAX_PAUSE_S or w.end - chunk[0][0].start > MAX_CUE_S
                          or lang != chunk[0][1]):
                groups.append(chunk)
                chunk, chars = [], 0
            chunk.append((w, lang))
            chars += len(t) + 1
            if t.endswith((".", "!", "?")) or chars > MAX_CHARS_TOTAL:
                groups.append(chunk)
                chunk, chars = [], 0
        if chunk:
            groups.append(chunk)
        return [Cue(id=i, start_ms=_ms(g[0][0].start), end_ms=max(_ms(g[0][0].start), _ms(g[-1][0].end)),
                    text=_two_lines([w for w, _ in g]), lang=g[0][1])
                for i, g in enumerate(groups, 1)]


def main_language(windows: List[Tuple[str, float]]) -> Optional[Tuple[str, float]]:
    """The film's main language from sample windows spread over it: the one with the most probability summed over
    its sure windows, and that sum over all windows as its probability. None when no window is sure.
    Why (Serial Experiments Lain, 2026-12-24): Whisper's own vote over the FIRST three speech segments heard the
    English opening song and said « en » at 52 %; 10 of 11 sample windows said Japanese, and decoding Japanese as
    English dropped most lines (« incomplete: 12-18 % of the speech has no subtitle »)."""
    votes: Dict[str, float] = {}
    for lang, p in windows:
        if p >= SURE_WINDOW:
            votes[lang] = votes.get(lang, 0.0) + p
    if not votes:
        return None
    lang = max(votes, key=votes.get)
    return lang, round(votes[lang] / len(windows), 3)


def spoken_languages(windows: List[Tuple[str, float]], main: str) -> List[str]:
    """The languages a film speaks, from Whisper's detection on sample speech windows [(language, probability)]: the
    main one, plus each other language that is sure (≥ SURE_WINDOW) on at least MIN_WINDOWS windows and
    MIN_WINDOW_SHARE of the sure ones. [main] alone means one language for the whole film."""
    sure = [lang for lang, p in windows if p >= SURE_WINDOW]
    counts: Dict[str, int] = {}
    for lang in sure:
        counts[lang] = counts.get(lang, 0) + 1
    others = [lang for lang, n in sorted(counts.items(), key=lambda kv: -kv[1])
              if lang != main and n >= MIN_WINDOWS and n >= MIN_WINDOW_SHARE * len(sure)]
    return [main] + others[:MAX_LANGUAGES - 1]


def label_languages(segments: List[AsrSegment], languages: List[str]) -> None:
    """Sets each segment's language from its text, choosing only among the film's `languages` (langdetect's best
    allowed guess when it is clear on 3+ words); an unclear segment takes the language of the one before it (the
    main language for the first). Whisper re-detects the language per 30 s window, so the text is the finer signal."""
    from langdetect import DetectorFactory, LangDetectException, detect_langs
    DetectorFactory.seed = 0
    allowed, last = set(languages), languages[0]
    for s in segments:
        guess = None
        if len(s.text.split()) >= 3:
            try:
                ranked = [g for g in detect_langs(s.text) if g.lang.split("-")[0] in allowed]
            except LangDetectException:
                ranked = []
            if ranked and ranked[0].prob >= SURE_TEXT:
                guess = ranked[0].lang.split("-")[0]
        s.language = last = guess or last


def _ms(seconds: float) -> int:
    return int(round(max(0.0, seconds) * 1000))


def _two_lines(words: List[AsrWord]) -> str:
    """Two lines at most, broken at the space nearest the middle."""
    text = " ".join(w.text.strip() for w in words)
    if len(text) > MAX_CHARS_LINE:
        spaces = [i for i, c in enumerate(text) if c == " "]
        if spaces:
            cut = min(spaces, key=lambda i: abs(i - len(text) // 2))
            text = text[:cut] + "\n" + text[cut + 1:]
    return text
