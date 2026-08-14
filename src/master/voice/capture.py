from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from enum import StrEnum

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
    "people",
    "playing",
    "ringing",
    "silence",
    "sighing",
    "sniffing",
    "sound",
    "sounds",
    "soft",
    "speaking",
    "speech",
    "start",
    "static",
    "talking",
    "tense",
    "chatter",
    "unintelligible",
    "water",
    "whistling",
}
NOISE_PHRASES = {"baby crying", "crowd cheering", "mouse clicking"}
NOISE_WORD_FORMS = {
    "chattered": "chatter",
    "chattering": "chatter",
    "chatters": "chatter",
    "murmur": "murmur",
    "murmured": "murmur",
    "murmuring": "murmur",
    "murmurs": "murmur",
    "sigh": "sigh",
    "sighed": "sigh",
    "sighing": "sigh",
    "sighs": "sigh",
    "splash": "splash",
    "splashed": "splash",
    "splashes": "splash",
    "splashing": "splash",
    "tap": "tap",
    "tapped": "tap",
    "tapping": "tap",
    "taps": "tap",
}
NOISE_WORDS.update(NOISE_WORD_FORMS.values())
NOISE_ANCHORS = NOISE_WORDS - {
    "a",
    "and",
    "dramatic",
    "in",
    "no",
    "only",
    "people",
    "playing",
    "soft",
    "tense",
}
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
END_PHRASE = re.compile(
    r"\b(?:that(?:'|’)?s\s+it|send\s+(?:it|that)(?:\s+to\s+(?:me|master))?|"
    r"send|submit\s+it|over)\b[.!?]*$",
    re.IGNORECASE,
)
DEFAULT_SILENCE_SECONDS = 3.0


class VoiceEventKind(StrEnum):
    UPDATE = "update"
    PAUSE = "pause"
    COMMIT = "commit"


@dataclass(frozen=True, slots=True)
class VoiceEvent:
    kind: VoiceEventKind
    text: str


class VoiceCapture:
    def __init__(
        self, command: tuple[str, ...], silence_seconds: float = DEFAULT_SILENCE_SECONDS
    ) -> None:
        if not command:
            raise ValueError("voice command cannot be empty")
        if silence_seconds <= 0:
            raise ValueError("voice silence timeout must be positive")
        self.command = command
        self.silence_seconds = silence_seconds
        self.process: asyncio.subprocess.Process | None = None

    async def events(self) -> AsyncIterator[VoiceEvent]:
        self.process = await asyncio.create_subprocess_exec(
            *self.command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        assert self.process.stdout is not None
        buffered = ""
        pending = b""
        pending_text: str | None = None
        last_update_at = 0.0
        paused = False
        while True:
            timeout = None
            if (buffered or pending_text) and not paused:
                elapsed = asyncio.get_running_loop().time() - last_update_at
                timeout = max(0.0, self.silence_seconds - elapsed)
            try:
                if timeout is None:
                    raw = await self.process.stdout.read(4096)
                else:
                    raw = await asyncio.wait_for(self.process.stdout.read(4096), timeout)
            except TimeoutError:
                if pending_text:
                    buffered = merge_transcript(buffered, pending_text)
                    pending = b""
                    pending_text = None
                if buffered:
                    paused = True
                    yield VoiceEvent(VoiceEventKind.PAUSE, buffered)
                    buffered = ""
                continue
            if not raw:
                if pending_text:
                    buffered = merge_transcript(buffered, pending_text)
                if buffered:
                    yield VoiceEvent(VoiceEventKind.COMMIT, buffered)
                break
            pending += raw
            frames, pending = _split_output_frames(pending)
            previous_pending_text = pending_text
            pending_text = None
            for frame in frames:
                text, complete = _parse_output_frame(frame)
                if text:
                    merged = merge_transcript(buffered, text)
                    if merged != buffered:
                        last_update_at = asyncio.get_running_loop().time()
                        paused = False
                        buffered = merged
                        yield VoiceEvent(VoiceEventKind.UPDATE, buffered)
                if complete:
                    yield VoiceEvent(VoiceEventKind.COMMIT, buffered)
                    buffered = ""
                    paused = False
            if pending:
                pending_text, _ = _parse_output_frame(pending)
                if pending_text and pending_text != previous_pending_text:
                    last_update_at = asyncio.get_running_loop().time()
                    paused = False
        code = await self.process.wait()
        if code != 0:
            raise RuntimeError(f"voice process exited with status {code}")

    async def lines(self) -> AsyncIterator[str]:
        async for event in self.events():
            if event.kind in {VoiceEventKind.PAUSE, VoiceEventKind.COMMIT}:
                yield event.text

    async def stop(self) -> None:
        if self.process is None or self.process.returncode is not None:
            return
        self.process.terminate()
        try:
            await asyncio.wait_for(self.process.wait(), 2)
        except TimeoutError:
            self.process.kill()
            await self.process.wait()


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
    return _collapse_immediate_repeats(text)


def merge_transcript(buffered: str, incoming: str) -> str:
    buffered = _collapse_immediate_repeats(buffered)
    incoming = _collapse_immediate_repeats(incoming)
    if not buffered:
        return incoming
    previous = buffered.split()
    current = incoming.split()
    previous_folded = [_comparison_word(word) for word in previous]
    current_folded = [_comparison_word(word) for word in current]
    if current_folded == previous_folded:
        return buffered
    if current_folded[: len(previous_folded)] == previous_folded:
        return incoming
    if previous_folded[: len(current_folded)] == current_folded:
        return buffered
    overlap = 0
    for size in range(1, min(len(previous), len(current)) + 1):
        if previous_folded[-size:] == current_folded[:size]:
            overlap = size
    return _collapse_immediate_repeats(" ".join((*previous, *current[overlap:])))


def _split_output_frames(raw: bytes) -> tuple[list[bytes], bytes]:
    parts = re.split(rb"[\r\n]+", raw)
    if raw.endswith((b"\r", b"\n")):
        return [part for part in parts if part], b""
    return [part for part in parts[:-1] if part], parts[-1]


def _parse_output_frame(raw: bytes) -> tuple[str | None, bool]:
    text = normalize_transcript(raw.decode(errors="replace"))
    if not text:
        return None, False
    complete = bool(END_PHRASE.search(text))
    text = END_PHRASE.sub(" ", text)
    text = WHITESPACE.sub(" ", text).strip(" \t\r\n.,!?;:-")
    return text or None, complete


def _comparison_word(word: str) -> str:
    return "".join(character for character in word.casefold() if character.isalnum())


def _collapse_immediate_repeats(text: str) -> str:
    words = text.split()
    folded = [_comparison_word(word) for word in words]
    index = 0
    while index < len(words):
        repeat_size = 0
        for size in range((len(words) - index) // 2, 1, -1):
            if folded[index : index + size] == folded[index + size : index + 2 * size]:
                repeat_size = size
                break
        if not repeat_size:
            index += 1
            continue
        del words[index + repeat_size : index + 2 * repeat_size]
        del folded[index + repeat_size : index + 2 * repeat_size]
    return " ".join(words)


def _strip_noise_annotation(match: re.Match[str]) -> str:
    return " " if _is_noise_label(match.group(1)) else match.group(0)


def _is_noise_label(text: str) -> bool:
    normalized = [
        NOISE_WORD_FORMS.get(word, word)
        for word in re.findall(r"[a-z]+", text.casefold().replace("_", " "))
    ]
    if " ".join(normalized) in NOISE_PHRASES:
        return True
    words = set(normalized)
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
