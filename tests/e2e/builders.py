from __future__ import annotations

import json


def _text_response(text: str, structured: dict | None = None) -> dict:
    resp: dict = {"parts": [{"type": "text", "text": text}]}
    if structured is not None:
        resp["info"] = {"structured": structured}
    return resp


# Routing builders

def route_to(project: str, kind: str = "feature",
             title: str = "task", summary: str = "") -> dict:
    structured = {
        "intent": "route",
        "project": project,
        "kind": kind,
        "title": title,
        "summary": summary or title,
    }
    text = json.dumps(structured)
    return _text_response(text, structured)


def route_conversation(response: str) -> dict:
    return _text_response(response, {"intent": "conversation", "response": response})


def route_clarify(question: str) -> dict:
    return _text_response(question, {"intent": "clarify", "question": question})


# Planning builders

def plan_with(briefs: list[str]) -> dict:
    structured = {"briefs": briefs, "questions": [], "self_execute": False}
    return _text_response(json.dumps(structured), structured)


def plan_with_questions(questions: list[dict], briefs: list[str]) -> dict:
    structured = {"briefs": briefs, "questions": questions, "self_execute": False}
    return _text_response(json.dumps(structured), structured)


def plan_self_execute(file: str, content: str) -> dict:
    structured = {
        "self_execute": True,
        "file": file,
        "content": content,
        "briefs": [],
        "questions": [],
    }
    return _text_response(json.dumps(structured), structured)


# Worker builders

def commit_file(path: str, content: str, message: str = "update") -> dict:
    structured = {"files": {path: content}, "message": message}
    return _text_response(f"committed {path}", structured)


def commit_files(files: dict[str, str], message: str = "update") -> dict:
    structured = {"files": files, "message": message}
    return _text_response(f"committed {len(files)} files", structured)


def worker_escalate(type: str, message: str) -> dict:
    structured = {"escalation": {"type": type, "message": message}}
    return _text_response(message, structured)


def worker_tests_pass() -> dict:
    structured = {"tests": {"passed": True, "output": "all tests passed"}}
    return _text_response("tests passed", structured)


def worker_tests_fail(output: str) -> dict:
    structured = {"tests": {"passed": False, "output": output}}
    return _text_response(f"tests failed: {output}", structured)


# Review builders

def review_approve() -> dict:
    structured = {"approved": True, "findings": []}
    return _text_response("approved", structured)


def review_reject(findings: list[str]) -> dict:
    structured = {"approved": False, "findings": findings}
    return _text_response(f"rejected: {'; '.join(findings)}", structured)


# Integration builders

def integrate_success() -> dict:
    structured = {"integrated": True, "conflict": False}
    return _text_response("integrated", structured)


def rebase_conflict(ours: str, theirs: str) -> dict:
    structured = {"integrated": False, "conflict": True, "ours": ours, "theirs": theirs}
    return _text_response(f"conflict: {ours} vs {theirs}", structured)
