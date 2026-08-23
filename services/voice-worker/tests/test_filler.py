"""Tool-call filler speech."""

from __future__ import annotations

import asyncio
import os
import random
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from filler import GENERIC_PHRASES, TOOL_PHRASES, FillerSpeaker  # noqa: E402


class RecordingSay:
    def __init__(self) -> None:
        self.said: list[str] = []

    async def __call__(self, phrase: str) -> None:
        self.said.append(phrase)


class FillerSpeakerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.say = RecordingSay()
        self.speaker = FillerSpeaker(
            self.say, min_gap_seconds=8.0, rng=random.Random(1234)
        )

    def test_speaks_once_for_a_slow_tool(self) -> None:
        spoke = asyncio.run(self.speaker.announce("search_web", now=100.0))
        self.assertTrue(spoke)
        self.assertEqual(len(self.say.said), 1)
        self.assertIn(self.say.said[0], TOOL_PHRASES["search_web"])

    def test_unknown_tool_uses_the_generic_pool(self) -> None:
        asyncio.run(self.speaker.announce("some_new_tool", now=100.0))
        self.assertIn(self.say.said[0], GENERIC_PHRASES)

    def test_parallel_calls_do_not_stack_filler(self) -> None:
        async def scenario() -> None:
            await asyncio.gather(
                self.speaker.announce("search_web", now=100.0),
                self.speaker.announce("search_emails", now=100.0),
                self.speaker.announce("read_email", now=100.1),
            )

        asyncio.run(scenario())
        self.assertEqual(len(self.say.said), 1)

    def test_filler_resumes_after_the_gap(self) -> None:
        asyncio.run(self.speaker.announce("search_web", now=100.0))
        asyncio.run(self.speaker.announce("search_web", now=109.0))
        self.assertEqual(len(self.say.said), 2)

    def test_phrasing_never_repeats_back_to_back(self) -> None:
        now = 0.0
        for _ in range(40):
            now += 10.0
            asyncio.run(self.speaker.announce("search_web", now=now))
        pairs = zip(self.say.said, self.say.said[1:])
        self.assertFalse(any(first == second for first, second in pairs))

    def test_single_option_tool_falls_back_rather_than_repeating(self) -> None:
        now = 0.0
        for _ in range(6):
            now += 10.0
            asyncio.run(self.speaker.announce("send_email", now=now))
        pairs = zip(self.say.said, self.say.said[1:])
        self.assertFalse(any(first == second for first, second in pairs))

    def test_speech_failure_is_swallowed(self) -> None:
        async def broken(phrase: str) -> None:
            raise RuntimeError("tts down")

        speaker = FillerSpeaker(broken, rng=random.Random(1))
        self.assertFalse(asyncio.run(speaker.announce("search_web", now=1.0)))


if __name__ == "__main__":
    unittest.main()
