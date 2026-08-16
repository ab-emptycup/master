from __future__ import annotations

from tests.e2e.builders import (
    route_to, route_conversation, route_clarify,
    plan_with, plan_with_questions, plan_self_execute,
    commit_file, commit_files, worker_escalate,
    worker_tests_pass, worker_tests_fail,
    review_approve, review_reject,
    integrate_success, rebase_conflict,
)


# Routing builders

def test_route_to_structure():
    r = route_to("myapp", kind="feature", title="add greet")
    assert r["parts"][0]["type"] == "text"
    text = r["parts"][0]["text"]
    assert "myapp" in text
    assert "feature" in text


def test_route_to_structured_output():
    r = route_to("myapp")
    assert r["info"]["structured"]["project"] == "myapp"
    assert r["info"]["structured"]["intent"] == "route"


def test_route_conversation():
    r = route_conversation("The project uses pytest for testing.")
    assert "pytest" in r["parts"][0]["text"]


def test_route_clarify():
    r = route_clarify("Which project: alpha or beta?")
    assert r["info"]["structured"]["intent"] == "clarify"


# Planning builders

def test_plan_with():
    r = plan_with(briefs=["add greet() to main.py", "add tests"])
    structured = r["info"]["structured"]
    assert len(structured["briefs"]) == 2
    assert structured["briefs"][0] == "add greet() to main.py"


def test_plan_with_questions():
    qs = [{"text": "Auth method?", "options": ["JWT", "cookies"], "recommended": 0}]
    r = plan_with_questions(questions=qs, briefs=["implement auth"])
    structured = r["info"]["structured"]
    assert len(structured["questions"]) == 1
    assert structured["questions"][0]["recommended"] == 0
    assert len(structured["briefs"]) == 1


def test_plan_self_execute():
    r = plan_self_execute("config.py", 'VERSION = "2.0"')
    structured = r["info"]["structured"]
    assert structured["self_execute"] is True
    assert structured["file"] == "config.py"


# Worker builders

def test_commit_file():
    r = commit_file("main.py", "def greet(): pass", "feat: greet")
    structured = r["info"]["structured"]
    assert structured["files"]["main.py"] == "def greet(): pass"
    assert structured["message"] == "feat: greet"


def test_commit_files():
    r = commit_files({"a.py": "a", "b.py": "b"}, "feat: two files")
    assert len(r["info"]["structured"]["files"]) == 2


def test_worker_escalate():
    r = worker_escalate("need_clarification", "cursor or offset?")
    structured = r["info"]["structured"]
    assert structured["escalation"]["type"] == "need_clarification"
    assert structured["escalation"]["message"] == "cursor or offset?"


def test_worker_tests_pass():
    r = worker_tests_pass()
    assert r["info"]["structured"]["tests"]["passed"] is True


def test_worker_tests_fail():
    r = worker_tests_fail("AssertionError in test_foo")
    assert r["info"]["structured"]["tests"]["passed"] is False
    assert "AssertionError" in r["info"]["structured"]["tests"]["output"]


# Review builders

def test_review_approve():
    r = review_approve()
    assert r["info"]["structured"]["approved"] is True


def test_review_reject():
    r = review_reject(["missing validation", "no error handling"])
    structured = r["info"]["structured"]
    assert structured["approved"] is False
    assert len(structured["findings"]) == 2


# Integration builders

def test_integrate_success():
    r = integrate_success()
    assert r["info"]["structured"]["integrated"] is True


def test_rebase_conflict():
    r = rebase_conflict("add feature", "refactor base")
    structured = r["info"]["structured"]
    assert structured["conflict"] is True
    assert structured["ours"] == "add feature"
