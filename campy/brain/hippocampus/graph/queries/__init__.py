"""
campy/brain/hippocampus/graph/queries/ — the B314 named-query registry.

One module per domain (`lessons.py`, and more as follow-up cards migrate
other files — `quests.py`, `retrieval.py`, ...), each exporting a tuple of
`NamedQuery` objects. This module assembles all of them into a single
`QueryRegistry`, `REGISTRY`, imported by `GraphGateway` call sites.

Registering a bad query (duplicate name, non-static Cypher, ...) raises
here, at import time — see `gateway.NamedQuery.__post_init__` /
`QueryRegistry.register`.
"""

from __future__ import annotations

from campy.brain.hippocampus.graph.gateway import QueryRegistry
from campy.brain.hippocampus.graph.queries.arc import ARC_QUERIES
from campy.brain.hippocampus.graph.queries.backup import BACKUP_QUERIES
from campy.brain.hippocampus.graph.queries.capability import CAPABILITY_QUERIES
from campy.brain.hippocampus.graph.queries.continuity import CONTINUITY_QUERIES
from campy.brain.hippocampus.graph.queries.lessons import LESSONS_QUERIES
from campy.brain.hippocampus.graph.queries.quests import QUEST_QUERIES
from campy.brain.hippocampus.graph.queries.orchestrator import ORCHESTRATOR_QUERIES
from campy.brain.hippocampus.graph.queries.pathways import PATHWAY_QUERIES
from campy.brain.hippocampus.graph.queries.sweep import SWEEP_QUERIES
from campy.brain.hippocampus.graph.queries.retrieval import RETRIEVAL_QUERIES
from campy.brain.hippocampus.graph.queries.working_memory import WORKING_MEMORY_QUERIES
from campy.brain.hippocampus.graph.queries.capture import CAPTURE_QUERIES
from campy.brain.hippocampus.graph.queries.ingest import INGEST_QUERIES
from campy.brain.hippocampus.graph.queries.review_routes import REVIEW_QUERIES
from campy.brain.hippocampus.graph.queries.task_graph import TASK_GRAPH_QUERIES
from campy.brain.hippocampus.graph.queries.web import WEB_QUERIES
from campy.brain.hippocampus.graph.queries.basal_ganglia import BASAL_GANGLIA_QUERIES
from campy.brain.hippocampus.graph.queries.explore import EXPLORE_QUERIES
from campy.brain.hippocampus.graph.queries.thalamus import THALAMUS_QUERIES
from campy.brain.hippocampus.graph.queries.temporal_lobe import TEMPORAL_LOBE_QUERIES
from campy.brain.hippocampus.graph.queries.provenance import PROVENANCE_QUERIES
from campy.brain.hippocampus.graph.queries.cli import CLI_QUERIES
from campy.brain.hippocampus.graph.queries.model_router import MODEL_ROUTER_QUERIES
from campy.brain.hippocampus.graph.queries.handoff import HANDOFF_QUERIES
from campy.brain.hippocampus.graph.queries.handoff_bus import HANDOFF_BUS_QUERIES
from campy.brain.hippocampus.graph.queries.observations import OBSERVATION_QUERIES
from campy.brain.hippocampus.graph.queries.concept_links import CONCEPT_LINK_QUERIES
from campy.brain.hippocampus.graph.queries.kinds import KIND_QUERIES
from campy.brain.hippocampus.graph.queries.steward import KIND_STEWARD_QUERIES
from campy.brain.hippocampus.graph.queries.entity_admission import ENTITY_ADMISSION_QUERIES
from campy.brain.hippocampus.graph.queries.entity_standing import ENTITY_STANDING_QUERIES
from campy.brain.hippocampus.graph.queries.spoken_by import SPOKEN_BY_QUERIES
from campy.brain.hippocampus.graph.queries.typed_objects import TYPED_OBJECT_QUERIES
from campy.brain.hippocampus.graph.queries.roles import ROLE_QUERIES
from campy.brain.hippocampus.graph.queries.properties import PROPERTY_QUERIES
from campy.brain.hippocampus.graph.queries.turn_mentions import TURN_MENTION_QUERIES
from campy.brain.hippocampus.graph.queries.turn_origin import TURN_ORIGIN_QUERIES
from campy.brain.hippocampus.graph.queries.question_analysis import QUESTION_ANALYSIS_QUERIES
from campy.brain.hippocampus.graph.queries.query_hits import QUERY_HIT_QUERIES
from campy.brain.hippocampus.graph.queries.session_subjects import SESSION_SUBJECT_QUERIES
from campy.brain.hippocampus.graph.queries.subjects import SUBJECT_QUERIES
from campy.brain.hippocampus.graph.queries.entity_hygiene import ENTITY_HYGIENE_QUERIES
from campy.brain.hippocampus.graph.queries.provisional import PROVISIONAL_QUERIES

REGISTRY = QueryRegistry()
REGISTRY.register_all(LESSONS_QUERIES)
REGISTRY.register_all(BACKUP_QUERIES)
REGISTRY.register_all(CAPABILITY_QUERIES)
REGISTRY.register_all(CONTINUITY_QUERIES)
REGISTRY.register_all(ARC_QUERIES)
REGISTRY.register_all(QUEST_QUERIES)
REGISTRY.register_all(SWEEP_QUERIES)
REGISTRY.register_all(PATHWAY_QUERIES)
REGISTRY.register_all(ORCHESTRATOR_QUERIES)
REGISTRY.register_all(RETRIEVAL_QUERIES)
REGISTRY.register_all(WORKING_MEMORY_QUERIES)
REGISTRY.register_all(CAPTURE_QUERIES)
REGISTRY.register_all(INGEST_QUERIES)
REGISTRY.register_all(TASK_GRAPH_QUERIES)
REGISTRY.register_all(REVIEW_QUERIES)
REGISTRY.register_all(WEB_QUERIES)
REGISTRY.register_all(BASAL_GANGLIA_QUERIES)
REGISTRY.register_all(EXPLORE_QUERIES)
REGISTRY.register_all(THALAMUS_QUERIES)
REGISTRY.register_all(TEMPORAL_LOBE_QUERIES)
REGISTRY.register_all(PROVENANCE_QUERIES)
REGISTRY.register_all(CLI_QUERIES)
REGISTRY.register_all(MODEL_ROUTER_QUERIES)
REGISTRY.register_all(HANDOFF_QUERIES)
REGISTRY.register_all(HANDOFF_BUS_QUERIES)
REGISTRY.register_all(OBSERVATION_QUERIES)
REGISTRY.register_all(CONCEPT_LINK_QUERIES)
REGISTRY.register_all(KIND_QUERIES)
REGISTRY.register_all(KIND_STEWARD_QUERIES)
REGISTRY.register_all(ENTITY_ADMISSION_QUERIES)
REGISTRY.register_all(ENTITY_STANDING_QUERIES)
REGISTRY.register_all(SPOKEN_BY_QUERIES)
REGISTRY.register_all(TYPED_OBJECT_QUERIES)
REGISTRY.register_all(ROLE_QUERIES)
REGISTRY.register_all(PROPERTY_QUERIES)
REGISTRY.register_all(TURN_MENTION_QUERIES)
REGISTRY.register_all(TURN_ORIGIN_QUERIES)
REGISTRY.register_all(QUESTION_ANALYSIS_QUERIES)
REGISTRY.register_all(QUERY_HIT_QUERIES)
REGISTRY.register_all(SUBJECT_QUERIES)
REGISTRY.register_all(SESSION_SUBJECT_QUERIES)
REGISTRY.register_all(ENTITY_HYGIENE_QUERIES)
REGISTRY.register_all(PROVISIONAL_QUERIES)

# B454: re-attach sqlite-vec/FTS indexing for sparql= node-creates (they bypass
# OxigraphClient.write_node(), the only place that indexes).
from campy.brain.hippocampus.graph.queries.vector_indexing import apply_vector_index_specs

apply_vector_index_specs(REGISTRY)

__all__ = ["REGISTRY"]
