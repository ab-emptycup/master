from __future__ import annotations

from master.core.entities import Answer, CompoundCard, Question


def test_question_round_trip():
    q = Question(
        text="Pick one",
        options=("a", "b"),
        descriptions=("desc a",),
        recommended=0,
        multi_select=False,
        followups={0: ("follow up",)},
        label="Pick",
    )
    from master.protocol import question_from_dict, question_to_dict
    d = question_to_dict(q)
    assert isinstance(d, dict)
    assert d["text"] == "Pick one"
    assert d["options"] == ["a", "b"]
    q2 = question_from_dict(d)
    assert q2 == q


def test_answer_round_trip():
    a = Answer(question_index=0, selected_option=1, selected_options=(1, 2), clarification="note")
    from master.protocol import answer_from_dict, answer_to_dict
    d = answer_to_dict(a)
    a2 = answer_from_dict(d)
    assert a2 == a


def test_card_round_trip():
    card = CompoundCard(
        id="abc123",
        task_id="task-1",
        questions=(Question(text="Q?", options=("yes", "no")),),
        context="some context",
    )
    from master.protocol import card_from_dict, card_to_dict
    d = card_to_dict(card)
    card2 = card_from_dict(d)
    assert card2.id == card.id
    assert card2.questions == card.questions
    assert card2.context == card.context


def test_encode_client_input_message():
    from master.protocol import decode_message, encode_message
    msg = {"type": "input", "text": "fix the bug"}
    line = encode_message(msg)
    assert line.endswith(b"\n")
    assert b"\n" not in line[:-1]
    decoded = decode_message(line)
    assert decoded == msg


def test_encode_server_event_message():
    from master.protocol import decode_message, encode_message
    msg = {"type": "event", "text": "\x1b[32m✓ done\x1b[0m"}
    line = encode_message(msg)
    decoded = decode_message(line)
    assert decoded["text"] == "\x1b[32m✓ done\x1b[0m"


def test_decode_invalid_json():
    from master.protocol import decode_message
    assert decode_message(b"not json\n") is None


def test_encode_server_inbox_message():
    from master.protocol import card_to_dict, decode_message, encode_message
    card = CompoundCard(
        id="c1", task_id="t1",
        questions=(Question(text="Q?", options=("a",)),),
    )
    msg = {"type": "inbox", "cards": [card_to_dict(card)]}
    line = encode_message(msg)
    decoded = decode_message(line)
    assert decoded["type"] == "inbox"
    assert len(decoded["cards"]) == 1
