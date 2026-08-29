"""Newline-delimited JSON protocol between MasterDaemon and TUIClient."""

from __future__ import annotations

import json
from typing import Literal, NotRequired, TypedDict

from master.core.entities import Answer, CompoundCard, Question
from master.core.enums import InboxStatus


class InputMessage(TypedDict):
    type: Literal["input"]
    text: str


class AnswerMessage(TypedDict):
    type: Literal["answer"]
    card_id: str
    answers: list[dict]


class SubscribeMessage(TypedDict):
    type: Literal["subscribe"]
    projects: NotRequired[list[str] | None]


class AdoptMessage(TypedDict):
    type: Literal["adopt"]
    task_id: NotRequired[str]


class PingMessage(TypedDict):
    type: Literal["ping"]


class ClientStopMessage(TypedDict):
    type: Literal["stop"]


ClientMessage = (
    InputMessage
    | AnswerMessage
    | SubscribeMessage
    | AdoptMessage
    | PingMessage
    | ClientStopMessage
)


class HelloMessage(TypedDict):
    type: Literal["hello"]
    client_id: str


class EventMessage(TypedDict):
    type: Literal["event"]
    text: str


class InboxMessage(TypedDict):
    type: Literal["inbox"]
    cards: list[dict]


class QueueMessage(TypedDict):
    type: Literal["queue"]
    lines: list[dict]


class ClearStreamMessage(TypedDict):
    type: Literal["clear_stream"]


class ReadyMessage(TypedDict):
    type: Literal["ready"]
    orphaned_tasks: int


class DisconnectMessage(TypedDict):
    type: Literal["disconnect"]
    reason: str


class PongMessage(TypedDict):
    type: Literal["pong"]


ServerMessage = (
    HelloMessage
    | EventMessage
    | InboxMessage
    | QueueMessage
    | ClearStreamMessage
    | ReadyMessage
    | DisconnectMessage
    | PongMessage
)


def question_to_dict(q: Question) -> dict:
    d: dict = {"text": q.text, "options": list(q.options)}
    if q.descriptions:
        d["descriptions"] = list(q.descriptions)
    if q.recommended != -1:
        d["recommended"] = q.recommended
    if q.multi_select:
        d["multi_select"] = True
    if q.followups:
        d["followups"] = {str(k): list(v) for k, v in q.followups.items()}
    if q.label:
        d["label"] = q.label
    return d


def question_from_dict(d: dict) -> Question:
    followups = {}
    for k, v in d.get("followups", {}).items():
        followups[int(k)] = tuple(v)
    return Question(
        text=d["text"],
        options=tuple(d["options"]),
        descriptions=tuple(d.get("descriptions", ())),
        recommended=d.get("recommended", -1),
        multi_select=d.get("multi_select", False),
        followups=followups,
        label=d.get("label", ""),
    )


def answer_to_dict(a: Answer) -> dict:
    d: dict = {"question_index": a.question_index}
    if a.selected_option is not None:
        d["selected_option"] = a.selected_option
    if a.selected_options:
        d["selected_options"] = list(a.selected_options)
    if a.clarification:
        d["clarification"] = a.clarification
    return d


def answer_from_dict(d: dict) -> Answer:
    return Answer(
        question_index=d["question_index"],
        selected_option=d.get("selected_option"),
        selected_options=tuple(d.get("selected_options", ())),
        clarification=d.get("clarification", ""),
    )


def card_to_dict(card: CompoundCard) -> dict:
    return {
        "id": card.id,
        "task_id": card.task_id,
        "questions": [question_to_dict(q) for q in card.questions],
        "answers": [answer_to_dict(a) for a in card.answers],
        "status": card.status.value if hasattr(card.status, "value") else card.status,
        "context": card.context,
        "source_type": card.source_type,
        "session_id": card.session_id,
    }


def card_from_dict(d: dict) -> CompoundCard:
    return CompoundCard(
        id=d["id"],
        task_id=d["task_id"],
        questions=tuple(question_from_dict(q) for q in d["questions"]),
        answers=tuple(answer_from_dict(a) for a in d.get("answers", [])),
        status=InboxStatus(d.get("status", "pending")),
        context=d.get("context", ""),
        source_type=d.get("source_type", "task"),
        session_id=d.get("session_id"),
    )


def encode_message(msg: dict) -> bytes:
    return json.dumps(msg, separators=(",", ":")).encode() + b"\n"


def decode_message(data: bytes) -> dict | None:
    try:
        return json.loads(data.strip())
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
