# transcriber.py — VideoTranscriber: Faster-Whisper (turbo, int8, VAD, 4 threads) → AsrResult, with killable audio extraction, OV detection and span re-runs. Exports: VideoTranscriber, names_prompt, speech_timeline.

import os
import logging
import ffmpeg
import gc
from faster_whisper import WhisperModel
from faster_whisper.audio import decode_audio
from faster_whisper.vad import VadOptions, get_speech_timestamps
from typing import Callable, List, Optional, Sequence, Tuple
from pathlib import Path

import numpy as np

from .asr_result import (SAMPLE_WINDOWS, AsrResult, AsrSegment, AsrWord, label_languages, main_language,
                         spoken_languages)
from .jobs import JobHandle, JobAborted

logger = logging.getLogger("SubStudio.Transcriber")

SAMPLE_RATE = 16000
# Half of this 8-thread laptop (D-0001). CTranslate2 takes its thread count from cpu_threads, not from
# OMP_NUM_THREADS alone, so the cap is passed explicitly.
ASR_THREADS = int(os.getenv("ASR_THREADS", "4"))
DEFAULT_MODEL = os.getenv("WHISPER_MODEL", "turbo")
# Whisper keeps only the last ~224 tokens of a prompt, and long prose prompts make it hallucinate: names only.
MAX_PROMPT_CHARS = 300
VAD = VadOptions(min_silence_duration_ms=500)


def names_prompt(names: Sequence[str]) -> Optional[str]:
    """A short 'Names: A, B.' prompt that biases spelling of proper nouns, or None when there are none."""
    seen, kept, length = set(), [], 0
    for n in (s.strip() for s in names):
        if not n or n.lower() in seen or length + len(n) + 2 > MAX_PROMPT_CHARS:
            continue
        seen.add(n.lower())
        kept.append(n)
        length += len(n) + 2
    return f"Names: {', '.join(kept)}." if kept else None


def speech_timeline(audio: np.ndarray) -> List[Tuple[float, float]]:
    """Silero VAD speech spans in seconds: what the quality gate measures sync and coverage against."""
    return [(c["start"] / SAMPLE_RATE, c["end"] / SAMPLE_RATE) for c in get_speech_timestamps(audio, VAD)]


class VideoTranscriber:
    def __init__(self, model_size: str = DEFAULT_MODEL):
        self.model = None
        self.current_model_size = None
        self.default_model_size = model_size

    def _get_model(self, model_size: str):
        if self.model is None or self.current_model_size != model_size:
            if self.model is not None:
                logger.warning(f"Model mismatch. Clearing [{self.current_model_size}] to load [{model_size}]...")
                self.model = None
                gc.collect()

            logger.info(f"LOADING WHISPER MODEL: [{model_size}] (CPU, int8, {ASR_THREADS} threads)")
            self.model = WhisperModel(model_size, device="cpu", compute_type="int8",
                                      cpu_threads=ASR_THREADS, num_workers=1)
            self.current_model_size = model_size
        return self.model

    def extract_audio(self, video_path: str, job: Optional[JobHandle] = None) -> str:
        audio_path = str(Path(video_path).with_suffix(".tmp.wav"))
        process = None
        try:
            # run_async (not run) so the child PID is reachable and abort() can kill it.
            process = (
                ffmpeg
                .input(video_path)
                .output(audio_path, acodec='pcm_s16le', ac=1, ar='16k', vn=None, sn=None)
                .overwrite_output()
                .run_async(pipe_stdout=True, pipe_stderr=True)
            )
            if job:
                job.track(process)
            _, stderr = process.communicate()

            if job and job.is_aborted:
                raise JobAborted(job.file_id)

            if process.returncode != 0:
                # The tail: ffmpeg prints its version banner first and the actual reason last.
                logger.error(f"❌ Audio extraction failed: {stderr.decode(errors='ignore').strip()[-400:]}")
                return ""
            return audio_path
        except JobAborted:
            raise
        except Exception as e:
            logger.error(f"❌ Audio extraction failed: {e}")
            return ""
        finally:
            if job:
                job.untrack()

    def load_audio(self, video_path: str, job: Optional[JobHandle] = None) -> np.ndarray:
        """The video's first audio track as 16 kHz mono float32. Raises on no audio track or empty audio."""
        audio_file = self.extract_audio(video_path, job=job)
        try:
            if not audio_file or not os.path.exists(audio_file):
                raise Exception("Could not extract an audio track (none in the file, or ffmpeg failed).")
            audio = decode_audio(audio_file, sampling_rate=SAMPLE_RATE)
        finally:
            if audio_file and os.path.exists(audio_file):
                try:
                    os.remove(audio_file)
                except OSError as e:
                    logger.warning(f"Could not delete temp audio {audio_file}: {e}")
        if len(audio) == 0:
            raise Exception("The audio track is empty (0 s): nothing to transcribe.")
        return audio

    def detect_language(self, audio: np.ndarray, model_size: Optional[str] = None) -> Tuple[str, float]:
        """OV: the spoken language and its probability (languages())."""
        lang, prob, _ = self.languages(audio, speech_timeline(audio), model_size)
        return lang, prob

    def languages(self, audio: np.ndarray, speech: Sequence[Tuple[float, float]], model_size: Optional[str] = None
                  ) -> Tuple[str, float, List[Tuple[str, float]]]:
        """(main language, its probability, the sample windows): voted over windows spread across the whole film
        (asr_result.main_language), since the first speech is often a song or a cold open in another language;
        Whisper's own vote over the first 3 speech segments only when no window is sure."""
        windows = self.sample_languages(audio, speech, model_size)
        voted = main_language(windows)
        if voted:
            return voted[0], voted[1], windows
        lang, prob, _ = self._get_model(model_size or self.default_model_size).detect_language(
            audio, vad_filter=True, vad_parameters=VAD, language_detection_segments=3)
        return lang, prob, windows

    def sample_languages(self, audio: np.ndarray, speech: Sequence[Tuple[float, float]],
                         model_size: Optional[str] = None) -> List[Tuple[str, float]]:
        """Whisper's language on up to SAMPLE_WINDOWS windows of 30 s of speech only, spread evenly over the film:
        [(language, probability)]. 5-14 s per window on this laptop (measured beside a running transcription).
        Only the sampled windows are copied, never the whole film's speech."""
        spans = [(int(a * SAMPLE_RATE), int(b * SAMPLE_RATE)) for a, b in speech] or [(0, len(audio))]
        total, size = sum(b - a for a, b in spans), 30 * SAMPLE_RATE
        chunks = max(1, total // size)
        picks = sorted({int(i * chunks / SAMPLE_WINDOWS) for i in range(SAMPLE_WINDOWS)}) if chunks > SAMPLE_WINDOWS \
            else list(range(chunks))

        def window(offset: int) -> np.ndarray:
            """30 s of speech starting `offset` samples into the speech, gathered across spans."""
            parts, need, seen = [], size, 0
            for a, b in spans:
                if seen + (b - a) <= offset:
                    seen += b - a
                    continue
                start = a + max(0, offset - seen)
                take = min(b, start + need)
                parts.append(audio[start:take])
                need -= take - start
                seen += b - a
                if need <= 0:
                    break
            return np.concatenate(parts)

        model = self._get_model(model_size or self.default_model_size)
        out = []
        for i in picks:
            lang, prob, _ = model.detect_language(window(i * size), language_detection_segments=1)
            out.append((lang, prob))
        return out

    def detect_video_language(self, video_path: str, job: Optional[JobHandle] = None) -> Tuple[str, float]:
        """The OV of a video whose audio stream carries no language tag (plan() needs it before planning).
        Raises the same named errors as transcribe() on no audio track, empty audio or no speech."""
        audio = self.load_audio(video_path, job=job)
        if not speech_timeline(audio):
            raise Exception("No speech detected: the audio language cannot be identified.")
        return self.detect_language(audio)

    def transcribe(
        self,
        video_path: str,
        file_id: str,
        on_progress: Callable,
        current_file: int,
        total_files: int,
        model_size: Optional[str] = None,
        names: Sequence[str] = (),
        language: Optional[str] = None,
        spans: Optional[Sequence[Tuple[float, float]]] = None,
        job: Optional[JobHandle] = None
    ) -> AsrResult:
        """Transcribe the whole track, or only `spans` (seconds) for a correction re-run. `language` given (the OV
        once known) skips detection; otherwise it is detected and returned with its probability."""
        file_prefix = f"[{current_file}/{total_files} Files]"
        target_size = model_size or self.default_model_size

        try:
            on_progress(file_id, "transcribing", 5, f"{file_prefix} Step 2/5: Extracting audio...")
            audio = self.load_audio(video_path, job=job)
            duration = len(audio) / SAMPLE_RATE
            speech = speech_timeline(audio)
            if not speech:
                raise Exception(f"No speech detected in {duration:.0f} s of audio: no subtitle to make.")

            whisper = self._get_model(target_size)
            languages: List[str] = []
            if language:
                lang_prob = 1.0
            else:
                language, lang_prob, windows = self.languages(audio, speech, target_size)
                logger.info(f"Detected audio language: {language} ({lang_prob:.0%})")
                if not spans:
                    # A film may speak several languages (Iron Sky: English and German): from the same windows,
                    # so a one-language film is decoded in one language as before.
                    found = spoken_languages(windows, language)
                    if len(found) > 1:
                        languages = found
                        logger.info(f"Several languages spoken: {', '.join(found)} "
                                    f"({', '.join(f'{l} {p:.0%}' for l, p in windows)}): each line keeps its own")

            options = dict(language=language, beam_size=5, word_timestamps=True,
                           initial_prompt=names_prompt(names), condition_on_previous_text=False)
            if languages:
                options["multilingual"] = True   # Whisper re-detects the language on every 30 s window
            if spans:
                # faster-whisper ignores the VAD when clips are given: the caller chose the spans.
                options["clip_timestamps"] = [x for s in spans for x in s]
            else:
                # Silero VAD skips silence and music, the main source of invented lines on quiet passages.
                options.update(vad_filter=True, vad_parameters=VAD)
            segments, _ = whisper.transcribe(audio, **options)

            out: List[AsrSegment] = []
            last_logged_pct = -1
            for seg in segments:
                if job:
                    job.raise_if_aborted()
                out.append(AsrSegment(
                    start=seg.start, end=seg.end, text=seg.text.strip(), avg_logprob=seg.avg_logprob,
                    no_speech_prob=seg.no_speech_prob, compression_ratio=seg.compression_ratio,
                    words=[AsrWord(w.start, w.end, w.word, w.probability) for w in (seg.words or [])]))

                current_pct = min(100, int(seg.end / duration * 100))
                on_progress(file_id, "transcribing", 10 + current_pct * 80 // 100,
                            f"{file_prefix} Step 2/5: AI Transcribing ({current_pct}%)")
                if current_pct >= last_logged_pct + 5:
                    logger.info(f"Transcription Progress: {current_pct}%")
                    last_logged_pct = (current_pct // 5) * 5

            if not any(w.text.strip() for s in out for w in s.words):
                # An empty result would flow on to translation and muxing as a « done » job with blank tracks.
                raise Exception(f"No words recognised in {duration:.0f} s of audio: no subtitle to make.")

            if languages:
                label_languages(out, languages)
            on_progress(file_id, "transcribing", 95, f"{file_prefix} Step 2/5: Finalizing subtitles...")
            return AsrResult(model=target_size, language=language, language_probability=lang_prob,
                             duration=duration, speech=speech, segments=out, languages=languages)

        except JobAborted:
            logger.warning(f"🛑 {file_prefix} Transcription aborted by user.")
            raise
        except Exception as e:
            logger.error(f"❌ {file_prefix} Transcription error: {str(e)}")
            raise
