from __future__ import annotations

import re

from master.voice.capture import merge_transcript

INCOMPLETE_ENDINGS = re.compile(
    r"(?:\b(?:about|and|as|but|because|for|from|if|of|or|that|to|which|who|when|where|while|with)|"
    r"\b(?:a|an|the|this|these|those|my|your|our)|"
    r"\b(?:want|need|like|trying|going|have|has)\s+to|"
    r"\b(?:want|need|would\s+like)\s+you\s+to|"
    r"\b(?:add|change|check|choose|create|fix|hide|inspect|make|remove|show|use))\s*$",
    re.IGNORECASE,
)
NEW_REQUEST = re.compile(r"^new\s+request\b[\s,:-]*(.*)$", re.IGNORECASE)
CANCEL_DRAFT = re.compile(
    r"(?:^cancel|(?:^|\s)(?:cancel\s+dictation|discard\s+draft))[.!?]*$", re.IGNORECASE
)
CANCEL_NEGATION = re.compile(r"\b(?:do\s+not|don['’]t|not\s+to)\s+cancel[.!?]*$", re.IGNORECASE)


def merge_voice_draft(existing: str, update: str) -> str:
    return merge_transcript(existing.strip(), update.strip()).strip()


def is_incomplete_utterance(text: str) -> bool:
    clean = " ".join(text.split()).strip(" ,.;:!?-")
    if not clean:
        return True
    if len(clean.split()) < 3:
        return True
    return bool(INCOMPLETE_ENDINGS.search(clean))


def new_request_text(text: str) -> str | None:
    match = NEW_REQUEST.match(text.strip())
    return match.group(1).strip() if match else None


def is_cancel_command(text: str) -> bool:
    clean = text.strip()
    return not CANCEL_NEGATION.search(clean) and bool(CANCEL_DRAFT.search(clean))
