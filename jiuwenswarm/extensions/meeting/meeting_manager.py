# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Team-owned meeting activation and host media cleanup."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any, Literal

from openjiuwen.agent_teams.meeting import (
    MeetingCoordinator,
    MeetingState,
)
from openjiuwen.agent_teams.schema.events import TeamEvent, TeamTopic

from jiuwenswarm.common.config import get_config
from jiuwenswarm.common.utils import mask_sensitive
from jiuwenswarm.common.voice_matching import MemberVoiceRegistry

from .grant_driver import MeetingGrantDriver, MeetingPlaybackConsumer
from .messages import publish_message
from .participants import MeetingPublicationSession
from .playback import BrowserPlaybackConsumer

if TYPE_CHECKING:
    from openjiuwen.agent_teams.tools.team import TeamBackend

    from jiuwenswarm.agents.harness.team.team_manager import TeamManager

logger = logging.getLogger(__name__)


@dataclass
class _Meeting:
    owner_id: str | None
    phase: Literal["starting", "active", "disabled", "closing", "cleanup_failed"]
    abandoned: bool = False
    backend: TeamBackend | None = None
    coordinator: MeetingCoordinator | None = None
    state: MeetingState | None = None
    task: asyncio.Task | None = None
    initializing: asyncio.Task | None = None
    startup_id: str | None = None
    publication: MeetingPublicationSession | None = None
    driver: MeetingGrantDriver | None = None
    disable_on_cleanup: bool = True
    release_playback: bool = False
    retiring: bool = False
    activation_error: str | None = None
    cleanup_error: str | None = None
    voices: MemberVoiceRegistry | None = None


def _meeting_enabled() -> bool:
    experimental = get_config().get("experimental") or {}
    return (
        isinstance(experimental, dict)
        and experimental.get("team_meeting_enabled") is True
    )


class MeetingManager:
    """One lifecycle record per session; requests never own lifecycle tasks."""

    def __init__(
        self,
        team_manager: TeamManager,
        *,
        enabled: Callable[[], bool] = _meeting_enabled,
        emit: Callable[[dict], Awaitable[bool]] | None = None,
    ) -> None:
        self._team_manager = team_manager
        self._enabled = enabled
        self._emit = emit
        self._sessions: dict[str, _Meeting] = {}
        self._tasks: set[asyncio.Task] = set()
        self._lock = asyncio.Lock()
        self._runtime_listeners: dict[str, tuple[Any, Callable]] = {}
        self._queue_topics: dict[str, tuple[Any, str]] = {}
        self._runtime_lock = asyncio.Lock()
        self._stopped_sessions: set[str] = set()
        self._stopping = False

    def set_emitter(self, emit: Callable[[dict], Awaitable[bool]]) -> None:
        """Bind status delivery after the Team runtime has started."""
        self._emit = emit

    def publication_for_session(self, session_id: str, team_name: str) -> MeetingPublicationSession | None:
        """Resolve only the current native scope; ordinary sessions allocate nothing."""
        meeting = self._sessions.get(session_id)
        if meeting is None or meeting.publication is None:
            return None
        if (
            meeting.phase != "active" or not self._enabled()
            or not self._runtime_matches(session_id, meeting)
            or not meeting.backend.meeting_enabled
        ):
            meeting.publication.close()
            meeting.publication = None
            if meeting.driver is not None:
                self._spawn(self._driver_is_current(session_id, meeting))
            return None
        if meeting.state is None or meeting.state.scope.team_name != team_name:
            return None
        return meeting.publication if not meeting.publication.closed else None

    def _require_publication_locked(self, session_id: str, meeting_id: str) -> _Meeting:
        meeting = self._sessions.get(session_id)
        if (
            meeting is None or meeting.phase != "active" or meeting.state is None
            or meeting.state.scope.meeting_id != meeting_id or not self._enabled()
            or not self._runtime_matches(session_id, meeting)
        ):
            raise ValueError("A matching active meeting is required for publication")
        return meeting

    async def _prepare_publication_locked(
        self, session_id: str, meeting: _Meeting,
    ) -> MeetingPublicationSession:
        driver = meeting.driver
        if driver is None or meeting.coordinator is None:
            raise ValueError("The Team queue consumer has not started")
        team_agent = self._team_manager.get_team_agent(session_id)
        if getattr(getattr(team_agent, "spec", None), "spawn_mode", "inprocess") != "inprocess":
            raise ValueError("Coordinated publication supports native in-process members only")
        if getattr(getattr(team_agent, "spec", None), "enable_team_plan", False):
            raise ValueError("Finish Team plan mode before enabling coordinated publication")
        members = await meeting.backend.db.member.get_team_members(meeting.state.scope.team_name)
        if any(member.role not in {"leader", "teammate"} for member in members):
            raise ValueError("Coordinated publication supports native in-process members only")
        return MeetingPublicationSession(
            meeting.coordinator, driver.wake,
            # Addressed members are meeting state, independent of audio transport.
            on_addressed_members=lambda _names: self._publish_status(session_id),
            on_interrupt=lambda member, token: driver.interrupt(token, leader=member),
        )

    async def open_browser_playback(
        self, session_id: str, owner_id: str, startup_id: str, model: str, default_voice: str,
    ) -> dict:
        """Claim an existing Team and assign compatible voices before exposing its tools."""
        if not owner_id or not startup_id or not model:
            raise ValueError("Incomplete playback configuration")
        await self.request_start(session_id, owner_id, startup_id)
        try:
            state = await self.start(session_id)
            meeting_id = state.scope.meeting_id
            async with self._lock:
                meeting = self._require_publication_locked(session_id, meeting_id)
                if (meeting.owner_id, meeting.startup_id) != (owner_id, startup_id) or meeting.driver is None:
                    raise ValueError("Playback startup has expired")
                driver = meeting.driver
                voices = meeting.voices
            leader = state.leader_member_name
            if voices is None or voices.model != model or (
                default_voice and voices.get_voice(leader).provider_voice_id != default_voice
            ):
                voices = await asyncio.to_thread(MemberVoiceRegistry, session_id, state.scope.team_name, model)
                voices.assign_voice(leader, preference=default_voice or None)
            members = await meeting.backend.db.member.get_team_members(state.scope.team_name)
            voices.assign_roster((member.member_name for member in members), leader_id=leader)
            consumer = BrowserPlaybackConsumer(driver, voices)
            await self.enable_grant_driver(
                session_id, meeting_id, consumer=consumer, owner_id=owner_id, startup_id=startup_id,
            )
            return {"meeting_id": meeting_id}
        except BaseException:
            await self.release(session_id, owner_id, startup_id)
            raise

    async def browser_playback(
        self, session_id: str, owner_id: str, startup_id: str, meeting_id: str,
    ) -> BrowserPlaybackConsumer:
        """Resolve the owning route, including stop receipts during Team teardown."""
        async with self._lock:
            meeting = self._sessions.get(session_id)
            if (
                not owner_id or not startup_id or meeting is None or meeting.driver is None
                or (meeting.owner_id, meeting.startup_id) != (owner_id, startup_id)
                or meeting.driver.coordinator.scope.meeting_id != meeting_id
                or not isinstance(meeting.driver.consumer, BrowserPlaybackConsumer)
            ):
                raise ValueError("Unknown browser playback")
            return meeting.driver.consumer

    async def enable_grant_driver(
        self, session_id: str, meeting_id: str, *, consumer: MeetingPlaybackConsumer,
        owner_id: str, startup_id: str | None = None,
    ) -> MeetingGrantDriver:
        """Attach playback only for the connection and startup that claimed the meeting."""

        async with self._lock:
            meeting = self._require_publication_locked(session_id, meeting_id)
            # A reconnect can reuse both the persisted meeting ID and the connection.
            if not owner_id or meeting.owner_id != owner_id or meeting.startup_id != startup_id:
                raise ValueError("Playback requires the current meeting owner and startup")
            if not await self._refresh_enabled_locked(meeting):
                raise ValueError("Team meeting is no longer enabled")
            driver = meeting.driver
            if driver is None:
                raise ValueError("The Team queue consumer has not started")
            if driver.consumer is not None and driver.consumer is not consumer:
                raise ValueError("Meeting grant driver already has a consumer")
            if meeting.state.interruption_id:
                raise ValueError("Resolve the retained interruption before attaching playback")
            publication = meeting.publication
            if publication is None or publication.closed:
                publication = await self._prepare_publication_locked(session_id, meeting)
            if isinstance(consumer, BrowserPlaybackConsumer) and consumer.driver is not driver:
                raise ValueError("Playback runtime has changed")
            await driver.attach_consumer(consumer)
            if isinstance(consumer, BrowserPlaybackConsumer):
                meeting.voices = consumer.voices
            meeting.publication = publication
            return driver

    async def _refresh_enabled_locked(self, meeting: _Meeting) -> bool:
        """Reconcile SDK-owned lifecycle at playback boundaries, without polling."""
        if meeting.coordinator is None:
            return False
        state = await meeting.coordinator.get_state()
        if state is None or state.closed:
            return False
        meeting.state = state
        if meeting.driver is not None:
            meeting.driver.set_audio_enabled(state.enabled and self._enabled())
        if not state.enabled and meeting.publication is not None:
            meeting.publication.close()
        return state.enabled

    async def _driver_is_current(self, session_id: str, meeting: _Meeting) -> bool:
        async with self._lock:
            if self._sessions.get(session_id) is not meeting or meeting.retiring or meeting.phase == "starting":
                return False
            if not self._runtime_matches(session_id, meeting):
                return False
            state = await meeting.coordinator.get_state()
            if state is None or state.closed:
                return False
            meeting.state = state
            meeting.driver.set_audio_enabled(state.enabled and self._enabled() and meeting.phase == "active")
            if not state.enabled and meeting.publication is not None:
                meeting.publication.close()
            return True

    async def _owned_driver(self, session_id: str, meeting_id: str, owner_id: str) -> MeetingGrantDriver | None:
        async with self._lock:
            meeting = self._sessions.get(session_id)
            if (
                not owner_id or meeting is None or meeting.state is None
                or meeting.phase not in {"active", "disabled", "closing"}
                or not self._runtime_matches(session_id, meeting)
                or meeting.state.scope.meeting_id != meeting_id or meeting.owner_id != owner_id
            ):
                return None
            return meeting.driver

    async def complete_playback(
        self, session_id: str, meeting_id: str, request_id: str, lease_token: str, *, owner_id: str,
    ) -> bool:
        driver = await self._owned_driver(session_id, meeting_id, owner_id)
        return await driver.complete_playback(driver.coordinator.scope, request_id, lease_token) if driver else False

    async def fail_playback(
        self, session_id: str, meeting_id: str, request_id: str, lease_token: str, *, owner_id: str,
    ) -> bool:
        driver = await self._owned_driver(session_id, meeting_id, owner_id)
        return await driver.fail_playback(driver.coordinator.scope, request_id, lease_token) if driver else False

    async def retry_publication(
        self, session_id: str, meeting_id: str, request_id: str, lease_token: str, *, owner_id: str,
    ) -> bool:
        driver = await self._owned_driver(session_id, meeting_id, owner_id)
        return await driver.retry_publication(driver.coordinator.scope, request_id, lease_token) if driver else False

    def _spawn(self, coroutine) -> asyncio.Task:
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            logger.error(
                "Meeting lifecycle failed: %s",
                error,
                exc_info=(type(error), error, error.__traceback__),
            )

    def _team_backend(self, session_id: str):
        team_name = self._team_manager.get_active_team_name(session_id)
        backend = getattr(
            self._team_manager.get_team_agent(session_id), "team_backend", None
        )
        if (
            session_id in self._stopped_sessions
            or backend is None
            or (team_name is not None and backend.team_name != team_name)
            or backend.group_session_id != session_id
        ):
            raise RuntimeError(
                "An existing Team runtime is required to start a meeting"
            )
        # Request-round markers can be cleared while the retained Team still
        # owns its meeting, queued messages, and browser playback.
        return backend.team_name, backend

    def _runtime_matches(self, session_id: str, meeting: _Meeting) -> bool:
        try:
            _, backend = self._team_backend(session_id)
        except RuntimeError:
            return False
        return backend is meeting.backend

    async def team_runtime_ready(self, session_id: str) -> None:
        """Subscribe before agent startup; runtime readiness does not imply a Team row."""
        if not self._stopping:
            self._stopped_sessions.discard(session_id)
            await self.attach_team_runtime(session_id)
            await self._publish_status(session_id)

    async def _team_created(self, session_id: str) -> None:
        """Apply the global default only at successful Team creation."""
        experimental = get_config().get("experimental") or {}
        try:
            if self._enabled() and experimental.get("team_meeting_default_enabled") is True:
                await self.start(session_id)
            else:
                await self.attach_team_runtime(session_id)
        except Exception:
            logger.exception("New Team meeting activation failed: session_id=%s", session_id)
        finally:
            await self._publish_status(session_id)

    async def _publish_status(self, session_id: str) -> None:
        if self._emit is None:
            return
        try:
            await self._emit({
                "request_id": "", "channel_id": "web", "session_id": session_id,
                "payload": {"event_type": "meeting.state", "session_id": session_id,
                            **await self.lifecycle_status(session_id)},
            })
        except Exception:
            logger.exception("Meeting state notification failed: session_id=%s", session_id)

    async def _refresh_runtime(self, session_id: str) -> None:
        await self.attach_team_runtime(session_id)
        await self._publish_status(session_id)

    async def attach_team_runtime(self, session_id: str, *, wake: bool = False) -> None:
        """Bind one listener and recover queued work for the current backend."""
        async with self._runtime_lock:
            if self._stopping or session_id in self._stopped_sessions:
                return
            try:
                _, backend = self._team_backend(session_id)
            except RuntimeError:
                return
            agent = self._team_manager.get_team_agent(session_id)
            listener = self._runtime_listeners.get(session_id)
            replacing = listener is not None and listener[0] is not agent
            if listener is None or replacing:
                if listener is not None:
                    listener[0].remove_event_listener(listener[1])

                async def on_event(event) -> None:
                    if self._stopping or self._team_manager.get_team_agent(session_id) is not agent:
                        return
                    if event.payload.get("team_name") != backend.team_name:
                        return
                    if event.event_type == TeamEvent.CREATED:
                        self._spawn(self._team_created(session_id))
                    elif event.event_type == TeamEvent.MEETING_QUEUE_CHANGED:
                        current = self._sessions.get(session_id)
                        if current is not None and current.driver is not None and current.driver.started:
                            current.driver.wake()
                        else:
                            self._spawn(self.attach_team_runtime(session_id, wake=True))
                    elif event.event_type == TeamEvent.MEETING_STATE_CHANGED:
                        self._spawn(self._refresh_runtime(session_id))

                agent.add_event_listener(on_event)
                self._runtime_listeners[session_id] = (agent, on_event)
            # Listen before the queue exists, so its first admission can create
            # and wake the worker without a browser or a global runtime scan.
            queue_topic = TeamTopic.MEETING_QUEUE.build(session_id, backend.team_name)
            topic = self._queue_topics.get(session_id)
            if replacing or topic != (backend.messager, queue_topic):
                if topic is not None:
                    await topic[0].unsubscribe(topic[1])
                await backend.messager.subscribe(queue_topic, self._runtime_listeners[session_id][1])
                self._queue_topics[session_id] = (backend.messager, queue_topic)
            coordinator = await backend.get_meeting()
            state = await coordinator.get_state() if coordinator is not None else None
            old = self._sessions.get(session_id)
            if old is not None and old.phase == "starting":
                # Startup attaches the worker once activation is committed.
                return
            if old is not None and old.coordinator is not None and (
                old.backend is not backend or state is None or state.closed or old.coordinator.scope != state.scope
            ):
                if old.publication is not None:
                    old.publication.close()
                if old.driver is not None:
                    await old.driver.aclose()
                async with self._lock:
                    if self._sessions.get(session_id) is old:
                        self._sessions.pop(session_id)
                # Closing the old driver may release its lease in the same database.
                # Recover only the owner that remains after teardown.
                if coordinator is not None:
                    state = await coordinator.get_state()
            if state is None or state.closed:
                return
            async with self._lock:
                meeting = self._sessions.get(session_id)
                if meeting is None:
                    meeting = _Meeting(None, "active" if state.enabled else "disabled")
                    meeting.backend, meeting.coordinator, meeting.state = backend, coordinator, state
                    self._sessions[session_id] = meeting
                if meeting.backend is not backend or meeting.coordinator is None:
                    return
                meeting.state = state
                if meeting.driver is None:
                    conversation = (
                        await backend.group_conversation() if backend.conversation_mode == "group_chat" else None
                    )
                    meeting.driver = MeetingGrantDriver(
                        coordinator, is_current=lambda: self._driver_is_current(session_id, meeting),
                        publish_granted=partial(publish_message, coordinator, backend.message_manager, conversation),
                    )
                    if state.owner_request_id:
                        request = await coordinator.get_speaker()
                        if request is not None:
                            meeting.driver.recover_publication(request)
                            wake = True
                if not meeting.driver.started and not state.owner_request_id:
                    # Start on actual queued work, not an empty enable/disable
                    # notification. This also recovers backlog on runtime reload.
                    wake = wake or bool(await coordinator.list_pending())
                meeting.driver.set_audio_enabled(state.enabled and self._enabled() and meeting.phase == "active")
                if state.enabled and meeting.phase == "disabled":
                    meeting.phase = "active"
                    meeting.disable_on_cleanup = True
                    meeting.release_playback = False
                    meeting.driver.set_audio_enabled(self._enabled())
                consumer = meeting.driver.consumer
                if state.enabled and meeting.phase == "active" and consumer is not None and meeting.publication is None:
                    meeting.publication = await self._prepare_publication_locked(session_id, meeting)
                if not state.enabled and meeting.phase == "active":
                    meeting.disable_on_cleanup = False
                    self._begin_close_locked(session_id, meeting)
                if wake:
                    meeting.driver.wake()

    async def stop_team_runtime(self, session_id: str) -> None:
        """Stop and await the queue worker before its Team backend is torn down."""
        if session_id not in self._sessions and session_id not in self._runtime_listeners:
            return
        self._stopped_sessions.add(session_id)
        async with self._runtime_lock:
            listener = self._runtime_listeners.pop(session_id, None)
            if listener is not None:
                listener[0].remove_event_listener(listener[1])
            topic = self._queue_topics.pop(session_id, None)
            if topic is not None:
                await topic[0].unsubscribe(topic[1])
            async with self._lock:
                meeting = self._sessions.get(session_id)
                if meeting is None:
                    return
                if meeting.publication is not None:
                    meeting.publication.close()
                meeting.retiring = True
                pending = [
                    task for task in (meeting.initializing, meeting.task) if task is not None and not task.done()
                ]
                for task in pending:
                    task.cancel()
                driver = meeting.driver
                if driver is not None:
                    driver.close()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            if driver is not None:
                await driver.aclose()
            async with self._lock:
                if self._sessions.get(session_id) is meeting:
                    self._sessions.pop(session_id)

    def _request_locked(
        self, session_id: str, owner_id: str | None, startup_id: str | None = None
    ) -> _Meeting:
        if not session_id or not session_id.strip():
            raise ValueError("Meeting session ID must be non-empty")
        if self._stopping or not self._enabled():
            raise RuntimeError("Team meetings are disabled or shutting down")
        meeting = self._sessions.get(session_id)
        if meeting is not None:
            if meeting.phase == "cleanup_failed":
                self._begin_close_locked(session_id, meeting)
                raise RuntimeError(
                    "Meeting cleanup is being retried; retry after it ends"
                )
            if meeting.phase == "closing":
                raise RuntimeError("Meeting is closing; retry after it ends")
            if owner_id is not None and meeting.owner_id not in (None, owner_id):
                raise RuntimeError("Another connection owns this meeting")
            if startup_id is not None and meeting.startup_id not in (None, startup_id):
                raise RuntimeError("Another startup already owns this meeting")
            if meeting.phase == "disabled":
                meeting.activation_error = None
                meeting.phase = "starting"
                meeting.abandoned = False
                meeting.disable_on_cleanup = True
                meeting.release_playback = False
                meeting.task = self._spawn(self._run_start(session_id, meeting))
            if meeting.phase == "active" and not self._runtime_matches(
                session_id, meeting
            ):
                self._begin_close_locked(session_id, meeting)
                raise RuntimeError("The meeting belongs to a different Team runtime")
            if owner_id is not None:
                meeting.owner_id = owner_id
            if startup_id is not None:
                meeting.startup_id = startup_id
            return meeting
        meeting = _Meeting(owner_id, "starting")
        meeting.startup_id = startup_id
        self._sessions[session_id] = meeting
        meeting.task = self._spawn(self._run_start(session_id, meeting))
        return meeting

    async def start(self, session_id: str) -> MeetingState:
        """Wait for startup on an existing Team without owning its task."""
        async with self._lock:
            if not session_id or not session_id.strip():
                raise ValueError("Meeting session ID must be non-empty")
            if not self._enabled():
                raise RuntimeError("Team meetings are disabled")
            _, backend = self._team_backend(session_id)
            await backend.db.initialize()
            if await backend.get_team_info() is None:
                raise RuntimeError("Team has not been created")
            meeting = self._request_locked(session_id, None)
            if meeting.phase == "active":
                if meeting.state is None:
                    raise RuntimeError("Missing active meeting state")
                return meeting.state
            task = meeting.task
        if task is None:
            raise RuntimeError("Missing meeting startup task")
        state = await asyncio.shield(task)
        if state is None:
            raise RuntimeError("Meeting startup was abandoned")
        return state

    async def request_start(
        self, session_id: str, owner_id: str, startup_id: str | None = None
    ) -> MeetingState | None:
        """Enable an existing Team; pre-creation selection belongs to global settings."""
        try:
            if not owner_id:
                raise ValueError("Meeting owner is required")
            async with self._lock:
                _, backend = self._team_backend(session_id)
                await backend.db.initialize()
                if await backend.get_team_info() is None:
                    raise RuntimeError("Team has not been created")
                meeting = self._request_locked(session_id, owner_id, startup_id)
                return meeting.state if meeting.phase == "active" else None
        except Exception:
            logger.exception("Meeting start rejected: session_id=%s startup_id=%s", session_id, startup_id)
            raise

    async def _initialize(self, session_id: str, meeting: _Meeting) -> MeetingState:
        _, backend = self._team_backend(session_id)
        meeting.backend = backend
        meeting.coordinator = await backend.enable_meeting()
        state = await meeting.coordinator.get_state()
        if state is None or not state.enabled:
            raise RuntimeError("Team meeting did not become active")
        return state

    async def _run_start(
        self, session_id: str, meeting: _Meeting
    ) -> MeetingState | None:
        activated = False
        stage = "initialize"
        try:
            async with self._lock:
                if meeting.abandoned or not self._enabled():
                    return None
                meeting.phase = "starting"
                meeting.initializing = self._spawn(
                    self._initialize(session_id, meeting)
                )
            await self._publish_status(session_id)
            state = await meeting.initializing
            async with self._lock:
                if (
                    self._sessions.get(session_id) is meeting
                    and not meeting.abandoned
                    and self._enabled()
                    and self._runtime_matches(session_id, meeting)
                ):
                    meeting.state = state
                    meeting.phase = "active"
                    activated = True
            if activated:
                stage = "attach_runtime"
                await self.attach_team_runtime(session_id)
                return state
            return None
        except TimeoutError:
            activated = False
            meeting.activation_error = "Meeting activation timed out"
            logger.exception("Meeting activation timed out: session_id=%s startup_id=%s stage=%s",
                             session_id, meeting.startup_id, stage)
            return None
        except asyncio.CancelledError:
            if not meeting.abandoned:
                raise
            return None
        except Exception as exc:
            activated = False
            meeting.activation_error = mask_sensitive(str(exc).strip() or type(exc).__name__)
            logger.exception("Meeting activation failed: session_id=%s startup_id=%s stage=%s error=%s",
                             session_id, meeting.startup_id, stage, meeting.activation_error)
            return None
        finally:
            if not activated and not meeting.retiring:
                # Cancellation is cooperative. Keep the session reserved while a
                # dependency unwinds, even if it suppresses cancellation briefly.
                initializing = meeting.initializing
                if initializing is not None and not initializing.done():
                    async with self._lock:
                        self._release_locked(session_id, meeting)
                    await asyncio.shield(
                        asyncio.gather(initializing, return_exceptions=True)
                    )
                meeting.initializing = None
                async with self._lock:
                    task = self._begin_close_locked(session_id, meeting)
                if task is not None:
                    await asyncio.shield(task)
            else:
                meeting.initializing = None
            await self._publish_status(session_id)

    def _begin_close_locked(
        self, session_id: str, meeting: _Meeting
    ) -> asyncio.Task | None:
        if self._sessions.get(session_id) is not meeting:
            return None
        meeting.phase = "closing"
        if meeting.publication is not None:
            meeting.publication.close()
        if meeting.driver is not None:
            meeting.driver.set_audio_enabled(False)
        if meeting.backend is None:
            if meeting.activation_error:
                meeting.phase = "disabled"
            else:
                self._sessions.pop(session_id)
            return None
        meeting.task = self._spawn(self._close(session_id, meeting))
        return meeting.task

    async def _close(self, session_id: str, meeting: _Meeting) -> None:
        stage = "resolve_meeting"
        try:
            # Enable may persist a row before its state-change notification fails.
            coordinator = meeting.coordinator or await meeting.backend.get_meeting()
            if coordinator is not None and meeting.disable_on_cleanup:
                stage = "disable_meeting"
                disabled = await meeting.backend.disable_meeting(meeting_id=coordinator.scope.meeting_id)
                if not disabled:
                    state = await coordinator.get_state()
                    if state is not None and state.enabled:
                        raise RuntimeError("Team meeting disable did not finish; retry cleanup")
            while True:
                if meeting.release_playback and meeting.driver is not None:
                    stage = "detach_playback"
                    await meeting.driver.detach_consumer()
                state = await coordinator.get_state() if coordinator is not None else None
                async with self._lock:
                    if self._sessions.get(session_id) is not meeting:
                        return
                    # A disconnect can upgrade an End already in progress.
                    # Recheck after taking the lock instead of spawning another
                    # detach or clearing ownership before media is retired.
                    if meeting.release_playback and meeting.driver is not None and meeting.driver.consumer is not None:
                        continue
                    meeting.phase = "disabled"
                    meeting.cleanup_error = None
                    if state is not None:
                        meeting.state = state
                    if meeting.release_playback:
                        meeting.owner_id = None
                        meeting.startup_id = None
                    meeting.publication = None
                    break
        except BaseException as exc:
            async with self._lock:
                meeting.phase = "cleanup_failed"
                meeting.cleanup_error = mask_sensitive(str(exc).strip() or type(exc).__name__)
            logger.exception(
                "Meeting cleanup failed: session_id=%s startup_id=%s meeting_id=%s stage=%s error=%s",
                session_id, meeting.startup_id,
                meeting.state.scope.meeting_id if meeting.state is not None else None,
                stage, meeting.cleanup_error,
            )
            await self._publish_status(session_id)
            raise
        await self._publish_status(session_id)

    def _release_locked(
        self, session_id: str, meeting: _Meeting
    ) -> asyncio.Task | None:
        meeting.activation_error = None
        meeting.release_playback = True
        if meeting.phase == "starting":
            meeting.abandoned = True
            meeting.phase = "closing"
            if meeting.initializing is not None:
                meeting.initializing.cancel()
            return meeting.task
        if meeting.phase == "closing":
            return meeting.task
        return self._begin_close_locked(session_id, meeting)

    async def release(
        self, session_id: str, owner_id: str, startup_id: str | None = None,
        *, transport_closed: bool = False,
    ) -> bool:
        """Connection/page teardown: stop media and disable the Team meeting."""
        if not owner_id:
            return False
        async with self._lock:
            meeting = self._sessions.get(session_id)
            if meeting is None:
                return True
            if meeting.owner_id is None and (meeting.driver is None or meeting.driver.consumer is None):
                return True
            if meeting.owner_id != owner_id:
                logger.warning("Meeting release rejected: session_id=%s startup_id=%s phase=%s reason=owner_mismatch",
                               session_id, startup_id, meeting.phase)
                return False
            if startup_id is not None and meeting.startup_id != startup_id:
                logger.warning("Meeting release rejected: session_id=%s startup_id=%s phase=%s reason=startup_mismatch",
                               session_id, startup_id, meeting.phase)
                return False
            if transport_closed and meeting.driver is not None:
                consumer = meeting.driver.consumer
                if isinstance(consumer, BrowserPlaybackConsumer):
                    if not startup_id:
                        raise ValueError("Startup identity required for browser teardown")
                    meeting.driver.abandon_transport(consumer)
            task = self._release_locked(session_id, meeting)
        if task is not None:
            await asyncio.shield(task)
        return True

    async def end(
        self, session_id: str, meeting_id: str, owner_id: str | None = None
    ) -> bool:
        """Disable a matching meeting; re-enabling reuses its persisted identity."""
        async with self._lock:
            meeting = self._sessions.get(session_id)
            if (
                meeting is None
                or meeting.state is None
                or meeting.phase not in ("active", "disabled", "closing", "cleanup_failed")
                or meeting.state.scope.meeting_id != meeting_id
                or (owner_id is not None and meeting.owner_id not in (None, owner_id))
            ):
                return False
            task = (
                meeting.task
                if meeting.phase == "closing"
                else self._begin_close_locked(session_id, meeting)
            )
        if task is not None:
            await asyncio.shield(task)
        # A stopped Team has no chat stream left to correct a stale busy flag.
        # Reconcile only this ended meeting; an active/resuming Team owns its
        # own processing status and must not be marked idle here.
        if (
            not self._team_manager.is_runtime_active(session_id)
            and not self._team_manager.is_runtime_pending(session_id)
            and self._emit is not None
        ):
            await self._emit({
                "request_id": "",
                "channel_id": "web",
                "session_id": session_id,
                "payload": {
                    "event_type": "chat.processing_status",
                    "session_id": session_id,
                    "is_processing": False,
                    "is_complete": True,
                },
                "is_complete": False,
            })
        return True

    async def lifecycle_status(
        self, session_id: str, startup_id: str | None = None
    ) -> dict[str, Any]:
        status = await self._lifecycle_status(session_id, startup_id)
        try:
            _, backend = self._team_backend(session_id)
        except RuntimeError:
            return {**status, "team_exists": False, "enabled": False, "addressed_members": []}
        await backend.db.initialize()
        exists = await backend.get_team_info() is not None
        coordinator = await backend.get_meeting() if exists else None
        state = await coordinator.get_state() if coordinator is not None else None
        return {**status, "team_exists": exists,
                **({"meeting_id": state.scope.meeting_id} if state is not None else {}),
                "addressed_members": list(state.addressed_members) if state is not None and not state.closed else [],
                "enabled": state is not None and state.enabled and not state.closed}

    async def _lifecycle_status(
        self, session_id: str, startup_id: str | None = None
    ) -> dict[str, str]:
        async with self._lock:
            meeting = self._sessions.get(session_id)
            if meeting is None or (
                startup_id is not None and meeting.startup_id != startup_id
            ):
                return {"state": "idle"}
            if meeting.phase == "active" and (
                not self._enabled() or not self._runtime_matches(session_id, meeting)
            ):
                self._release_locked(session_id, meeting)
            if meeting.phase != "active":
                if meeting.phase == "cleanup_failed":
                    return {
                        "state": "cleanup_failed",
                        **({"error": meeting.cleanup_error} if meeting.cleanup_error else {}),
                        **({"activation_error": meeting.activation_error} if meeting.activation_error else {}),
                    }
                if meeting.activation_error:
                    return {"state": "failed", "error": meeting.activation_error}
                return {
                    "state": "idle" if meeting.phase == "disabled" else meeting.phase
                }
            coordinator = meeting.coordinator
        if coordinator is None:
            return {"state": "idle"}
        state = await coordinator.get_state()
        async with self._lock:
            if self._sessions.get(session_id) is not meeting:
                return {"state": "idle"}
            if meeting.phase != "active":
                return {"state": meeting.phase}
            if state is None or not state.enabled:
                meeting.disable_on_cleanup = False
                if meeting.publication is not None:
                    meeting.publication.close()
                if meeting.driver is not None:
                    self._begin_close_locked(session_id, meeting)
                    return {"state": "closing"}
                meeting.phase = "disabled"
                return {"state": "idle"}
            meeting.state = state
            return {
                "state": "active",
                "session_id": session_id,
                "team_name": state.scope.team_name,
                "meeting_id": state.scope.meeting_id,
                "conversation_mode": getattr(meeting.backend, "conversation_mode", "team"),
            }

    async def status(self, session_id: str) -> MeetingState | None:
        async with self._lock:
            meeting = self._sessions.get(session_id)
            coordinator = (
                meeting.coordinator
                if meeting is not None and meeting.phase == "active"
                else None
            )
        return await coordinator.get_state() if coordinator is not None else None

    async def aclose(self) -> None:
        """Drain lifecycle work before the Team databases are shut down."""
        self._stopping = True
        for session_id in list(set(self._sessions) | set(self._runtime_listeners)):
            await self.stop_team_runtime(session_id)
        tasks = tuple(self._tasks)
        if tasks:
            await asyncio.shield(asyncio.gather(*tasks, return_exceptions=True))
        if self._sessions:
            raise RuntimeError(
                "Meeting cleanup failed during shutdown; retry before closing Team databases"
            )


_server_manager: MeetingManager | None = None


def get_active_publication(session_id: str, team_name: str) -> MeetingPublicationSession | None:
    return (
        _server_manager.publication_for_session(session_id, team_name)
        if _server_manager is not None else None
    )


def get_server_meeting_manager(
    team_manager: TeamManager | None = None, *, emit: Callable[[dict], Awaitable[bool]] | None = None,
) -> MeetingManager:
    global _server_manager
    if _server_manager is None:
        if team_manager is None:
            raise RuntimeError("Meeting service requires the owning Team manager")
        _server_manager = MeetingManager(team_manager, emit=emit)
    elif emit is not None:
        _server_manager.set_emitter(emit)
    return _server_manager


async def team_runtime_ready(team_manager: TeamManager, session_id: str) -> None:
    """Keep ordinary Team startup free of meeting subscriptions when disabled."""
    if _meeting_enabled():
        await get_server_meeting_manager(team_manager).team_runtime_ready(session_id)


async def stop_meeting_runtime(session_id: str) -> None:
    """Teardown an existing runtime without creating the global service."""
    if _server_manager is not None:
        await _server_manager.stop_team_runtime(session_id)


async def close_server_meeting_manager() -> None:
    global _server_manager
    if _server_manager is not None:
        await _server_manager.aclose()
        _server_manager = None
