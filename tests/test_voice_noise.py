from __future__ import annotations

import pytest

from master.voice.capture import merge_transcript, normalize_transcript


@pytest.mark.parametrize(
    "annotation",
    [
        "(water splashing)",
        "(soft music)",
        "(people chattering)",
        "(tapping)",
        "(tense music)",
        "(crowd murmuring)",
        "(sighs)",
    ],
)
def test_voice_drops_supplied_noise_annotations(annotation: str) -> None:
    assert normalize_transcript(annotation) is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("(water splashing) update the footer", "update the footer"),
        ("update (soft music) the footer", "update the footer"),
        ("update the footer (people chattering)", "update the footer"),
        (
            "(tapping) update (tense music) the footer (crowd murmuring) (sighs)",
            "update the footer",
        ),
    ],
)
def test_voice_preserves_speech_around_supplied_annotations(raw: str, expected: str) -> None:
    assert normalize_transcript(raw) == expected


def test_voice_keeps_unknown_parenthetical_speech() -> None:
    assert normalize_transcript("deploy (only after review) to staging") == (
        "deploy (only after review) to staging"
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("fix the footer fix the footer", "fix the footer"),
        ("please update it. Please update it.", "please update it."),
        (
            "open settings and change the color change the color before saving",
            "open settings and change the color before saving",
        ),
        ("fix the footer fix the footer fix the footer", "fix the footer"),
    ],
)
def test_voice_collapses_immediate_repeated_phrases(raw: str, expected: str) -> None:
    assert normalize_transcript(raw) == expected


@pytest.mark.parametrize("raw", ["no no", "yes yes", "very very important"])
def test_voice_preserves_repeated_single_word_answers(raw: str) -> None:
    assert normalize_transcript(raw) == raw


def test_voice_merge_collapses_repetition_without_changing_rolling_overlap() -> None:
    text = merge_transcript("change the master stream", "the master stream log format")
    text = merge_transcript(text, "log format log format to use colors")

    assert text == "change the master stream log format to use colors"
