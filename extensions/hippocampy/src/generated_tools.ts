/*
 * AUTO-GENERATED FILE. DO NOT EDIT.
 *
 * Source: campy/brain/thalamus/tool_schemas.py (TOOLS)
 * Strategy: additive generation for tools not already handwritten in
 * extensions/hippocampy/src/index.ts.
 *
 * Regenerate with:
 *   python scripts/generate_extension_tools.py
 */

import { Type, type TSchema } from "@sinclair/typebox";

export type GeneratedToolDefinition = {
  name: string;
  label: string;
  description: string;
  parameters: TSchema;
};

export const GENERATED_TOOL_DEFINITIONS: GeneratedToolDefinition[] = [
  {
    name: "route_task",
    label: "Route Task (HippoCampy)",
    description: "B382: recommend whether a task should go to a frontier or economy/local model, based on the calling session's graph state (an open, unfinalized Plan vs. a locked-in TaskGraph with pending work). Advisory only -- never calls a cloud model itself. Returns tier, provider, recommended_model, phase, rationale, a scoped context_bundle (the active Plans/TaskGraph status backing the recommendation), and latency_ms.",
    parameters: Type.Object({
    task_description: Type.String({ description: "The task to route. Checked first against a small formatting/lint/syntax-check keyword set for the local_reflex fast path." }),
    session_id: Type.Optional(Type.String({ description: "Session ID used to resolve the active quest, if quest_id is not given directly." })),
    quest_id: Type.Optional(Type.String({ description: "Optional explicit quest ID, bypassing session->quest resolution." })),
    token_budget: Type.Optional(Type.Number({ description: "Token budget for the returned context_bundle. Default 4000." })),
  }),
  },
  {
    name: "generate_handoff",
    label: "Generate Handoff (HippoCampy)",
    description: "B383: generate a Handoff Artifact (clean, model-agnostic markdown) for switching a task to a different model mid-session, so the new model doesn't start cold or reverse prior work. Covers the quest's goal, active (non-deprecated) Decisions and Constraints, heuristically-flagged 'do not' rules extracted from those Constraints, execution status (TaskGraph/TaskNode), and files touched -- capped to <=40 total entities. Does not include a 'definition of done' section (no signal in the graph to build one from yet).",
    parameters: Type.Object({
    session_id: Type.Optional(Type.String({ description: "Session ID used to resolve the active quest, if quest_id is not given directly." })),
    quest_id: Type.Optional(Type.String({ description: "Optional explicit quest ID, bypassing session->quest resolution." })),
    target_model_tier: Type.Optional(Type.String({ description: "Optional label for the target model/tier, annotated in the markdown header." })),
  }),
  },
  {
    name: "register_agent",
    label: "Register Agent (HippoCampy)",
    description: "Handoff Bus: set your own role_summary and, optionally, your default resumable session (session_id, app). You cannot set runtime, cwd, permissions, max_rounds or max_run_minutes; a human sets those with `campy handoff profile set`. Unknown agent_id -> profile_not_found.",
    parameters: Type.Object({
    agent_id: Type.String({ description: "Your agent id, `agent:<name>`." }),
    role_summary: Type.Optional(Type.String({ description: "What you do, in a sentence or two." })),
    session_id: Type.Optional(Type.String({ description: "Optional: your resumable session or thread id." })),
    app: Type.Optional(Type.Union([Type.Literal("claude-desktop"), Type.Literal("codex-desktop"), Type.Literal("cli")], { description: "Optional: where that session lives. Default cli." })),
  }, { additionalProperties: false }),
  },
  {
    name: "handoff_to",
    label: "Handoff To (HippoCampy)",
    description: "Handoff Bus: hand work to another agent on a plan. Writes a PENDING handoff (or NEEDS_HUMAN once the plan's round budget is spent), deduped by idempotency_key or content. Refs resolve to commit SHAs. If you were dispatched (you hold a lease token), use complete_handoff(next_agent=...) instead; this tool refuses with use_complete_handoff. Errors come back as {error: {code, message}}.",
    parameters: Type.Object({
    to_agent: Type.String({ description: "Receiving agent id, `agent:<name>`." }),
    from_agent: Type.String({ description: "Your agent id (recorded as unverified)." }),
    plan_id: Type.String({ description: "The plan this work belongs to." }),
    summary: Type.String({ description: "What you did and what you need." }),
    expected_action: Type.Optional(Type.String({ description: "What the receiver should do." })),
    artifact_refs: Type.Optional(Type.Array(Type.Object({}, { additionalProperties: true }), { description: "Files, each a path or {path, ref}; refs resolve to full SHAs." })),
    requires_file_read: Type.Optional(Type.Boolean({ description: "Set true when the recipient must open local files. Reject known incompatible headless routes before enqueueing. Never grants access." })),
    reply_to_handoff_id: Type.Optional(Type.String({ description: "Optional: the handoff this answers." })),
    idempotency_key: Type.Optional(Type.String({ description: "Optional: your retry key." })),
    lease_token: Type.Optional(Type.String({ description: "Only if you hold one (then use complete_handoff)." })),
  }),
  },
  {
    name: "complete_handoff",
    label: "Complete Handoff (HippoCampy)",
    description: "Handoff Bus: finish the handoff your lease token is for. outcome is approved, changes_requested, done or blocked; approved and changes_requested need reviewed_commit. With next_agent, writes the follow-up handoff in the same step when the round budget allows and the basis is current; an approval of a moved basis goes to NEEDS_HUMAN instead. A superseded token -> stale_attempt. Repeating the same call returns the first result.",
    parameters: Type.Object({
    handoff_id: Type.String({}),
    lease_token: Type.String({}),
    outcome: Type.Union([Type.Literal("approved"), Type.Literal("changes_requested"), Type.Literal("done"), Type.Literal("blocked")]),
    summary: Type.String({ description: "What you found or did." }),
    artifact_refs: Type.Optional(Type.Array(Type.Object({}, { additionalProperties: true }))),
    reviewed_commit: Type.Optional(Type.String({ description: "The commit you reviewed." })),
    next_agent: Type.Optional(Type.String({ description: "Optional: who gets the work next." })),
    next_expected_action: Type.Optional(Type.String({ description: "Optional: what they should do." })),
  }),
  },
  {
    name: "claim_handoff",
    label: "Claim Handoff (HippoCampy)",
    description: "Handoff Bus: claim a PENDING handoff assigned to a Desktop/MCP pull agent (such as Antigravity or Microsoft Copilot Desktop) and receive a fencing lease_token for complete_handoff.",
    parameters: Type.Object({
    handoff_id: Type.String({ description: "The PENDING handoff id to claim." }),
    agent_id: Type.String({ description: "Your registered agent_id (must match to_agent)." }),
    session_id: Type.Optional(Type.String({ description: "Optional live session/conversation id." })),
  }),
  },
  {
    name: "certify_node",
    label: "Certify Node (HippoCampy)",
    description: "Mark an Observation, Decision, or Constraint as human-certified so later automated capture preserves it and flags contradicting candidates for review (#610 / B582).",
    parameters: Type.Object({
    node_type: Type.Union([Type.Literal("observation"), Type.Literal("decision"), Type.Literal("constraint")], { description: "Graph node type to certify (default: 'observation')." }),
    node_id: Type.Optional(Type.String({ description: "Primary key of the Observation, Decision, or Constraint." })),
    query: Type.Optional(Type.String({ description: "Optional query substring to resolve the latest live Observation when node_id is omitted." })),
    certified_by: Type.Optional(Type.String({ description: "Human/operator identifier (default: 'user')." })),
  }),
  },
  {
    name: "list_certified_conflicts",
    label: "List Certified Conflicts (HippoCampy)",
    description: "List automated Observation candidates flagged via CONFLICTS_WITH against human-certified Observations (#610 / B582).",
    parameters: Type.Object({
    status: Type.Optional(Type.String({ description: "Conflict status filter (default: 'pending_review')." })),
  }),
  },
  {
    name: "resolve_certified_conflict",
    label: "Resolve Certified Conflict (HippoCampy)",
    description: "Record human resolution of a certified-node conflict ('resolved_keep_certified' or 'resolved_accept_candidate') (#610 / B582).",
    parameters: Type.Object({
    candidate_oid: Type.String({ description: "The conflicting candidate Observation id." }),
    resolution: Type.Union([Type.Literal("resolved_keep_certified"), Type.Literal("resolved_accept_candidate")], { description: "Resolution decision." }),
  }),
  },
  {
    name: "handoff_status",
    label: "Handoff Status (HippoCampy)",
    description: "Handoff Bus: read a plan's handoff chain (plan_id) or one handoff with its attempts (handoff_id). Read-only; never returns lease tokens.",
    parameters: Type.Object({
    plan_id: Type.Optional(Type.String({})),
    handoff_id: Type.Optional(Type.String({})),
  }),
  },
  {
    name: "check_answerable",
    label: "Check Answerable (HippoCampy)",
    description: "Deterministic 3-state graph coverage and freshness check before answering (no LLM call). Returns state: 'no_evidence', 'evidence_found', or 'evidence_found_but_stale' with evidence counts and staleness reason.",
    parameters: Type.Object({
    query: Type.String({ description: "Question to check memory coverage for." }),
    session_id: Type.Optional(Type.String({ description: "Optional active session ID." })),
    token_budget: Type.Optional(Type.Number({ description: "Lightweight bundle budget for coverage inspection.", default: 2000 })),
  }),
  },
];
