from tests.e2e.scenarios import RepoSpec, ScriptedResponse, CapturedRequest


def test_repo_spec_creation():
    spec = RepoSpec(files={"main.py": "print('hello')", "README.md": "# App"})
    assert spec.files["main.py"] == "print('hello')"
    assert len(spec.files) == 2
    assert spec.commits is None


def test_repo_spec_with_commits():
    spec = RepoSpec(files={"main.py": ""}, commits=["initial", "add feature"])
    assert len(spec.commits) == 2


def test_scripted_response_matches_pattern():
    sr = ScriptedResponse(pattern="add.*function", response={"parts": []})
    assert sr.matches("add a greet function to main.py")
    assert not sr.matches("remove the old code")


def test_scripted_response_none_matches_all():
    sr = ScriptedResponse(pattern=None, response={"parts": []})
    assert sr.matches("anything at all")
    assert sr.matches("")


def test_captured_request_fields():
    cr = CapturedRequest(
        method="POST", path="/session/s1/message",
        body={"parts": [{"type": "text", "text": "hello"}]},
        session_id="s1", role="planner", timestamp=1000.0,
    )
    assert cr.session_id == "s1"
    assert cr.role == "planner"
