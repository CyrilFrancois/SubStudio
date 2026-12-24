# D-0006 A film that speaks several languages keeps each line in its own language

**Date:** 2026-12-24 · **Decided by:** Cyril (two choices, asked in the SubStudio thread), built by Claude ·
**Status:** accepted.

**Context.** Iron Sky (2012) is half English, half German. SubStudio gave a whole film one language: Whisper detected
German at 67 % and decoded everything as German, so the English half came out as German or garbled, and no
translator source language could be named (« the subtitle's own language could not be detected »).

**Decision** (Cyril, 2026-12-24):
1. **The OV track is mixed, as spoken:** each line in the language actually spoken.
2. **Detected automatically:** no per-video option.

**Mechanism.**
- `core/transcriber.sample_languages`: Whisper's language on 16 windows of 30 s of speech, spread over the film;
  `core/asr_result.spoken_languages`: a second language counts when sure (≥ 0.5) on 2+ windows and 15 %+ of them.
  Only then is the film decoded with `multilingual=True` (Whisper re-detects per 30 s window), and
  `label_languages` names each segment's language from its text, among the film's languages only.
- Each cue carries its language (`Cue.lang`; None for every one-language track, so nothing else changes), and a cue
  never mixes two (`AsrResult.to_cues`).
- `core/cells.produce_cell`: the OV cell (`plan.is_ov`) keeps the mixed transcript as is; every other cell keeps the
  lines already in its language as heard and translates the others, one run per source language.
- `core/gate/verdict.evaluate`: a mixed track's text may be any of its languages; a source line already in the wanted
  language is not « left untranslated ».
- `ASR_VERSION` 3: one-language transcripts made before are transcribed again.

**Measured** (2026-12-24, sampling alone, beside a running transcription): Iron Sky → German and English (German
windows 55-100 %, English 74-100 %); Fallout S01E01 → English only (16 windows 88-100 %). 200-223 s per film
under that load: about 4-5 % of a film's transcription time.

**Limits.** A 30 s window holding both languages is decoded in one of them. The OV track is tagged with the audio's
main language although it is mixed. A bilingual track read back from the file loses its per-line languages (SRT has
no field): a retry transcribes again (cached).

**Reopen if** a mono-language film is found split in two languages (false second language), or the sampling cost
matters more than bilingual films.
