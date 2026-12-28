# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Private playback routes for the Web channel."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from agent_gateway.common.protocol_ids import is_valid_session_id
from agent_gateway.extensions.sdk import ApplicationPluginExtension, ApplicationPluginServices

from jiuwenswarm.common.schema.message import ReqMethod

from .gateway_playback import PlaybackRoute

logger = logging.getLogger(__name__)


class MeetingApplicationPlugin(ApplicationPluginExtension):
    plugin_id = "meeting"

    def __init__(self) -> None:
        self._routes: dict[Any, PlaybackRoute] = {}

    async def initialize(self, config: Any) -> None:
        pass

    async def shutdown(self) -> None:
        await asyncio.gather(*(self.disconnect(ws, ()) for ws in tuple(self._routes)))

    def bind_web_channel(self, channel: Any, services: ApplicationPluginServices) -> None:
        client = services.require_agent_client()

        async def playback(ws: Any, req_id: str, params: dict, session_id: str | None) -> None:
            try:
                target = params.get("session_id") or session_id
                startup = params["startup_id"]
                if (
                    not isinstance(target, str) or not is_valid_session_id(target) or target == "new"
                    or not isinstance(startup, str) or not 0 < len(startup.strip()) <= 128
                    or (session_id and session_id != target)
                ):
                    raise ValueError("Invalid playback session")
                route = self._routes.get(ws)
                if params["action"] == "open":
                    if route is not None:
                        raise ValueError("Close the active playback route first")
                    route = PlaybackRoute(channel, client, ws, target, startup)
                    self._routes[ws] = route
                    try:
                        payload = await route.open()
                    except BaseException:
                        await self.disconnect(ws, ())
                        raise
                elif route is None or (target, startup) != (route.session_id, route.startup):
                    raise ValueError("Unknown playback route")
                elif params["action"] == "close":
                    await self._close_route(ws, route)
                    payload = {"closed": True}
                else:
                    payload = await route.command(params)
            except Exception as exc:
                logger.warning("Browser playback request failed: %s", type(exc).__name__)
                await channel.send_response(
                    ws, req_id, ok=False, code="MEETING_PLAYBACK_FAILED", error="MEETING_PLAYBACK_FAILED",
                )
                return
            await channel.send_response(ws, req_id, ok=True, payload=payload)

        channel.register_method(ReqMethod.MEETING_PLAYBACK.value, playback, local_only=True)
        channel.on_disconnect(self.disconnect)

    async def _close_route(self, ws: Any, route: PlaybackRoute) -> None:
        try:
            for attempt in range(3):
                try:
                    await route.close()
                    return
                except RuntimeError:
                    if attempt == 2:
                        raise
                    await asyncio.sleep(0.2 * (attempt + 1))
        finally:
            if self._routes.get(ws) is route:
                self._routes.pop(ws)

    async def disconnect(self, ws: Any, session_ids: Any) -> None:
        route = self._routes.get(ws)
        if route is not None:
            try:
                await self._close_route(ws, route)
            except Exception:
                logger.exception("Meeting route teardown failed")


async def register_extensions(registry: Any) -> list[MeetingApplicationPlugin]:
    extension = MeetingApplicationPlugin()
    registry.register_application_plugin(extension)
    return [extension]
