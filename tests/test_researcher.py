from __future__ import annotations


def test_build_researcher_prompt_includes_project() -> None:
    from master.roles.researcher import build_researcher_prompt
    prompt = build_researcher_prompt(
        project="myapp", project_path="/path/to/myapp",
        topic="caching", round_number=1,
    )
    assert "myapp" in prompt
    assert "caching" in prompt


def test_build_researcher_prompt_includes_learnings() -> None:
    from master.roles.researcher import build_researcher_prompt
    prompt = build_researcher_prompt(
        project="myapp", project_path="/path",
        topic="caching", round_number=1,
        learnings="- Prefers LRU\n- Wants TTL on all entries",
    )
    assert "Prefers LRU" in prompt
    assert "TTL" in prompt


def test_build_researcher_prompt_includes_previous_answers() -> None:
    from master.roles.researcher import build_researcher_prompt
    prompt = build_researcher_prompt(
        project="myapp", project_path="/path",
        topic="caching", round_number=2,
        previous_answers=["Round 1: Q: Cache strategy? → LRU"],
    )
    assert "LRU" in prompt
    assert "Round 1" in prompt


def test_build_researcher_prompt_requires_json_output() -> None:
    from master.roles.researcher import build_researcher_prompt
    prompt = build_researcher_prompt(
        project="myapp", project_path="/path",
        topic="caching", round_number=1,
    )
    assert "json" in prompt.lower()
    assert "context" in prompt
    assert "questions" in prompt
    assert "phase" in prompt
