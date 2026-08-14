from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from master.config import MasterConfig
from master.core.loop import MasterApplication
from master.core.models import InputSource, VoiceDraftStatus
from master.harness.router import (
    MasterClarification,
    MasterDecision,
    MasterIntent,
    MasterRoute,
)
from master.voice.capture import VoiceCapture, VoiceEvent, VoiceEventKind
from master.voice.turns import is_cancel_command, is_incomplete_utterance


def config_file(
    tmp_path: Path,
    *,
    silence: float = 0.01,
    incomplete: float = 0.04,
    clarification: float = 60,
) -> Path:
    path = tmp_path / "master.toml"
    path.write_text(
        "[master]\n"
        "data_dir = 'data'\n"
        "opencode_command = 'true'\n"
        "auto_restart = false\n"
        "[voice]\n"
        "enabled = false\n"
        "command = ['whisper-stream']\n"
        f"silence_seconds = {silence}\n"
        f"incomplete_silence_seconds = {incomplete}\n"
        f"clarification_timeout = {clarification}\n"
        "vad_threshold = 0.7\n"
        "[[projects]]\n"
        "name = 'alpha'\n"
        f"path = '{tmp_path}'\n",
        encoding="utf-8",
    )
    return path


async def run_input_loop(app: MasterApplication) -> asyncio.Task[None]:
    runner = asyncio.create_task(app._input_loop())
    await asyncio.sleep(0)
    return runner


async def stop_task(task: asyncio.Task[None]) -> None:
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_noise_annotation_is_removed_before_voice_draft_display(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FakeStdout:
        async def read(self, _: int = -1) -> bytes:
            return b"(mouse clicking) change the status color\n"

    class FakeProcess:
        stdout = FakeStdout()
        returncode = None

        async def wait(self) -> int:
            return 0

    async def fake_subprocess(*_: object, **__: object) -> FakeProcess:
        return FakeProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_subprocess)
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    events = VoiceCapture(("fake-whisper",)).events()
    try:
        await app._handle_voice_event(await anext(events))
    finally:
        await events.aclose()

    assert app.voice_draft is not None
    assert app.voice_draft.text == "change the status color"


@pytest.mark.asyncio
async def test_voice_fragments_route_once_as_one_turn(tmp_path: Path) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        return_value=MasterDecision(answer="updated", confidence=0.9)
    )
    runner = await run_input_loop(app)
    try:
        await app._handle_voice_event(
            VoiceEvent(VoiceEventKind.UPDATE, "I want to change the response color to")
        )
        await app._handle_voice_event(
            VoiceEvent(VoiceEventKind.PAUSE, "I want to change the response color to")
        )
        await asyncio.sleep(0.01)
        app.master_router.route.assert_not_awaited()  # type: ignore[union-attr]

        await app._handle_voice_event(VoiceEvent(VoiceEventKind.UPDATE, "yellow"))
        await app._handle_voice_event(VoiceEvent(VoiceEventKind.PAUSE, "yellow"))
        async with asyncio.timeout(1):
            while app.master_router.route.await_count == 0:  # type: ignore[union-attr]
                await asyncio.sleep(0.01)
    finally:
        await stop_task(runner)

    app.master_router.route.assert_awaited_once()  # type: ignore[union-attr]
    assert app.master_router.route.await_args.args[0] == (  # type: ignore[union-attr]
        "I want to change the response color to yellow"
    )
    voice_messages = [
        item.message for item in app.notifications.history if item.input_source is InputSource.VOICE
    ]
    assert voice_messages == ["I want to change the response color to yellow"]


@pytest.mark.asyncio
async def test_capture_pauses_still_produce_one_routed_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    blocked = asyncio.Event()

    class FakeStdout:
        stage = 0

        async def read(self, _: int = -1) -> bytes:
            if self.stage == 0:
                self.stage = 1
                return b"I want to change the response color to\n"
            if self.stage == 1:
                self.stage = 2
                await blocked.wait()
            if self.stage == 2:
                self.stage = 3
                return b"yellow\n"
            await blocked.wait()
            return b""

    class FakeProcess:
        stdout = FakeStdout()
        returncode = None

        async def wait(self) -> int:
            return 0

    async def fake_subprocess(*_: object, **__: object) -> FakeProcess:
        return FakeProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_subprocess)
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        return_value=MasterDecision(answer="updated", confidence=0.9)
    )
    runner = await run_input_loop(app)
    events = VoiceCapture(("fake-whisper",), silence_seconds=0.01).events()
    try:
        for _ in range(4):
            await app._handle_voice_event(await anext(events))
        async with asyncio.timeout(1):
            while app.master_router.route.await_count == 0:  # type: ignore[union-attr]
                await asyncio.sleep(0.01)
    finally:
        await events.aclose()
        await stop_task(runner)

    app.master_router.route.assert_awaited_once()  # type: ignore[union-attr]
    assert app.master_router.route.await_args.args[0].endswith("to yellow")  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_complete_voice_turn_submits_at_first_pause(tmp_path: Path) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        return_value=MasterDecision(answer="ok", confidence=0.9)
    )
    runner = await run_input_loop(app)
    try:
        await app._handle_voice_event(
            VoiceEvent(VoiceEventKind.PAUSE, "show the current worker status")
        )
        async with asyncio.timeout(1):
            while app.master_router.route.await_count == 0:  # type: ignore[union-attr]
                await asyncio.sleep(0.01)
    finally:
        await stop_task(runner)

    app.master_router.route.assert_awaited_once()  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_voice_conversation_delivers_visible_response(tmp_path: Path) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        return_value=MasterDecision(
            answer="Why did the chicken cross the road? To get to the other side.",
            confidence=0.9,
        )
    )

    await app.handle_input("Tell me a joke", source=InputSource.VOICE)

    assert app.notifications.history[-1].message.startswith("Why did the chicken")
    assert app.notifications.history[-1].project == "master"


@pytest.mark.asyncio
async def test_project_conversation_is_forwarded_even_with_response(tmp_path: Path) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        return_value=MasterDecision(
            (
                MasterRoute(
                    MasterIntent.PROJECT_MESSAGE,
                    project="alpha",
                    message="How does this project work?",
                ),
            ),
            confidence=0.9,
        )
    )
    manager = app.managers.get("alpha")
    manager.forward = AsyncMock()  # type: ignore[method-assign]

    await app.handle_input("How does this project work?", source=InputSource.VOICE)

    manager.forward.assert_awaited_once()
    assert app.notifications.history == ()


@pytest.mark.parametrize("transcript", ["crowd cheering", "sound of falling water"])
@pytest.mark.asyncio
async def test_ambient_voice_audio_routes_to_no_action(tmp_path: Path, transcript: str) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        return_value=MasterDecision((MasterRoute(MasterIntent.NO_ACTION),), confidence=0.9)
    )

    await app.handle_input(transcript, source=InputSource.VOICE)

    app.master_router.route.assert_awaited_once()  # type: ignore[union-attr]
    assert app.notifications.history == ()


@pytest.mark.asyncio
async def test_incomplete_voice_turn_submits_at_hard_timeout(tmp_path: Path) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    await app._handle_voice_event(VoiceEvent(VoiceEventKind.PAUSE, "I also want you to"))

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(app.inputs.get_envelope(), 0.01)
    envelope = await asyncio.wait_for(app.inputs.get_envelope(), 0.1)

    assert envelope.text == "I also want you to"
    assert envelope.source is InputSource.VOICE


@pytest.mark.asyncio
async def test_voice_cancel_discards_draft_without_routing(tmp_path: Path) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    await app._handle_voice_event(VoiceEvent(VoiceEventKind.UPDATE, "change the footer"))
    await app._handle_voice_event(
        VoiceEvent(VoiceEventKind.UPDATE, "change the footer cancel dictation")
    )

    assert app.voice_draft is None
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(app.inputs.get_envelope(), 0.02)


def test_request_ending_in_cancel_is_not_a_control_command() -> None:
    assert not is_cancel_command("change the button label to cancel")


@pytest.mark.asyncio
async def test_spoken_cancel_clears_pending_question(tmp_path: Path) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    app._set_pending_route("change the color", "Which color?", InputSource.VOICE)

    await app._handle_voice_event(VoiceEvent(VoiceEventKind.UPDATE, "cancel"))

    assert app.state.pending_route is None
    assert app.voice_draft is None
    assert app.notifications.history[-1].message == "cancelled pending question"
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(app.inputs.get_envelope(), 0.01)


def test_capture_marker_pending_question_is_cleared_on_startup(tmp_path: Path) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    app._set_pending_route("[Start speaking]", "Please rephrase it.", InputSource.VOICE)

    app._clear_noise_pending_route()

    assert app.state.pending_route is None


@pytest.mark.asyncio
async def test_scoped_voice_answer_and_expiry(tmp_path: Path) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        side_effect=[
            MasterDecision(
                clarification=MasterClarification("Which color?"), confidence=0.8
            ),
            MasterDecision(
                (
                    MasterRoute(
                        MasterIntent.PROJECT_MESSAGE,
                        project="alpha",
                        message="yellow",
                    ),
                ),
                confidence=0.9,
            ),
            MasterDecision(answer="new", confidence=0.9),
        ]
    )
    manager = app.managers.get("alpha")
    manager.forward = AsyncMock()  # type: ignore[method-assign]

    await app.handle_input("change the response color", source=InputSource.VOICE)
    assert app.state.pending_route is not None
    await app.handle_input("yellow", source=InputSource.VOICE)
    second = app.master_router.route.await_args_list[1].args[0]  # type: ignore[union-attr]
    assert "Pending question: Which color?" in second
    assert second.endswith("User reply: yellow")
    assert manager.forward.await_args.args[0] == "yellow"  # type: ignore[union-attr]

    app._set_pending_route("old request", "Old question?", InputSource.VOICE)
    assert app.state.pending_route is not None
    app.state.pending_route.expires_at = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    await app.handle_input("show new status", source=InputSource.VOICE)
    assert app.master_router.route.await_args_list[2].args[0] == "show new status"  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_clarification_retry_retains_context_and_resolves_rephrased_intent(
    tmp_path: Path,
) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        side_effect=[
            MasterDecision(
                clarification=MasterClarification("What would you like?"), confidence=0.8
            ),
            MasterDecision(
                clarification=MasterClarification("Could you rephrase that?"), confidence=0.8
            ),
            MasterDecision(
                answer="Here is a joke.",
                confidence=0.9,
            ),
        ]
    )

    await app.handle_input("Tell me something", source=InputSource.VOICE)
    await app.handle_input("Something funny", source=InputSource.VOICE)
    await app.handle_input("Please tell me a joke", source=InputSource.VOICE)

    final_prompt = app.master_router.route.await_args_list[2].args[0]  # type: ignore[union-attr]
    assert "Tell me something" in final_prompt
    assert "Something funny" in final_prompt
    assert final_prompt.endswith("User reply: Please tell me a joke")
    assert app.state.pending_route is None
    assert app.notifications.history[-1].message == "Here is a joke."


@pytest.mark.asyncio
async def test_pending_voice_question_expires_without_more_input(tmp_path: Path) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path, clarification=0.02)))
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        return_value=MasterDecision(
            clarification=MasterClarification("Which color?"), confidence=0.8
        )
    )

    await app.handle_input("change the color", source=InputSource.VOICE)
    assert app.state.pending_route is not None
    await asyncio.sleep(0.04)

    assert app.state.pending_route is None
    assert app.notifications.pending == ()


@pytest.mark.asyncio
async def test_new_request_clears_scoped_question(tmp_path: Path) -> None:
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    app._set_pending_route("change the color", "Which color?", InputSource.VOICE)
    app.master_router.route = AsyncMock(  # type: ignore[method-assign]
        return_value=MasterDecision(answer="workers", confidence=0.9)
    )

    await app.handle_input("new request show worker status", source=InputSource.VOICE)

    assert app.master_router.route.await_args.args[0] == "show worker status"  # type: ignore[union-attr]
    assert app.state.pending_route is None


@pytest.mark.asyncio
async def test_send_it_commits_current_capture_without_waiting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    blocked = asyncio.Event()

    class FakeStdout:
        stage = 0

        async def read(self, _: int = -1) -> bytes:
            if self.stage == 0:
                self.stage = 1
                return b"change the response color to\n"
            if self.stage == 1:
                self.stage = 2
                await blocked.wait()
            if self.stage == 2:
                self.stage = 3
                return b"send it\n"
            await blocked.wait()
            return b""

    class FakeProcess:
        stdout = FakeStdout()
        returncode = None

        async def wait(self) -> int:
            return 0

    async def fake_subprocess(*_: object, **__: object) -> FakeProcess:
        return FakeProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_subprocess)
    app = MasterApplication(MasterConfig.load(config_file(tmp_path)))
    events = VoiceCapture(("fake-whisper",), silence_seconds=0.01).events()
    try:
        for _ in range(4):
            event = await asyncio.wait_for(anext(events), 0.1)
            await app._handle_voice_event(event)
            if event.kind is VoiceEventKind.COMMIT:
                break
    finally:
        await events.aclose()

    envelope = await asyncio.wait_for(app.inputs.get_envelope(), 0.1)
    assert envelope.text == "change the response color to"


def test_voice_draft_survives_restart_and_vad_is_configured(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path))
    app = MasterApplication(config)
    app._set_voice_draft("unfinished request", VoiceDraftStatus.PAUSED)

    restored = MasterApplication(config)

    assert restored.voice_draft is not None
    assert restored.voice_draft.text == "unfinished request"
    assert restored.voice_draft.status is VoiceDraftStatus.PAUSED
    assert restored._voice_command()[-2:] == ("--vad-thold", "0.7")


@pytest.mark.asyncio
async def test_restored_incomplete_draft_resumes_timeout(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path, silence=0.01, incomplete=0.03))
    app = MasterApplication(config)
    app._set_voice_draft("I also want you to", VoiceDraftStatus.PAUSED)

    restored = MasterApplication(config)
    restored._restore_voice_draft_timer()
    envelope = await asyncio.wait_for(restored.inputs.get_envelope(), 0.1)

    assert envelope.text == "I also want you to"
    assert restored.voice_draft is None


@pytest.mark.asyncio
async def test_turning_voice_off_preserves_draft_without_submitting(tmp_path: Path) -> None:
    config = MasterConfig.load(config_file(tmp_path, silence=0.01, incomplete=0.03))
    app = MasterApplication(config)
    app._voice_enabled = True
    app._set_voice_draft("I also want you to", VoiceDraftStatus.PAUSED)
    app._restore_voice_draft_timer()

    await app.set_voice_enabled(False, notify=False)
    await asyncio.sleep(0.04)

    assert app.voice_draft is not None
    assert app.voice_draft.text == "I also want you to"
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(app.inputs.get_envelope(), 0.01)

    app._voice_loop = AsyncMock()  # type: ignore[method-assign]
    await app.set_voice_enabled(True, notify=False)
    envelope = await asyncio.wait_for(app.inputs.get_envelope(), 0.1)

    assert envelope.text == "I also want you to"


@pytest.mark.parametrize(
    "text",
    [
        "I am just trying to check if",
        "Also I want you to",
        "I want all the",
        "No I want to change",
        "manager task queues as",
    ],
)
def test_incomplete_voice_phrases_are_not_committed_early(text: str) -> None:
    assert is_incomplete_utterance(text)
