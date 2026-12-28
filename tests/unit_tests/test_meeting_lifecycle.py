# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Team meeting acceptance scenarios with a real queue and an injected playback consumer."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from openjiuwen.agent_teams.messager import InProcessMessager
from openjiuwen.agent_teams.schema.events import EventMessage, TeamEvent
from openjiuwen.agent_teams.schema.meeting import MeetingRoute, SpeechRequestStatus
from openjiuwen.agent_teams.tools.database import DatabaseConfig, TeamDatabase
from openjiuwen.agent_teams.tools.team import TeamBackend

from jiuwenswarm.extensions.meeting import meeting_manager
from jiuwenswarm.extensions.meeting.meeting_manager import MeetingManager
from jiuwenswarm.extensions.meeting.publication import MeetingSetAddressedMembersTool


SESSION = "meeting-lifecycle-session"
TEAM = "meeting-lifecycle-team"
LEADER = "leader"


@pytest_asyncio.fixture
async def meeting(monkeypatch, tmp_path):
    experimental = {"team_meeting_enabled": True, "team_meeting_default_enabled": False}
    monkeypatch.setattr(meeting_manager, "get_config", lambda: {"experimental": experimental})
    db = TeamDatabase(DatabaseConfig(connection_string=str(tmp_path / "team.db")))
    backend = TeamBackend(TEAM, LEADER, True, db, InProcessMessager())
    backend.bind_group_session(SESSION)
    listeners = set()
    agent = SimpleNamespace(
        team_backend=backend, add_event_listener=listeners.add, remove_event_listener=listeners.remove,
    )
    teams = Mock()
    teams.get_active_team_name.return_value = TEAM
    teams.get_team_agent.return_value = agent
    teams.is_runtime_active.return_value = True
    states = asyncio.Queue()
    speech = asyncio.Queue()

    async def emit_state(wire: dict) -> bool:
        states.put_nowait(wire["payload"])
        return True

    manager = MeetingManager(teams, emit=emit_state)

    async def create_team():
        await db.team.create_team(TEAM, "Meeting team", LEADER)
        for name in (LEADER, "alice", "bob", "carol"):
            await db.member.create_member(name, TEAM, name.title(), "{}", "ready")
        event = EventMessage(event_type=TeamEvent.CREATED, payload={"team_name": TEAM})
        for listener in tuple(listeners):
            await listener(event)

    async def connect(owner="first"):
        await manager.request_start(SESSION, owner, owner)
        state = await manager.start(SESSION)
        meeting_id = state.scope.meeting_id
        consumer = Mock()
        consumer.stop = AsyncMock()
        consumer.speech_ready = AsyncMock(side_effect=speech.put)
        consumer.speech_error = AsyncMock()
        consumer.interrupt = AsyncMock()
        return await manager.enable_grant_driver(
            SESSION, meeting_id, consumer=consumer, owner_id=owner, startup_id=owner,
        )

    try:
        await db.initialize()
        await manager.team_runtime_ready(SESSION)
        yield SimpleNamespace(
            manager=manager, backend=backend, experimental=experimental, states=states,
            listeners=listeners, teams=teams, speech=speech, create_team=create_team, connect=connect,
        )
    finally:
        await manager.aclose()
        await db.close()


async def queue_reply(coordinator, member: str):
    return await coordinator.for_member(member).enqueue_message(
        f"Full reply from {member}", speech_text=f"Short reply from {member}",
        route=MeetingRoute(kind="broadcast"),
    )


async def complete_speech(driver, request):
    assert await driver.complete_playback(request.scope, request.request_id, request.lease_token)


@pytest.mark.asyncio
@pytest.mark.parametrize("auto_start", [False, True])
async def test_team_creation_applies_the_auto_meeting_setting(meeting, auto_start):
    meeting.experimental["team_meeting_default_enabled"] = auto_start
    before = await meeting.manager.lifecycle_status(SESSION)
    assert not before["team_exists"]
    assert not before["enabled"]
    with pytest.raises(RuntimeError, match="Team has not been created"):
        await meeting.manager.request_start(SESSION, "first", "first")

    await meeting.create_team()

    expected_state = "active" if auto_start else "idle"
    async with asyncio.timeout(5):
        while True:
            status = await meeting.states.get()
            if status["team_exists"] and status["state"] == expected_state:
                break
    assert status["enabled"] is auto_start
    assert (await meeting.backend.get_meeting() is not None) is auto_start


@pytest.mark.asyncio
async def test_ending_meeting_drains_queued_text_and_reconnect_preserves_scope(meeting):
    await meeting.create_team()
    driver = await meeting.connect()
    coordinator = await meeting.backend.get_meeting()
    meeting_id = coordinator.scope.meeting_id
    alice = await queue_reply(coordinator, "alice")
    first = await asyncio.wait_for(meeting.speech.get(), 5)
    assert first.request_id == alice.request_id
    assert first.speech_text == "Short reply from alice"
    assert (await coordinator.get_request(alice.request_id)).message.content == "Full reply from alice"
    pending = [await queue_reply(coordinator, member) for member in ("bob", "carol")]

    assert await meeting.manager.end(SESSION, meeting_id, "first")
    status = await meeting.manager.lifecycle_status(SESSION)
    assert status["state"] == "idle" and status["team_exists"] and not status["enabled"]
    assert meeting.manager.publication_for_session(SESSION, TEAM) is None
    # End lets the current utterance finish but must drain later messages without audio.
    await complete_speech(driver, first)
    for queued in pending:
        async with asyncio.timeout(5):
            while True:
                published = await coordinator.get_request(queued.request_id)
                if published.status == SpeechRequestStatus.TEXT_ONLY:
                    break
                await asyncio.sleep(0.01)
        assert published.message.content == f"Full reply from {queued.member_name}"
        assert published.lease_token is None
    assert meeting.speech.empty()

    assert await meeting.manager.release(SESSION, "first", "first")
    new_driver = await meeting.connect("second")
    assert new_driver.coordinator.scope == coordinator.scope
    assert not await meeting.manager.release(SESSION, "first", "first")
    next_reply = await queue_reply(coordinator, "alice")
    resumed = await asyncio.wait_for(meeting.speech.get(), 5)
    assert resumed.request_id == next_reply.request_id
    await complete_speech(new_driver, resumed)


@pytest.mark.asyncio
async def test_leader_and_addressed_member_get_next_turns_without_preempting_speaker(meeting):
    await meeting.create_team()
    driver = await meeting.connect()
    coordinator = await meeting.backend.get_meeting()
    alice = await queue_reply(coordinator, "alice")
    first = await asyncio.wait_for(meeting.speech.get(), 5)
    bob, carol, leader = [await queue_reply(coordinator, member) for member in ("bob", "carol", LEADER)]
    set_addressed = MeetingSetAddressedMembersTool(coordinator, LEADER)
    result = await set_addressed.invoke({"member_names": ["carol"]})

    assert result.success, result.error
    assert (await meeting.manager.lifecycle_status(SESSION))["addressed_members"] == ["carol"]
    assert (await coordinator.get_speaker()).request_id == alice.request_id
    assert meeting.speech.empty()
    await complete_speech(driver, first)

    for queued in (leader, carol, bob):
        turn = await asyncio.wait_for(meeting.speech.get(), 5)
        assert turn.request_id == queued.request_id
        assert turn.member_name == queued.member_name
        await complete_speech(driver, turn)


@pytest.mark.asyncio
async def test_reconnected_owner_rejects_delayed_playback_attachment(meeting):
    await meeting.create_team()
    manager = meeting.manager
    state = await manager.start(SESSION)
    meeting_id = state.scope.meeting_id
    await manager.request_start(SESSION, "owner", "previous")
    assert await manager.release(SESSION, "owner", "previous")
    await manager.request_start(SESSION, "owner", "current")
    assert (await manager.start(SESSION)).scope == state.scope

    for owner, startup in (("other", "current"), ("owner", "previous"), ("owner", None)):
        with pytest.raises(ValueError, match="owner"):
            await manager.enable_grant_driver(
                SESSION, meeting_id, consumer=Mock(), owner_id=owner, startup_id=startup,
            )
        assert manager.publication_for_session(SESSION, TEAM) is None

    consumer = Mock(stop=AsyncMock())
    driver = await manager.enable_grant_driver(
        SESSION, meeting_id, consumer=consumer, owner_id="owner", startup_id="current",
    )
    assert driver.consumer is consumer
    assert manager.publication_for_session(SESSION, TEAM) is not None


@pytest.mark.asyncio
async def test_consumer_and_owner_boundaries(meeting):
    await meeting.create_team()
    state = await meeting.manager.start(SESSION)
    assert meeting.manager.publication_for_session(SESSION, TEAM) is None
    with pytest.raises(ValueError, match="owner"):
        await meeting.manager.enable_grant_driver(
            SESSION, state.scope.meeting_id, consumer=Mock(), owner_id="first",
        )
    await meeting.manager.request_start(SESSION, "first", "first")
    with pytest.raises(ValueError, match="playback consumer"):
        await meeting.manager.enable_grant_driver(
            SESSION, state.scope.meeting_id, consumer=object(), owner_id="first", startup_id="first",
        )
    assert meeting.manager.publication_for_session(SESSION, TEAM) is None
    driver = await meeting.connect()
    publication = meeting.manager.publication_for_session(SESSION, TEAM)
    assert publication is not None
    assert meeting.manager.publication_for_session(SESSION, "other") is None
    assert meeting.manager.publication_for_session("other", TEAM) is None
    with pytest.raises(RuntimeError, match="Another connection"):
        await meeting.manager.request_start(SESSION, "other")
    assert not await meeting.manager.release(SESSION, "first", "stale")
    assert not await meeting.manager.end(SESSION, state.scope.meeting_id, "other")
    queued = await queue_reply(driver.coordinator, "alice")
    request = await asyncio.wait_for(meeting.speech.get(), 5)
    assert request.request_id == queued.request_id
    args = (SESSION, state.scope.meeting_id, request.request_id, request.lease_token)
    assert not await meeting.manager.complete_playback(*args, owner_id="other")
    assert await meeting.manager.complete_playback(*args, owner_id="first")
    await meeting.manager.stop_team_runtime(SESSION)
    assert publication.closed
    assert not meeting.listeners
    assert driver.state.phase == "closed"


@pytest.mark.asyncio
async def test_runtime_reload_recovers_pending_text_without_a_consumer(meeting):
    await meeting.create_team()
    driver = await meeting.connect()
    await meeting.manager.stop_team_runtime(SESSION)
    queued = await queue_reply(driver.coordinator, "alice")
    await meeting.manager.team_runtime_ready(SESSION)
    async with asyncio.timeout(5):
        while True:
            request = await driver.coordinator.get_request(queued.request_id)
            if request.status == SpeechRequestStatus.TEXT_ONLY:
                break
            await asyncio.sleep(0.01)
    assert request.message.content == "Full reply from alice"
    assert meeting.speech.empty()
    assert meeting.manager.publication_for_session(SESSION, TEAM) is None


@pytest.mark.asyncio
async def test_native_team_profiles_resolve_live_publication(meeting, monkeypatch):
    from openjiuwen.agent_teams.rails.team_context import TeamHandleKey
    from openjiuwen.core.foundation.tool import ToolCard
    from openjiuwen.core.single_agent.ability_manager import AbilityManager
    from openjiuwen.core.single_agent.rail.base import AgentCallbackContext, ModelCallInputs
    from openjiuwen.harness.prompts.builder import SystemPromptBuilder

    from jiuwenswarm.agents.swarm.config_specs import build_member_capability_specs
    from jiuwenswarm.agents.swarm.context import SwarmBuildContext
    from jiuwenswarm.agents.swarm.providers.member_rails import build_meeting_participant

    for mode in ("team.work.normal", "code.team"):
        for role in ("leader", "teammate"):
            rails, _ = build_member_capability_specs({}, mode, role)
            assert [rail.type for rail in rails].count("swarm.meeting_participant") == 1

    monkeypatch.setattr(meeting_manager, "_server_manager", meeting.manager)
    context = SwarmBuildContext(
        session_id=SESSION, member_name=LEADER, role="leader", language="en",
        extras={TeamHandleKey.TEAM_BACKEND: meeting.backend},
    )
    rail = build_meeting_participant({}, context)
    abilities = AbilityManager(owner_id="test-live-meeting")
    abilities.add(ToolCard(id="send", name="send_message", description="send", input_params={"properties": {}}))
    agent = SimpleNamespace(ability_manager=abilities, system_prompt_builder=SystemPromptBuilder(language="en"))
    rail.init(agent)
    try:
        await meeting.create_team()
        await meeting.connect()
        ctx = AgentCallbackContext(agent=agent, inputs=ModelCallInputs(tools=await abilities.list_tool_info()))
        await rail.before_model_call(ctx)
        assert "meeting_speak" in {tool.name for tool in ctx.inputs.tools}
        assert "meeting_speak" in agent.system_prompt_builder.build()
        await meeting_manager.stop_meeting_runtime(SESSION)
        assert abilities.get("meeting_speak") is None
        assert agent.system_prompt_builder.get_section("meeting_publication") is None
    finally:
        rail.uninit(agent)
        abilities.teardown_tools()


@pytest.mark.asyncio
async def test_disabled_feature_does_not_subscribe(monkeypatch):
    monkeypatch.setattr(meeting_manager, "_server_manager", None)
    monkeypatch.setattr(meeting_manager, "get_config", lambda: {})
    teams = Mock()
    await meeting_manager.team_runtime_ready(teams, SESSION)
    teams.get_team_agent.assert_not_called()
    assert meeting_manager.get_active_publication(SESSION, TEAM) is None


@pytest.mark.asyncio
async def test_release_during_startup_disables_persisted_meeting(meeting, monkeypatch):
    await meeting.create_team()
    entered = asyncio.Event()
    enable = meeting.backend.enable_meeting

    async def pause_after_enable():
        await enable()
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(meeting.backend, "enable_meeting", pause_after_enable)
    async with asyncio.timeout(5):
        await meeting.manager.request_start(SESSION, "owner", "startup")
        await entered.wait()
        assert await meeting.manager.release(SESSION, "owner", "startup")
    assert not (await meeting.manager.lifecycle_status(SESSION))["enabled"]
    assert meeting.manager.publication_for_session(SESSION, TEAM) is None


@pytest.mark.asyncio
async def test_replacement_runtime_rejects_old_receipt_and_detaches_listener(meeting):
    await meeting.create_team()
    driver = await meeting.connect()
    await queue_reply(driver.coordinator, "alice")
    request = await asyncio.wait_for(meeting.speech.get(), 5)
    publication = meeting.manager.publication_for_session(SESSION, TEAM)
    backend = TeamBackend(TEAM, LEADER, True, meeting.backend.db, InProcessMessager())
    backend.bind_group_session(SESSION)
    listeners = set()
    meeting.teams.get_team_agent.return_value = SimpleNamespace(
        team_backend=backend, add_event_listener=listeners.add, remove_event_listener=listeners.remove,
    )
    assert not await meeting.manager.complete_playback(
        SESSION, request.scope.meeting_id, request.request_id, request.lease_token, owner_id="first",
    )
    await meeting.manager.team_runtime_ready(SESSION)
    assert driver.state.phase == "closed"
    assert publication.closed
    assert not meeting.listeners and len(listeners) == 1
    assert meeting.manager.publication_for_session(SESSION, TEAM) is None
    new_driver = await meeting.connect("second")
    next_request = await queue_reply(new_driver.coordinator, "bob")
    granted = await asyncio.wait_for(meeting.speech.get(), 5)
    assert granted.request_id == next_request.request_id
    await complete_speech(new_driver, granted)


@pytest.mark.asyncio
async def test_cleanup_failure_keeps_state_for_retry(meeting, monkeypatch):
    await meeting.create_team()
    driver = await meeting.connect()
    meeting_id = driver.coordinator.scope.meeting_id
    with monkeypatch.context() as patch:
        patch.setattr(meeting.backend, "disable_meeting", AsyncMock(side_effect=RuntimeError("disable failed")))
        with pytest.raises(RuntimeError, match="disable failed"):
            await meeting.manager.end(SESSION, meeting_id, "first")
    status = await meeting.manager.lifecycle_status(SESSION)
    assert status["state"] == "cleanup_failed"
    assert meeting.manager.publication_for_session(SESSION, TEAM) is None
    assert await meeting.manager.end(SESSION, meeting_id, "first")
    assert not (await meeting.manager.lifecycle_status(SESSION))["enabled"]


@pytest_asyncio.fixture
async def browser(meeting, tmp_path, monkeypatch):
    from agent_gateway.extensions.sdk import ApplicationPluginServices
    from agent_gateway.routing import e2a_proxy
    from e2a.wire_codec import parse_agent_server_wire_unary

    from jiuwenswarm.common import speech, voice_matching
    from jiuwenswarm.common.e2a.agent_compat import e2a_to_agent_request
    from jiuwenswarm.common.schema.message import ReqMethod
    from jiuwenswarm.extensions.meeting.extension import MeetingApplicationPlugin
    from jiuwenswarm.server.worker.execution_host import WorkerExecutionHost

    monkeypatch.setattr(voice_matching, "get_config_dir", lambda: tmp_path)
    voice_matching.save_voice_catalog("""
voices:
  - {name: Anna, voice_id: anna, languages: [en], models: [model]}
  - {name: Boris, voice_id: boris, languages: [en], models: [model]}
  - {name: Claire, voice_id: claire, languages: [en], models: [model]}
""")
    monkeypatch.setattr(speech, "tts_model_config", lambda: ("https://tts.invalid", "secret", "model", "claire"))
    synthesize = AsyncMock(return_value=(b"audio", "audio/mpeg", "model"))
    monkeypatch.setattr(speech, "synthesize_speech", synthesize)
    monkeypatch.setattr(meeting_manager, "_server_manager", meeting.manager)

    host = object.__new__(WorkerExecutionHost)

    async def send_request(client, env, *, label, timeout_seconds):
        request = e2a_to_agent_request(env)
        assert request.user_id == "user"
        assert request.req_method == ReqMethod.MEETING_PLAYBACK
        sink = SimpleNamespace(send=AsyncMock())
        await host.dispatch_parsed_request(sink, request, asyncio.Lock())
        return parse_agent_server_wire_unary(json.loads(sink.send.call_args.args[0]))

    monkeypatch.setattr(e2a_proxy, "send_agent_request_with_timeout", send_request)
    events = asyncio.Queue()
    ws = object()
    channel = Mock(channel_id="web", send_response=AsyncMock())
    channel.connection_user_id.return_value = "user"

    async def send_event(target, event, payload):
        assert target is ws and event == "meeting.playback"
        events.put_nowait(payload)

    channel.send_event = send_event
    plugin = MeetingApplicationPlugin()
    plugin.bind_web_channel(channel, ApplicationPluginServices(agent_client=Mock()))
    handler = channel.register_method.call_args.args[1]

    async def call(action, fields=None, *, target=ws, startup="browser"):
        await handler(target, "rpc", {"action": action, "startup_id": startup, **(fields or {})}, SESSION)
        return channel.send_response.call_args.kwargs

    await meeting.create_team()
    try:
        yield SimpleNamespace(call=call, events=events, tts=synthesize, disconnect=lambda: plugin.disconnect(ws, ()))
    finally:
        await plugin.shutdown()


@pytest.mark.asyncio
async def test_browser_plays_only_granted_member_summaries_and_validates_receipts(meeting, browser):
    assert (await browser.call("open"))["ok"]
    coordinator = await meeting.backend.get_meeting()
    for speaker, voice in (("alice", "anna"), (LEADER, "claire"), ("bob", "boris"), ("alice", "anna")):
        queued = await queue_reply(coordinator, speaker)
        event = await asyncio.wait_for(browser.events.get(), 3)
        assert event["speaker"] == speaker and event["kind"] == "speech"
        assert "lease_token" not in event and "text" not in event
        identity = {"playback_id": event["playback_id"]}
        receipt = {**identity, "count": 1, "outcome": "completed"}
        chunk = {**identity, "index": 0, "voice": "forged", "text": "injected"}
        assert not (await browser.call("result", receipt))["ok"]
        assert not (await browser.call("chunk", chunk, target=object()))["ok"]
        assert not (await browser.call("chunk", chunk, startup="stale"))["ok"]
        response = await browser.call("chunk", chunk)
        assert response["payload"] == {"audio_base64": "YXVkaW8=", "audio_mime": "audio/mpeg"}
        browser.tts.assert_awaited_with(f"Short reply from {speaker}", member_voice=voice, expected_model="model")
        assert (await coordinator.get_speaker()).request_id == queued.request_id
        assert not (await browser.call("result", {**receipt, "count": 0}))["ok"]
        assert (await browser.call("result", receipt))["ok"]
        assert await coordinator.get_speaker() is None
        assert not (await browser.call("chunk", chunk))["ok"]
    assert (await browser.call("close"))["ok"]
    assert not (await coordinator.get_state()).enabled


@pytest.mark.asyncio
async def test_browser_disconnect_drains_synthesis_and_releases_lease(meeting, browser):
    entered = asyncio.Event()

    async def pending(text, *, member_voice, expected_model):
        entered.set()
        await asyncio.Event().wait()

    browser.tts.side_effect = pending
    assert (await browser.call("open"))["ok"]
    coordinator = await meeting.backend.get_meeting()
    await queue_reply(coordinator, "alice")
    async with asyncio.timeout(5):
        event = await browser.events.get()
        task = asyncio.create_task(browser.call("chunk", {"playback_id": event["playback_id"], "index": 0}))
        await entered.wait()
        await browser.disconnect()
        assert not (await task)["ok"]
    assert await coordinator.get_speaker() is None
    assert meeting.manager.publication_for_session(SESSION, TEAM) is None


@pytest.mark.asyncio
async def test_browser_catalog_mismatch_rolls_back_startup(meeting, browser, monkeypatch):
    from jiuwenswarm.common import speech

    with monkeypatch.context() as patch:
        patch.setattr(speech, "tts_model_config", lambda: ("https://tts.invalid", "", "other", "anna"))
        assert not (await browser.call("open"))["ok"]
    assert meeting.manager.publication_for_session(SESSION, TEAM) is None
    assert (await browser.call("open", startup="retry"))["ok"]


@pytest.mark.asyncio
async def test_browser_interrupt_waits_for_stop_and_failed_chunk_advances(meeting, browser):
    assert (await browser.call("open"))["ok"]
    coordinator = await meeting.backend.get_meeting()
    publication = meeting.manager.publication_for_session(SESSION, TEAM)
    async with asyncio.timeout(5):
        await queue_reply(coordinator, "alice")
        first = await browser.events.get()
        speaker = await coordinator.get_speaker()
        await queue_reply(coordinator, "bob")
        interrupt = asyncio.create_task(publication.on_interrupt(LEADER, speaker.lease_token))
        stop = await browser.events.get()
        assert stop["kind"] == "interrupt" and stop["playback_id"] == first["playback_id"]
        assert not (await browser.call("stopped", {"stop_id": "foreign"}))["ok"]
        assert not interrupt.done()
        assert (await browser.call("stopped", {"stop_id": stop["stop_id"]}))["ok"]
        assert await interrupt
        second = await browser.events.get()
        assert second["speaker"] == "bob"
        await queue_reply(coordinator, "carol")
        failed = {"playback_id": second["playback_id"], "outcome": "failed", "count": 0}
        assert (await browser.call("result", failed))["ok"]
        assert (await browser.events.get())["speaker"] == "carol"


@pytest.mark.asyncio
async def test_browser_uses_ordered_chunks_and_detects_provider_changes(meeting, browser, monkeypatch):
    from jiuwenswarm.common import speech

    assert (await browser.call("open"))["ok"]
    coordinator = await meeting.backend.get_meeting()
    await coordinator.for_member("alice").enqueue_message(
        "Written reply", speech_text="a" * 800 + "b", route=MeetingRoute(kind="broadcast"),
    )
    event = await asyncio.wait_for(browser.events.get(), 3)
    assert event["chunk_count"] == 2
    fields = {"playback_id": event["playback_id"]}
    assert not (await browser.call("chunk", {**fields, "index": 1}))["ok"]
    assert (await browser.call("chunk", {**fields, "index": 0}))["ok"]
    browser.tts.assert_awaited_once_with("a" * 800, member_voice="anna", expected_model="model")
    assert not (await browser.call("chunk", {**fields, "index": 0}))["ok"]
    monkeypatch.setattr(speech, "tts_model_config", lambda: ("https://changed.invalid", "", "model", "anna"))
    assert not (await browser.call("chunk", {**fields, "index": 1}))["ok"]
    assert browser.tts.await_count == 1
    assert (await browser.call("result", {**fields, "outcome": "failed", "count": 1}))["ok"]
    assert await coordinator.get_speaker() is None
