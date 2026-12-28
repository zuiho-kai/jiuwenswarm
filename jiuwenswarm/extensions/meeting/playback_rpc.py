# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Session-routed meeting control for the worker that owns the native Team."""

from __future__ import annotations

import logging

from .meeting_manager import MeetingManager, get_server_meeting_manager

logger = logging.getLogger(__name__)


async def dispatch(manager: MeetingManager, session_id: str, params: dict) -> dict:
    """Only Gateway supplies owner identity, TTS model and preferred voice."""
    owner, startup = params["owner"], params["startup_id"]
    if not all(isinstance(value, str) and value.strip() for value in (session_id, owner, startup)):
        raise ValueError("Missing route identity")
    action = params["action"]
    if action == "open":
        return await manager.open_browser_playback(session_id, owner, startup, params["model"], params["voice"])
    if action == "close":
        if not await manager.release(session_id, owner, startup, transport_closed=True):
            raise ValueError("Stale playback route")
        return {"closed": True}

    consumer = await manager.browser_playback(session_id, owner, startup, params["meeting_id"])
    if action == "next":
        return await consumer.next_event()
    if action == "chunk":
        return await consumer.chunk(params["playback_id"], params["index"])
    if action == "result":
        return await consumer.result(params["playback_id"], params["outcome"], params["count"])
    if action == "stopped":
        return consumer.confirm_stop(params["stop_id"])
    raise ValueError("Unknown playback action")


async def handle_playback(session_id: str, params: dict) -> tuple[bool, dict]:
    """Do not forward provider diagnostics, catalog paths or lease data to the UI."""
    from jiuwenswarm.agents.harness.team.team_manager import get_team_manager

    try:
        manager = get_server_meeting_manager(get_team_manager())
        return True, await dispatch(manager, session_id, params)
    except Exception as exc:
        logger.warning("Meeting playback rejected: session=%s type=%s", session_id, type(exc).__name__)
        return False, {"code": "MEETING_PLAYBACK_FAILED", "detail_key": "meetingPlayback.failed"}
