# ladder.py — runs Cyril's subtitle ladder (D-0002) for one video: rungs 1–2 for every language first, then 3–4 per cell. Exports: Ladder, LadderDeps, work_dir_for.
"""
Order (doc/user-process.md §2): for every plan, OV first and source-only ones included, try the subtitles already
there (rung 1), then ONE download call for every language still missing (rung 2). Only then does each wanted cell
that is still open translate from a human subtitle that passed (rung 3), or, when no good subtitle exists anywhere,
transcribe once and translate the transcript (rung 4). A machine translation is never the source of another one.

The quality gate (core/gate, `deps.gate`) judges every subtitle before it counts: an existing one (`_existing`), a
download that ffsubsync could match to the audio (`_download`), and each translation or transcript (`_produce`). A
rejected one falls through to the next rung with the gate's sentence. A subtitle the current SubStudio did not make
is « ignored » only when `count_existing` is off; it is on by default (Cyril, 2026-11-19, D-0002).
"""
import asyncio
import hashlib
import logging
import os
import tempfile
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Dict, List, Optional, Tuple

from .acquire import FetchResult, ProvidersUnavailable, fetch
from .acquire.types import ExistingSub, Rung
from .cells import CellState, Origin, Source, VideoRun, produce_cell
from .gate import THRESHOLDS
from .jobs import JobAborted
from .subtitles import Cue, TranslationContext, Translator, detect_language, ease_reading, load_file, shorten_fast, wrap_lines

logger = logging.getLogger("SubStudio.Ladder")

_UNLABELLED = "und"  # run.human key of a human source whose language is unknown


def work_dir_for(video_path: str) -> str:
    """The per-video work folder: outside the library, so nothing is ever written beside the source."""
    root = os.getenv("SUBSTUDIO_WORK_DIR") or os.path.join(tempfile.gettempdir(), "SubStudio", "work")
    return os.path.join(root, hashlib.sha1(os.path.realpath(video_path).encode("utf-8")).hexdigest()[:16])


@dataclass
class LadderDeps:
    translator: Translator
    transcribe: Callable[[], Tuple[List[Cue], Optional[str]]]  # blocking: ASR → (cues, the language the text is in)
    load_embedded: Callable[[int], List[Cue]]         # blocking: one embedded text track (index among subtitles)
    fetch: Callable[..., FetchResult] = fetch         # blocking: (video_path, languages, work_dir)
    downloads_enabled: bool = True
    count_existing: bool = False
    preloaded: Dict[str, List[Cue]] = field(default_factory=dict)  # ExistingSub.ref → cues (the user's own pick)
    # The user's pick when its language cannot be detected (too little text): no rung 1 for it, but still a human
    # source to translate from, as the user asked.
    unlabelled: Optional[List[Cue]] = None
    # The context for a source made of these cues (core/context.get_context: the lookup plus the names in them).
    # None: the run's context as is.
    context: Optional[Callable[[Optional[List[Cue]]], TranslationContext]] = None
    # The quality gate (core/gate.evaluate) and the speech it measures against: () → (spans in ms, audio length ms),
    # blocking, called once per video. None (tests only): every subtitle is accepted as is.
    gate: Optional[Callable[..., Any]] = None
    speech: Optional[Callable[[], Tuple[List[Tuple[int, int]], Optional[int]]]] = None
    check_abort: Callable[[], None] = lambda: None
    progress: Callable[[str, int, str], None] = lambda status, percent, message: None
    # Finished work kept across retries and restarts (core/artifacts). None (tests): nothing is kept.
    artifacts: Optional[Any] = None


class Ladder:
    def __init__(self, run: VideoRun, deps: LadderDeps):
        self.run, self.deps = run, deps
        self._searched = False  # set by human(): this ladder ran rungs 1–2 itself, so fill() never searches again
        # Our own tracks that passed rung 1 with lines still in the source language (ExistingSub.untranslated): fill()
        # re-translates only those lines (_repair).
        self._partial: Dict[str, Tuple[ExistingSub, List[Cue]]] = {}

    # --- bookkeeping -------------------------------------------------------------------------------------------
    def _note(self, lang: str, text: str) -> None:
        cell = self.run.cells.get(lang)
        if cell is not None:
            cell.attempts.append(text)
        logger.info(f"{lang.upper()}: {text}")

    def _context_for(self, cues: List[Cue], lang: Optional[str], asr: bool) -> TranslationContext:
        base = self.deps.context(cues) if self.deps.context else self.run.context
        return replace(base, source_lang=lang, source_is_asr=asr)

    def _accept(self, lang: str, cues: List[Cue], rung: Rung) -> None:
        self.run.human[lang] = Source(cues=cues, rung=rung, language=lang,
                                      context=self._context_for(cues, lang, False))
        cell = self.run.cells.get(lang)
        if cell is not None:
            cell.cues, cell.origin, cell.state, cell.reason = cues, Origin(rung), CellState.PASSED, ""
        logger.info(f"{lang.upper()}: {Origin(rung).label()}" + ("" if cell else " (as a translation source)"))

    # --- rungs 1–2 ---------------------------------------------------------------------------------------------
    async def human(self) -> None:
        """Rungs 1–2 for every plan; fills run.human and passes the wanted cells they satisfy."""
        self._searched = True
        to_download: List[str] = []
        for lang, plan in self.run.plans.items():
            self.deps.check_abort()
            for step in (s for s in plan.steps if s.rung == Rung.EXISTING):
                cues, why = await self._existing(step.source)
                if cues:
                    self._accept(lang, cues, Rung.EXISTING)
                    left = step.source.untranslated
                    if left and lang in self.run.cells:
                        # Kept, and a source for the others, but its cell goes on to fill(): a line the translator
                        # refused once (SUBSTUDIO_UNTRANSLATED) is tried again rather than left forever.
                        self._partial[lang] = (step.source, cues)
                        self.run.cells[lang].state = CellState.PENDING
                        self._note(lang, f"existing: {lang} kept, {len(left)} line{'s' if len(left) > 1 else ''} "
                                         f"still in {step.source.from_language or 'the source language'}: "
                                         f"translating {'them' if len(left) > 1 else 'it'} again")
                    break
                self._note(lang, f"existing: {why}")
            if lang not in self.run.human and any(s.rung == Rung.DOWNLOAD for s in plan.steps):
                to_download.append(lang)
        if to_download and self.deps.downloads_enabled:
            await self._download(to_download)
        if self.deps.unlabelled:
            self.run.human[_UNLABELLED] = Source(cues=self.deps.unlabelled, rung=Rung.EXISTING, language=None,
                                                 context=self._context_for(self.deps.unlabelled, None, False))

    async def _existing(self, sub: ExistingSub) -> Tuple[Optional[List[Cue]], str]:
        if not sub.marked and not self.deps.count_existing:
            return None, f"ignored: {sub.language} {sub.kind}"
        if not sub.text:
            return None, f"{sub.language} {sub.kind} track is image-based and cannot be checked"
        try:
            if sub.ref in self.deps.preloaded:
                cues = self.deps.preloaded[sub.ref]
            elif sub.kind == "sidecar":
                cues = await asyncio.to_thread(load_file, sub.ref)
            else:
                cues = await asyncio.to_thread(self.deps.load_embedded, int(sub.ref))
        except JobAborted:
            raise
        except Exception as e:  # an unreadable subtitle falls through to the next rung, with its reason
            return None, f"unreadable {sub.language} {sub.kind}: {str(e)[:120]}"
        if not cues:
            return None, f"{sub.language} {sub.kind} has no lines"
        why = await self._verdict(cues, sub.language, label=sub.language)
        self.run.judged[(sub.kind, sub.ref)] = why is None
        return (None, f"{sub.language} {sub.kind} rejected: {why}") if why else (cues, "")

    async def _download(self, langs: List[str]) -> None:
        self.deps.progress("processing", 12, f"Searching online for {', '.join(l.upper() for l in langs)} subtitles...")
        try:
            # The video as it is now (renamed « X (Sub-…).mkv » after a swap, when a retry searches again); the work
            # folder stays keyed on the queued path so a retry finds the same one.
            video_now = self.run.output_path or self.run.path
            # Each candidate is gated inside the search, so a rejected one makes room for the next (another cut or
            # release); the speech the gate measures against is read once, before.
            unchecked = await self._speech_ready()

            def accept(lang: str, path: str) -> Optional[str]:
                if unchecked:
                    return unchecked
                return self._verdict_now(load_file(path), lang)

            result = await asyncio.to_thread(self.deps.fetch, video_now, langs, work_dir_for(self.run.path),
                                             accept=accept)
        except JobAborted:
            raise
        except ProvidersUnavailable:
            for lang in langs:
                self._note(lang, "download: no subtitle site answered")
            return
        except Exception as e:  # a crashed search is reported per language, never read as « none online »
            logger.error(f"Subtitle download failed: {e}")
            for lang in langs:
                self._note(lang, f"download failed: {str(e)[:120]}")
            return
        down = f" ({', '.join(sorted(result.failed_providers))} unreachable)" if result.failed_providers else ""
        for lang in langs:
            for why in result.rejected.get(lang, []):
                self._note(lang, f"download: rejected {why}")
            got = result.subtitles.get(lang)
            if got is not None:
                self._accept(lang, await asyncio.to_thread(load_file, got.path), Rung.DOWNLOAD)
            elif not result.rejected.get(lang):
                self._note(lang, f"download: none found online{down}")

    async def _search_again(self, lang: str) -> bool:
        cell, plan = self.run.cells[lang], self.run.plans[lang]
        earlier = [a for a in cell.attempts if a.startswith("download")]
        # Search again only after a failure that can pass (no site answered, a quota, nothing listed yet), never when
        # every candidate was downloaded and judged: the same files would come back and be turned down again.
        transient = ("none found online", "no subtitle site answered", "could not be downloaded", "download failed")
        if (self._searched or not self.deps.downloads_enabled or not earlier
                or not any(s.rung == Rung.DOWNLOAD for s in plan.steps)
                or not any(t in a for a in earlier for t in transient)):
            return False
        # The fresh search replaces the old lines, so the attempts read as what happened on this retry.
        cell.attempts = [a for a in cell.attempts if not a.startswith("download")]
        await self._download([lang])
        return cell.state == CellState.PASSED

    # --- rungs 3–4 ---------------------------------------------------------------------------------------------
    async def fill(self, lang: str, on_batch: Optional[Callable[[int, int], None]] = None) -> None:
        """Rung 3, else 4, for one wanted cell not passed at rungs 1–2. Ends PASSED or FAILED with one sentence.

        On a retry (a ladder that did not run human() itself), rung 2 is tried again first when the earlier search
        failed or found nothing: a daily quota resets and sites come back. A download that was found but could not
        be matched to the audio is not searched again: the same file would come back."""
        cell, plan = self.run.cells[lang], self.run.plans[lang]
        if lang in self._partial:
            await self._repair(lang, on_batch)
            return
        if await self._search_again(lang):
            return
        for step in plan.steps:
            if step.rung == Rung.TRANSLATE:
                # The plan's order first (OV first); then any other human source, e.g. the user's unlabelled pick.
                sources = [l for l in step.from_languages if l in self.run.human]
                sources += [l for l in self.run.human if l not in sources and l != lang]
                if not sources:
                    self._note(lang, "translate: no good subtitle in another language")
                    continue
                for src in sources:
                    if await self._produce(cell, self.run.human[src], on_batch):
                        return
                    if src != sources[-1]:
                        self._note(lang, f"translate from {src}: {cell.reason}")
                # A good human subtitle existed, so rung 4 (« no good subtitle anywhere ») does not apply.
                return
            if step.rung == Rung.ASR:
                try:
                    source = await self.asr()
                except JobAborted:
                    raise
                except Exception as e:
                    cell.state, cell.reason = CellState.FAILED, f"transcription failed: {str(e)[:160]}"
                    return
                await self._produce(cell, source, on_batch)
                return
        cell.state = CellState.FAILED
        cell.reason = cell.attempts[-1] if cell.attempts else "no rung could produce this language"

    async def _repair(self, lang: str, on_batch) -> None:
        """Our track passed rung 1 with lines left in its source language: keep every other line as shipped and send
        only those again, from that language's subtitle as it passed in this run, then gate the whole. The cell never
        ends worse than the track it had: when the retry cannot run or fails, the track is kept as it was."""
        sub, cues = self._partial.pop(lang)
        cell, src_lang = self.run.cells[lang], sub.from_language
        source = self.run.human.get(src_lang) if src_lang and src_lang != lang else None
        if source is None:
            why = f"no good {src_lang or 'source-language'} subtitle in this run"
        elif len(source.cues) != len(cues) or any((a.start_ms, a.end_ms) != (b.start_ms, b.end_ms)
                                                  for a, b in zip(source.cues, cues)):
            # The tag's positions name lines of the track as it was translated; another source would mislabel them.
            why = f"the {src_lang} subtitle no longer matches it line for line"
        else:
            left = set(sub.untranslated)
            known = {s.id: c.text for pos, (s, c) in enumerate(zip(source.cues, cues), start=1) if pos not in left}
            if await self._produce(cell, source, on_batch, known=known):
                return
            why = cell.reason
        self._note(lang, f"existing: the {len(sub.untranslated)} line(s) still in {src_lang} were not translated "
                         f"again ({why}); kept as it was")
        cell.cues, cell.origin, cell.state, cell.reason = cues, Origin(Rung.EXISTING), CellState.PASSED, ""

    async def _produce(self, cell, source: Source, on_batch, known: Optional[Dict[int, str]] = None) -> bool:
        """Translate (or keep, for a transcript in the cell's language) from `source`, wrap the lines as they will
        be written, then gate them. False with cell.reason set when either step fails."""
        plan = self.run.plans.get(cell.language)
        await asyncio.to_thread(produce_cell, cell, source, self.deps.translator,
                                on_batch=on_batch, check_abort=self.deps.check_abort, cache=self.deps.artifacts,
                                known=known, as_spoken=bool(plan and plan.is_ov))
        if cell.state != CellState.PASSED:
            return False
        # Wrapped at the gate's own line limit: one number, so SubStudio's wrapping can never fail its own gate.
        cell.cues = wrap_lines(cell.cues, THRESHOLDS["max_line_chars"])
        if cell.origin is not None and cell.origin.kind() in ("translated", "transcribed"):
            # Lines SubStudio wrote (never a human track): a too-fast line keeps the pause after it, at the gate's own
            # reading speed (core/subtitles/reading). Starts and ids never change.
            await self._speech_ready()
            cell.cues = ease_reading(cell.cues, THRESHOLDS["max_cps"],
                                     audio_end_ms=self.run.speech[1] if self.run.speech else None)
        # What produce_cell did, not a comparison of languages: a source speaking several languages is translated
        # line by line even into its main language, and kept as spoken for the OV (D-0006).
        translated = cell.origin is not None and cell.origin.kind() == "translated"
        shorten = getattr(self.deps.translator, "shorten", None)
        if translated and shorten is not None:
            # A line still too fast after the pause: rewritten within its character budget by the translator,
            # refused by computation when over budget or cut short (core/subtitles/reading.shorten_fast).
            def ask(src: str, text: str, budget: int) -> str:
                self.deps.check_abort()
                try:
                    return shorten(src, text, budget, cell.language, source.language)
                except JobAborted:
                    raise
                except Exception as e:  # the line stays as it was and the gate judges it: never the video's failure
                    logger.error(f"{cell.language}: shortening a too-fast line failed: {str(e)[:200]}")
                    return ""
            # A line kept as heard (already in this language, a film speaking several) is not a translation to shorten.
            cell.cues, n = await asyncio.to_thread(shorten_fast, cell.cues,
                                                   {c.id: c.text for c in source.cues if c.lang != cell.language}, ask,
                                                   THRESHOLDS["max_cps"], THRESHOLDS["max_line_chars"])
            if n:
                self._note(cell.language, f"translate: {n} line(s) too fast to read were shortened")
        # A transcript's times come from this very audio, and a translation keeps its source's times by id: so for an
        # ASR source, a sync the gate cannot measure (a short clip) is not a fault; for a human track it is.
        why = await self._verdict(cell.cues, cell.language, source=source.cues if translated else None,
                                  timing_from_audio=source.rung == Rung.ASR)
        if why:
            cell.state, cell.reason, cell.cues = CellState.FAILED, why, None
            return False
        return True

    async def _speech_ready(self) -> Optional[str]:
        """Reads the video's speech once (the gate's own detector, never Whisper's). None when it is there (or no
        gate is set), else the sentence every check gets: without the speech, nothing can be checked."""
        if self.deps.gate is None or self.run.speech is not None:
            return None
        try:
            self.run.speech = await asyncio.to_thread(self.deps.speech)
        except JobAborted:
            raise
        except Exception as e:  # no audio, unreadable audio: nothing can be checked, so nothing passes
            return f"the audio could not be checked: {str(e)[:120]}"
        return None

    def _verdict_now(self, cues: List[Cue], lang: str, label: Optional[str] = None,
                     source: Optional[List[Cue]] = None, timing_from_audio: bool = False) -> Optional[str]:
        """The gate on `cues` for `lang` (blocking; speech already read): None when it passes, else its sentence."""
        if self.deps.gate is None:
            return None
        spans, duration_ms = self.run.speech
        try:
            v = self.deps.gate(cues, spans, lang, label=label, duration_ms=duration_ms, source=source,
                               timing_from_audio=timing_from_audio)
        except JobAborted:
            raise
        except Exception as e:  # e.g. « no speech detected: sync cannot be measured »: unchecked, so not passed
            return str(e)[:200] or type(e).__name__
        return None if v.passed else (v.reason or "rejected by the quality gate")

    async def _verdict(self, cues: List[Cue], lang: str, label: Optional[str] = None,
                       source: Optional[List[Cue]] = None, timing_from_audio: bool = False) -> Optional[str]:
        """None when the gate passes `cues` for `lang`, else its one sentence (Verdict.reason)."""
        unchecked = await self._speech_ready()
        if unchecked:
            return unchecked
        return await asyncio.to_thread(self._verdict_now, cues, lang, label, source, timing_from_audio)

    async def asr(self) -> Source:
        if self.run.asr is None:
            self.deps.progress("processing", 15, "Transcribing with Whisper...")
            cues, spoken = await asyncio.to_thread(self.deps.transcribe)
            if not cues:
                raise RuntimeError("no speech detected")
            lang = spoken or detect_language(cues)
            self.run.asr = Source(cues=cues, rung=Rung.ASR, language=lang,
                                  context=self._context_for(cues, lang, True))
        return self.run.asr
