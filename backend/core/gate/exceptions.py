# exceptions.py — Per-video gate limits decided by a person, with the reason, keyed by the audio's fingerprint. Exports: limits_for, record, EXCEPTIONS_FILE.
"""A film can be right to fail a general limit: Dune Part Two's Fremen dialogue is in an invented language that the
film shows through burned-in subtitles, so its transcript covers 86 % of the speech, and a line there would be wrong
text (STEWARD for Cyril, 2026-12-24, away mode, Cyril may overturn). Such a decision is recorded here, never by
loosening THRESHOLDS for every video.

Kept in <STATE_DIR>/gate_exceptions.json, keyed by core/artifacts.audio_fingerprint: SubStudio renames a video on
every update (« (Sub-EN,FR) »), and the fingerprint survives that, as the transcription cache does. Each entry:
{"limits": {threshold: value}, "reason": "...", "decided_by": "...", "date": "YYYY-MM-DD", "video": "<name then>"}.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Callable, Dict, Optional

from .verdict import THRESHOLDS

logger = logging.getLogger("SubStudio.Gate.Exceptions")

EXCEPTIONS_FILE = "gate_exceptions.json"


def _path() -> Path:
    from api.config import STATE_DIR  # the one state dir (artifacts.py does the same)
    return Path(STATE_DIR) / EXCEPTIONS_FILE


def _load(path: Optional[Path] = None) -> Dict[str, dict]:
    p = path or _path()
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:  # unreadable: no exception applies, the general limits judge (never looser)
        logger.error("Gate exceptions in %s are unreadable (%s): the general limits apply", p, e)
        return {}


def limits_for(fingerprint: Callable[[], str], path: Optional[Path] = None) -> Optional[dict]:
    """The limits recorded for this video, or None. `fingerprint` is called only when an exception exists at all,
    since hashing a film's audio takes a while."""
    table = _load(path)
    if not table:
        return None
    try:
        entry = table.get(fingerprint())
    except Exception as e:  # no fingerprint: the general limits judge
        logger.error("No audio fingerprint, so no gate exception can apply: %s", e)
        return None
    if not entry:
        return None
    limits = {k: v for k, v in entry.get("limits", {}).items() if k in THRESHOLDS}
    logger.info("Gate exception for this video (%s, %s): %s", entry.get("decided_by"), entry.get("date"),
                entry.get("reason"))
    return limits or None


def record(fingerprint: str, limits: dict, reason: str, decided_by: str, date: str, video: str,
           path: Optional[Path] = None) -> None:
    """Adds or replaces one video's entry; refuses a limit the gate does not have, and an empty reason."""
    unknown = set(limits) - set(THRESHOLDS)
    if unknown or not reason.strip():
        raise ValueError(f"not gate limits: {sorted(unknown)}" if unknown else "a gate exception needs its reason")
    p = path or _path()
    table = _load(p)
    table[fingerprint] = {"limits": limits, "reason": reason, "decided_by": decided_by, "date": date, "video": video}
    tmp = p.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(table, f, ensure_ascii=False, indent=1)
    os.replace(tmp, p)
