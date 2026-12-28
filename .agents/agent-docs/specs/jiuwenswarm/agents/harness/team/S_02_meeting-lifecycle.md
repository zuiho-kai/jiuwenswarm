---
id: S_02_meeting-lifecycle
title: Team meeting lifecycle and publication scope
type: S
author: unknown
author_email: hienchuphan@gmail.com
updated: 2026-12-22
modules:
  - team-agent
files:
  - jiuwenswarm/extensions/meeting/meeting_manager.py
  - jiuwenswarm/extensions/meeting/participants.py
  - jiuwenswarm/agents/harness/team/team_manager.py
  - jiuwenswarm/agents/swarm/config_specs.py
  - jiuwenswarm/server/worker/execution_host.py
---

# Team meeting lifecycle and publication scope

## Activation and ownership

The Team backend owns the persisted meeting identity, queue, and speaking lease. The host keeps a lifecycle record per session and checks the current Team backend instance before publishing. Request completion alone does not end the meeting.

With `experimental.team_meeting_enabled` set to true, the Runner Team hook subscribes to Team events and queue notifications. At Team creation, `experimental.team_meeting_default_enabled` selects automatic startup. Both switches default to off. Startup needs a matching Team row. Repeated requests from the same owner and startup share activation. A competing owner or startup cannot take over.

## Native members

The Team and code member profiles include `swarm.meeting_participant`. Only native leaders and teammates with the matching active publication session receive the role prompt and tools. Attaching the playback consumer requires in-process members and Team plan mode to be off. Existing permission filtering and the native roster tool survive attachment. A late callback from a revoked policy stops the invocation. Ending publication removes its tools and restores the Leader bootstrap prompt.

## Delivery and teardown

Before attaching playback, the connection must claim the meeting with `request_start`. The host checks the owner and startup IDs under the same lock used to attach the consumer. An omitted startup ID matches only a claim made without one. A delayed attachment from a previous startup cannot activate publication after a reconnect, even when the meeting ID and connection are reused.

The host wakes the grant driver on queue admission and reconciles pending or claimed work after runtime reload. Without playback, pending messages can be published as text. Playback receipts require the current owner, meeting, request, and lease.

End disables new speech, allows the current utterance to finish and drains later messages as text. Release checks the owner and optional startup identity, detaches playback, and clears ownership. A failed cleanup remains retryable. Team teardown unsubscribes listeners and drains the worker before the backend closes. Server shutdown closes the shared manager.
