"""
campy/brain/hippocampus/graph/queries/handoff_bus.py -- Handoff Bus Phase 1.

Registered SPARQL for docs/superpowers/specs/2026-12-09-deterministic-agent-
handoff-design.md (revision 2). Namespace `handoff_bus.*`, because B383 owns
`handoff.*` (queries/handoff.py).

Every state transition is ONE conditional SPARQL update (spec §4.3): the
WHERE clause carries the precondition (the handoff's current status, the
attempt's lease token, the single-flight check, the round count), so two
callers racing for the same transition cannot both win. `execute_write`
returns nothing, so each caller reads back by a key it minted (the attempt's
`lease_token`, the handoff's `content_hash`) to learn whether it won.

Conventions used below:
- Instance IRIs are minted in Python with `vector_store.mint_uri` and passed
  as params (`h`, `a`, `p`, ...); a str under the store's base binds as an IRI.
- A param passed as None binds UNDEF, and a template triple that uses it is
  skipped. That is how optional columns and optional edges are written.
- `IF(cond, x, ?nothing)` leaves a variable unbound when `cond` is false
  (`?nothing` is never bound), which is how one update writes a follow-up
  handoff only when the budget allows it.
- Subqueries cannot see the injected VALUES, so a per-plan or per-handoff
  count is computed GROUP BY the key and joined back on it, under OPTIONAL
  (no rows means zero).

The Cypher strings are the gateway's required semantic contract; Oxigraph
runs the `sparql=` text.
"""

from __future__ import annotations

from campy.brain.hippocampus.graph.gateway import NamedQuery

# Rounds counted on a plan since its last human checkpoint (spec §4.2).
# Joined back on ?plan_id; under OPTIONAL so a plan with no handoffs is 0.
_ROUNDS_SUBQUERY = """
              OPTIONAL {
                SELECT ?plan_id (COUNT(DISTINCT ?rx) AS ?rounds_so_far) WHERE {
                  ?rx a campy:Handoff ; campy:plan_id ?plan_id ; campy:created_at ?rx_created .
                  OPTIONAL {
                    ?rp a campy:Plan ; campy:plan_id ?plan_id ;
                        campy:handoff_rounds_reset_at ?rounds_reset_at .
                  }
                  FILTER(!BOUND(?rounds_reset_at) || ?rx_created > ?rounds_reset_at)
                } GROUP BY ?plan_id
              }
"""

_HANDOFF_COLUMNS = """
              OPTIONAL { ?h campy:plan_id ?plan_id }
              OPTIONAL { ?h campy:HANDED_OFF_BY ?from_profile . ?from_profile campy:role_summary ?from_role }
              OPTIONAL { ?h campy:from_agent ?from_agent }
              OPTIONAL { ?h campy:to_agent ?to_agent }
              OPTIONAL { ?h campy:status ?status }
              OPTIONAL { ?h campy:needs_human_reason ?needs_human_reason }
              OPTIONAL { ?h campy:summary ?summary }
              OPTIONAL { ?h campy:ORIGINALLY_ASSIGNED_TO ?original_profile .
                         ?original_profile campy:agent_id ?original_agent }
              OPTIONAL { ?h campy:expected_action ?expected_action }
              OPTIONAL { ?h campy:artifact_refs_json ?artifact_refs_json }
              OPTIONAL { ?h campy:response_refs_json ?response_refs_json }
              OPTIONAL { ?h campy:reply_to_handoff_id ?reply_to_handoff_id }
              OPTIONAL { ?h campy:round_num ?round_num }
              OPTIONAL { ?h campy:round_limit ?round_limit }
              OPTIONAL { ?h campy:outcome ?outcome }
              OPTIONAL { ?h campy:response_summary ?response_summary }
              OPTIONAL { ?h campy:reviewed_commit ?reviewed_commit }
              OPTIONAL { ?h campy:verdict_basis_current ?verdict_basis_current }
              OPTIONAL { ?h campy:completion_source ?completion_source }
              OPTIONAL { ?h campy:follow_up_handoff_id ?follow_up_handoff_id }
              OPTIONAL { ?h campy:payload_hash ?payload_hash }
              OPTIONAL { ?h campy:origin_kind ?origin_kind }
              OPTIONAL { ?h campy:identity_verified ?identity_verified }
              OPTIONAL { ?h campy:basis_plan_hash ?basis_plan_hash }
              OPTIONAL { ?h campy:basis_branch ?basis_branch }
              OPTIONAL { ?h campy:basis_commit ?basis_commit }
              OPTIONAL { ?h campy:basis_captured_at ?basis_captured_at }
              OPTIONAL { ?h campy:created_at ?created_at }
              OPTIONAL { ?h campy:completed_at ?completed_at }
              OPTIONAL { ?h campy:source ?source }
              OPTIONAL { ?h campy:source_version ?source_version }
              OPTIONAL { ?h campy:observed_at ?observed_at }
              OPTIONAL { ?h campy:evidence_ref ?evidence_ref }
              OPTIONAL { ?h campy:authority ?authority }
              OPTIONAL { ?h campy:content_hash ?content_hash }
              OPTIONAL { ?h campy:pending_since ?pending_since }
              OPTIONAL { ?h campy:dispatch_after ?dispatch_after }
              OPTIONAL { ?h campy:notified_at ?notified_at }
              OPTIONAL {
                SELECT ?h (SAMPLE(?es_app) AS ?sender_app) WHERE {
                  ?h campy:EMITTED_IN ?es . ?es campy:external_app_id ?es_app .
                } GROUP BY ?h
              }
"""

_HANDOFF_SELECT = (
    "?handoff_id ?plan_id ?from_agent ?to_agent ?status ?needs_human_reason ?summary "
    "?original_agent ?expected_action ?artifact_refs_json ?response_refs_json ?reply_to_handoff_id "
    "?round_num ?round_limit ?outcome ?response_summary ?reviewed_commit "
    "?verdict_basis_current ?completion_source ?follow_up_handoff_id ?payload_hash "
    "?origin_kind ?identity_verified ?basis_plan_hash ?basis_branch ?basis_commit "
    "?basis_captured_at ?created_at ?completed_at ?source ?source_version ?observed_at "
    "?evidence_ref ?authority ?content_hash ?from_role "
    # Phase 2: backstop clock, transient back-off, notification mark, sender app (EMITTED_IN)
    "?pending_since ?dispatch_after ?notified_at ?sender_app"
)

_ATTEMPT_COLUMNS = """
              OPTIONAL { ?a campy:handoff_id ?handoff_id }
              OPTIONAL { ?a campy:attempt_no ?attempt_no }
              OPTIONAL { ?a campy:status ?attempt_status }
              OPTIONAL { ?a campy:runtime ?runtime }
              OPTIONAL { ?a campy:session_key ?session_key }
              OPTIONAL { ?a campy:session_id_in ?session_id_in }
              OPTIONAL { ?a campy:session_id_out ?session_id_out }
              OPTIONAL { ?a campy:cli_version ?cli_version }
              OPTIONAL { ?a campy:heartbeat_at ?heartbeat_at }
              OPTIONAL { ?a campy:lease_expires_at ?lease_expires_at }
              OPTIONAL { ?a campy:exit_code ?exit_code }
              OPTIONAL { ?a campy:exit_class ?exit_class }
              OPTIONAL { ?a campy:basis_drift ?basis_drift }
              OPTIONAL { ?a campy:basis_head_seen ?basis_head_seen }
              OPTIONAL { ?a campy:context_age_s ?context_age_s }
              OPTIONAL { ?a campy:completion_hash ?completion_hash }
              OPTIONAL { ?a campy:started_at ?started_at }
              OPTIONAL { ?a campy:ended_at ?ended_at }
              OPTIONAL { ?a campy:pid ?pid }
              OPTIONAL { ?a campy:pid_started_at ?pid_started_at }
              OPTIONAL { ?a campy:pgid ?pgid }
              OPTIONAL { ?a campy:output_path ?output_path }
              OPTIONAL { ?a campy:brief_compiled_at ?brief_compiled_at }
              OPTIONAL { ?a campy:process_ended_at ?process_ended_at }
"""

_ATTEMPT_SELECT = (
    "?attempt_id ?handoff_id ?attempt_no ?attempt_status ?runtime ?session_key ?session_id_in "
    "?session_id_out ?cli_version ?heartbeat_at ?lease_expires_at ?exit_code ?exit_class "
    "?basis_drift ?basis_head_seen ?context_age_s ?completion_hash ?started_at ?ended_at "
    # Written by the Phase 2 dispatcher; read here so handoff_status shows them.
    "?pid ?pid_started_at ?pgid ?output_path ?brief_compiled_at ?process_ended_at"
)

_PROFILE_COLUMNS = """
              OPTIONAL { ?p campy:runtime ?runtime }
              OPTIONAL { ?p campy:cwd ?cwd }
              OPTIONAL { ?p campy:permission_mode ?permission_mode }
              OPTIONAL { ?p campy:allowed_tools_json ?allowed_tools_json }
              OPTIONAL { ?p campy:max_rounds ?max_rounds }
              OPTIONAL { ?p campy:max_run_minutes ?max_run_minutes }
              OPTIONAL { ?p campy:default_model ?default_model }
              OPTIONAL { ?p campy:role_summary ?role_summary }
              OPTIONAL { ?p campy:profile_source ?profile_source }
              OPTIONAL { ?p campy:require_linked_session ?require_linked_session }
              OPTIONAL { ?p campy:session_state ?session_state }
              OPTIONAL { ?p campy:runtime_bin ?runtime_bin }
              OPTIONAL { ?p campy:remote_exposed ?remote_exposed }
              OPTIONAL { ?p campy:delivery_mode ?delivery_mode }
              OPTIONAL { ?p campy:allowed_followup_agents_json ?allowed_followup_agents_json }
              OPTIONAL { ?p campy:allow_file_exchange_ack ?allow_file_exchange_ack }
              OPTIONAL { ?p campy:updated_at ?updated_at }
"""

# The human-owned profile columns `campy handoff profile set` replaces.
_HUMAN_PROFILE_PREDICATES = (
    "campy:runtime, campy:cwd, campy:permission_mode, campy:allowed_tools_json, "
    "campy:max_rounds, campy:max_run_minutes, campy:default_model, "
    "campy:require_linked_session, campy:runtime_bin, campy:remote_exposed, "
    "campy:delivery_mode, campy:allowed_followup_agents_json, campy:allow_file_exchange_ack, "
    "campy:profile_source, campy:updated_at"
)

HANDOFF_BUS_QUERIES = [
    # ------------------------------------------------------------------
    # Profiles and session bindings
    # ------------------------------------------------------------------
    NamedQuery(
        name="handoff_bus.get_agent_profile",
        cypher="""
        MATCH (p:AgentProfile {agent_id: $agent_id})
        OPTIONAL MATCH (p)-[:PROFILE_OF]->(w:AgentWorker)
        RETURN p.agent_id AS agent_id, p.runtime AS runtime, p.cwd AS cwd,
               p.permission_mode AS permission_mode, p.allowed_tools_json AS allowed_tools_json,
               p.max_rounds AS max_rounds, p.max_run_minutes AS max_run_minutes,
               p.default_model AS default_model, p.role_summary AS role_summary,
               p.profile_source AS profile_source, p.updated_at AS updated_at,
               w.worker_id AS worker_id
        """,
        params=("agent_id",),
        mutating=False,
        description="Handoff Bus: one agent's profile (runtime, cwd, flags, limits, role)",
        sparql="""
            SELECT ?agent_id ?runtime ?cwd ?permission_mode ?allowed_tools_json ?max_rounds
                   ?max_run_minutes ?default_model ?role_summary ?profile_source
                   ?require_linked_session ?session_state ?runtime_bin ?remote_exposed
                   ?delivery_mode ?allowed_followup_agents_json ?allow_file_exchange_ack ?updated_at ?worker_id
            WHERE {
              ?p a campy:AgentProfile ; campy:agent_id ?agent_id .
""" + _PROFILE_COLUMNS + """              OPTIONAL { ?p campy:PROFILE_OF ?w . ?w campy:worker_id ?worker_id }
            }
        """,
    ),
    NamedQuery(
        name="handoff_bus.list_agent_profiles",
        cypher="""
        MATCH (p:AgentProfile)
        OPTIONAL MATCH (p)-[:PROFILE_OF]->(w:AgentWorker)
        RETURN p.agent_id AS agent_id, p.runtime AS runtime, p.cwd AS cwd,
               p.permission_mode AS permission_mode, p.allowed_tools_json AS allowed_tools_json,
               p.max_rounds AS max_rounds, p.max_run_minutes AS max_run_minutes,
               p.default_model AS default_model, p.role_summary AS role_summary,
               p.profile_source AS profile_source, p.require_linked_session AS require_linked_session,
               p.session_state AS session_state, p.runtime_bin AS runtime_bin, p.updated_at AS updated_at,
               w.worker_id AS worker_id
        ORDER BY p.agent_id
        """,
        params=(),
        mutating=False,
        description="Handoff Bus: list all registered agent profiles for the Live Handoff Board",
        sparql="""
            SELECT ?agent_id ?runtime ?cwd ?permission_mode ?allowed_tools_json ?max_rounds
                   ?max_run_minutes ?default_model ?role_summary ?profile_source
                   ?require_linked_session ?session_state ?runtime_bin ?remote_exposed
                   ?delivery_mode ?allowed_followup_agents_json ?allow_file_exchange_ack ?updated_at ?worker_id
            WHERE {
              ?p a campy:AgentProfile ; campy:agent_id ?agent_id .
""" + _PROFILE_COLUMNS + """              OPTIONAL { ?p campy:PROFILE_OF ?w . ?w campy:worker_id ?worker_id }
            }
            ORDER BY ?agent_id
        """,
    ),
    NamedQuery(
        name="handoff_bus.list_allowed_roots",
        cypher="""
        MATCH (q:MainQuest) WHERE q.git_repo_root IS NOT NULL AND q.git_repo_root <> ''
        RETURN DISTINCT q.git_repo_root AS root
        """,
        params=(),
        mutating=False,
        description="Handoff Bus §6.5: repository roots an agent profile's cwd may sit under",
        sparql="""
            SELECT DISTINCT ?root WHERE {
              ?q a campy:MainQuest ; campy:git_repo_root ?root .
              FILTER(STR(?root) != "")
            }
        """,
    ),
    NamedQuery(
        name="handoff_bus.upsert_agent_profile",
        cypher="""
        MERGE (p:AgentProfile {agent_id: $agent_id})
        SET p.runtime = $runtime, p.cwd = $cwd, p.permission_mode = $permission_mode,
            p.allowed_tools_json = $allowed_tools_json, p.max_rounds = $max_rounds,
            p.max_run_minutes = $max_run_minutes, p.default_model = $default_model,
            p.profile_source = 'human_cli', p.updated_at = $now
        MERGE (w:AgentWorker {worker_id: $agent_id})
        MERGE (p)-[:PROFILE_OF]->(w)
        """,
        params=("p", "w", "agent_id", "runtime", "cwd", "permission_mode", "allowed_tools_json",
                "max_rounds", "max_run_minutes", "default_model", "now"),
        optional_params=("require_linked_session", "runtime_bin", "remote_exposed",
                         "delivery_mode", "allowed_followup_agents_json", "allow_file_exchange_ack"),
        mutating=True,
        description=("Handoff Bus: human CLI writes an agent's runtime, cwd, flags and limits "
                     "(replaces them; role_summary is kept), linked to its B323 AgentWorker"),
        sparql="""
            DELETE { ?p ?human_pred ?old_value }
            INSERT {
              ?p a campy:AgentProfile ; campy:agent_id ?agent_id ;
                 campy:runtime ?runtime ; campy:cwd ?cwd ;
                 campy:permission_mode ?permission_mode ;
                 campy:allowed_tools_json ?allowed_tools_json ;
                 campy:max_rounds ?max_rounds ; campy:max_run_minutes ?max_run_minutes ;
                 campy:default_model ?default_model ;
                 campy:require_linked_session ?require_linked_session ;
                 campy:runtime_bin ?runtime_bin ;
                 campy:remote_exposed ?remote_exposed ;
                 campy:delivery_mode ?delivery_mode ;
                 campy:allowed_followup_agents_json ?allowed_followup_agents_json ;
                 campy:allow_file_exchange_ack ?allow_file_exchange_ack ;
                 campy:profile_source "human_cli" ; campy:updated_at ?now ;
                 campy:PROFILE_OF ?w .
              ?w a campy:AgentWorker ; campy:worker_id ?agent_id .
            }
            WHERE {
              OPTIONAL {
                ?p ?human_pred ?old_value .
                FILTER(?human_pred IN (""" + _HUMAN_PROFILE_PREDICATES + """))
              }
            }
        """,
    ),
    NamedQuery(
        name="handoff_bus.set_profile_session_state",
        cypher="""
        MATCH (p:AgentProfile {agent_id: $agent_id})
        SET p.session_state = $session_state, p.updated_at = $now
        """,
        params=("agent_id", "session_state", "now"),
        mutating=True,
        description="Handoff Bus: set AgentProfile.session_state ('active' or 'relink_required')",
        sparql="""
            DELETE {
              ?p campy:session_state ?old_ss ; campy:updated_at ?old_up .
            }
            INSERT {
              ?p campy:session_state ?session_state ; campy:updated_at ?now .
            }
            WHERE {
              ?p a campy:AgentProfile ; campy:agent_id ?agent_id .
              OPTIONAL { ?p campy:session_state ?old_ss }
              OPTIONAL { ?p campy:updated_at ?old_up }
            }
        """,
    ),
    NamedQuery(
        name="handoff_bus.set_role_summary",
        cypher="""
        MATCH (p:AgentProfile {agent_id: $agent_id})
        SET p.role_summary = $role_summary, p.profile_source = 'agent_register', p.updated_at = $now
        """,
        params=("agent_id", "role_summary", "now"),
        mutating=True,
        description="Handoff Bus: register_agent sets an existing profile's role_summary (nothing else)",
        sparql="""
            DELETE {
              ?p campy:role_summary ?old_role ; campy:profile_source ?old_ps ; campy:updated_at ?old_up .
            }
            INSERT {
              ?p campy:role_summary ?role_summary ; campy:profile_source "agent_register" ;
                 campy:updated_at ?now .
            }
            WHERE {
              ?p a campy:AgentProfile ; campy:agent_id ?agent_id .
              OPTIONAL { ?p campy:role_summary ?old_role }
              OPTIONAL { ?p campy:profile_source ?old_ps }
              OPTIONAL { ?p campy:updated_at ?old_up }
            }
        """,
    ),
    NamedQuery(
        name="handoff_bus.bind_session",
        cypher="""
        MATCH (p:AgentProfile {agent_id: $agent_id})
        MERGE (b:AgentSession {binding_id: $binding_id})
        SET b.agent_id = $agent_id, b.plan_id = $plan_id, b.runtime = $runtime,
            b.session_id = $session_id, b.app = $app, b.bound_at = $now,
            b.cli_version_seen = $cli_version_seen, b.status = 'active'
        MERGE (b)-[:BOUND_TO]->(p)
        """,
        params=("b", "binding_id", "agent_id", "plan_id", "runtime", "session_id", "app", "now",
                "cli_version_seen"),
        mutating=True,
        description="Handoff Bus: bind (or rebind) an agent's resumable session for a plan, or its default",
        sparql="""
            DELETE {
              ?b campy:session_id ?old_sid ; campy:runtime ?old_rt ; campy:app ?old_app ;
                 campy:status ?old_status ; campy:bound_at ?old_bound ;
                 campy:cli_version_seen ?old_cli .
            }
            INSERT {
              ?b a campy:AgentSession ; campy:binding_id ?binding_id ; campy:agent_id ?agent_id ;
                 campy:plan_id ?plan_id ; campy:runtime ?runtime ; campy:session_id ?session_id ;
                 campy:app ?app ; campy:bound_at ?now ; campy:cli_version_seen ?cli_version_seen ;
                 campy:status "active" ; campy:BOUND_TO ?p .
            }
            WHERE {
              ?p a campy:AgentProfile ; campy:agent_id ?agent_id .
              OPTIONAL { ?b campy:session_id ?old_sid }
              OPTIONAL { ?b campy:runtime ?old_rt }
              OPTIONAL { ?b campy:app ?old_app }
              OPTIONAL { ?b campy:status ?old_status }
              OPTIONAL { ?b campy:bound_at ?old_bound }
              OPTIONAL { ?b campy:cli_version_seen ?old_cli }
            }
        """,
    ),
    NamedQuery(
        name="handoff_bus.get_session_binding",
        cypher="""
        MATCH (b:AgentSession {status: 'active'})-[:BOUND_TO]->(:AgentProfile {agent_id: $agent_id})
        WHERE b.plan_id = $plan_id OR b.plan_id IS NULL
        RETURN b.binding_id AS binding_id, b.plan_id AS bound_plan_id, b.runtime AS runtime,
               b.session_id AS session_id, b.app AS app, b.last_resumed_at AS last_resumed_at
        ORDER BY b.plan_id IS NULL
        """,
        params=("agent_id", "plan_id"),
        mutating=False,
        description=("Handoff Bus: an agent's active session for this plan, else its default "
                     "(plan binding first)"),
        sparql="""
            SELECT ?binding_id ?bound_plan_id ?runtime ?session_id ?app ?last_resumed_at
                   ?is_default WHERE {
              ?prof a campy:AgentProfile ; campy:agent_id ?agent_id .
              ?b a campy:AgentSession ; campy:BOUND_TO ?prof ; campy:status "active" ;
                 campy:binding_id ?binding_id ; campy:session_id ?session_id .
              OPTIONAL { ?b campy:last_resumed_at ?last_resumed_at }
              OPTIONAL { ?b campy:runtime ?runtime }
              OPTIONAL { ?b campy:app ?app }
              OPTIONAL { ?b campy:plan_id ?bound_plan_id }
              FILTER(!BOUND(?bound_plan_id) || ?bound_plan_id = ?plan_id)
              BIND(!BOUND(?bound_plan_id) AS ?is_default)
            }
            ORDER BY ?is_default
        """,
    ),
    NamedQuery(
        name="handoff_bus.list_active_session_bindings",
        cypher="""
        MATCH (b:AgentSession {status: 'active'})-[:BOUND_TO]->(p:AgentProfile)
        RETURN b.binding_id AS binding_id, p.agent_id AS agent_id, b.plan_id AS bound_plan_id,
               b.runtime AS runtime, b.session_id AS session_id, b.app AS app,
               b.bound_at AS bound_at, b.last_resumed_at AS last_resumed_at
        ORDER BY b.bound_at DESC
        """,
        params=(),
        mutating=False,
        description="Handoff Bus: list all active AgentSession bindings for the Live Handoff Board",
        sparql="""
            SELECT ?binding_id ?agent_id ?bound_plan_id ?runtime ?session_id ?app
                   ?bound_at ?last_resumed_at WHERE {
              ?prof a campy:AgentProfile ; campy:agent_id ?agent_id .
              ?b a campy:AgentSession ; campy:BOUND_TO ?prof ; campy:status "active" ;
                 campy:binding_id ?binding_id ; campy:session_id ?session_id .
              OPTIONAL { ?b campy:plan_id ?bound_plan_id }
              OPTIONAL { ?b campy:runtime ?runtime }
              OPTIONAL { ?b campy:app ?app }
              OPTIONAL { ?b campy:bound_at ?bound_at }
              OPTIONAL { ?b campy:last_resumed_at ?last_resumed_at }
            }
            ORDER BY DESC(?bound_at)
        """,
    ),
    NamedQuery(
        name="handoff_bus.clear_default_session_binding",
        cypher="""
        MATCH (b:AgentSession {binding_id: $binding_id, status: 'active'})
        SET b.status = 'inactive'
        """,
        params=("binding_id",),
        mutating=True,
        description="Handoff Bus: unlink an agent's default AgentSession binding from the board",
        sparql="""
            DELETE { ?b campy:status "active" }
            INSERT { ?b campy:status "inactive" }
            WHERE {
              ?b a campy:AgentSession ; campy:binding_id ?binding_id ; campy:status "active" .
            }
        """,
    ),
    # ------------------------------------------------------------------
    # The plan a handoff works on (basis: §3.3, §8.1)
    # ------------------------------------------------------------------
    NamedQuery(
        name="handoff_bus.get_plan",
        cypher="""
        MATCH (p:Plan {plan_id: $plan_id})
        OPTIONAL MATCH (p)-[:TARGETS]->(q:MainQuest)
        RETURN p.goal AS goal, p.strategy AS strategy, p.status AS plan_status,
               p.handoff_max_rounds AS handoff_max_rounds, q.quest_id AS quest_id,
               q.git_repo_root AS quest_root
        """,
        params=("plan_id",),
        mutating=False,
        description="Handoff Bus: a plan's goal, strategy, status, round override, quest and repo root",
        sparql="""
            SELECT ?goal ?strategy ?plan_status ?handoff_max_rounds ?quest_id ?quest_root WHERE {
              ?p a campy:Plan ; campy:plan_id ?plan_id .
              OPTIONAL { ?p campy:goal ?goal }
              OPTIONAL { ?p campy:strategy ?strategy }
              OPTIONAL { ?p campy:status ?plan_status }
              OPTIONAL { ?p campy:handoff_max_rounds ?handoff_max_rounds }
              OPTIONAL {
                ?p campy:TARGETS ?q . ?q a campy:MainQuest ; campy:quest_id ?quest_id .
                OPTIONAL { ?q campy:git_repo_root ?quest_root }
              }
            }
            LIMIT 1
        """,
    ),
    NamedQuery(
        name="handoff_bus.get_plan_steps",
        cypher="""
        MATCH (s:PlanStep)-[:STEP_OF]->(p:Plan {plan_id: $plan_id})
        RETURN s.step_id AS step_id, s.step_number AS step_number,
               s.description AS description, s.status AS step_status
        ORDER BY s.step_number
        """,
        params=("plan_id",),
        mutating=False,
        description="Handoff Bus §8.1: a plan's steps, whose text and status make up its basis hash",
        sparql="""
            SELECT ?step_id ?step_number ?description ?step_status WHERE {
              ?p a campy:Plan ; campy:plan_id ?plan_id .
              ?s campy:STEP_OF ?p ; campy:step_id ?step_id .
              OPTIONAL { ?s campy:step_number ?step_number }
              OPTIONAL { ?s campy:description ?description }
              OPTIONAL { ?s campy:status ?step_status }
            }
            ORDER BY ?step_number ?step_id
        """,
    ),
    NamedQuery(
        name="handoff_bus.count_rounds_for_plan",
        cypher="""
        MATCH (h:Handoff {plan_id: $plan_id})
        OPTIONAL MATCH (p:Plan {plan_id: $plan_id})
        WHERE p.handoff_rounds_reset_at IS NULL OR h.created_at > p.handoff_rounds_reset_at
        RETURN count(DISTINCT h) AS rounds
        """,
        params=("plan_id",),
        mutating=False,
        description="Handoff Bus §4.2: handoffs on a plan since its last human checkpoint",
        sparql="""
            SELECT (COUNT(DISTINCT ?h) AS ?rounds) WHERE {
              ?h a campy:Handoff ; campy:plan_id ?plan_id ; campy:created_at ?created .
              OPTIONAL {
                ?p a campy:Plan ; campy:plan_id ?plan_id ; campy:handoff_rounds_reset_at ?reset .
              }
              FILTER(!BOUND(?reset) || ?created > ?reset)
            }
        """,
    ),
    # ------------------------------------------------------------------
    # Handoff create (dedupe + round budget in one update)
    # ------------------------------------------------------------------
    NamedQuery(
        name="handoff_bus.create",
        cypher="""
        // Contract only; the store runs the SPARQL. Creates a Handoff unless one
        // with this content_hash exists; status PENDING, or NEEDS_HUMAN when the
        // plan's round count already reached round_limit.
        CREATE (h:Handoff {handoff_id: $handoff_id})
        """,
        params=("h", "handoff_id", "plan_id", "pl", "from_agent", "fp", "to_agent", "tp",
                "summary", "expected_action", "artifact_refs_json", "reply_to_handoff_id", "rt", "requires_file_read",
                "round_limit", "payload_hash", "content_hash", "origin_kind", "identity_verified",
                "basis_plan_hash", "basis_branch", "basis_commit", "basis_captured_at", "now",
                "source", "source_version", "evidence_ref"),
        mutating=True,
        description=("Handoff Bus §4.1/§4.2: write a new Handoff unless its dedupe key exists; "
                     "PENDING, or NEEDS_HUMAN once the plan's round budget is spent"),
        sparql="""
            INSERT {
              ?h a campy:Handoff ; campy:handoff_id ?handoff_id ; campy:plan_id ?plan_id ;
                 campy:from_agent ?from_agent ; campy:to_agent ?to_agent ;
                 campy:status ?new_status ; campy:needs_human_reason ?new_reason ;
                 campy:summary ?summary ; campy:expected_action ?expected_action ;
                 campy:artifact_refs_json ?artifact_refs_json ; campy:requires_file_read ?requires_file_read ;
                 campy:reply_to_handoff_id ?reply_to_handoff_id ;
                 campy:round_num ?new_round ; campy:round_limit ?round_limit ;
                 campy:payload_hash ?payload_hash ; campy:content_hash ?content_hash ;
                 campy:origin_kind ?origin_kind ; campy:identity_verified ?identity_verified ;
                 campy:basis_plan_hash ?basis_plan_hash ; campy:basis_branch ?basis_branch ;
                 campy:basis_commit ?basis_commit ; campy:basis_captured_at ?basis_captured_at ;
                 campy:created_at ?now ; campy:pending_since ?now ; campy:observed_at ?now ;
                 campy:source ?source ; campy:source_version ?source_version ;
                 campy:evidence_ref ?evidence_ref ; campy:authority "earned" ;
                 campy:HANDOFF_FOR_PLAN ?pl ; campy:HANDED_OFF_BY ?fp ;
                 campy:HANDED_OFF_TO ?tp ; campy:REPLIES_TO ?rt .
            }
            WHERE {
              FILTER NOT EXISTS { ?dup a campy:Handoff ; campy:content_hash ?content_hash }
""" + _ROUNDS_SUBQUERY + """
              BIND(COALESCE(?rounds_so_far, 0) + 1 AS ?new_round)
              BIND(IF(?new_round > ?round_limit, "NEEDS_HUMAN", "PENDING") AS ?new_status)
              BIND(IF(?new_round > ?round_limit, "round_budget_spent", ?nothing) AS ?new_reason)
            }
        """,
    ),
    NamedQuery(
        name="handoff_bus.get_by_dedupe_key",
        cypher="""
        MATCH (h:Handoff {content_hash: $content_hash})
        RETURN h.handoff_id AS handoff_id, h.payload_hash AS payload_hash, h.status AS status,
               h.round_num AS round_num
        """,
        params=("content_hash",),
        mutating=False,
        description="Handoff Bus (B320): the handoff already written under this dedupe key, if any",
        sparql="""
            SELECT ?handoff_id ?payload_hash ?status ?round_num ?needs_human_reason WHERE {
              ?h a campy:Handoff ; campy:content_hash ?content_hash ; campy:handoff_id ?handoff_id .
              OPTIONAL { ?h campy:payload_hash ?payload_hash }
              OPTIONAL { ?h campy:status ?status }
              OPTIONAL { ?h campy:round_num ?round_num }
              OPTIONAL { ?h campy:needs_human_reason ?needs_human_reason }
            }
            LIMIT 1
        """,
    ),
    NamedQuery(
        name="handoff_bus.get_handoff",
        cypher="""
        MATCH (h:Handoff {handoff_id: $handoff_id}) RETURN h
        """,
        params=("handoff_id",),
        mutating=False,
        description="Handoff Bus: every column of one handoff",
        sparql="""
            SELECT """ + _HANDOFF_SELECT + """ WHERE {
              ?h a campy:Handoff ; campy:handoff_id ?handoff_id .
""" + _HANDOFF_COLUMNS + """
            }
            LIMIT 1
        """,
    ),
    NamedQuery(
        name="handoff_bus.get_chain_for_plan",
        cypher="""
        MATCH (h:Handoff {plan_id: $plan_id}) RETURN h ORDER BY h.created_at ASC
        """,
        params=("plan_id",),
        mutating=False,
        description="Handoff Bus: every handoff on a plan, oldest first",
        sparql="""
            SELECT """ + _HANDOFF_SELECT + """ WHERE {
              ?h a campy:Handoff ; campy:plan_id ?plan_id ; campy:handoff_id ?handoff_id .
""" + _HANDOFF_COLUMNS.replace("OPTIONAL { ?h campy:plan_id ?plan_id }\n", "") + """
            }
            ORDER BY ?created_at ?round_num
        """,
    ),
    NamedQuery(
        name="handoff_bus.get_reply_chain",
        cypher="""
        MATCH (h:Handoff {handoff_id: $handoff_id})-[:REPLIES_TO*1..10]->(e:Handoff)
        RETURN e.handoff_id AS handoff_id, e.from_agent AS from_agent, e.outcome AS outcome,
               e.summary AS summary, e.response_summary AS response_summary, e.created_at AS created_at
        """,
        params=("handoff_id",),
        mutating=False,
        description="Handoff Bus §6.1: the earlier handoffs this one replies to (for the brief)",
        sparql="""
            SELECT ?earlier_id ?from_agent ?to_agent ?outcome ?summary ?response_summary
                   ?created_at ?completed_at WHERE {
              ?h a campy:Handoff ; campy:handoff_id ?handoff_id .
              ?h campy:REPLIES_TO+ ?e .
              ?e campy:handoff_id ?earlier_id .
              OPTIONAL { ?e campy:from_agent ?from_agent }
              OPTIONAL { ?e campy:to_agent ?to_agent }
              OPTIONAL { ?e campy:outcome ?outcome }
              OPTIONAL { ?e campy:summary ?summary }
              OPTIONAL { ?e campy:response_summary ?response_summary }
              OPTIONAL { ?e campy:created_at ?created_at }
              OPTIONAL { ?e campy:completed_at ?completed_at }
            }
            ORDER BY ?created_at
        """,
    ),
    NamedQuery(
        name="handoff_bus.list_dispatchable",
        cypher="""
        MATCH (h:Handoff {status: 'PENDING'}) RETURN h.handoff_id AS handoff_id ORDER BY h.created_at
        """,
        params=("now",),
        mutating=False,
        description=("Handoff Bus §6.1: PENDING handoffs whose target session has no running "
                     "attempt and no live process, past any back-off, oldest first"),
        sparql="""
            SELECT DISTINCT ?handoff_id ?to_agent ?plan_id ?runtime ?session_id ?binding_id ?original_agent ?reply_to_handoff_id
                   ?created_at ?pending_since WHERE {
              ?h a campy:Handoff ; campy:status "PENDING" ; campy:handoff_id ?handoff_id ;
                 campy:to_agent ?to_agent ; campy:created_at ?created_at .
              OPTIONAL { ?h campy:plan_id ?plan_id }
              OPTIONAL { ?h campy:pending_since ?pending_since }
              OPTIONAL { ?h campy:ORIGINALLY_ASSIGNED_TO ?original . ?original campy:agent_id ?original_agent }
              OPTIONAL { ?h campy:reply_to_handoff_id ?reply_to_handoff_id }
              OPTIONAL { ?h campy:dispatch_after ?dispatch_after }
              FILTER(!BOUND(?dispatch_after) || ?dispatch_after <= ?now)
              OPTIONAL { ?prof a campy:AgentProfile ; campy:agent_id ?to_agent ; campy:runtime ?runtime }
              OPTIONAL {
                ?pb a campy:AgentSession ; campy:agent_id ?to_agent ; campy:status "active" ;
                    campy:plan_id ?plan_id ; campy:session_id ?plan_session_id ;
                    campy:binding_id ?plan_binding_id .
              }
              OPTIONAL {
                ?db a campy:AgentSession ; campy:agent_id ?to_agent ; campy:status "active" ;
                    campy:session_id ?default_session_id ; campy:binding_id ?default_binding_id .
                FILTER NOT EXISTS { ?db campy:plan_id ?any_plan }
              }
              BIND(COALESCE(?plan_session_id, ?default_session_id) AS ?session_id)
              BIND(IF(BOUND(?plan_session_id), ?plan_binding_id, ?default_binding_id) AS ?binding_id)
              BIND(IF(BOUND(?session_id), CONCAT(STR(?runtime), "|", STR(?session_id)), ?nothing)
                   AS ?session_key)
              FILTER(!BOUND(?session_key) || NOT EXISTS {
                ?busy a campy:HandoffAttempt ; campy:status "running" ; campy:session_key ?session_key .
              })
              # Phase 2: a session stays busy while its process lives, even after
              # complete_handoff marked the attempt completed (the agent may still be
              # writing its last turn into that session).
              FILTER(!BOUND(?session_key) || NOT EXISTS {
                ?live a campy:HandoffAttempt ; campy:session_key ?session_key ; campy:pid ?live_pid .
                FILTER NOT EXISTS { ?live campy:process_ended_at ?live_ended }
              })
            }
            ORDER BY ?created_at ?handoff_id
        """,
    ),
    NamedQuery(
        name="handoff_bus.get_active_for_agent",
        cypher="""
        MATCH (h:Handoff)-[:HANDED_OFF_TO]->(:AgentProfile {agent_id: $to_agent})
        WHERE h.status IN ['PENDING', 'DISPATCHED']
        RETURN h.handoff_id AS handoff_id, h.status AS status, h.plan_id AS plan_id
        """,
        params=("to_agent",),
        mutating=False,
        description="Handoff Bus: an agent's PENDING or DISPATCHED handoffs (Stop-hook guard)",
        sparql="""
            SELECT ?handoff_id ?status ?plan_id ?created_at WHERE {
              ?tp a campy:AgentProfile ; campy:agent_id ?to_agent .
              ?h a campy:Handoff ; campy:HANDED_OFF_TO ?tp ; campy:handoff_id ?handoff_id ;
                 campy:status ?status .
              FILTER(?status IN ("PENDING", "DISPATCHED"))
              OPTIONAL { ?h campy:plan_id ?plan_id }
              OPTIONAL { ?h campy:created_at ?created_at }
            }
            ORDER BY ?created_at
        """,
    ),
    # ------------------------------------------------------------------
    # Attempts: claim, renew, end, complete (all compare-and-set)
    # ------------------------------------------------------------------
    NamedQuery(
        name="handoff_bus.claim",
        cypher="""
        // Contract only. PENDING -> DISPATCHED plus a new running HandoffAttempt,
        // unless another attempt is running on the same session_key.
        MATCH (h:Handoff {handoff_id: $handoff_id, status: 'PENDING'})
        SET h.status = 'DISPATCHED'
        """,
        params=("h", "handoff_id", "a", "attempt_id", "lease_token", "runtime", "session_key",
                "session_id_in", "now", "lease_expires_at", "basis_drift", "context_age_s",
                "basis_head_seen", "assigned_to", "assigned_plan", "assigned_domain", "assigned_skills"),
        mutating=True,
        description=("Handoff Bus §4.3: claim a PENDING handoff (new attempt + lease token), "
                     "single-flight per session"),
        sparql="""
            DELETE { ?h campy:status "PENDING" }
            INSERT {
              ?h campy:status "DISPATCHED" .
              ?a a campy:HandoffAttempt ; campy:attempt_id ?attempt_id ;
                 campy:handoff_id ?handoff_id ; campy:attempt_no ?attempt_no ;
                 campy:lease_token ?lease_token ; campy:status "running" ;
                 campy:runtime ?runtime ; campy:session_key ?session_key ;
                 campy:session_id_in ?session_id_in ;
                 campy:started_at ?now ; campy:heartbeat_at ?now ;
                 campy:lease_expires_at ?lease_expires_at ;
                 campy:basis_drift ?basis_drift ; campy:context_age_s ?context_age_s ;
                 campy:basis_head_seen ?basis_head_seen ;
                 campy:ATTEMPT_OF ?h .
            }
            WHERE {
              ?h a campy:Handoff ; campy:handoff_id ?handoff_id ; campy:status "PENDING" .
              ?h campy:to_agent ?assigned_to ; campy:HANDOFF_FOR_PLAN ?assignment_plan .
              ?assignment_plan campy:plan_id ?assigned_plan .
              OPTIONAL { ?assignment_plan campy:domain ?current_domain }
              OPTIONAL { ?assignment_plan campy:skills_json ?current_skills }
              FILTER(COALESCE(STR(?current_domain), "") = ?assigned_domain &&
                     COALESCE(STR(?current_skills), "") = ?assigned_skills)
              FILTER NOT EXISTS {
                ?busy a campy:HandoffAttempt ; campy:status "running" ; campy:session_key ?session_key .
              }
              FILTER NOT EXISTS {
                ?alive a campy:HandoffAttempt ; campy:session_key ?session_key ; campy:pid ?alive_pid .
                FILTER NOT EXISTS { ?alive campy:process_ended_at ?alive_ended }
              }
              FILTER NOT EXISTS {
                ?live a campy:HandoffAttempt ; campy:status "running" ; campy:handoff_id ?handoff_id .
              }
              OPTIONAL {
                SELECT ?handoff_id (COUNT(DISTINCT ?pa) AS ?prior_attempts) WHERE {
                  ?pa a campy:HandoffAttempt ; campy:handoff_id ?handoff_id .
                } GROUP BY ?handoff_id
              }
              BIND(COALESCE(?prior_attempts, 0) + 1 AS ?attempt_no)
            }
        """,
    ),
    NamedQuery(
        name="handoff_bus.get_attempt_by_token",
        cypher="""
        MATCH (a:HandoffAttempt {lease_token: $lease_token})-[:ATTEMPT_OF]->(h:Handoff)
        RETURN a.attempt_id AS attempt_id, a.status AS attempt_status, h.status AS handoff_status
        """,
        params=("lease_token",),
        mutating=False,
        description="Handoff Bus: the attempt holding this lease token and its handoff's state",
        sparql="""
            SELECT """ + _ATTEMPT_SELECT + """ ?handoff_status ?to_agent ?from_agent ?plan_id
                   ?follow_up_handoff_id WHERE {
              ?a a campy:HandoffAttempt ; campy:lease_token ?lease_token ;
                 campy:attempt_id ?attempt_id .
""" + _ATTEMPT_COLUMNS + """
              OPTIONAL {
                ?a campy:ATTEMPT_OF ?h .
                OPTIONAL { ?h campy:status ?handoff_status }
                OPTIONAL { ?h campy:to_agent ?to_agent }
                OPTIONAL { ?h campy:from_agent ?from_agent }
                OPTIONAL { ?h campy:plan_id ?plan_id }
                OPTIONAL { ?h campy:follow_up_handoff_id ?follow_up_handoff_id }
              }
            }
            LIMIT 1
        """,
    ),
    NamedQuery(
        name="handoff_bus.get_attempts_for_handoff",
        cypher="""
        MATCH (a:HandoffAttempt)-[:ATTEMPT_OF]->(h:Handoff {handoff_id: $handoff_id})
        RETURN a ORDER BY a.attempt_no
        """,
        params=("handoff_id",),
        mutating=False,
        description="Handoff Bus: every attempt of one handoff, first first (no lease tokens)",
        sparql="""
            SELECT """ + _ATTEMPT_SELECT + """ WHERE {
              ?a a campy:HandoffAttempt ; campy:handoff_id ?handoff_id ; campy:attempt_id ?attempt_id .
""" + _ATTEMPT_COLUMNS.replace("OPTIONAL { ?a campy:handoff_id ?handoff_id }\n", "") + """
            }
            ORDER BY ?attempt_no
        """,
    ),
    NamedQuery(
        name="handoff_bus.list_running_attempts",
        cypher="""
        MATCH (a:HandoffAttempt {status: 'running'}) RETURN a
        """,
        params=(),
        mutating=False,
        description="Handoff Bus §6.2/§6.4: running attempts, for heartbeat, watchdog and restart",
        sparql="""
            SELECT """ + _ATTEMPT_SELECT + """ WHERE {
              ?a a campy:HandoffAttempt ; campy:status "running" ; campy:attempt_id ?attempt_id .
""" + _ATTEMPT_COLUMNS.replace("OPTIONAL { ?a campy:status ?attempt_status }\n", "") + """
              BIND("running" AS ?attempt_status)
            }
            ORDER BY ?started_at
        """,
    ),
    NamedQuery(
        name="handoff_bus.renew_lease",
        cypher="""
        MATCH (a:HandoffAttempt {lease_token: $lease_token, status: 'running'})
        SET a.heartbeat_at = $now, a.lease_expires_at = $lease_expires_at
        """,
        params=("lease_token", "now", "lease_expires_at"),
        mutating=True,
        description="Handoff Bus §4.1: renew a running attempt's lease (current token only)",
        sparql="""
            DELETE { ?a campy:heartbeat_at ?old_hb ; campy:lease_expires_at ?old_le }
            INSERT { ?a campy:heartbeat_at ?now ; campy:lease_expires_at ?lease_expires_at }
            WHERE {
              ?a a campy:HandoffAttempt ; campy:lease_token ?lease_token ; campy:status "running" .
              OPTIONAL { ?a campy:heartbeat_at ?old_hb }
              OPTIONAL { ?a campy:lease_expires_at ?old_le }
            }
        """,
    ),
    NamedQuery(
        name="handoff_bus.end_attempt",
        cypher="""
        MATCH (a:HandoffAttempt {lease_token: $lease_token, status: 'running'})-[:ATTEMPT_OF]->(h:Handoff {status: 'DISPATCHED'})
        SET a.status = $attempt_status, a.ended_at = $now, h.status = $handoff_status
        """,
        params=("lease_token", "attempt_status", "handoff_status", "needs_human_reason",
                "outcome", "response_summary", "completion_source", "exit_code", "exit_class",
                "session_id_out", "dispatch_after", "now"),
        mutating=True,
        description=("Handoff Bus §4/§6.3: end a running attempt (current token only) and move "
                     "its handoff to PENDING (optionally not before dispatch_after) or NEEDS_HUMAN"),
        sparql="""
            DELETE {
              ?a campy:status "running" ; campy:ended_at ?old_a_ended ;
                 campy:exit_code ?old_a_ec ; campy:exit_class ?old_a_ecl ;
                 campy:session_id_out ?old_a_so .
              ?h campy:status "DISPATCHED" ; campy:needs_human_reason ?old_reason ;
                 campy:outcome ?old_outcome ; campy:response_summary ?old_rs ;
                 campy:completion_source ?old_cs ; campy:dispatch_after ?old_after .
            }
            INSERT {
              ?a campy:status ?attempt_status ; campy:ended_at ?now ;
                 campy:exit_code ?exit_code ; campy:exit_class ?exit_class ;
                 campy:session_id_out ?session_id_out .
              ?h campy:status ?handoff_status ; campy:needs_human_reason ?needs_human_reason ;
                 campy:outcome ?outcome ; campy:response_summary ?response_summary ;
                 campy:completion_source ?completion_source ; campy:dispatch_after ?dispatch_after .
            }
            WHERE {
              ?a a campy:HandoffAttempt ; campy:lease_token ?lease_token ; campy:status "running" ;
                 campy:ATTEMPT_OF ?h .
              ?h campy:status "DISPATCHED" .
              OPTIONAL { ?a campy:ended_at ?old_a_ended }
              OPTIONAL { ?a campy:exit_code ?old_a_ec }
              OPTIONAL { ?a campy:exit_class ?old_a_ecl }
              OPTIONAL { ?a campy:session_id_out ?old_a_so }
              OPTIONAL { ?h campy:needs_human_reason ?old_reason }
              OPTIONAL { ?h campy:outcome ?old_outcome }
              OPTIONAL { ?h campy:response_summary ?old_rs }
              OPTIONAL { ?h campy:completion_source ?old_cs }
              OPTIONAL { ?h campy:dispatch_after ?old_after }
            }
        """,
    ),
    NamedQuery(
        name="handoff_bus.complete",
        cypher="""
        // Contract only. Current token's attempt -> completed; its handoff ->
        // COMPLETED (or NEEDS_HUMAN), and the follow-up handoff when allowed.
        MATCH (a:HandoffAttempt {lease_token: $lease_token, status: 'running'})-[:ATTEMPT_OF]->(h:Handoff)
        SET a.status = 'completed', h.status = 'COMPLETED'
        """,
        params=("lease_token", "now", "outcome", "response_summary", "response_refs_json",
                "reviewed_commit", "verdict_basis_current", "forced_reason", "completion_hash",
                "wants_follow_up", "round_limit",
                # the follow-up handoff (all unused when wants_follow_up is false)
                "f", "f_handoff_id", "f_to_agent", "f_tp", "f_fp", "f_from_agent",
                "f_expected_action", "f_payload_hash", "f_content_hash", "f_source", "f_source_version",
                "f_evidence_ref", "f_basis_plan_hash", "f_basis_branch", "f_basis_commit",
                "f_origin_kind", "f_identity_verified", "completion_source"),
        mutating=True,
        description=("Handoff Bus §5: complete the current attempt; COMPLETED, or NEEDS_HUMAN when "
                     "forced or over budget; writes the follow-up handoff only when allowed"),
        sparql="""
            DELETE {
              ?a campy:status "running" ; campy:ended_at ?old_a_ended ;
                 campy:completion_hash ?old_a_ch .
              ?h campy:status "DISPATCHED" ; campy:needs_human_reason ?old_reason ;
                 campy:outcome ?old_outcome ; campy:response_summary ?old_rs ;
                 campy:response_refs_json ?old_refs ; campy:reviewed_commit ?old_rc ;
                 campy:verdict_basis_current ?old_vbc ; campy:completion_source ?old_cs ;
                 campy:completed_at ?old_ca ; campy:follow_up_handoff_id ?old_fu .
            }
            INSERT {
              ?a campy:status "completed" ; campy:ended_at ?now ; campy:completion_hash ?completion_hash .
              ?h campy:status ?final_status ; campy:needs_human_reason ?final_reason ;
                 campy:outcome ?outcome ; campy:response_summary ?response_summary ;
                 campy:response_refs_json ?response_refs_json ;
                 campy:reviewed_commit ?reviewed_commit ;
                 campy:verdict_basis_current ?verdict_basis_current ;
                 campy:completion_source ?completion_source ; campy:completed_at ?now ;
                 campy:follow_up_handoff_id ?written_follow_up_id .
              ?follow a campy:Handoff ; campy:handoff_id ?written_follow_up_id ;
                 campy:plan_id ?plan_id ; campy:from_agent ?f_from_agent ;
                 campy:to_agent ?f_to_agent ; campy:status "PENDING" ;
                 campy:summary ?response_summary ; campy:expected_action ?f_expected_action ;
                 campy:artifact_refs_json ?response_refs_json ;
                 campy:reply_to_handoff_id ?handoff_id ;
                 campy:round_num ?follow_round ; campy:round_limit ?round_limit ;
                 campy:payload_hash ?f_payload_hash ; campy:content_hash ?f_content_hash ;
                 campy:origin_kind ?f_origin_kind ; campy:identity_verified ?f_identity_verified ;
                 campy:basis_plan_hash ?f_basis_plan_hash ; campy:basis_branch ?f_basis_branch ;
                 campy:basis_commit ?f_basis_commit ; campy:basis_captured_at ?now ;
                 campy:created_at ?now ; campy:pending_since ?now ; campy:observed_at ?now ;
                 campy:source ?f_source ; campy:source_version ?f_source_version ;
                 campy:evidence_ref ?f_evidence_ref ; campy:authority "earned" ;
                 campy:REPLIES_TO ?h ; campy:HANDOFF_FOR_PLAN ?plan_node ;
                 campy:HANDED_OFF_BY ?f_fp ; campy:HANDED_OFF_TO ?f_tp .
            }
            WHERE {
              ?a a campy:HandoffAttempt ; campy:lease_token ?lease_token ; campy:status "running" ;
                 campy:ATTEMPT_OF ?h .
              ?h campy:status "DISPATCHED" ; campy:handoff_id ?handoff_id ; campy:plan_id ?plan_id .
              OPTIONAL { ?a campy:ended_at ?old_a_ended }
              OPTIONAL { ?a campy:completion_hash ?old_a_ch }
              OPTIONAL { ?h campy:needs_human_reason ?old_reason }
              OPTIONAL { ?h campy:outcome ?old_outcome }
              OPTIONAL { ?h campy:response_summary ?old_rs }
              OPTIONAL { ?h campy:response_refs_json ?old_refs }
              OPTIONAL { ?h campy:reviewed_commit ?old_rc }
              OPTIONAL { ?h campy:verdict_basis_current ?old_vbc }
              OPTIONAL { ?h campy:completion_source ?old_cs }
              OPTIONAL { ?h campy:completed_at ?old_ca }
              OPTIONAL { ?h campy:follow_up_handoff_id ?old_fu }
              OPTIONAL { ?h campy:HANDOFF_FOR_PLAN ?plan_node }
""" + _ROUNDS_SUBQUERY + """
              BIND(?wants_follow_up && COALESCE(?rounds_so_far, 0) >= ?round_limit AS ?over_budget)
              BIND(IF(BOUND(?forced_reason), "NEEDS_HUMAN",
                      IF(?over_budget, "NEEDS_HUMAN", "COMPLETED")) AS ?final_status)
              BIND(IF(BOUND(?forced_reason), ?forced_reason,
                      IF(?over_budget, "round_budget_spent", ?nothing)) AS ?final_reason)
              BIND(IF(?wants_follow_up && !?over_budget && !BOUND(?forced_reason), ?f, ?nothing)
                   AS ?follow)
              BIND(IF(BOUND(?follow), ?f_handoff_id, ?nothing) AS ?written_follow_up_id)
              BIND(COALESCE(?rounds_so_far, 0) + 1 AS ?follow_round)
            }
        """,
    ),
    # ------------------------------------------------------------------
    # Human exits from NEEDS_HUMAN (the CLI is Phase 2; the queries are here)
    # ------------------------------------------------------------------
    NamedQuery(
        name="handoff_bus.human_retry",
        cypher="""
        MATCH (h:Handoff {handoff_id: $handoff_id, status: 'NEEDS_HUMAN'})
        SET h.status = 'PENDING', h.needs_human_reason = NULL, h.pending_since = $now,
            h.notified_at = NULL, h.dispatch_after = NULL
        """,
        params=("handoff_id", "now"),
        mutating=True,
        description=("Handoff Bus §4: a human sends a NEEDS_HUMAN handoff back to PENDING "
                     "(restarts the 24h backstop clock and the notification mark)"),
        sparql="""
            DELETE {
              ?h campy:status "NEEDS_HUMAN" ; campy:needs_human_reason ?old_reason ;
                 campy:pending_since ?old_since ; campy:notified_at ?old_notified ;
                 campy:dispatch_after ?old_after ; campy:outcome ?old_outcome ;
                 campy:response_summary ?old_rs ; campy:response_refs_json ?old_refs ;
                 campy:reviewed_commit ?old_rc ; campy:verdict_basis_current ?old_vbc ;
                 campy:completion_source ?old_cs ; campy:completed_at ?old_ca .
            }
            INSERT { ?h campy:status "PENDING" ; campy:pending_since ?now }
            WHERE {
              ?h a campy:Handoff ; campy:handoff_id ?handoff_id ; campy:status "NEEDS_HUMAN" .
              OPTIONAL { ?h campy:needs_human_reason ?old_reason }
              OPTIONAL { ?h campy:pending_since ?old_since }
              OPTIONAL { ?h campy:notified_at ?old_notified }
              OPTIONAL { ?h campy:dispatch_after ?old_after }
              OPTIONAL { ?h campy:outcome ?old_outcome }
              OPTIONAL { ?h campy:response_summary ?old_rs }
              OPTIONAL { ?h campy:response_refs_json ?old_refs }
              OPTIONAL { ?h campy:reviewed_commit ?old_rc }
              OPTIONAL { ?h campy:verdict_basis_current ?old_vbc }
              OPTIONAL { ?h campy:completion_source ?old_cs }
              OPTIONAL { ?h campy:completed_at ?old_ca }
            }
        """,
    ),
    NamedQuery(
        name="handoff_bus.demote_completed_to_needs_human",
        cypher="""
        MATCH (h:Handoff {handoff_id: $handoff_id, status: 'COMPLETED'})
        SET h.status = 'NEEDS_HUMAN', h.needs_human_reason = $reason
        """,
        params=("handoff_id", "reason"),
        mutating=True,
        description=("Phase 0D (P1): demote a COMPLETED handoff to NEEDS_HUMAN when post-exit "
                     "session verification fails, preserving completion fields as audit evidence"),
        sparql="""
            DELETE { ?h campy:status "COMPLETED" ; campy:needs_human_reason ?old_reason }
            INSERT { ?h campy:status "NEEDS_HUMAN" ; campy:needs_human_reason ?reason }
            WHERE {
              ?h a campy:Handoff ; campy:handoff_id ?handoff_id ; campy:status "COMPLETED" .
              OPTIONAL { ?h campy:needs_human_reason ?old_reason }
            }
        """,
    ),
    NamedQuery(
        name="handoff_bus.human_cancel",
        cypher="""
        MATCH (h:Handoff {handoff_id: $handoff_id}) WHERE h.status IN ['PENDING', 'NEEDS_HUMAN']
        SET h.status = 'CANCELLED', h.completion_source = 'human', h.completed_at = $now
        """,
        params=("handoff_id", "now"),
        mutating=True,
        description="Handoff Bus §4: a human cancels a PENDING or NEEDS_HUMAN handoff",
        sparql="""
            DELETE {
              ?h campy:status ?old_status ; campy:completion_source ?old_cs ;
                 campy:completed_at ?old_ca .
            }
            INSERT { ?h campy:status "CANCELLED" ; campy:completion_source "human" ; campy:completed_at ?now }
            WHERE {
              ?h a campy:Handoff ; campy:handoff_id ?handoff_id ; campy:status ?old_status .
              OPTIONAL { ?h campy:completion_source ?old_cs }
              OPTIONAL { ?h campy:completed_at ?old_ca }
              FILTER(?old_status IN ("PENDING", "NEEDS_HUMAN"))
            }
        """,
    ),
    NamedQuery(
        name="handoff_bus.reset_plan_rounds",
        cypher="""
        MATCH (p:Plan {plan_id: $plan_id}) SET p.handoff_rounds_reset_at = $now
        """,
        params=("plan_id", "now"),
        mutating=True,
        description="Handoff Bus §4.2: the human checkpoint that restarts a plan's round count",
        sparql="""
            DELETE { ?p campy:handoff_rounds_reset_at ?old_reset }
            INSERT { ?p campy:handoff_rounds_reset_at ?now }
            WHERE {
              ?p a campy:Plan ; campy:plan_id ?plan_id .
              OPTIONAL { ?p campy:handoff_rounds_reset_at ?old_reset }
            }
        """,
    ),

    # ------------------------------------------------------------------
    # Phase 2: the dispatcher's own reads and writes (§6)
    # ------------------------------------------------------------------
    NamedQuery(
        name="handoff_bus.record_spawn",
        cypher="""
        MATCH (a:HandoffAttempt {lease_token: $lease_token, status: 'running'})
        SET a.pid = $pid, a.pid_started_at = $pid_started_at, a.pgid = $pgid,
            a.output_path = $output_path, a.cli_version = $cli_version,
            a.brief_compiled_at = $brief_compiled_at
        """,
        params=("lease_token", "pid", "pid_started_at", "pgid", "output_path", "cli_version",
                "brief_compiled_at"),
        mutating=True,
        description="Handoff Bus §6.1 step 6: record the spawned process on its running attempt",
        sparql="""
            INSERT {
              ?att campy:pid ?pid ; campy:pid_started_at ?pid_started_at ; campy:pgid ?pgid ;
                 campy:output_path ?output_path ; campy:cli_version ?cli_version ;
                 campy:brief_compiled_at ?brief_compiled_at .
            }
            WHERE {
              ?att a campy:HandoffAttempt ; campy:lease_token ?lease_token ; campy:status "running" .
              # ?att, not ?a: B427's checker reads "?a campy:x" as an rdf:type triple.
              FILTER NOT EXISTS { ?att campy:pid ?old_pid }
            }
        """,
    ),
    NamedQuery(
        name="handoff_bus.record_file_exchange",
        cypher="""
        MATCH (a:HandoffAttempt {lease_token: $lease_token, status: 'running'})
        SET a.exchange_dir = $exchange_dir, a.challenge_hash = $challenge_hash
        """,
        params=("lease_token", "exchange_dir", "challenge_hash"),
        mutating=True,
        description="Phase 5B: persist file-exchange directory and SHA-256 challenge verifier on a running attempt",
        sparql="""
            DELETE { ?att campy:exchange_dir ?old_dir ; campy:challenge_hash ?old_ch . }
            INSERT { ?att campy:exchange_dir ?exchange_dir ; campy:challenge_hash ?challenge_hash . }
            WHERE {
              ?att a campy:HandoffAttempt ; campy:lease_token ?lease_token ; campy:status "running" .
              OPTIONAL { ?att campy:exchange_dir ?old_dir }
              OPTIONAL { ?att campy:challenge_hash ?old_ch }
            }
        """,
    ),
    NamedQuery(
        name="handoff_bus.list_active_file_exchanges",
        cypher="""
        MATCH (a:HandoffAttempt {status: 'running'})-[:ATTEMPT_OF]->(h:Handoff)
        WHERE a.pid IS NULL AND a.challenge_hash IS NOT NULL
        RETURN a, h
        """,
        params=(),
        mutating=False,
        description="Phase 5B: active file-exchange attempts for restart-safe polling (daemon-internal; includes lease_token)",
        sparql="""
            SELECT ?attempt_id ?handoff_id ?lease_token ?runtime ?session_id_in
                   ?exchange_dir ?challenge_hash ?started_at ?lease_expires_at
                   ?to_agent ?from_agent ?plan_id ?summary ?expected_action
                   ?permission_mode ?allowed_followup_agents_json
            WHERE {
              ?att a campy:HandoffAttempt ; campy:status "running" ;
                   campy:attempt_id ?attempt_id ; campy:lease_token ?lease_token ;
                   campy:challenge_hash ?challenge_hash .
              FILTER NOT EXISTS { ?att campy:pid ?pid }
              OPTIONAL { ?att campy:handoff_id ?handoff_id }
              OPTIONAL { ?att campy:runtime ?runtime }
              OPTIONAL { ?att campy:session_id_in ?session_id_in }
              OPTIONAL { ?att campy:exchange_dir ?exchange_dir }
              OPTIONAL { ?att campy:started_at ?started_at }
              OPTIONAL { ?att campy:lease_expires_at ?lease_expires_at }
              OPTIONAL {
                ?att campy:ATTEMPT_OF ?h .
                OPTIONAL { ?h campy:to_agent ?to_agent }
                OPTIONAL { ?h campy:from_agent ?from_agent }
                OPTIONAL { ?h campy:plan_id ?plan_id }
                OPTIONAL { ?h campy:summary ?summary }
                OPTIONAL { ?h campy:expected_action ?expected_action }
                OPTIONAL {
                  ?h campy:HANDED_OFF_TO ?tp .
                  OPTIONAL { ?tp campy:permission_mode ?permission_mode }
                  OPTIONAL { ?tp campy:allowed_followup_agents_json ?allowed_followup_agents_json }
                }
              }
            }
            ORDER BY ?started_at
        """,
    ),
    NamedQuery(
        name="handoff_bus.list_live_processes",
        cypher="""
        MATCH (a:HandoffAttempt)-[:ATTEMPT_OF]->(h:Handoff)
        WHERE a.pid IS NOT NULL AND a.process_ended_at IS NULL
        RETURN a, h.to_agent AS to_agent, h.plan_id AS plan_id
        """,
        params=(),
        mutating=False,
        description=("Handoff Bus §6.2/§6.4: attempts whose process the dispatcher has not seen "
                     "end (running, or completed while the CLI is still finishing). Internal to "
                     "the daemon: returns the lease token, which no MCP tool ever does"),
        sparql="""
            SELECT """ + _ATTEMPT_SELECT + """ ?lease_token ?to_agent ?plan_id ?handoff_status
                   ?max_run_minutes WHERE {
              ?a a campy:HandoffAttempt ; campy:attempt_id ?attempt_id ; campy:pid ?pid ;
                 campy:lease_token ?lease_token .
              FILTER NOT EXISTS { ?a campy:process_ended_at ?ended }
""" + _ATTEMPT_COLUMNS.replace("OPTIONAL { ?a campy:pid ?pid }\n", "") + """
              OPTIONAL {
                ?a campy:ATTEMPT_OF ?h .
                OPTIONAL { ?h campy:status ?handoff_status }
                OPTIONAL { ?h campy:to_agent ?to_agent }
                OPTIONAL { ?h campy:plan_id ?plan_id }
                OPTIONAL {
                  ?h campy:HANDED_OFF_TO ?tp . ?tp campy:max_run_minutes ?max_run_minutes .
                }
              }
            }
            ORDER BY ?started_at
        """,
    ),
    NamedQuery(
        name="handoff_bus.list_unspawned_attempts",
        cypher="""
        MATCH (a:HandoffAttempt {status: 'running'}) WHERE a.pid IS NULL RETURN a.lease_token
        """,
        params=(),
        mutating=False,
        description=("Handoff Bus §6.4: running attempts with no recorded process (the daemon "
                     "stopped between claim and spawn). Internal to the daemon: returns the "
                     "lease token"),
        sparql="""
            SELECT ?attempt_id ?handoff_id ?attempt_no ?lease_token ?runtime ?started_at ?lease_expires_at WHERE {
              ?a a campy:HandoffAttempt ; campy:status "running" ; campy:attempt_id ?attempt_id ;
                 campy:lease_token ?lease_token .
              FILTER NOT EXISTS { ?a campy:pid ?pid }
              OPTIONAL { ?a campy:handoff_id ?handoff_id }
              OPTIONAL { ?a campy:attempt_no ?attempt_no }
              OPTIONAL { ?a campy:runtime ?runtime }
              OPTIONAL { ?a campy:started_at ?started_at }
              OPTIONAL { ?a campy:lease_expires_at ?lease_expires_at }
            }
        """,
    ),
    NamedQuery(
        name="handoff_bus.record_session_out",
        cypher="""
        MATCH (a:HandoffAttempt {attempt_id: $attempt_id}) SET a.session_id_out = $session_id_out
        """,
        params=("attempt_id", "session_id_out"),
        mutating=True,
        description=("Handoff Bus §6.1 step 7: the session id the CLI reported, kept on the "
                     "attempt whatever the attempt's outcome"),
        sparql="""
            DELETE { ?a campy:session_id_out ?old }
            INSERT { ?a campy:session_id_out ?session_id_out }
            WHERE {
              ?a a campy:HandoffAttempt ; campy:attempt_id ?attempt_id .
              OPTIONAL { ?a campy:session_id_out ?old }
            }
        """,
    ),
    NamedQuery(
        name="handoff_bus.mark_process_ended",
        cypher="""
        MATCH (a:HandoffAttempt {attempt_id: $attempt_id}) WHERE a.process_ended_at IS NULL
        SET a.process_ended_at = $now
        """,
        params=("attempt_id", "now"),
        mutating=True,
        description="Handoff Bus §6.2: the attempt's process is gone (frees its session for the next claim)",
        sparql="""
            INSERT { ?a campy:process_ended_at ?now }
            WHERE {
              ?a a campy:HandoffAttempt ; campy:attempt_id ?attempt_id .
              FILTER NOT EXISTS { ?a campy:process_ended_at ?ended }
            }
        """,
    ),
    NamedQuery(
        name="handoff_bus.expire_pending",
        cypher="""
        MATCH (h:Handoff {handoff_id: $handoff_id, status: 'PENDING'})
        WHERE coalesce(h.pending_since, h.created_at) < $cutoff
        SET h.status = 'NEEDS_HUMAN', h.needs_human_reason = $reason
        """,
        params=("handoff_id", "cutoff", "reason"),
        mutating=True,
        description=("Handoff Bus §8.4/§6.5: a PENDING handoff goes to NEEDS_HUMAN instead of "
                     "being dispatched (backstop: PENDING since before the cutoff; a refused "
                     "dispatch passes a cutoff in the future)"),
        sparql="""
            DELETE { ?h campy:status "PENDING" ; campy:needs_human_reason ?old_reason }
            INSERT { ?h campy:status "NEEDS_HUMAN" ; campy:needs_human_reason ?reason }
            WHERE {
              ?h a campy:Handoff ; campy:handoff_id ?handoff_id ; campy:status "PENDING" .
              OPTIONAL { ?h campy:pending_since ?since }
              OPTIONAL { ?h campy:created_at ?created }
              OPTIONAL { ?h campy:needs_human_reason ?old_reason }
              FILTER(COALESCE(?since, ?created) < ?cutoff)
            }
        """,
    ),
    NamedQuery(
        name="handoff_bus.pending_failover_returns", params=(), mutating=False,
        cypher="// Unacknowledged replacement results",
        description="Find completed local replacements without a return card",
        sparql="""
            SELECT ?hid ?original_agent ?requester ?worker ?pid WHERE {
              ?card campy:ORIGINALLY_ASSIGNED_TO ?original ; campy:handoff_id ?hid ;
                    campy:plan_id ?pid ; campy:to_agent ?worker ; campy:from_agent ?requester ;
                    campy:status "COMPLETED" ; campy:completion_source "mcp" ; campy:outcome "done" .
              ?original campy:agent_id ?original_agent .
              FILTER NOT EXISTS { ?reply campy:REPLIES_TO ?card }
              FILTER NOT EXISTS { ?card campy:follow_up_handoff_id ?next }
            }
        """,
    ),
    NamedQuery(
        name="handoff_bus.transfer_once",
        cypher="// Compare-and-set a failed local handoff onto a preapproved alternate",
        params=("hid", "source_agent", "target_agent", "why", "now"),
        mutating=True,
        description="Keep task identity and attempt history while changing the local assignee once",
        sparql="""
            DELETE {
              ?card campy:to_agent ?source_agent ; campy:HANDED_OFF_TO ?old ;
                    campy:status "NEEDS_HUMAN" ; campy:needs_human_reason ?why ;
                    campy:dispatch_after ?delay .
            }
            INSERT {
              ?card campy:to_agent ?target_agent ; campy:HANDED_OFF_TO ?new ;
                    campy:ORIGINALLY_ASSIGNED_TO ?old ; campy:status "PENDING" ;
                    campy:dispatch_after ?now .
            }
            WHERE {
              ?card a campy:Handoff ; campy:handoff_id ?hid ; campy:status "NEEDS_HUMAN" ;
                    campy:to_agent ?source_agent ; campy:needs_human_reason ?why ;
                    campy:HANDED_OFF_TO ?old ; campy:HANDOFF_FOR_PLAN ?plan .
              ?old campy:agent_id ?source_agent ; campy:cwd ?folder .
              ?new a campy:AgentProfile ; campy:agent_id ?target_agent ; campy:cwd ?folder .
              FILTER (?new != ?old)
              FILTER NOT EXISTS { ?card campy:ORIGINALLY_ASSIGNED_TO ?previous }
              FILTER NOT EXISTS { ?card campy:notified_at ?notified }
              FILTER NOT EXISTS { ?card campy:outcome ?finished }
              FILTER NOT EXISTS { ?card campy:DELIVERED_VIA ?delivery }
              FILTER NOT EXISTS { ?plan campy:source ?src FILTER(STRSTARTS(STR(?src), "remote:")) }
              FILTER NOT EXISTS { ?graph campy:REVIEW_FOR ?plan }
              FILTER NOT EXISTS {
                ?attempt a campy:HandoffAttempt ; campy:handoff_id ?hid .
                FILTER NOT EXISTS { ?attempt campy:process_ended_at ?ended }
              }
              OPTIONAL { ?card campy:dispatch_after ?delay }
            }
        """,
    ),
    NamedQuery(
        name="handoff_bus.list_needs_human_unnotified",
        cypher="""
        MATCH (h:Handoff {status: 'NEEDS_HUMAN'}) WHERE h.notified_at IS NULL
        RETURN h.handoff_id AS handoff_id, h.needs_human_reason AS needs_human_reason
        """,
        params=(),
        mutating=False,
        description=("Handoff Bus §4.1 rule 7: NEEDS_HUMAN handoffs nobody was told about yet, "
                     "whichever path put them there"),
        sparql="""
            SELECT ?handoff_id ?needs_human_reason ?plan_id ?to_agent ?outcome WHERE {
              ?h a campy:Handoff ; campy:status "NEEDS_HUMAN" ; campy:handoff_id ?handoff_id .
              FILTER NOT EXISTS { ?h campy:notified_at ?n }
              OPTIONAL { ?h campy:needs_human_reason ?needs_human_reason }
              OPTIONAL { ?h campy:plan_id ?plan_id }
              OPTIONAL { ?h campy:to_agent ?to_agent }
              OPTIONAL { ?h campy:outcome ?outcome }
            }
            ORDER BY ?handoff_id
        """,
    ),
    NamedQuery(
        name="handoff_bus.mark_notified",
        cypher="""
        MATCH (h:Handoff {handoff_id: $handoff_id, status: 'NEEDS_HUMAN'})
        WHERE h.notified_at IS NULL SET h.notified_at = $now
        """,
        params=("handoff_id", "now"),
        mutating=True,
        description="Handoff Bus §4.1 rule 7: claim the one notification for this NEEDS_HUMAN entry",
        sparql="""
            INSERT { ?h campy:notified_at ?now }
            WHERE {
              ?h a campy:Handoff ; campy:handoff_id ?handoff_id ; campy:status "NEEDS_HUMAN" .
              FILTER NOT EXISTS { ?h campy:notified_at ?n }
            }
        """,
    ),
    NamedQuery(
        name="handoff_bus.rotate_session_binding",
        cypher="""
        MATCH (b:AgentSession {binding_id: $binding_id, session_id: $session_id, status: 'active'})
        SET b.status = 'rotated'
        """,
        params=("binding_id", "session_id"),
        mutating=True,
        description=("Handoff Bus §6.3: the bound session is gone; mark the binding rotated "
                     "(only if it still names that session)"),
        sparql="""
            DELETE { ?b campy:status "active" }
            INSERT { ?b campy:status "rotated" }
            WHERE {
              ?b a campy:AgentSession ; campy:binding_id ?binding_id ;
                 campy:session_id ?session_id ; campy:status "active" .
            }
        """,
    ),
    NamedQuery(
        name="handoff_bus.mark_session_resumed",
        cypher="""
        MATCH (b:AgentSession {binding_id: $binding_id}) SET b.last_resumed_at = $now
        """,
        params=("binding_id", "now"),
        mutating=True,
        description="Handoff Bus §6.1 step 7: when the dispatcher last ran this session",
        sparql="""
            DELETE { ?b campy:last_resumed_at ?old }
            INSERT { ?b campy:last_resumed_at ?now }
            WHERE {
              ?b a campy:AgentSession ; campy:binding_id ?binding_id .
              OPTIONAL { ?b campy:last_resumed_at ?old }
            }
        """,
    ),
    NamedQuery(
        name="handoff_bus.link_emitted_in",
        cypher="""
        MATCH (h:Handoff {handoff_id: $handoff_id}), (s:Session)
        WHERE s.external_session_id = $session_id OR s.session_id = $session_id
        MERGE (h)-[:EMITTED_IN]->(s)
        """,
        params=("handoff_id", "session_id"),
        mutating=True,
        description=("Handoff Bus §3.2: link a handoff to the Session it was sent from, when "
                     "memory knows that session (B321 external_session_id, else Campy's own id)"),
        sparql="""
            INSERT { ?h campy:EMITTED_IN ?s }
            WHERE {
              ?h a campy:Handoff ; campy:handoff_id ?handoff_id .
              FILTER NOT EXISTS { ?h campy:EMITTED_IN ?any }
              # One Session per id, joined back on ?session_id (a subquery cannot
              # see the injected VALUES, so it is grouped by the key instead).
              {
                SELECT ?session_id (SAMPLE(?s0) AS ?s) WHERE {
                  ?s0 a campy:Session .
                  { ?s0 campy:external_session_id ?session_id } UNION { ?s0 campy:session_id ?session_id }
                } GROUP BY ?session_id
              }
            }
        """,
    ),
    NamedQuery(
        name="handoff_bus.list_handoffs",
        cypher="""
        MATCH (h:Handoff) WHERE $status_filter IS NULL OR h.status = $status_filter
        RETURN h ORDER BY h.created_at DESC
        """,
        params=("status_filter",),
        mutating=False,
        description="Handoff Bus: `campy handoff list` (newest first, optional status filter)",
        sparql="""
            SELECT ?handoff_id ?plan_id ?from_agent ?to_agent ?status ?needs_human_reason
                   ?round_num ?round_limit ?outcome ?created_at ?completed_at WHERE {
              ?h a campy:Handoff ; campy:handoff_id ?handoff_id ; campy:status ?status .
              FILTER(!BOUND(?status_filter) || ?status = ?status_filter)
              OPTIONAL { ?h campy:plan_id ?plan_id }
              OPTIONAL { ?h campy:from_agent ?from_agent }
              OPTIONAL { ?h campy:to_agent ?to_agent }
              OPTIONAL { ?h campy:needs_human_reason ?needs_human_reason }
              OPTIONAL { ?h campy:round_num ?round_num }
              OPTIONAL { ?h campy:round_limit ?round_limit }
              OPTIONAL { ?h campy:outcome ?outcome }
              OPTIONAL { ?h campy:created_at ?created_at }
              OPTIONAL { ?h campy:completed_at ?completed_at }
            }
            ORDER BY DESC(?created_at) ?handoff_id
        """,
    ),
    # ------------------------------------------------------------------
    # Phase 3: Handoff Board (web), APPROVED notification
    # ------------------------------------------------------------------
    NamedQuery(
        name="handoff_bus.set_plan_metadata",
        cypher="""
        MATCH (pl:Plan {plan_id: $plan_id})
        SET pl.domain = $domain, pl.skills_json = $skills_json
        """,
        params=("plan_id", "domain", "skills_json"),
        mutating=True,
        description="Handoff Bus Phase 2: set optional domain label and skills_json on a Plan node",
        sparql="""
            DELETE {
              ?pl campy:domain ?old_domain ; campy:skills_json ?old_skills .
            }
            INSERT {
              ?pl campy:domain ?domain ; campy:skills_json ?skills_json .
            }
            WHERE {
              ?pl a campy:Plan ; campy:plan_id ?plan_id .
              OPTIONAL { ?pl campy:domain ?old_domain }
              OPTIONAL { ?pl campy:skills_json ?old_skills }
            }
        """,
    ),
    NamedQuery(
        name="handoff_bus.board_handoffs",
        cypher="""
        MATCH (h:Handoff)
        WHERE h.status IN ['PENDING', 'DISPATCHED', 'NEEDS_HUMAN'] OR h.created_at >= $since
        OPTIONAL MATCH (pl:Plan {plan_id: h.plan_id})
        RETURN h, pl.goal AS plan_goal, pl.domain AS plan_domain, pl.skills_json AS plan_skills_json
        ORDER BY h.plan_id, h.created_at
        """,
        params=("since",),
        mutating=False,
        description=("Handoff Bus §7 Phase 3 board: every open handoff plus any created since "
                     "`since`, all columns and the plan goal/domain/skills, grouped by plan, oldest first"),
        sparql="""
            SELECT """ + _HANDOFF_SELECT + """ ?plan_goal ?plan_domain ?plan_skills_json WHERE {
              ?h a campy:Handoff ; campy:handoff_id ?handoff_id .
""" + _HANDOFF_COLUMNS + """
              OPTIONAL {
                ?pl a campy:Plan ; campy:plan_id ?plan_id .
                OPTIONAL { ?pl campy:goal ?plan_goal }
                OPTIONAL { ?pl campy:domain ?plan_domain }
                OPTIONAL { ?pl campy:skills_json ?plan_skills_json }
              }
              FILTER((BOUND(?status) && ?status IN ("PENDING", "DISPATCHED", "NEEDS_HUMAN"))
                     || (BOUND(?created_at) && ?created_at >= ?since))
            }
            ORDER BY ?plan_id ?created_at ?round_num ?handoff_id
        """,
    ),
    NamedQuery(
        name="handoff_bus.board_attempts",
        cypher="""
        MATCH (a:HandoffAttempt)-[:ATTEMPT_OF]->(h:Handoff)
        WHERE h.status IN ['PENDING', 'DISPATCHED', 'NEEDS_HUMAN'] OR h.created_at >= $since
        RETURN a ORDER BY a.handoff_id, a.attempt_no
        """,
        params=("since",),
        mutating=False,
        description=("Handoff Bus §7 Phase 3 board: the attempts of the handoffs board_handoffs "
                     "returns (no lease tokens)"),
        sparql="""
            SELECT """ + _ATTEMPT_SELECT + """ WHERE {
              ?a a campy:HandoffAttempt ; campy:attempt_id ?attempt_id ; campy:handoff_id ?handoff_id .
""" + _ATTEMPT_COLUMNS.replace("OPTIONAL { ?a campy:handoff_id ?handoff_id }\n", "") + """
              ?bh a campy:Handoff ; campy:handoff_id ?handoff_id .
              OPTIONAL { ?bh campy:status ?bh_status }
              OPTIONAL { ?bh campy:created_at ?bh_created }
              FILTER((BOUND(?bh_status) && ?bh_status IN ("PENDING", "DISPATCHED", "NEEDS_HUMAN"))
                     || (BOUND(?bh_created) && ?bh_created >= ?since))
            }
            ORDER BY ?handoff_id ?attempt_no
        """,
    ),
    NamedQuery(
        name="handoff_bus.list_approved_unnotified",
        cypher="""
        MATCH (h:Handoff {status: 'COMPLETED', outcome: 'approved'})
        WHERE h.notified_at IS NULL AND h.completed_at >= $since
        RETURN h.handoff_id AS handoff_id, h.to_agent AS to_agent,
               h.reviewed_commit AS reviewed_commit, h.completed_at AS completed_at
        """,
        params=("since",),
        mutating=False,
        description=("Handoff Bus §7 Phase 3: approved handoffs completed since `since` that "
                     "nobody was told about yet"),
        sparql="""
            SELECT ?handoff_id ?to_agent ?reviewed_commit ?plan_id ?completed_at WHERE {
              ?h a campy:Handoff ; campy:status "COMPLETED" ; campy:outcome "approved" ;
                 campy:handoff_id ?handoff_id ; campy:completed_at ?completed_at .
              FILTER(?completed_at >= ?since)
              FILTER NOT EXISTS { ?h campy:notified_at ?n }
              OPTIONAL { ?h campy:to_agent ?to_agent }
              OPTIONAL { ?h campy:reviewed_commit ?reviewed_commit }
              OPTIONAL { ?h campy:plan_id ?plan_id }
            }
            ORDER BY ?completed_at ?handoff_id
        """,
    ),
    NamedQuery(
        name="handoff_bus.mark_approved_notified",
        cypher="""
        MATCH (h:Handoff {handoff_id: $handoff_id, status: 'COMPLETED', outcome: 'approved'})
        WHERE h.notified_at IS NULL SET h.notified_at = $now
        """,
        params=("handoff_id", "now"),
        mutating=True,
        description="Handoff Bus §7 Phase 3: claim the one APPROVED notification for this handoff",
        sparql="""
            INSERT { ?h campy:notified_at ?now }
            WHERE {
              ?h a campy:Handoff ; campy:handoff_id ?handoff_id ; campy:status "COMPLETED" ;
                 campy:outcome "approved" .
              FILTER NOT EXISTS { ?h campy:notified_at ?n }
            }
        """,
    ),
]
