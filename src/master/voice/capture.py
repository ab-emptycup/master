from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator

TIMESTAMP_PREFIX = re.compile(
    r"^\s*\[\d{2}:\d{2}:\d{2}(?:\.\d+)?\s*-->\s*"
    r"\d{2}:\d{2}:\d{2}(?:\.\d+)?]\s*"
)
ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
ANNOTATION = re.compile(r"[\[(]([^\])\r\n]{1,100})[\])]", re.IGNORECASE)
NOISE_WORDS = {
    "a",
    "ambient",
    "and",
    "applause",
    "audio",
    "background",
    "beeping",
    "bell",
    "bells",
    "bird",
    "birds",
    "blank",
    "breathing",
    "buzz",
    "buzzes",
    "buzzing",
    "chime",
    "chimes",
    "chirping",
    "clapping",
    "clicking",
    "coughing",
    "crowd",
    "detected",
    "dramatic",
    "foreign",
    "gunshot",
    "hammering",
    "hum",
    "humming",
    "hums",
    "hissing",
    "in",
    "inaudible",
    "keyboard",
    "language",
    "laughing",
    "mumbling",
    "mumble",
    "mumbles",
    "music",
    "no",
    "noise",
    "noises",
    "only",
    "pause",
    "pauses",
    "playing",
    "ringing",
    "silence",
    "sighing",
    "sniffing",
    "sound",
    "sounds",
    "speaking",
    "speech",
    "static",
    "talking",
    "chatter",
    "unintelligible",
    "water",
    "whistling",
}
NOISE_ANCHORS = NOISE_WORDS - {"a", "and", "dramatic", "in", "only", "playing"}
LANGUAGE_WORDS = {
    "arabic",
    "bengali",
    "chinese",
    "dutch",
    "french",
    "german",
    "greek",
    "hindi",
    "italian",
    "japanese",
    "korean",
    "polish",
    "portuguese",
    "punjabi",
    "russian",
    "spanish",
    "tamil",
    "telugu",
    "thai",
    "turkish",
    "ukrainian",
    "urdu",
    "vietnamese",
}
FILLER_ONLY = re.compile(
    r"^(?:(?:u+h+|u+m+|h+m+|m+h*m+|e+r+m*|a+h+|mm+hmm|mhm)[,.!?\s]*)+$",
    re.IGNORECASE,
)
WHITESPACE = re.compile(r"\s+")


class VoiceCapture:
    def __init__(self, command: tuple[str, ...]) -> None:
        if not command:
            raise ValueError("voice command cannot be empty")
        self.command = command
        self.process: asyncio.subprocess.Process | None = None
        self._last_text: str | None = None
        self._last_text_at = 0.0

    async def lines(self) -> AsyncIterator[str]:
        self.process = await asyncio.create_subprocess_exec(
            *self.command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        assert self.process.stdout is not None
        while raw := await self.process.stdout.readline():
            text = normalize_transcript(raw.decode(errors="replace"))
            if text and not self._is_duplicate(text):
                yield text
        code = await self.process.wait()
        if code != 0:
            raise RuntimeError(f"voice process exited with status {code}")

    async def stop(self) -> None:
        if self.process is None or self.process.returncode is not None:
            return
        self.process.terminate()
        try:
            await asyncio.wait_for(self.process.wait(), 2)
        except TimeoutError:
            self.process.kill()
            await self.process.wait()

    def _is_duplicate(self, text: str) -> bool:
        now = asyncio.get_running_loop().time()
        same_text = text.casefold() == (self._last_text or "").casefold()
        duplicate = same_text and now - self._last_text_at < 2
        self._last_text = text
        self._last_text_at = now
        return duplicate


def normalize_transcript(raw: str) -> str | None:
    text = ANSI_ESCAPE.sub("", raw)
    text = TIMESTAMP_PREFIX.sub("", text)
    text = ANNOTATION.sub(_strip_noise_annotation, text)
    text = WHITESPACE.sub(" ", text).strip(" \t\r\n.,!?;:-")
    if not text or FILLER_ONLY.fullmatch(text) or _is_noise_label(text):
        return None
    if not any(character.isalnum() for character in text):
        return None
    if _non_latin_ratio(text) > 0.25:
        return None
    return text


def _strip_noise_annotation(match: re.Match[str]) -> str:
    return " " if _is_noise_label(match.group(1)) else match.group(0)


def _is_noise_label(text: str) -> bool:
    words = set(re.findall(r"[a-z]+", text.casefold().replace("_", " ")))
    if words & LANGUAGE_WORDS and words <= LANGUAGE_WORDS | {"in", "speaking", "language", "a"}:
        return True
    return bool(words & NOISE_ANCHORS) and words <= NOISE_WORDS


def _non_latin_ratio(text: str) -> float:
    letters = [character for character in text if character.isalpha()]
    if not letters:
        return 0.0
    non_latin = sum(not _is_latin(character) for character in letters)
    return non_latin / len(letters)


def _is_latin(character: str) -> bool:
    codepoint = ord(character)
    return (
        0x0041 <= codepoint <= 0x007A
        or 0x00C0 <= codepoint <= 0x024F
        or 0x1E00 <= codepoint <= 0x1EFF
    )
