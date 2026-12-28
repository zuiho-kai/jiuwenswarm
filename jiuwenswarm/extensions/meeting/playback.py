# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Worker-owned speech and playback receipts for a single browser connection."""

from __future__ import annotations

import asyncio
from uuid import uuid4

from openjiuwen.agent_teams.schema.meeting import SpeechInterruption, SpeechRequest

from jiuwenswarm.common.speech import MAX_TTS_TEXT_CHARS
from jiuwenswarm.common.voice_matching import MemberVoiceRegistry

from .grant_driver import MeetingGrantDriver


def speech_chunks(text: str) -> tuple[str, ...]:
    """Keep complete summaries within the HTTP speech provider's per-call limit."""
    remaining = text.strip()
    if not remaining:
        raise ValueError("Missing speech summary")
    chunks = []
    while len(remaining) > MAX_TTS_TEXT_CHARS:
        prefix = remaining[:MAX_TTS_TEXT_CHARS]
        boundary = max(prefix.rfind(mark) for mark in ("。", ". ", "\n", "！", "？", "! ", "? ", " "))
        end = boundary + 1 if boundary >= MAX_TTS_TEXT_CHARS // 2 else MAX_TTS_TEXT_CHARS
        chunks.append(remaining[:end])
        remaining = remaining[end:].lstrip()
    if remaining:
        chunks.append(remaining)
    return tuple(chunks)


class BrowserPlaybackConsumer:
    """Expose only the active grant. Text and lease tokens stay off the browser wire."""

    def __init__(self, driver: MeetingGrantDriver, voices: MemberVoiceRegistry) -> None:
        self.driver = driver
        self.voices = voices
        self._events: asyncio.Queue[dict] = asyncio.Queue()
        self._request: SpeechRequest | None = None
        self._playback_id: str | None = None
        self._chunks: tuple[str, ...] = ()
        self._receipt: tuple[str, str, int] | None = None
        self._result_lock = asyncio.Lock()
        self._stops: dict[str, asyncio.Future[bool]] = {}
        self._closed = False

    async def next_event(self) -> dict:
        """Bound the Gateway wait so a dropped connection cannot retain a reader."""
        try:
            return await asyncio.wait_for(self._events.get(), timeout=8)
        except TimeoutError:
            return {}

    async def speech_ready(self, request: SpeechRequest) -> None:
        if self._closed or not await self.driver.playback_is_current(
            request.scope, request.request_id, request.lease_token,
        ):
            return
        if self._closed:
            return
        # Late native members may join after the initial roster snapshot.
        voice = self.voices.assign_voice(request.member_name)
        self._chunks = speech_chunks(request.speech_text)
        self._request = request
        self._playback_id = uuid4().hex
        self._events.put_nowait({
            "kind": "speech", "playback_id": self._playback_id, "speaker": request.member_name,
            "voice": voice.voice_id, "chunk_count": len(self._chunks),
        })

    async def speech_error(self, request: SpeechRequest | None, error: str) -> None:
        self._events.put_nowait({"kind": "error"})

    def _active(self, playback_id: str) -> SpeechRequest:
        if self._closed or self._request is None or self._playback_id != playback_id:
            raise ValueError("Playback is no longer active")
        return self._request

    async def chunk(self, playback_id: str, index: int) -> dict:
        """Resolve trusted TTS inputs for the Gateway after checking the live lease."""
        request = self._active(playback_id)
        if type(index) is not int or not 0 <= index < len(self._chunks):
            raise ValueError("Invalid chunk")
        if not await self.driver.playback_is_current(request.scope, request.request_id, request.lease_token):
            raise ValueError("Stale speech lease")
        self._active(playback_id)
        voice = self.voices.get_voice(request.member_name)
        return {"text": self._chunks[index], "voice": voice.provider_voice_id, "model": voice.model}

    async def result(self, playback_id: str, outcome: str, count: int) -> dict:
        """Advance exactly once after natural completion or explicit playback failure."""
        if type(count) is not int or outcome not in ("completed", "failed"):
            raise ValueError("Invalid playback receipt")
        async with self._result_lock:
            if self._receipt == (playback_id, outcome, count):
                return {"accepted": True}
            request = self._active(playback_id)
            if not self._chunks or not 0 <= count <= len(self._chunks):
                raise ValueError("Invalid progress")
            args = request.scope, request.request_id, request.lease_token
            if outcome == "completed":
                if count != len(self._chunks):
                    raise ValueError("Incomplete playback")
                accepted = await self.driver.complete_playback(*args)
            else:
                accepted = await self.driver.fail_playback(*args, advance=True)
            if not accepted:
                raise ValueError("Stale playback receipt")
            self._receipt = playback_id, outcome, count
            if self._playback_id == playback_id:
                self._request = None
                self._chunks = ()
            return {"accepted": True}

    async def _stop(self, stop_id: str, kind: str) -> None:
        waiter = self._stops.get(stop_id)
        if waiter is None:
            waiter = asyncio.get_running_loop().create_future()
            self._stops[stop_id] = waiter
        self._events.put_nowait({"kind": kind, "stop_id": stop_id, "playback_id": self._playback_id})
        if not await asyncio.wait_for(asyncio.shield(waiter), timeout=10):
            raise RuntimeError("Playback transport disconnected")
        self._stops.pop(stop_id, None)

    def confirm_stop(self, stop_id: str) -> dict:
        """Stop acknowledgements must not wait for the driver lock."""
        waiter = self._stops.get(stop_id)
        if waiter is None:
            raise ValueError("Unknown stop")
        if not waiter.done():
            waiter.set_result(True)
        return {"accepted": True}

    async def interrupt(self, interruption: SpeechInterruption) -> None:
        if self._request is None:
            return
        if (interruption.request_id, interruption.lease_token) != (
            self._request.request_id, self._request.lease_token,
        ):
            raise ValueError("Stale interruption")
        self._chunks = ()
        await self._stop(interruption.interruption_id, "interrupt")
        self._request = None

    async def stop(self) -> None:
        if not self._closed and self._request is not None:
            await self._stop("shutdown", "shutdown")
        self._closed = True
        self._events.put_nowait({"kind": "closed"})

    def abandon_transport(self) -> None:
        """Retire the reader without reporting interrupted audio as completed."""
        self._closed = True
        self._request = None
        self._chunks = ()
        for waiter in self._stops.values():
            if not waiter.done():
                waiter.set_result(False)
        self._events.put_nowait({"kind": "closed"})
