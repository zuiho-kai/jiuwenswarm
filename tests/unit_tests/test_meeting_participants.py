# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Model-visible meeting tools and native member cleanup."""

from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from openjiuwen.agent_teams.meeting import MeetingCoordinator
from openjiuwen.agent_teams.meeting.member import MeetingMemberClient
from openjiuwen.agent_teams.schema.meeting import MeetingScope, MeetingState
from openjiuwen.agent_teams.tools.locales import make_translator
from openjiuwen.agent_teams.tools.tool_member import ListMembersTool
from openjiuwen.core.foundation.tool import ToolCard
from openjiuwen.core.single_agent.ability_manager import AbilityManager
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext, ModelCallInputs, ToolCallInputs
from openjiuwen.harness.prompts import PromptSection
from openjiuwen.harness.prompts.builder import SystemPromptBuilder

from jiuwenswarm.extensions.meeting.messages import create_meeting_message_tool
from jiuwenswarm.extensions.meeting.participants import MeetingParticipantRail, MeetingPublicationSession


def _session():
    coordinator = Mock(spec=MeetingCoordinator)
    coordinator.for_member.side_effect = lambda name: MeetingMemberClient(coordinator, name)
    coordinator.get_state.return_value = MeetingState(MeetingScope("s", "team", "m"), "leader", (), None, None, None, 1)
    return MeetingPublicationSession(coordinator, Mock(), on_interrupt=AsyncMock())


@pytest.mark.asyncio
@pytest.mark.parametrize("leader", [True, False])
async def test_mount_only_new_tools_and_revoke_stale_invocations(leader):
    backend = SimpleNamespace(is_leader=leader)
    resolve = Mock(return_value=None)
    rail = MeetingParticipantRail(
        "s", "team", "leader" if leader else "alice", language="cn",
        roster_tool=ListMembersTool(backend, make_translator("cn")),
        create_send_tool=partial(create_meeting_message_tool, backend, language="cn"),
        resolve_session=resolve,
    )
    abilities = AbilityManager(owner_id="test-meeting-member")
    builder = SystemPromptBuilder(language="en")
    agent = SimpleNamespace(ability_manager=abilities, system_prompt_builder=builder)
    for name in ("send_message", "list_members", "hidden"):
        abilities.add(ToolCard(id=name, name=name, description=name, input_params={"properties": {}}))
    builder.add_section(PromptSection(name="team_bootstrap", content={"en": "bootstrap"}, priority=1))
    rail.init(agent)
    ctx = AgentCallbackContext(agent=agent, inputs=ModelCallInputs(tools=await abilities.list_tool_info(["send_message"])))
    await rail.before_model_call(ctx)
    resolve.assert_called_once_with("s", "team")
    assert [tool.name for tool in ctx.inputs.tools] == ["send_message"]
    session = _session()
    resolve.return_value = session
    try:
        await rail.before_model_call(ctx)
        assert not ctx.has_force_finish_request
        names = {tool.name for tool in ctx.inputs.tools}
        assert "hidden" not in names and "list_members" not in names
        if leader:
            assert {"meeting_interrupt_speech", "meeting_set_addressed_members", "meeting_speak"} <= names
            assert "bootstrap" not in builder.build()
        else:
            assert names == {"meeting_send_message"}
        assert ("meeting_speak" if leader else "meeting_send_message") in builder.build()
        stale = AgentCallbackContext(
            agent=agent, inputs=ToolCallInputs(tool_name="send_message", tool_call=SimpleNamespace(id="late")), extra=ctx.extra.copy(),
        )
        session.close()
        resolve.return_value = _session()
        await rail.before_tool_call(stale)
        assert stale.consume_force_finish().result["meeting_error"] == "meeting_unavailable"
        await rail.before_model_call(ctx)
        assert ctx.consume_force_finish().result["output"] == "会议发布不可用或发布范围已结束。"
        assert {tool.name for tool in await abilities.list_tool_info()} == {"send_message", "list_members", "hidden"}
        assert builder.get_section("meeting_publication") is None
        assert "bootstrap" in builder.build()
    finally:
        rail.uninit(agent)
        session.close()
        abilities.teardown_tools()


@pytest.mark.asyncio
async def test_closed_session_cannot_attach_after_member_lookup():
    session = _session()
    def close_during_lookup():
        session.close()
        return session.coordinator.get_state.return_value

    session.coordinator.get_state.side_effect = close_during_lookup
    with pytest.raises(ValueError, match="scope has ended"):
        await session.attach(Mock(), "alice", "en", create_send_tool=Mock())
