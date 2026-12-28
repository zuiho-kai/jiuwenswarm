# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Route approved worker speech to exactly one browser using Gateway's HTTP TTS."""

from __future__ import annotations

import asyncio
import base64
import logging
from enum import StrEnum
from secrets import token_hex
from typing import Any

from agent_gateway.routing.e2a_proxy import fetch_agent_unary

from jiuwenswarm.common import speech
from jiuwenswarm.common.schema.message import ReqMethod

logger = logging.getLogger(__name__)


class _Method(StrEnum):
    # The proxy uses .value for diagnostics and passes extension names as strings to E2A.
    PLAYBACK = ReqMethod.MEETING_PLAYBACK.value


class PlaybackRoute:
    """Keep credentials and synthesis tasks local to the authenticated connection."""

    def __init__(self, channel: Any, client: Any, ws: Any, session_id: str, startup: str) -> None:
        self.channel = channel
        self.client = client
        self.ws = ws
        self.user_id = channel.connection_user_id(ws)
        self.session_id = session_id
        self.startup = startup
        self.owner = token_hex(24)
        self.meeting_id = None
        self._config = speech.tts_model_config()
        self._reader: asyncio.Task | None = None
        self._synthesis: asyncio.Task | None = None
        self._closed = False
        self._released = False
        self._claim_requested = False
        self._lifecycle = asyncio.Lock()
        self._playback_id: str | None = None
        self._produced = 0
        self._count = 0
        self._stop_id: str | None = None

    async def _fetch(self, action: str, fields: dict | None = None) -> dict:
        ok, payload = await fetch_agent_unary(
            agent_client=self.client, req_method=_Method.PLAYBACK, session_id=self.session_id,
            channel_id=self.channel.channel_id, user_id=self.user_id, timeout_seconds=15,
            params={
                "owner": self.owner, "startup_id": self.startup, "meeting_id": self.meeting_id,
                "action": action, **(fields or {}),
            },
        )
        if not ok:
            raise RuntimeError("Worker rejected playback")
        return payload

    async def open(self) -> dict:
        async with self._lifecycle:
            endpoint, _, model, voice = self._config
            if self._closed or not endpoint or not model:
                raise ValueError("Playback unavailable")
            self._claim_requested = True
            result = await self._fetch("open", {"model": model, "voice": voice})
            self.meeting_id = result["meeting_id"]
            self._reader = asyncio.create_task(self._read_events())
            return result

    async def _drain(self) -> None:
        task = self._synthesis
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def close(self) -> None:
        async with self._lifecycle:
            if self._released:
                return
            self._closed = True
            if self._reader is not None and self._reader is not asyncio.current_task():
                self._reader.cancel()
                await asyncio.gather(self._reader, return_exceptions=True)
            await self._drain()
            if self._claim_requested:
                await self._fetch("close")
            self._released = True

    async def _send(self, event: dict) -> None:
        await self.channel.send_event(self.ws, "meeting.playback", {
            **event, "session_id": self.session_id, "startup_id": self.startup,
        })

    async def _read_events(self) -> None:
        # One bounded wait per active route. No global push interception or session broadcast.
        try:
            while not self._closed:
                event = await self._fetch("next")
                if not event:
                    continue
                kind = event["kind"]
                if kind == "speech":
                    self._playback_id = event["playback_id"]
                    self._count = event["chunk_count"]
                    self._produced = 0
                elif kind in ("interrupt", "shutdown"):
                    self._playback_id = None
                    self._stop_id = event["stop_id"]
                await self._send(event)
                if kind in ("interrupt", "shutdown"):
                    await self._drain()
                if kind in ("closed", "error", "shutdown"):
                    return
        except Exception as exc:
            logger.warning("Meeting playback reader ended: %s", type(exc).__name__)
            await self._send({"kind": "error"})

    def _check_current(self, playback_id: str) -> None:
        if self._closed or not playback_id or playback_id != self._playback_id:
            raise ValueError("Playback is stale")

    async def _chunk(self, playback_id: str, index: int) -> dict:
        fields = {"playback_id": playback_id, "index": index}
        chunk = await self._fetch("chunk", fields)
        self._check_current(playback_id)
        if self._config != speech.tts_model_config() or chunk["model"] != self._config[2]:
            raise ValueError("TTS configuration changed")
        audio, mime, _ = await speech.synthesize_speech(
            chunk["text"], member_voice=chunk["voice"], expected_model=chunk["model"],
        )
        # A grant may have been revoked while the provider was synthesizing.
        await self._fetch("chunk", fields)
        self._check_current(playback_id)
        if self._config != speech.tts_model_config():
            raise ValueError("TTS configuration changed")
        self._produced += 1
        return {"audio_base64": base64.b64encode(audio).decode("ascii"), "audio_mime": mime}

    async def command(self, params: dict) -> dict:
        """Forward only validated browser receipts and server-resolved synthesis requests."""
        if self._closed or self.meeting_id is None:
            raise ValueError("Playback is unavailable")
        action = params["action"]
        if action == "stopped":
            stop_id = params["stop_id"]
            if not stop_id or stop_id != self._stop_id:
                raise ValueError("Unknown stop receipt")
            await self._drain()
            return await self._fetch("stopped", {"stop_id": stop_id})
        playback_id = params["playback_id"]
        self._check_current(playback_id)
        if self._synthesis is not None:
            raise ValueError("Synthesis in progress")
        if action == "chunk":
            index = params["index"]
            if type(index) is not int or index != self._produced or index >= self._count:
                raise ValueError("Invalid chunk order")
            self._synthesis = asyncio.create_task(self._chunk(playback_id, index))
            try:
                return await self._synthesis
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
                raise ValueError("Synthesis interrupted") from None
            finally:
                self._synthesis = None
        if action == "result":
            count = params["count"]
            if type(count) is not int or not 0 <= count <= self._produced:
                raise ValueError("Unproduced chunks")
            return await self._fetch("result", {
                "playback_id": playback_id, "outcome": params["outcome"], "count": count,
            })
        raise ValueError("Unsupported command")
