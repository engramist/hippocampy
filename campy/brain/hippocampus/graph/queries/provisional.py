"""
#612 (B584): Isolated Tier-1 provisional named-graph SPARQL queries.

Every triple written by Tier-1 zero-LLM ingest lives strictly inside
`GRAPH <urn:campy:provisional> { ... }`. Because standard Oxigraph default-graph
queries (including `current_truth` and confirmed `Observation` queries) read only
the default graph, provisional edges are structurally isolated until Tier 2
confirms and promotes facts into the default graph (Principle 3).
"""

from __future__ import annotations

from campy.brain.hippocampus.graph.gateway import NamedQuery

PROVISIONAL_GRAPH_URI = "urn:campy:provisional"

PROVISIONAL_QUERIES = (
    NamedQuery(
        name="provisional.add_turn_entity",
        cypher="MATCH (m:Message {message_id: $m_uri}) RETURN m.message_id",
        params=("m_uri", "entity", "session_id", "at"),
        mutating=True,
        description="#612 (B584): write a Tier-1 provisional entity mention into GRAPH <urn:campy:provisional>",
        sparql=f"""
            INSERT {{
                GRAPH <{PROVISIONAL_GRAPH_URI}> {{
                    ?m_uri campy:provisional true ;
                           campy:provisional_session ?session_id ;
                           campy:provisional_at ?at ;
                           campy:PROVISIONAL_MENTIONS ?entity .
                }}
            }}
            WHERE {{ }}
            """,
    ),
    NamedQuery(
        name="provisional.add_similar_turn",
        cypher="MATCH (m1:Message {message_id: $m1_uri}), (m2:Message {message_id: $m2_uri}) RETURN m1.message_id, m2.message_id",
        params=("m1_uri", "m2_uri", "score", "at"),
        mutating=True,
        description="#612 (B584): write a Tier-1 provisional similarity edge into GRAPH <urn:campy:provisional>",
        sparql=f"""
            INSERT {{
                GRAPH <{PROVISIONAL_GRAPH_URI}> {{
                    ?m1_uri campy:PROVISIONAL_SIMILAR_TO ?m2_uri ;
                            campy:provisional true ;
                            campy:provisional_at ?at .
                    ?m2_uri campy:PROVISIONAL_SIMILAR_TO ?m1_uri .
                }}
            }}
            WHERE {{ }}
            """,
    ),
    NamedQuery(
        name="provisional.recent_turns_by_entities",
        cypher="MATCH (m:Message) WHERE m.created_at >= $since RETURN m.message_id AS m, m.created_at AS at",
        params=("ent_vals", "since"),
        mutating=False,
        description="#612 (B584): short-horizon recency recall strictly from GRAPH <urn:campy:provisional> (including 1-hop provisional neighbors)",
        sparql=f"""
            SELECT DISTINCT ?m ?at ?hop WHERE {{
                VALUES ?ent_val {{ }}
                {{
                    GRAPH <{PROVISIONAL_GRAPH_URI}> {{
                        ?m campy:PROVISIONAL_MENTIONS ?ent_val ;
                           campy:provisional true ;
                           campy:provisional_at ?at .
                    }}
                    BIND(0 AS ?hop)
                }}
                UNION
                {{
                    GRAPH <{PROVISIONAL_GRAPH_URI}> {{
                        ?seed campy:PROVISIONAL_MENTIONS ?ent_val ;
                              campy:provisional true ;
                              campy:PROVISIONAL_SIMILAR_TO ?m .
                        ?m campy:provisional true ;
                           campy:provisional_at ?at .
                    }}
                    BIND(1 AS ?hop)
                }}
                FILTER(?at >= ?since)
            }}
            ORDER BY ?hop DESC(?at) ?m
            LIMIT 12
            """,
    ),
    NamedQuery(
        name="provisional.prune_turn",
        cypher="MATCH (m:Message {message_id: $m_uri}) RETURN m.message_id",
        params=("m_uri",),
        mutating=True,
        description="#612 (B584): prune Tier-1 provisional triples for a turn after Tier 2 consolidation confirms it",
        sparql=f"""
            DELETE {{
                GRAPH <{PROVISIONAL_GRAPH_URI}> {{
                    ?m_uri ?p ?o .
                    ?s ?p2 ?m_uri .
                }}
            }}
            WHERE {{
                GRAPH <{PROVISIONAL_GRAPH_URI}> {{
                    {{ ?m_uri ?p ?o }} UNION {{ ?s ?p2 ?m_uri }}
                }}
            }}
            """,
    ),
)
