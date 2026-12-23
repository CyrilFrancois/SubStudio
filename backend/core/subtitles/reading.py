# reading.py — ease_reading: gives a too-fast cue more time on screen by extending its end into the silence before the next cue; never moves a start, never merges; shorten_fast: rewrites a translated line still too fast within its character budget. Exports: ease_reading, shorten_fast, MIN_GAP_MS, MAX_CUE_MS.
"""Why (S05E12, 2026-11-19): French is about 20 % longer than English, but a translation keeps its source's times by
id, and a transcript's times are Whisper's, tight to the speech. 9 % of the French lines were over the gate's 35
characters a second, so the language failed although every line was right. Captioning practice gives such a line
the pause after it: a viewer reads on after the voice stops.

Rules, all computed, none asked of a model:
- a start never moves (the line appears when it is spoken);
- an end only moves later, and stops MIN_GAP_MS before the next cue starts (no overlap, a visible change of line),
  at MAX_CUE_MS of display, and at the end of the audio;
- a cue already readable is left exactly as it was; ids, order and text never change, so everything keyed by id
  (Review's source lines, the translation cache, the untranslated-line record) still lines up.
Measured on the real S05E12 French: 91.2 % of lines readable → 96.7 % (the gate needs 95 %), share of cue time on
speech unchanged (0.931). Merging two cues would also work but breaks the 1:1 ids: not needed, so not done.
"""

from dataclasses import replace
from typing import Callable, Dict, List, Optional, Tuple

from .cues import Cue, wrap_lines

MIN_GAP_MS = 80        # two cues never touch: the eye sees the line change (common subtitling guides: 2-3 frames)
MAX_CUE_MS = 7000      # a line never stays longer than this (common subtitling guides: 6-7 s)


def _chars(c: Cue) -> int:
    return len(c.text.replace("\n", ""))


def ease_reading(cues: List[Cue], max_cps: float, audio_end_ms: Optional[int] = None,
                 min_gap_ms: int = MIN_GAP_MS, max_cue_ms: int = MAX_CUE_MS) -> List[Cue]:
    """Same cues, same ids and starts; each cue over `max_cps` ends later, as far as it needs and the gap allows.
    `cues` must be in time order (as SubStudio writes them)."""
    out: List[Cue] = []
    for i, c in enumerate(cues):
        need_ms = int(_chars(c) * 1000 / max_cps) + 1   # the shortest display at which this cue reads within max_cps
        if c.end_ms - c.start_ms >= need_ms:
            out.append(c)
            continue
        limit = c.start_ms + max_cue_ms
        if i + 1 < len(cues):
            limit = min(limit, cues[i + 1].start_ms - min_gap_ms)
        if audio_end_ms is not None:
            limit = min(limit, audio_end_ms)
        end = max(c.end_ms, min(c.start_ms + need_ms, limit))   # later or unchanged, never earlier
        out.append(c if end == c.end_ms else replace(c, end_ms=end))
    return out


def _flat(text: str) -> str:
    return " ".join(text.split())


def _refused(old: str, new: str, budget: int) -> bool:
    """A shortened line the gate could not see is wrong, refused by computation (Ghosts S01, 2026-12-22: asked to
    « leave it unfinished », the model cut « Vous venez de dire que Trevor... », meaning gone, length fine)."""
    if not new or len(new) > budget:
        return True
    stem = new.rstrip(" .…").rstrip()
    truncated = bool(stem) and old.startswith(stem) and len(stem) < len(old.rstrip(" .…"))
    new_ellipsis = new.endswith(("...", "…")) and not old.endswith(("...", "…"))
    return truncated or new_ellipsis


_END = (".", "?", "!", "…", "»", '"', ")")   # a line ending so does not run on into the next one


def _keep_run_on(old: str, new: str) -> Optional[str]:
    """A line that runs on into the next (« … se venger, » / « donc il faut… ») keeps running on: the rewrite takes
    the old ending back in place of its full stop (Ghosts S01E16, 2026-12-22: « … se venger. » then a lowercase
    « donc »). A rewrite ending on « ? » or « ! » there is a different sentence: None, refused."""
    if old.endswith(_END) or not new.endswith(_END):
        return new
    if not new.endswith("."):
        return None
    tail = old[len(old.rstrip(",;:—– ")):]   # the old line's own run-on mark (« , », « : », a dash), or nothing
    return new.rstrip(".").rstrip() + tail


def shorten_fast(cues: List[Cue], source: Dict[int, str], shorten: Callable[[str, str, int], str],
                 max_cps: float, max_line: int) -> Tuple[List[Cue], int]:
    """After ease_reading: each translated line still over `max_cps` is rewritten by `shorten(source_text,
    line, budget)` within the characters its screen time allows; a reply over budget, a truncation, a new « … » or a
    line that ran on and now ends on « ? »/« ! » keeps the line as it was (the gate then judges it); one that ran on
    and now ends on a full stop gets its run-on mark back. Ids and times never change. Returns (cues, lines shortened).

    Why (Ghosts S01, 2026-12-22): fast sitcom English leaves no pause to extend into, and 21 of 24 French translations
    failed at 6-12 % of lines over 35 cps. Measured with TranslateGemma 4B on S01E16 / S01E02: 6.5 % → 1.5 % and
    6.4 % → 1.2 %, 2-3 min per episode; of 12 lines read against the English, 9 kept the meaning, 2 lost a detail."""
    out, n = [], 0
    for c in cues:
        budget = int(max_cps * (c.end_ms - c.start_ms) / 1000)
        if len(c.text.replace("\n", "")) <= budget or c.id not in source:
            out.append(c)
            continue
        old = _flat(c.text)
        new = shorten(_flat(source[c.id]), old, budget).strip()  # may hold one line per speaker: kept as given
        new = _keep_run_on(old, new) if new else new
        if new is None or _refused(old, _flat(new), budget):
            out.append(c)
            continue
        out.append(wrap_lines([replace(c, text=new)], max_line)[0])
        n += 1
    return out, n
