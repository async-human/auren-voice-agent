"""Short spoken acknowledgements that cover slow tool calls.

Silence during a two-second tool call is the most reliable way to make a voice
agent feel like software: the user assumes they were not heard and starts over,
which then collides with the reply. A brief "let me check" removes that entirely.

Two rules keep it from becoming its own tell. Nothing is spoken until a call is
actually slow, because acknowledging an instant tool and answering in the same
breath is worse than saying nothing. And phrasing never repeats back to back —
a fixed filler is recognisable within about four turns.
"""

from __future__ import annotations

import logging
import random
import time
from collections.abc import Awaitable, Callable

logger = logging.getLogger("auren.filler")

SayFn = Callable[[str], Awaitable[None]]

GENERIC_PHRASES: tuple[str, ...] = (
    "One sec.",
    "Let me check.",
    "Give me a moment.",
    "Looking now.",
    "Checking that.",
    "Just a moment.",
    "On it.",
)

# A phrase that names the work reads as attentive rather than stalling, so
# prefer one when the tool makes the subject obvious.
TOOL_PHRASES: dict[str, tuple[str, ...]] = {
    "search_web": ("Let me look that up.", "Searching now.", "Checking on that."),
    "search_emails": ("Checking your mail.", "Looking through your inbox."),
    "read_email": ("Opening that message.", "Pulling that up."),
    "list_calendar_events": ("Checking your calendar.", "Looking at your schedule."),
    "find_free_slots": ("Looking for openings.", "Checking your availability."),
    "create_calendar_event": ("Putting that on your calendar.",),
    "draft_email": ("Drafting that now.", "Writing that up."),
    "send_email": ("Sending that now.",),
    "create_document": ("Putting that document together.", "Writing that up."),
    "create_spreadsheet": ("Building that spreadsheet.",),
    "create_presentation": ("Putting those slides together.",),
    "recall": ("Let me remember.", "Checking what I have."),
    "search_notes": ("Looking through your notes.",),
}


class FillerSpeaker:
    """Speaks at most one short acknowledgement per slow stretch of tool work."""

    def __init__(
        self,
        say: SayFn,
        *,
        min_gap_seconds: float = 8.0,
        rng: random.Random | None = None,
    ) -> None:
        self._say = say
        self._min_gap_seconds = min_gap_seconds
        self._rng = rng or random.Random()
        self._last_phrase: str | None = None
        self._last_spoken_at: float | None = None

    def _choose(self, tool_name: str) -> str:
        options = TOOL_PHRASES.get(tool_name, GENERIC_PHRASES)
        # Never repeat the previous phrase; with a single option, fall back to
        # the generic pool rather than saying the same thing twice.
        candidates = [phrase for phrase in options if phrase != self._last_phrase]
        if not candidates:
            candidates = [
                phrase for phrase in GENERIC_PHRASES if phrase != self._last_phrase
            ] or list(GENERIC_PHRASES)
        return self._rng.choice(candidates)

    def _may_speak(self, now: float) -> bool:
        if self._last_spoken_at is None:
            return True
        return (now - self._last_spoken_at) >= self._min_gap_seconds

    async def announce(self, tool_name: str, *, now: float | None = None) -> bool:
        """Speak an acknowledgement. Returns whether anything was said.

        Parallel tool calls each report slowness, so the gap check is what keeps
        them from stacking into a stutter of filler.
        """
        current = time.monotonic() if now is None else now
        if not self._may_speak(current):
            return False
        phrase = self._choose(tool_name)
        # Reserve the slot before awaiting so concurrent callers cannot both pass.
        self._last_phrase = phrase
        self._last_spoken_at = current
        try:
            await self._say(phrase)
        except Exception:  # noqa: BLE001 - filler must never break a tool call
            logger.debug("Filler speech failed for %s", tool_name, exc_info=True)
            return False
        return True
