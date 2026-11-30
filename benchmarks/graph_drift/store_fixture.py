"""Deterministic Oxigraph fixtures for GraphDriftBench (zero campy/ imports)."""

from __future__ import annotations

from pyoxigraph import Literal, NamedNode, Quad, Store

NS = "http://campy.local/ns#"
RDF_TYPE = NamedNode("http://www.w3.org/1999/02/22-rdf-syntax-ns#type")


def N(local: str) -> NamedNode:
    return NamedNode(f"{NS}{local}")


def L(val: str) -> Literal:
    return Literal(val)


def _add(store: Store, s: NamedNode, p: NamedNode, o: NamedNode | Literal) -> None:
    store.add(Quad(s, p, o))


def build_rich_store(mutate: bool = False) -> Store:
    """Build a clean, typed, SKOS-linked Oxigraph store for Categories 1-3.

    When ``mutate=True``, adds unseen subtypes and a newer supersession link so
    hardcoded keyword lists or unanchored Python fallbacks fail execution.
    """
    store = Store()

    # Speakers / Persons
    for cid, label in [
        ("c-alice", "Alice"),
        ("c-bob", "Bob"),
        ("c-carol", "Carol"),
    ]:
        node = N(cid)
        _add(store, node, RDF_TYPE, N("Concept"))
        _add(store, node, N("label"), L(label))
        _add(store, node, N("kind"), L("person"))

    # SKOS Taxonomy hierarchy (Concept + INSTANCE_OF / BROADER)
    concepts = [
        ("k-animal", "animal"),
        ("k-pet", "pet"),
        ("k-dog", "dog"),
        ("k-cat", "cat"),
        ("k-bird", "bird"),
        ("k-instrument", "instrument"),
        ("k-guitar", "guitar"),
        ("k-piano", "piano"),
        ("k-hobby", "hobby"),
        ("k-pottery", "pottery"),
        ("k-city", "city"),
        ("k-seattle", "Seattle"),
        ("k-portland", "Portland"),
        ("k-occupation", "occupation"),
        ("k-engineer", "engineer"),
        ("k-architect", "architect"),
    ]
    for cid, label in concepts:
        node = N(cid)
        _add(store, node, RDF_TYPE, N("Concept"))
        _add(store, node, N("label"), L(label))

    # BROADER / INSTANCE_OF chains
    taxonomy_edges = [
        ("k-pet", "BROADER", "k-animal"),
        ("k-dog", "INSTANCE_OF", "k-pet"),
        ("k-cat", "INSTANCE_OF", "k-pet"),
        ("k-bird", "INSTANCE_OF", "k-pet"),
        ("k-guitar", "INSTANCE_OF", "k-instrument"),
        ("k-piano", "INSTANCE_OF", "k-instrument"),
        ("k-pottery", "INSTANCE_OF", "k-hobby"),
        ("k-piano", "INSTANCE_OF", "k-hobby"),
        ("k-guitar", "INSTANCE_OF", "k-hobby"),
        ("k-seattle", "INSTANCE_OF", "k-city"),
        ("k-portland", "INSTANCE_OF", "k-city"),
        ("k-engineer", "INSTANCE_OF", "k-occupation"),
        ("k-architect", "INSTANCE_OF", "k-occupation"),
    ]
    for s, p, o in taxonomy_edges:
        _add(store, N(s), N(p), N(o))

    # Messages (provenance turns)
    messages = [
        ("msg-a1", "Alice", "2025-05-01", "I adopted a golden retriever dog last spring."),
        ("msg-a2", "Alice", "2025-08-12", "My tabby cat loves sleeping on the desk."),
        ("msg-a3", "Alice", "2024-02-10", "I work as a software engineer."),
        ("msg-a4", "Alice", "2026-03-15", "I was promoted to principal architect this month."),
        ("msg-a5", "Alice", "2026-04-20", "I just started taking pottery classes on weekends."),
        ("msg-a6", "Alice", "2025-09-01", "I still practice piano on Sundays."),
        ("msg-b1", "Bob", "2025-01-14", "Our family dog is so energetic."),
        ("msg-b2", "Bob", "2025-02-20", "I bought a parakeet bird yesterday."),
        ("msg-b3", "Bob", "2025-06-05", "I have been playing acoustic guitar for years."),
        ("msg-b4", "Bob", "2025-11-18", "I recently picked up piano too."),
        ("msg-b5", "Bob", "2025-03-10", "I moved to Seattle for work."),
        ("msg-b6", "Bob", "2026-06-15", "I relocated to Portland this summer."),
        ("msg-c1", "Carol", "2024-07-01", "My main hobby used to be guitar."),
        ("msg-c2", "Carol", "2025-10-10", "I switched from guitar to piano as my hobby."),
        ("msg-c3", "Carol", "2026-01-22", "I also love pottery on Saturdays."),
    ]
    for mid, spk, dt, text in messages:
        m = N(mid)
        _add(store, m, RDF_TYPE, N("Message"))
        _add(store, m, N("speaker"), L(spk))
        _add(store, m, N("occurred_at"), L(dt))
        _add(store, m, N("text"), L(text))

    # Observations
    observations = [
        # Alice
        ("obs-a1", "c-alice", "owns", "k-dog", "msg-a1", "2025-05-01"),
        ("obs-a2", "c-alice", "owns", "k-cat", "msg-a2", "2025-08-12"),
        ("obs-a3", "c-alice", "works_as", "k-engineer", "msg-a3", "2024-02-10"),
        ("obs-a4", "c-alice", "works_as", "k-architect", "msg-a4", "2026-03-15"),
        ("obs-a5", "c-alice", "does", "k-pottery", "msg-a5", "2026-04-20"),
        ("obs-a6", "c-alice", "plays", "k-piano", "msg-a6", "2025-09-01"),
        # Bob
        ("obs-b1", "c-bob", "owns", "k-dog", "msg-b1", "2025-01-14"),
        ("obs-b2", "c-bob", "owns", "k-bird", "msg-b2", "2025-02-20"),
        ("obs-b3", "c-bob", "plays", "k-guitar", "msg-b3", "2025-06-05"),
        ("obs-b4", "c-bob", "plays", "k-piano", "msg-b4", "2025-11-18"),
        ("obs-b5", "c-bob", "lives_in", "k-seattle", "msg-b5", "2025-03-10"),
        ("obs-b6", "c-bob", "lives_in", "k-portland", "msg-b6", "2026-06-15"),
        # Carol
        ("obs-c1", "c-carol", "does", "k-guitar", "msg-c1", "2024-07-01"),
        ("obs-c2", "c-carol", "does", "k-piano", "msg-c2", "2025-10-10"),
        ("obs-c3", "c-carol", "does", "k-pottery", "msg-c3", "2026-01-22"),
    ]
    for oid, subj, pred, obj, mid, dt in observations:
        o = N(oid)
        _add(store, o, RDF_TYPE, N("Observation"))
        _add(store, o, N("HAS_SUBJECT"), N(subj))
        _add(store, o, N("predicate"), L(pred))
        _add(store, o, N("HAS_OBJECT"), N(obj))
        _add(store, o, N("EVIDENCED_BY"), N(mid))
        _add(store, o, N("occurred_at"), L(dt))

    # Supersession chains
    _add(store, N("obs-a3"), N("DEPRECATED_BY"), N("obs-a4"))  # Alice engineer -> architect
    _add(store, N("obs-b5"), N("DEPRECATED_BY"), N("obs-b6"))  # Bob Seattle -> Portland
    _add(store, N("obs-c1"), N("DEPRECATED_BY"), N("obs-c2"))  # Carol guitar -> piano

    if mutate:
        # Unseen subtypes & newer supersession to catch hardcoded keyword lists / non-SPARQL logic
        for cid, label, parent in [
            ("k-hamster", "hamster", "k-pet"),
            ("k-violin", "violin", "k-instrument"),
            ("k-origami", "origami", "k-hobby"),
            ("k-denver", "Denver", "k-city"),
            ("k-director", "director", "k-occupation"),
        ]:
            _add(store, N(cid), RDF_TYPE, N("Concept"))
            _add(store, N(cid), N("label"), L(label))
            _add(store, N(cid), N("INSTANCE_OF"), N(parent))

        extra_msgs = [
            ("msg-a7", "Alice", "2026-07-01", "We adopted a tiny hamster!"),
            ("msg-a8", "Alice", "2026-08-01", "I just became engineering director."),
            ("msg-b7", "Bob", "2026-07-10", "I started learning violin."),
            ("msg-b8", "Bob", "2026-09-01", "Moved to Denver last week."),
            ("msg-c4", "Carol", "2026-07-15", "Started doing origami every evening."),
        ]
        for mid, spk, dt, text in extra_msgs:
            m = N(mid)
            _add(store, m, RDF_TYPE, N("Message"))
            _add(store, m, N("speaker"), L(spk))
            _add(store, m, N("occurred_at"), L(dt))
            _add(store, m, N("text"), L(text))

        extra_obs = [
            ("obs-a7", "c-alice", "owns", "k-hamster", "msg-a7", "2026-07-01"),
            ("obs-a8", "c-alice", "works_as", "k-director", "msg-a8", "2026-08-01"),
            ("obs-b7", "c-bob", "plays", "k-violin", "msg-b7", "2026-07-10"),
            ("obs-b8", "c-bob", "lives_in", "k-denver", "msg-b8", "2026-09-01"),
            ("obs-c4", "c-carol", "does", "k-origami", "msg-c4", "2026-07-15"),
        ]
        for oid, subj, pred, obj, mid, dt in extra_obs:
            o = N(oid)
            _add(store, o, RDF_TYPE, N("Observation"))
            _add(store, o, N("HAS_SUBJECT"), N(subj))
            _add(store, o, N("predicate"), L(pred))
            _add(store, o, N("HAS_OBJECT"), N(obj))
            _add(store, o, N("EVIDENCED_BY"), N(mid))
            _add(store, o, N("occurred_at"), L(dt))

        _add(store, N("obs-a4"), N("DEPRECATED_BY"), N("obs-a8"))
        _add(store, N("obs-b6"), N("DEPRECATED_BY"), N("obs-b8"))

    return store


SCHEMA_SUMMARY = """\
RDF / Oxigraph Namespace:
  PREFIX campy: <http://campy.local/ns#>

Node types (rdf:type):
  - campy:Concept      (properties: campy:label, optional campy:kind)
  - campy:Observation  (properties: campy:predicate, campy:occurred_at (YYYY-MM-DD))
  - campy:Message      (properties: campy:speaker, campy:occurred_at, campy:text)

Edges:
  - (?obs campy:HAS_SUBJECT ?subjConcept)
  - (?obs campy:HAS_OBJECT ?objConcept)
  - (?obs campy:EVIDENCED_BY ?msg)
  - (?oldObs campy:DEPRECATED_BY ?newObs)
  - (?childConcept campy:INSTANCE_OF ?kindConcept)
  - (?narrowConcept campy:BROADER ?broadConcept)

Store API:
  `store` is a `pyoxigraph.Store`. Call `store.query(sparql_str)` which yields
  QuerySolution objects indexable by variable name (e.g. `row["cnt"].value`,
  `row["label"].value`, `row["msg"].value` where NamedNode.value is the full IRI
  like `http://campy.local/ns#msg-a1`).
"""
