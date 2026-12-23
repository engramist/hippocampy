# Local handoff recovery

Each ordinary local card keeps its handoff ID and plan through failover. Each execution gets a separate attempt, lease and session. The graph retains the original assignee and the board shows the transfer. Use the loopback board's POST /api/handoffs/a2a with the board request header and a JSON-RPC tasks/get request for the handoff ID. Exact handoff and plan IDs also work with compile_card_context. The separate message/send flow is a local text review subset with distinct primary, alternate and acknowledgment tasks.

## Configuration

Configure trusted routes in the daemon's own configuration. Replace the example identities with registered local profiles and pinned sessions. Restart the daemon after editing.

```toml
[handoff.failover."agent:primary"]
to = "agent:alternate"
session = "alternate-session-id"
return_to = "agent:requester"
return_session = "requester-session-id"
```

The return settings are optional. They authorize a communication-only receipt to that exact requester for a verified completed replacement with no other follow-up. Approval applies to the agent pair across the workspace. Do not configure a substitution when a named independent reviewer is mandatory.

## Eligibility

The dispatcher evaluates unnotified local failures regardless of whether the card came from the board, CLI, MCP or a follow-up. Configure routes before submitting work. A target must have an active pinned Claude or Codex session in the same working directory and a 1–30 minute run limit. Use communication-only for supplied evidence. A matching read-only mode requires the same runtime and tool configuration. Missing or incompatible bindings before execution and supported structured access or quota failures can transfer once. The previous process must have ended. The router checks the pinned target again before launch.

The dispatcher leaves uncertain delivery, expired leases, cancellations, session identity mismatches, post-launch write-capable work and unconfigured recipients for human reconciliation. Remote delivery stays bound to its trusted recipient. Managed A2A reviews retain their own explicit route. Do not automatically replay a card merely because its receipt is missing.
