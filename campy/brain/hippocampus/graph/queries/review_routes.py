"""Opt-in local review graphs. Handoff and HandoffAttempt remain the delivery ledger."""
from campy.brain.hippocampus.graph.gateway import NamedQuery

REVIEW_QUERIES = [
    NamedQuery(
        name="review.assignment", params=("target",), mutating=False,
        description="Resolve the exact handoff plan, graph and same-plan predecessor before claim",
        cypher="// Assignment context from the graph",
        sparql="""
        SELECT DISTINCT ?pid ?goal ?domain ?skills ?graph ?parent ?state ?outcome ?quest ?file_read WHERE {
          ?h a campy:Handoff ; campy:handoff_id ?target ; campy:HANDOFF_FOR_PLAN ?plan .
          ?plan a campy:Plan ; campy:plan_id ?pid .
          OPTIONAL { ?h campy:requires_file_read ?file_read }
          OPTIONAL { ?plan campy:goal ?goal }
          OPTIONAL { ?plan campy:domain ?domain }
          OPTIONAL { ?plan campy:skills_json ?skills }
          OPTIONAL { ?plan campy:TARGETS ?q . ?q campy:quest_id ?quest }
          OPTIONAL { ?g campy:REVIEW_FOR ?plan ; campy:graph_id ?graph }
          OPTIONAL {
            ?h campy:REPLIES_TO ?prior .
            ?prior campy:HANDOFF_FOR_PLAN ?plan ; campy:handoff_id ?parent ; campy:status ?state .
            OPTIONAL { ?prior campy:outcome ?outcome }
          }
        } LIMIT 2
        """),
    NamedQuery(
        name="review.history", params=("target",), mutating=False,
        description="Resolve a local plan, handoff or parent task to its bounded delivery history",
        cypher="// Read graph context anchored at a plan or card",
        sparql="""
        SELECT DISTINCT ?pid ?goal ?gid ?hid ?agent ?original ?state ?parent ?outcome ?created ?reason WHERE {
          { ?anchor campy:handoff_id ?target ; campy:HANDOFF_FOR_PLAN ?p }
          UNION { ?p a campy:Plan ; campy:plan_id ?target }
          UNION { ?t campy:task_id ?target ; campy:TASK_OF ?graph . ?graph campy:REVIEW_FOR ?p }
          ?p campy:plan_id ?pid ; campy:goal ?goal .
          OPTIONAL { ?g campy:REVIEW_FOR ?p ; campy:graph_id ?gid }
          OPTIONAL {
            ?card campy:HANDOFF_FOR_PLAN ?p ; campy:handoff_id ?hid ; campy:status ?state ;
                  campy:to_agent ?agent ; campy:created_at ?created .
            OPTIONAL { ?card campy:ORIGINALLY_ASSIGNED_TO ?first . ?first campy:agent_id ?original }
            OPTIONAL { ?card campy:REPLIES_TO ?prev . ?prev campy:handoff_id ?parent }
            OPTIONAL { ?card campy:outcome ?outcome }
            OPTIONAL { ?card campy:needs_human_reason ?reason }
          }
        } ORDER BY DESC(?created) LIMIT 17
        """),
    NamedQuery(
        name="review.recover_quota", params=("hid","old","reason"), mutating=True,
        description="Reclassify a verified managed primary failure after an adapter upgrade",
        cypher="// Update the reason without reopening the handoff",
        sparql="""
        DELETE { ?h campy:needs_human_reason ?old }
        INSERT { ?h campy:needs_human_reason ?reason }
        WHERE { ?h campy:handoff_id ?hid ; campy:status "NEEDS_HUMAN" ; campy:needs_human_reason ?old .
                ?r campy:PRIMARY_REVIEW ?h }
        """),
    NamedQuery(
        name="review.start", params=("plan", "pid", "graph", "gid", "review", "rid", "receipt",
                                    "cid", "goal", "policy", "now", "owner", "domain", "skills"), mutating=True,
        description="Atomically anchor an authorized review and receipt dependency on a new plan",
        cypher="// Initialize review graph, its contribution, and return receipt only once",
        sparql="""
        INSERT {
          ?plan a campy:Plan ; campy:plan_id ?pid ; campy:goal ?goal ; campy:status "active" ;
                campy:source "handoff_board" ; campy:created_at ?now ;
                campy:domain ?domain ; campy:skills_json ?skills .
          ?graph a campy:TaskGraph ; campy:graph_id ?gid ; campy:label ?goal ; campy:version 1 ;
                 campy:owner ?owner ; campy:status "active" ; campy:created_at ?now ;
                 campy:REVIEW_FOR ?plan .
          ?review a campy:TaskNode ; campy:task_id ?rid ; campy:label "Independent review" ;
                  campy:status "active" ; campy:owner ?owner ; campy:description ?policy ;
                  campy:TASK_OF ?graph .
          ?receipt a campy:TaskNode ; campy:task_id ?cid ; campy:label "Requester receipt" ;
                   campy:status "pending" ; campy:owner ?owner ; campy:TASK_OF ?graph ;
                   campy:DEPENDS_ON ?review .
        } WHERE {
          FILTER NOT EXISTS { ?p campy:plan_id ?pid }
          FILTER NOT EXISTS { ?g campy:graph_id ?gid }
          FILTER NOT EXISTS { ?t campy:task_id ?existing FILTER(?existing IN (?rid, ?cid)) }
        }
        """),
    NamedQuery(
        name="review.context", params=("pid", "pending"), optional_params=("pid",), mutating=False,
        description="Recover review context, delivery IDs and receipt state from the plan",
        cypher="// Match the task graph, contribution and receipt for each selected plan",
        sparql="""
        SELECT ?plan_id ?graph_id ?policy ?review_state ?receipt_state ?accepted ?ack
               ?primary ?fallback ?callback ?goal WHERE {
          ?g campy:REVIEW_FOR ?p ; campy:graph_id ?graph_id .
          ?p campy:plan_id ?plan_id ; campy:goal ?goal .
          FILTER(!BOUND(?pid) || ?plan_id = ?pid)
          ?c campy:TASK_OF ?g ; campy:DEPENDS_ON ?r ; campy:status ?receipt_state .
          FILTER(!?pending || ?receipt_state != "complete")
          ?r campy:TASK_OF ?g ; campy:description ?policy ; campy:status ?review_state .
          OPTIONAL { ?r campy:result ?accepted }
          OPTIONAL { ?c campy:result ?ack }
          OPTIONAL { ?r campy:PRIMARY_REVIEW ?first . ?first campy:handoff_id ?primary }
          OPTIONAL { ?r campy:FALLBACK_REVIEW ?second . ?second campy:handoff_id ?fallback }
          OPTIONAL { ?c campy:REVIEW_RETURN ?last . ?last campy:handoff_id ?callback }
        }
        """),
    NamedQuery(
        name="review.link", params=("pid","hid","role"), mutating=True,
        description="Attach one card per stage to the contribution or receipt in its own plan",
        cypher="// Link the card issued for this stage",
        sparql="""
        INSERT { ?node ?edge ?h } WHERE {
          ?g campy:REVIEW_FOR ?p .
          ?p campy:plan_id ?pid .
          ?h campy:HANDOFF_FOR_PLAN ?p ; campy:handoff_id ?hid .
          ?c campy:TASK_OF ?g ; campy:DEPENDS_ON ?r .
          ?r campy:TASK_OF ?g .
          BIND(IF(?role="callback", ?c, ?r) AS ?node)
          BIND(IF(?role="callback", campy:REVIEW_RETURN,
                  IF(?role="primary", campy:PRIMARY_REVIEW, campy:FALLBACK_REVIEW)) AS ?edge)
          FILTER NOT EXISTS { ?node ?edge ?prior }
        }
        """),
    NamedQuery(
        name="review.managed", params=("hid",), mutating=False,
        description="Prevent manual retries of cards owned by a review graph",
        cypher="// Check for a review plan",
        sparql="""SELECT ?g WHERE {
          ?h campy:handoff_id ?hid ; campy:HANDOFF_FOR_PLAN ?p . ?g campy:REVIEW_FOR ?p
        } LIMIT 1"""),
]
