"""Speech normalization and segmentation."""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from speech_text import (  # noqa: E402
    iter_speech_segments,
    normalize_for_speech,
    number_to_words,
    ordinal_to_words,
)


async def _collect(chunks, **kwargs):
    async def stream():
        for chunk in chunks:
            yield chunk

    return [segment async for segment in iter_speech_segments(stream(), **kwargs)]


def _run(coro):
    import asyncio

    return asyncio.run(coro)


class NumberWordsTests(unittest.TestCase):
    def test_spells_common_magnitudes(self) -> None:
        cases = {
            0: "zero",
            7: "seven",
            13: "thirteen",
            40: "forty",
            42: "forty-two",
            100: "one hundred",
            118: "one hundred eighteen",
            1200: "one thousand two hundred",
            1000000: "one million",
        }
        for value, expected in cases.items():
            self.assertEqual(number_to_words(value), expected, value)

    def test_ordinals_use_irregular_forms(self) -> None:
        cases = {1: "first", 2: "second", 3: "third", 5: "fifth", 12: "twelfth",
                 20: "twentieth", 21: "twenty-first", 24: "twenty-fourth"}
        for value, expected in cases.items():
            self.assertEqual(ordinal_to_words(value), expected, value)


class NormalizationTests(unittest.TestCase):
    def test_currency_includes_minor_units(self) -> None:
        self.assertEqual(
            normalize_for_speech("It costs $340.50."),
            "It costs three hundred forty dollars and fifty cents.",
        )

    def test_singular_currency_is_not_pluralized(self) -> None:
        self.assertEqual(normalize_for_speech("$1"), "one dollar")

    def test_uncommaed_thousands_are_not_truncated(self) -> None:
        self.assertEqual(normalize_for_speech("$1500"), "one thousand five hundred dollars")

    def test_twelve_hour_time_keeps_meridiem(self) -> None:
        self.assertEqual(
            normalize_for_speech("at 9:30am"), "at nine thirty AM"
        )

    def test_twenty_four_hour_time_preserves_following_space(self) -> None:
        self.assertEqual(
            normalize_for_speech("at 14:05 today"), "at fourteen oh five today"
        )

    def test_whole_hour_uses_military_form_past_noon(self) -> None:
        self.assertEqual(normalize_for_speech("at 17:00"), "at seventeen hundred")

    def test_iso_date_is_spoken_as_a_date(self) -> None:
        self.assertEqual(
            normalize_for_speech("on 2026-08-23"),
            "on August twenty-third, twenty twenty-six",
        )

    def test_phone_numbers_are_grouped_digits(self) -> None:
        self.assertEqual(
            normalize_for_speech("call 555-123-4567"),
            "call five five five, one two three, four five six seven",
        )

    def test_long_identifiers_are_read_as_digits(self) -> None:
        self.assertIn("four four seven one", normalize_for_speech("order 4471829"))

    def test_grouped_thousands_are_read_as_a_quantity(self) -> None:
        self.assertEqual(
            normalize_for_speech("1,200 units"), "one thousand two hundred units"
        )

    def test_abbreviations_expand(self) -> None:
        self.assertEqual(
            normalize_for_speech("Dr. Patel, approx. 5 min."),
            "Doctor Patel, approximately five minutes.",
        )

    def test_email_and_url_are_spoken(self) -> None:
        self.assertEqual(
            normalize_for_speech("mail sam@example.com"),
            "mail sam at example dot com",
        )
        self.assertEqual(
            normalize_for_speech("see auren.dev/pricing"), "see auren dot dev slash pricing"
        )

    def test_markdown_and_emoji_are_stripped(self) -> None:
        self.assertEqual(normalize_for_speech("**Done** \U0001f389"), "Done")

    def test_percentages_and_units(self) -> None:
        self.assertEqual(
            normalize_for_speech("45% of 5kg"), "forty-five percent of five kilograms"
        )

    def test_empty_input_is_safe(self) -> None:
        self.assertEqual(normalize_for_speech(""), "")


class SegmentationTests(unittest.TestCase):
    def test_abbreviation_does_not_split_a_sentence(self) -> None:
        segments = _run(
            _collect(["Dr. Patel called about the invoice. ", "It is settled."],
                     max_chars=200)
        )
        self.assertEqual(segments[0], "Doctor Patel called about the invoice.")
        self.assertEqual(segments[1], "It is settled.")

    def test_first_segment_may_break_at_a_clause(self) -> None:
        segments = _run(
            _collect(
                ["Sure, I can do that for you right away and then some more text."],
                max_chars=200,
                first_segment_max_chars=40,
            )
        )
        self.assertEqual(segments[0], "Sure,")

    def test_later_segments_do_not_break_at_clauses(self) -> None:
        segments = _run(
            _collect(
                ["First one is done. Second, which is long, keeps going here."],
                max_chars=200,
                first_segment_max_chars=200,
            )
        )
        self.assertEqual(segments[0], "First one is done.")
        self.assertEqual(segments[1], "Second, which is long, keeps going here.")

    def test_initials_do_not_split(self) -> None:
        segments = _run(_collect(["Ask J. R. Smith about it."], max_chars=200))
        self.assertEqual(len(segments), 1)

    def test_long_text_without_punctuation_splits_on_a_word(self) -> None:
        segments = _run(_collect(["word " * 60], max_chars=80))
        self.assertTrue(all(len(segment) <= 80 for segment in segments))
        self.assertTrue(len(segments) > 1)

    def test_trailing_text_is_flushed(self) -> None:
        segments = _run(_collect(["No terminator here"], max_chars=200))
        self.assertEqual(segments, ["No terminator here"])

    def test_empty_stream_yields_nothing(self) -> None:
        self.assertEqual(_run(_collect([], max_chars=200)), [])


if __name__ == "__main__":
    unittest.main()
