#!/usr/bin/env python3
"""Render identical lines through two TTS backends for a blind listener test.

Prosody is the naturalness ceiling once latency and turn-taking are handled, and
it is the one thing you cannot judge from inside the project: you have
habituated to your own voice. So this produces paired files and a shuffled
answer key rather than an opinion.

Both backends must speak the OpenAI audio API, which Chatterbox already does.

    python scripts/tts_ab_samples.py \\
        --a-base-url http://127.0.0.1:8004/v1 --a-model chatterbox-turbo \\
        --a-voice Olivia.wav \\
        --b-base-url https://api.example.com/v1 --b-model some-tts \\
        --b-voice nova --b-api-key "$TTS_API_KEY" \\
        --out ./tts-samples

Play the files in the printed order, score each 1-5 without looking at the key,
then read key.json. Anything under about a dozen listeners is a hint, not a
result.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
from pathlib import Path

import httpx

# Chosen to exercise what actually breaks: money, times, dates, identifiers,
# abbreviations, questions, and a long clause that tests breath and pacing.
DEFAULT_LINES: tuple[str, ...] = (
    "Your appointment is confirmed for Tuesday at nine thirty AM.",
    "That comes to three hundred forty dollars and fifty cents, including parts.",
    "I could not reach them, so I left a message and scheduled a follow-up.",
    "Doctor Patel replied about the invoice — do you want me to draft a response?",
    "Order four four seven one eight two nine shipped this morning.",
    "I have the report ready. It is about twelve pages, and I attached the summary "
    "up front so you do not have to read the whole thing before the meeting.",
    "Sorry — say that again?",
    "Done. Anything else?",
)


async def synthesize(
    client: httpx.AsyncClient,
    *,
    base_url: str,
    model: str,
    voice: str,
    api_key: str,
    text: str,
) -> bytes:
    response = await client.post(
        f"{base_url.rstrip('/')}/audio/speech",
        headers={"Authorization": f"Bearer {api_key}"} if api_key else {},
        json={"model": model, "input": text, "voice": voice, "response_format": "wav"},
        timeout=60.0,
    )
    response.raise_for_status()
    return response.content


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for side in ("a", "b"):
        parser.add_argument(f"--{side}-base-url", required=True)
        parser.add_argument(f"--{side}-model", required=True)
        parser.add_argument(f"--{side}-voice", required=True)
        parser.add_argument(f"--{side}-api-key", default="local")
    parser.add_argument("--out", type=Path, default=Path("./tts-samples"))
    parser.add_argument(
        "--lines",
        type=Path,
        help="Optional file with one line of dialogue per row.",
    )
    parser.add_argument("--seed", type=int, default=None)
    args = parser.parse_args()

    lines = (
        [row.strip() for row in args.lines.read_text().splitlines() if row.strip()]
        if args.lines
        else list(DEFAULT_LINES)
    )
    args.out.mkdir(parents=True, exist_ok=True)
    rng = random.Random(args.seed)

    key: list[dict[str, str]] = []
    async with httpx.AsyncClient() as client:
        for index, text in enumerate(lines, start=1):
            sides = ["a", "b"]
            # Randomize which backend is presented first so the order carries no
            # information about which is which.
            rng.shuffle(sides)
            for position, side in enumerate(sides, start=1):
                try:
                    audio = await synthesize(
                        client,
                        base_url=getattr(args, f"{side}_base_url"),
                        model=getattr(args, f"{side}_model"),
                        voice=getattr(args, f"{side}_voice"),
                        api_key=getattr(args, f"{side}_api_key"),
                        text=text,
                    )
                except httpx.HTTPError as error:
                    print(f"line {index} side {side} failed: {error}", file=sys.stderr)
                    return 1
                name = f"{index:02d}-{position}.wav"
                (args.out / name).write_bytes(audio)
                key.append({"file": name, "backend": side, "text": text})
                print(f"wrote {name}")

    (args.out / "key.json").write_text(json.dumps(key, indent=2))
    print(f"\n{len(key)} files in {args.out}. Score them before opening key.json.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
