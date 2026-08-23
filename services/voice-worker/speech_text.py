"""Turn model output into text a TTS engine can pronounce.

Speech synthesis reads characters, not intent. "$340.50" becomes "dollar sign
three four zero point five zero" unless something rewrites it first, and an
abbreviation like "Dr." looks exactly like the end of a sentence to a splitter
that keys on periods. Both are instant tells that the voice is a machine.

Normalization runs before segmentation on purpose: expanding abbreviations and
decimals removes nearly every non-terminal period, so the sentence splitter can
then trust the periods that remain.

Everything here is deterministic and dependency-free — a lookup table beats a
model for this, and the worker image should not grow for it.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterable, AsyncIterator

_ONES = (
    "zero", "one", "two", "three", "four", "five", "six", "seven", "eight",
    "nine", "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen",
    "sixteen", "seventeen", "eighteen", "nineteen",
)
_TENS = (
    "", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy",
    "eighty", "ninety",
)
_SCALES = ((1_000_000_000, "billion"), (1_000_000, "million"), (1_000, "thousand"))

_ORDINAL_WORDS = {
    "one": "first", "two": "second", "three": "third", "five": "fifth",
    "eight": "eighth", "nine": "ninth", "twelve": "twelfth",
}

_CURRENCIES = {
    "$": ("dollar", "cent"),
    "£": ("pound", "pence"),
    "€": ("euro", "cent"),
    "₹": ("rupee", "paisa"),
}

# Expanded before sentence splitting, which is what makes the splitter safe.
_ABBREVIATIONS = {
    "dr.": "Doctor", "mr.": "Mister", "mrs.": "Missus", "ms.": "Miss",
    "prof.": "Professor", "sr.": "Senior", "jr.": "Junior", "st.": "Street",
    "ave.": "Avenue", "blvd.": "Boulevard", "rd.": "Road", "inc.": "Incorporated",
    "ltd.": "Limited", "co.": "Company", "dept.": "Department",
    "est.": "estimated", "approx.": "approximately", "min.": "minutes",
    "max.": "maximum", "no.": "number", "vs.": "versus", "etc.": "etcetera",
    "e.g.": "for example", "i.e.": "that is", "a.m.": "AM", "p.m.": "PM",
}

_UNITS = {
    "kg": "kilograms", "km": "kilometres", "cm": "centimetres", "mm": "millimetres",
    "mb": "megabytes", "gb": "gigabytes", "kb": "kilobytes", "tb": "terabytes",
    "hr": "hours", "hrs": "hours", "min": "minutes", "mins": "minutes",
    "sec": "seconds", "secs": "seconds", "ft": "feet", "lb": "pounds",
    "lbs": "pounds", "mph": "miles per hour", "kmh": "kilometres per hour",
}

_MONTHS = (
    "January", "February", "March", "April", "May", "June", "July",
    "August", "September", "October", "November", "December",
)

_EMOJI_RE = re.compile(
    "[\U0001f000-\U0001faff\U00002600-\U000027bf\U0001f1e6-\U0001f1ff←-⇿⬀-⯿]",
    flags=re.UNICODE,
)


def number_to_words(value: int) -> str:
    """Spell a non-negative integer. Negative values are handled by callers."""
    if value < 0:
        return f"minus {number_to_words(abs(value))}"
    if value < 20:
        return _ONES[value]
    if value < 100:
        tens, ones = divmod(value, 10)
        return _TENS[tens] + (f"-{_ONES[ones]}" if ones else "")
    if value < 1000:
        hundreds, rest = divmod(value, 100)
        head = f"{_ONES[hundreds]} hundred"
        return f"{head} {number_to_words(rest)}" if rest else head
    for scale_value, scale_name in _SCALES:
        if value >= scale_value:
            count, rest = divmod(value, scale_value)
            head = f"{number_to_words(count)} {scale_name}"
            return f"{head} {number_to_words(rest)}" if rest else head
    return str(value)


def ordinal_to_words(value: int) -> str:
    words = number_to_words(value)
    head, _, last = words.rpartition(" ")
    stem, sep, tail = last.rpartition("-")
    target = tail or last
    if target in _ORDINAL_WORDS:
        converted = _ORDINAL_WORDS[target]
    elif target.endswith("y"):
        converted = target[:-1] + "ieth"
    else:
        converted = target + "th"
    rebuilt = f"{stem}{sep}{converted}" if tail else converted
    return f"{head} {rebuilt}" if head else rebuilt


def _year_to_words(year: int) -> str:
    """Read years the way people say them: 1984 is 'nineteen eighty-four'."""
    if 1100 <= year <= 1999 or 2010 <= year <= 2099:
        high, low = divmod(year, 100)
        if low == 0:
            return f"{number_to_words(high)} hundred"
        if low < 10:
            return f"{number_to_words(high)} oh {number_to_words(low)}"
        return f"{number_to_words(high)} {number_to_words(low)}"
    return number_to_words(year)


def _digits_to_words(digits: str) -> str:
    return " ".join(_ONES[int(digit)] for digit in digits if digit.isdigit())


def _spell_decimal(whole: str, fraction: str) -> str:
    head = number_to_words(int(whole)) if whole else "zero"
    return f"{head} point {_digits_to_words(fraction)}"


def _currency(match: re.Match[str]) -> str:
    symbol, whole, fraction = match.group("sym"), match.group("whole"), match.group("frac")
    major, minor = _CURRENCIES[symbol]
    amount = int(whole.replace(",", ""))
    words = f"{number_to_words(amount)} {major}{'' if amount == 1 else 's'}"
    if fraction:
        minor_amount = int(fraction.ljust(2, "0")[:2])
        if minor_amount:
            words += f" and {number_to_words(minor_amount)} {minor}{'' if minor_amount == 1 else 's'}"
    return words


def _clock_time(match: re.Match[str]) -> str:
    hour = int(match.group("hour"))
    minute = int(match.group("minute"))
    meridiem = (match.group("meridiem") or "").replace(".", "").upper()
    if minute == 0:
        if meridiem:
            spoken = number_to_words(hour)
        elif hour > 12:
            # 24-hour clock: "seventeen hundred", never "seventeen o'clock".
            spoken = f"{number_to_words(hour)} hundred"
        else:
            spoken = f"{number_to_words(hour)} o'clock"
    elif minute < 10:
        spoken = f"{number_to_words(hour)} oh {number_to_words(minute)}"
    else:
        spoken = f"{number_to_words(hour)} {number_to_words(minute)}"
    return f"{spoken} {meridiem}".strip()


def _iso_date(match: re.Match[str]) -> str:
    year, month, day = (int(match.group(name)) for name in ("year", "month", "day"))
    if not 1 <= month <= 12 or not 1 <= day <= 31:
        return match.group(0)
    return f"{_MONTHS[month - 1]} {ordinal_to_words(day)}, {_year_to_words(year)}"


def _phone(match: re.Match[str]) -> str:
    """Group phone digits so they are heard as a number, not a quantity."""
    groups = [group for group in re.split(r"[-.\s]", match.group(0)) if group]
    return ", ".join(_digits_to_words(group) for group in groups)


def _bare_number(match: re.Match[str]) -> str:
    raw = match.group(0)
    digits = raw.replace(",", "")
    # Long unpunctuated digit runs are identifiers, not quantities.
    if len(digits) > 6 and "," not in raw:
        return _digits_to_words(digits)
    return number_to_words(int(digits))


_CURRENCY_RE = re.compile(
    rf"(?P<sym>[{''.join(re.escape(key) for key in _CURRENCIES)}])"
    r"\s?(?P<whole>\d{1,3}(?:,\d{3})+|\d+)(?:\.(?P<frac>\d{1,2}))?"
)
_PERCENT_RE = re.compile(r"(?P<whole>\d+)(?:\.(?P<frac>\d+))?\s?%")
_TIME_RE = re.compile(
    r"\b(?P<hour>[01]?\d|2[0-3]):(?P<minute>[0-5]\d)(?:\s?(?P<meridiem>[ap]\.?m\.?))?",
    flags=re.IGNORECASE,
)
_ISO_DATE_RE = re.compile(r"\b(?P<year>\d{4})-(?P<month>\d{1,2})-(?P<day>\d{1,2})\b")
_PHONE_RE = re.compile(r"\b\d{3}[-.\s]\d{3}[-.\s]\d{4}\b")
_EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.]+\b")
_URL_RE = re.compile(r"\b(?:https?://)?(?:www\.)?[\w-]+\.(?:com|org|net|io|ai|co|dev|app|edu|gov)\b(?:/\S*)?")
_ORDINAL_RE = re.compile(r"\b(\d+)(?:st|nd|rd|th)\b", flags=re.IGNORECASE)
_UNIT_RE = re.compile(
    rf"\b(\d+(?:\.\d+)?)\s?({'|'.join(sorted(_UNITS, key=len, reverse=True))})\b",
    flags=re.IGNORECASE,
)
_DECIMAL_RE = re.compile(r"\b(\d+)\.(\d+)\b")
_NUMBER_RE = re.compile(r"\b\d{1,3}(?:,\d{3})+\b|\b\d+\b")
_ABBREV_RE = re.compile(
    rf"(?<!\w)({'|'.join(re.escape(key) for key in sorted(_ABBREVIATIONS, key=len, reverse=True))})",
    flags=re.IGNORECASE,
)
_MARKDOWN_RE = re.compile(r"(\*\*|__|\*|`{1,3}|^#{1,6}\s+|^[-*]\s+)", flags=re.MULTILINE)



# Titles are always followed by a name, so their period is never terminal.
# Every other abbreviation may legitimately end a sentence.
_TITLE_ABBREVIATIONS = frozenset(
    {"dr.", "mr.", "mrs.", "ms.", "prof.", "st.", "sr.", "jr."}
)


def _expand_abbreviation(match: re.Match[str]) -> str:
    key = match.group(1).lower()
    word = _ABBREVIATIONS[key]
    if key in _TITLE_ABBREVIATIONS:
        return word
    rest = match.string[match.end():]
    if not rest.strip() or re.match(r"\s+[A-Z]", rest):
        return f"{word}."
    return word


def normalize_for_speech(text: str) -> str:
    """Rewrite text so a TTS engine pronounces it the way a person would."""
    if not text:
        return ""

    result = _EMOJI_RE.sub("", text)
    result = _MARKDOWN_RE.sub("", result)

    # Order matters: the most specific patterns claim their digits first, so a
    # bare-number pass never gets to shred a phone number or a timestamp.
    result = _EMAIL_RE.sub(
        lambda m: m.group(0).replace("@", " at ").replace(".", " dot "), result
    )
    result = _URL_RE.sub(
        lambda m: re.sub(r"https?://|www\.", "", m.group(0)).replace(".", " dot ").replace("/", " slash "),
        result,
    )
    result = _ISO_DATE_RE.sub(_iso_date, result)
    result = _PHONE_RE.sub(_phone, result)
    result = _CURRENCY_RE.sub(_currency, result)
    result = _TIME_RE.sub(_clock_time, result)
    result = _PERCENT_RE.sub(
        lambda m: (
            _spell_decimal(m.group("whole"), m.group("frac"))
            if m.group("frac")
            else number_to_words(int(m.group("whole")))
        )
        + " percent",
        result,
    )
    result = _UNIT_RE.sub(
        lambda m: f"{_number_or_decimal(m.group(1))} {_UNITS[m.group(2).lower()]}", result
    )
    result = _ORDINAL_RE.sub(lambda m: ordinal_to_words(int(m.group(1))), result)
    result = _ABBREV_RE.sub(_expand_abbreviation, result)
    result = _DECIMAL_RE.sub(lambda m: _spell_decimal(m.group(1), m.group(2)), result)
    result = _NUMBER_RE.sub(_bare_number, result)

    result = re.sub(r"\s+([,.;!?])", r"\1", result)
    return re.sub(r"[ \t]{2,}", " ", result).strip()


def _number_or_decimal(raw: str) -> str:
    if "." in raw:
        whole, _, fraction = raw.partition(".")
        return _spell_decimal(whole, fraction)
    return number_to_words(int(raw))


_CLAUSE_END_RE = re.compile(r"(?<=[,;:])\s+|\s+(?=(?:and|but|so|because|then)\b)")
_TERMINATOR_RE = re.compile(r"[.!?]")


def _is_abbreviation_period(buffer: str, dot_index: int) -> bool:
    """Whether the period at `dot_index` belongs to an abbreviation or initial.

    Splitting on it would cut a sentence in half and put a spurious pause in the
    middle of "Dr. Patel" or "J. R. Smith".
    """
    start = dot_index
    while start > 0 and (buffer[start - 1].isalpha() or buffer[start - 1] == "."):
        start -= 1
    token = buffer[start : dot_index + 1].lower()
    if token in _ABBREVIATIONS:
        return True
    bare = token.rstrip(".")
    return len(bare) == 1 and bare.isalpha()


def _find_sentence_end(buffer: str, limit: int, *, final: bool) -> int | None:
    """Offset just past the first real sentence terminator, if it fits."""
    for match in _TERMINATOR_RE.finditer(buffer):
        dot = match.start()
        if _is_abbreviation_period(buffer, dot):
            continue
        rest = buffer[match.end() :]
        if rest and not rest[0].isspace():
            # A period inside a token (a decimal, a version) is not a boundary.
            continue
        if not rest and not final:
            # Mid-stream the next chunk may continue this token; wait for it.
            return None
        trailing = len(rest) - len(rest.lstrip())
        end = match.end() + trailing
        return end if end <= limit else None
    return None


def _split_at(
    buffer: str, max_chars: int, *, allow_clause: bool, final: bool
) -> int | None:
    """Find where to cut `buffer`, or None to wait for more text."""
    candidates: list[int] = []
    sentence = _find_sentence_end(buffer, max_chars, final=final)
    if sentence is not None:
        candidates.append(sentence)
    if allow_clause:
        clause = _CLAUSE_END_RE.search(buffer)
        if clause and clause.end() <= max_chars:
            candidates.append(clause.end())
    if candidates:
        # Earliest valid boundary wins; a clause break must not skip past the
        # sentence end that precedes it.
        return min(candidates)
    if len(buffer) >= max_chars:
        space = buffer.rfind(" ", 0, max_chars + 1)
        return space if space > 0 else max_chars
    return None


async def iter_speech_segments(
    text: AsyncIterable[str],
    *,
    max_chars: int,
    first_segment_max_chars: int | None = None,
) -> AsyncIterator[str]:
    """Yield normalized, speakable chunks as the model streams.

    The first chunk may break at a clause rather than a sentence: audio starting
    a beat earlier is worth more than a marginally longer opening phrase, and no
    later chunk is affected.
    """
    buffer = ""
    emitted = 0
    async for chunk in text:
        buffer += chunk
        while buffer:
            first = emitted == 0
            limit = (first_segment_max_chars or max_chars) if first else max_chars
            split_at = _split_at(buffer, limit, allow_clause=first, final=False)
            if split_at is None:
                break
            segment = normalize_for_speech(buffer[:split_at])
            buffer = buffer[split_at:].lstrip()
            if segment:
                emitted += 1
                yield segment

    final = normalize_for_speech(buffer)
    if final:
        yield final
