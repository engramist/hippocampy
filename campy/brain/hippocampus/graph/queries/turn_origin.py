"""
campy/brain/hippocampus/graph/queries/turn_origin.py -- #602 / #603 turn origin.

Where a user turn came from and how fast what it says goes out of date, for
the turns the bundle is about to show. One read, anchored on the Messages
themselves (`VALUES ?m { }`), walking the existing `SENT_IN` edge to the
Session that B321 already stamps with the platform's app and conversation id:

- `external_app_id`, `external_session_id` (B321) and `external_title` (#602)
  on the Session: which app and which conversation;
- `occurred_at` (B472) and `created_at` on the Message: when it was said,
  else when it was stored;
- `volatility` (#603) on the Message: its shelf-life class.

Every field is OPTIONAL: a store written before #602/#603 returns the turn
with nothing extra, and the bundle renders it exactly as before.
"""

from __future__ import annotations

from campy.brain.hippocampus.graph.gateway import NamedQuery

TURN_ORIGIN_QUERIES = [
    NamedQuery(
        name="turn_origin.for_messages",
        cypher="""
        MATCH (m:Message) WHERE m.message_id IN $ms
        OPTIONAL MATCH (m)-[:SENT_IN]->(s:Session)
        RETURN m.message_id AS m, s.external_app_id AS app, s.external_session_id AS conversation_id,
               s.external_title AS title, m.occurred_at AS occurred_at, m.created_at AS created_at,
               m.volatility AS volatility
        """,
        params=("ms",),
        mutating=False,
        description=("#602/#603: the app, conversation, said-at date and shelf-life class of the given "
                     "Messages (instance URIs): what the bundle stamps on each turn"),
        sparql="""
            SELECT ?m ?app ?conversation_id ?title ?occurred_at ?created_at ?volatility WHERE {
              VALUES ?m { }
              ?m a campy:Message .
              OPTIONAL { ?m campy:occurred_at ?occurred_at }
              OPTIONAL { ?m campy:created_at ?created_at }
              OPTIONAL { ?m campy:volatility ?volatility }
              OPTIONAL {
                ?m campy:SENT_IN ?s .
                OPTIONAL { ?s campy:external_app_id ?app }
                OPTIONAL { ?s campy:external_session_id ?conversation_id }
                OPTIONAL { ?s campy:external_title ?title }
              }
            }
            """,
    ),
    NamedQuery(
        name="turn_origin.user_turns_without_volatility",
        cypher="""
        MATCH (m:Message) WHERE m.role = 'user' AND m.archived = false AND m.volatility IS NULL
        RETURN m.message_id AS message_id, m.text_raw AS text_raw
        """,
        params=(),
        mutating=False,
        description="#603: live user Messages with no shelf-life class yet (backfill candidates)",
        sparql="""
            SELECT ?message_id ?text_raw WHERE {
              ?m a campy:Message ; campy:message_id ?message_id ;
                 campy:text_raw ?text_raw ; campy:role "user" .
              FILTER NOT EXISTS { ?m campy:archived true }
              FILTER NOT EXISTS { ?m campy:volatility ?v }
            }
            """,
    ),
]
