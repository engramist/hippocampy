"""
campy/brain/hippocampus/graph/queries/session_subjects.py -- B587: who and what a work chat is about.

A turn in a work chat rarely names its subject: "I prefer percentages", "we use Oxigraph". The graph already knows
both answers. The person is the store's one user; the project is the one the turn's session works on
(`Message -SENT_IN-> Session -WORKING_ON-> MainQuest`, whose `git_repo_root` is recorded at capture).

Writes (idempotent):
  session_subjects.ensure_concept    the User Concept or a project Concept, created once under a fixed id
  session_subjects.mark_lasting_read the idle batch has read this turn
  session_subjects.link_project      `MainQuest -ABOUT_PROJECT-> Concept` (at most one, first wins)
Reads:
  session_subjects.message_projects  the project folders and project Concepts of a turn's session
  session_subjects.lasting_waiting   the project turns the idle batch has not read yet (the graph is the queue)
  session_subjects.last_user_turn    when the user last typed anything
  session_subjects.named_speaker     whether anyone in the turn's session is named (then "I" is not the user)
"""

from __future__ import annotations

from campy.brain.hippocampus.graph.gateway import NamedQuery

SESSION_SUBJECT_QUERIES = [
    NamedQuery(
        name="session_subjects.message_projects",
        cypher="""
        MATCH (m:Message {message_id: $mid})-[:SENT_IN]->(:Session)-[:WORKING_ON]->(q:MainQuest)
        WHERE q.git_repo_root <> ''
        OPTIONAL MATCH (q)-[:ABOUT_PROJECT]->(c:Concept)
        RETURN DISTINCT q.quest_id AS quest_id, q.git_repo_root AS root, c.concept_id AS project_id,
               c.text_raw AS project_name
        """,
        params=("mid",),
        mutating=False,
        description="The project folders a turn's session works on, each with its project Concept when it has one",
        sparql="""
            SELECT DISTINCT ?quest_id ?root ?project_id ?project_name WHERE {
              ?m a campy:Message ; campy:message_id ?mid ; campy:SENT_IN ?s .
              ?s campy:WORKING_ON ?q .
              ?q a campy:MainQuest ; campy:quest_id ?quest_id ; campy:git_repo_root ?root .
              FILTER(STRLEN(STR(?root)) > 0)
              OPTIONAL { ?q campy:ABOUT_PROJECT ?c . ?c campy:concept_id ?project_id ; campy:text_raw ?project_name }
            }
            ORDER BY ?root ?quest_id
            """,
    ),
    NamedQuery(
        name="session_subjects.named_speaker",
        cypher="""
        MATCH (m:Message {message_id: $mid})-[:SENT_IN]->(:Session)<-[:SENT_IN]-(o:Message)
        WHERE o.speaker IS NOT NULL AND o.speaker <> ''
        RETURN o.speaker AS speaker LIMIT 1
        """,
        params=("mid",),
        mutating=False,
        description="A named speaker of the turn's session, if any (an import or a group chat): then 'I' is not the user",
        sparql="""
            SELECT ?speaker WHERE {
              ?m a campy:Message ; campy:message_id ?mid ; campy:SENT_IN ?s .
              ?o campy:SENT_IN ?s ; campy:speaker ?speaker .
              FILTER(STRLEN(STR(?speaker)) > 0)
            }
            LIMIT 1
            """,
    ),
    NamedQuery(
        name="session_subjects.ensure_concept",
        cypher="""
        MERGE (c:Concept {concept_id: $cid})
        ON CREATE SET c.text_raw = $text, c.gist_class = $gist, c.schema_org_type = $stype,
                      c.archived = false, c.created_at = $now
        """,
        params=("cid", "text", "gist", "stype", "now"),
        mutating=True,
        description="Create the User Concept or a project Concept under its fixed id when it does not exist",
        sparql="""
            INSERT {
              ?c a campy:Concept ;
                 campy:concept_id ?cid ;
                 campy:text_raw ?text ;
                 campy:gist_class ?gist ;
                 campy:schema_org_type ?stype ;
                 campy:confidence 0.95 ;
                 campy:confidence_low false ;
                 campy:pathway_strength 0.80 ;
                 campy:archived false ;
                 campy:flagged_for_review false ;
                 campy:source "rule:session_subject" ;
                 campy:created_at ?now ;
                 campy:last_accessed_at ?now .
            }
            WHERE {
              BIND(IRI(CONCAT("https://campy.dev/id/Concept/", ENCODE_FOR_URI(STR(?cid)))) AS ?c)
              FILTER NOT EXISTS { ?c a campy:Concept }
            }
            """,
    ),
    NamedQuery(
        name="session_subjects.link_project",
        cypher="""
        MATCH (q:MainQuest {quest_id: $qid}), (c:Concept {concept_id: $cid})
        WHERE NOT (q)-[:ABOUT_PROJECT]->()
        MERGE (q)-[:ABOUT_PROJECT]->(c)
        """,
        params=("qid", "cid"),
        mutating=True,
        description="Link a MainQuest to the Concept of the project it works on (at most one, first wins)",
        sparql="""
            INSERT { ?q campy:ABOUT_PROJECT ?c . }
            WHERE {
              ?q a campy:MainQuest ; campy:quest_id ?qid .
              ?c a campy:Concept ; campy:concept_id ?cid .
              FILTER NOT EXISTS { ?q campy:ABOUT_PROJECT ?had }
            }
            """,
    ),
    NamedQuery(
        name="session_subjects.lasting_waiting",
        cypher="""
        MATCH (m:Message)-[:SENT_IN]->(:Session)-[:WORKING_ON]->(q:MainQuest)
        WHERE m.role = 'user' AND q.git_repo_root <> '' AND m.lasting_read_by IS NULL AND m.created_at >= $since
          AND (m.archived IS NULL OR m.archived = false)
        RETURN DISTINCT m.message_id AS message_id, m.created_at AS created_at
        ORDER BY created_at, message_id LIMIT $limit
        """,
        params=("since", "limit"),
        mutating=False,
        description="B587 v2: user turns of project sessions that the idle batch has not read, oldest first",
        sparql="""
            SELECT DISTINCT ?message_id ?created_at WHERE {
              ?m a campy:Message ; campy:role "user" ; campy:message_id ?message_id ; campy:created_at ?at ;
                 campy:SENT_IN/campy:WORKING_ON ?q .
              ?q a campy:MainQuest ; campy:git_repo_root ?root .
              FILTER(STRLEN(STR(?root)) > 0)
              BIND(xsd:dateTime(STR(?at)) AS ?created_at)     # some writers store the time as text
              FILTER(?created_at >= ?since)
              FILTER NOT EXISTS { ?m campy:lasting_read_by ?by }
              FILTER NOT EXISTS { ?m campy:archived true }
            }
            ORDER BY ?created_at ?message_id
            """,
    ),
    NamedQuery(
        name="session_subjects.last_user_turn",
        cypher="MATCH (m:Message) WHERE m.role = 'user' RETURN max(m.created_at) AS at",
        params=(),
        mutating=False,
        description="B587 v2: when the newest user turn was captured",
        sparql="""
            SELECT (MAX(xsd:dateTime(STR(?t))) AS ?at) WHERE {
              ?m a campy:Message ; campy:role "user" ; campy:created_at ?t .
            }
            """,
    ),
    NamedQuery(
        name="session_subjects.mark_lasting_read",
        cypher="MATCH (m:Message {message_id: $mid}) WHERE m.lasting_read_by IS NULL SET m.lasting_read_by = $by",
        params=("mid", "by"),
        mutating=True,
        description="B587 v2: mark a turn as read by the idle batch, with the rule version that read it",
        sparql="""
            INSERT { ?m campy:lasting_read_by ?by . }
            WHERE {
              ?m a campy:Message ; campy:message_id ?mid .
              FILTER NOT EXISTS { ?m campy:lasting_read_by ?had }
            }
            """,
    ),
]
