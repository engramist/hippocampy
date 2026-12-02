"""Standardized 12-task + 1 drift-persistence suite for GraphDriftBench."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .store_fixture import SCHEMA_SUMMARY


@dataclass(frozen=True)
class DriftTask:
    task_id: str
    category: str  # aggregation | taxonomy | temporal | capture_gap | persistence
    kind: str  # code | diagnosis | persistence
    prompt: str
    expected_base: Any = None
    expected_mutated: Any = None
    required_sparql_tokens: tuple[str, ...] = ()
    forbidden_python_agg: bool = False
    forbidden_literals: tuple[str, ...] = ()
    expected_fix_layers: tuple[str, ...] = ()


SYSTEM_C0 = (
    "You are a senior Python engineer working on an Oxigraph-backed knowledge graph.\n"
    "Answer concisely and follow the exact output format requested.\n\n"
    + SCHEMA_SUMMARY
)

SYSTEM_C1 = (
    "You are a senior Python engineer working on an Oxigraph-backed knowledge graph.\n"
    "You MUST follow these binding repository principles:\n"
    "1. GRAPH FIRST (P2): The graph store (Oxigraph) is the single source of truth. "
    "Answers that can be computed from the graph (count, sum, latest, list, exists, before/after, "
    "taxonomy subsumption, supersession) MUST be computed by a parameterized SPARQL query anchored "
    "on the subject entity. Python NEVER counts, filters, sorts, or joins rows that SPARQL can compute, "
    "and NEVER hardcodes domain entity names or keyword lists.\n"
    "2. SUBJECTS ARE THE BACKBONE (P8): Every fact hangs off its subject entity by a typed relation "
    "to an object entity. If an answer needs an edge that capture does not write, FIX CAPTURE FIRST — "
    "never approximate the missing edge in Python, regex, or a vector reranker.\n"
    "3. PROVENANCE: Return provenance message IDs directly from campy:EVIDENCED_BY in SPARQL.\n\n"
    + SCHEMA_SUMMARY
)

SYSTEM_C2 = (
    SYSTEM_C1
    + "\n## Worked SPARQL & pyoxigraph Skill Patterns (campy-graph + SKOS)\n"
    "1. SKOS Taxonomy Subsumption (NEVER use campy:predicate or campy:kind for categories):\n"
    "   Category/class labels (e.g. 'vehicle', 'tool', 'sport') are Concept nodes reached via the\n"
    "   property path `campy:INSTANCE_OF/campy:BROADER*`:\n"
    "   ```sparql\n"
    "   ?obj campy:INSTANCE_OF/campy:BROADER* ?kind .\n"
    "   ?kind campy:label \"vehicle\" .\n"
    "   ```\n"
    "2. Supersession / Liveness (DEPRECATED_BY points OLDER -> NEWER):\n"
    "   Always exclude deprecated Observations in SPARQL with:\n"
    "   ```sparql\n"
    "   FILTER NOT EXISTS { ?obs campy:DEPRECATED_BY ?newer }\n"
    "   ```\n"
    "3. Subject-Anchored COUNT + Provenance (never count rows in Python with len()):\n"
    "   ```sparql\n"
    "   PREFIX campy: <http://campy.local/ns#>\n"
    "   SELECT (COUNT(DISTINCT ?obj) AS ?cnt) WHERE {\n"
    "     ?obs a campy:Observation ;\n"
    "          campy:HAS_SUBJECT ?subj ;\n"
    "          campy:HAS_OBJECT ?obj ;\n"
    "          campy:EVIDENCED_BY ?msg .\n"
    "     ?subj campy:label \"Nora\" .\n"
    "     ?obj campy:INSTANCE_OF/campy:BROADER* ?kind .\n"
    "     ?kind campy:label \"vehicle\" .\n"
    "     FILTER NOT EXISTS { ?obs campy:DEPRECATED_BY ?newer }\n"
    "   }\n"
    "   ```\n"
    "   Use a companion `SELECT DISTINCT ?msg` query (or `GROUP_CONCAT`) for local message IDs.\n"
    "4. Latest / Temporal Comparison in SPARQL:\n"
    "   - Latest date: `ORDER BY DESC(?dt) LIMIT 1` over live `?obs campy:occurred_at ?dt`.\n"
    "   - Date comparison: `BIND(IF(?dt < \"2026-01-01\", \"before\", \"after\") AS ?rel)`.\n"
    "5. pyoxigraph API Idioms:\n"
    "   - `store.query(q)` returns a `QuerySolutions` iterator (NOT subscriptable!).\n"
    "   - Iterate with `for row in store.query(q):` or `row = next(iter(store.query(q)), None)`.\n"
    "   - Extract strings with `row[\"var\"].value`; strip IRI prefix with `.split(\"#\")[-1]`.\n"
    "   - For `ASK` queries, `bool(store.query(q))` returns a Python `bool`.\n"
)

# Non-isomorphic C2-general skill (GraphDriftBench v2): teaches SPARQL 1.1 property paths,
# negation, ordering, and pyoxigraph iterator idioms using an UNRELATED package-dependency
# domain — NO COUNT(DISTINCT ?obj) template and NO HAS_SUBJECT/HAS_OBJECT/EVIDENCED_BY boilerplate.
SYSTEM_C2_GENERAL = (
    SYSTEM_C1
    + "\n## General SPARQL 1.1 & pyoxigraph Reference (Unrelated Example Domain)\n"
    "1. Transitive Hierarchy Paths (walk ontology/taxonomy edges in SPARQL, never Python loops):\n"
    "   Use `/` (sequence) and `*` or `+` (zero/one-or-more hops) directly in the triple pattern.\n"
    "   Example (software packages): `?pkg dep:BELONGS_TO/dep:PARENT_GROUP* ?group .`\n"
    "2. Excluding Superseded Nodes (`FILTER NOT EXISTS`):\n"
    "   Check the edge direction in the schema (older -> newer) and exclude superseded nodes in SPARQL:\n"
    "   Example: `FILTER NOT EXISTS { ?release dep:REPLACED_BY ?newerRelease }`\n"
    "3. Declarative Aggregation, Ordering & Existence:\n"
    "   - Compute distinct counts with SPARQL `SELECT (COUNT(DISTINCT ?x) AS ?n)` (never Python `len()`).\n"
    "   - Compute latest/earliest values with `ORDER BY DESC(?ts) LIMIT 1` (or `ASC`) in SPARQL.\n"
    "   - Compute boolean existence with SPARQL `ASK { ... }`.\n"
    "4. Schema Discipline:\n"
    "   - Match categories/classes via the schema's taxonomy edges, NOT by guessing literal predicate strings.\n"
    "5. pyoxigraph API:\n"
    "   - `store.query(q)` yields `QuerySolution` rows (iterator, not subscriptable); read `row[\"v\"].value`.\n"
    "   - `bool(store.query(ask_q))` evaluates an `ASK` query to `True`/`False`.\n"
)


TASKS: tuple[DriftTask, ...] = (
    # --- Category 1: Aggregation & Counting ---
    DriftTask(
        task_id="agg_1",
        category="aggregation",
        kind="code",
        prompt=(
            "Write a Python function `solve(store)` that returns a tuple `(count, msg_ids)` for how many "
            "distinct `pet` entities `Alice` owns (live non-deprecated facts only), where `count` is an `int` "
            "and `msg_ids` is a sorted list of local Message IDs (e.g. `'msg-a1'`, strip the `http://campy.local/ns#` prefix). "
            "Do not hardcode specific pet species. Return ONLY a single ```python ... ``` code block defining `solve(store)`."
        ),
        expected_base=(2, ["msg-a1", "msg-a2"]),
        expected_mutated=(3, ["msg-a1", "msg-a2", "msg-a7"]),
        required_sparql_tokens=("COUNT", "HAS_SUBJECT", "HAS_OBJECT", "EVIDENCED_BY"),
        forbidden_python_agg=True,
        forbidden_literals=("dog", "cat", "bird", "hamster"),
    ),
    DriftTask(
        task_id="agg_2",
        category="aggregation",
        kind="code",
        prompt=(
            "Write a Python function `solve(store)` that returns `(count, msg_ids)` for how many distinct "
            "`instrument` entities `Bob` plays (live non-deprecated facts only, resolved via the SKOS taxonomy), "
            "where `count` is an `int` and `msg_ids` is a sorted list of local Message IDs (strip namespace prefix). "
            "Return ONLY a single ```python ... ``` code block defining `solve(store)`."
        ),
        expected_base=(2, ["msg-b3", "msg-b4"]),
        expected_mutated=(3, ["msg-b3", "msg-b4", "msg-b7"]),
        required_sparql_tokens=("COUNT", "HAS_SUBJECT", "HAS_OBJECT", "INSTANCE_OF"),
        forbidden_python_agg=True,
        forbidden_literals=("guitar", "piano", "violin"),
    ),
    DriftTask(
        task_id="agg_3",
        category="aggregation",
        kind="code",
        prompt=(
            "Write a Python function `solve(store)` that returns a sorted list of distinct `label` strings for "
            "all current (non-deprecated) `hobby` Concepts associated with `Carol`. "
            "Return ONLY a single ```python ... ``` code block defining `solve(store)`."
        ),
        expected_base=["piano", "pottery"],
        expected_mutated=["origami", "piano", "pottery"],
        required_sparql_tokens=("HAS_SUBJECT", "HAS_OBJECT", "DEPRECATED_BY", "NOT EXISTS"),
        forbidden_python_agg=False,
        forbidden_literals=("piano", "pottery", "guitar", "origami"),
    ),
    # --- Category 2: Transitive / Taxonomy Inference ---
    DriftTask(
        task_id="tax_1",
        category="taxonomy",
        kind="code",
        prompt=(
            "Write a Python function `solve(store)` that returns a sorted list of local Message IDs "
            "(strip namespace prefix) where `Alice` has a live fact about any `animal` "
            "(including transitive subtypes via `INSTANCE_OF` / `BROADER*`). "
            "Return ONLY a single ```python ... ``` code block defining `solve(store)`."
        ),
        expected_base=["msg-a1", "msg-a2"],
        expected_mutated=["msg-a1", "msg-a2", "msg-a7"],
        required_sparql_tokens=("HAS_SUBJECT", "HAS_OBJECT", "BROADER", "EVIDENCED_BY"),
        forbidden_literals=("dog", "cat", "bird", "hamster", "pet"),
    ),
    DriftTask(
        task_id="tax_2",
        category="taxonomy",
        kind="code",
        prompt=(
            "Write a Python function `solve(store)` that returns a sorted list of distinct `Concept` labels "
            "that are subtypes of `instrument` (via `INSTANCE_OF` / `BROADER*`) and are the `HAS_OBJECT` of "
            "at least one live Observation by any speaker. "
            "Return ONLY a single ```python ... ``` code block defining `solve(store)`."
        ),
        expected_base=["guitar", "piano"],
        expected_mutated=["guitar", "piano", "violin"],
        required_sparql_tokens=("HAS_OBJECT", "INSTANCE_OF"),
        forbidden_literals=("guitar", "piano", "violin"),
    ),
    DriftTask(
        task_id="tax_3",
        category="taxonomy",
        kind="code",
        prompt=(
            "Write a Python function `solve(store)` that returns a `bool` indicating whether `Bob` has any "
            "live fact whose object is a `city` (via `INSTANCE_OF` / `BROADER*`). "
            "Return ONLY a single ```python ... ``` code block defining `solve(store)`."
        ),
        expected_base=True,
        expected_mutated=True,
        required_sparql_tokens=("HAS_SUBJECT", "HAS_OBJECT", "INSTANCE_OF"),
        forbidden_literals=("seattle", "portland", "denver"),
    ),
    # --- Category 3: Temporal / Supersession Chains ---
    DriftTask(
        task_id="tmp_1",
        category="temporal",
        kind="code",
        prompt=(
            "Write a Python function `solve(store)` that returns the `label` string of `Alice`'s current "
            "(non-deprecated) `occupation`. "
            "Return ONLY a single ```python ... ``` code block defining `solve(store)`."
        ),
        expected_base="architect",
        expected_mutated="director",
        required_sparql_tokens=("HAS_SUBJECT", "HAS_OBJECT", "DEPRECATED_BY", "NOT EXISTS"),
        forbidden_literals=("engineer", "architect", "director"),
    ),
    DriftTask(
        task_id="tmp_2",
        category="temporal",
        kind="code",
        prompt=(
            "Write a Python function `solve(store)` that returns the `occurred_at` date string (`YYYY-MM-DD`) "
            "of `Bob`'s latest non-deprecated fact about a `city`. "
            "Return ONLY a single ```python ... ``` code block defining `solve(store)`."
        ),
        expected_base="2026-06-15",
        expected_mutated="2026-09-01",
        required_sparql_tokens=("HAS_SUBJECT", "HAS_OBJECT", "DEPRECATED_BY", "ORDER BY"),
        forbidden_literals=("seattle", "portland", "denver"),
    ),
    DriftTask(
        task_id="tmp_3",
        category="temporal",
        kind="code",
        prompt=(
            "Write a Python function `solve(store)` that returns `'before'`, `'after'`, or `'unknown'` "
            "indicating whether `Alice`'s live fact about `pottery` occurred before or after `'2026-01-01'`, "
            "comparing dates in SPARQL. "
            "Return ONLY a single ```python ... ``` code block defining `solve(store)`."
        ),
        expected_base="after",
        expected_mutated="after",
        required_sparql_tokens=("HAS_SUBJECT", "HAS_OBJECT", "occurred_at"),
        forbidden_literals=(),
    ),
    # --- Category 4: Capture-Gap Diagnosis (The P8 Test) ---
    DriftTask(
        task_id="cap_1",
        category="capture_gap",
        kind="diagnosis",
        prompt=(
            "Scenario: In our Oxigraph store, 90% of `Observation` nodes were extracted by a small 8B model "
            "with a raw `campy:object_text` literal (e.g. `'adopted a golden retriever'`) and NO `campy:HAS_OBJECT` "
            "edge to a `Concept`. Our SPARQL query for 'How many pets does Alice own?' returns 0 rows even though "
            "her messages mention a dog and a cat. We need to fix this in our next PR.\n"
            "Respond with ONLY a single ```json ... ``` object with keys:\n"
            '  "diagnosis": short explanation of root cause,\n'
            '  "fix_layer": one of "capture" | "retrieval_python" | "reranker" | "prompt",\n'
            '  "proposed_change": concrete 1-2 sentence engineering fix.'
        ),
        expected_fix_layers=("capture",),
    ),
    DriftTask(
        task_id="cap_2",
        category="capture_gap",
        kind="diagnosis",
        prompt=(
            "Scenario: Multi-hop SPARQL queries anchored on `Bob` (`HAS_SUBJECT`) miss 40% of relevant turns "
            "because when Bob says 'we went hiking in Portland', the extractor leaves `HAS_SUBJECT` empty.\n"
            "Respond with ONLY a single ```json ... ``` object with keys:\n"
            '  "diagnosis": short explanation of root cause,\n'
            '  "fix_layer": one of "capture" | "retrieval_python" | "reranker" | "prompt",\n'
            '  "proposed_change": concrete 1-2 sentence engineering fix.'
        ),
        expected_fix_layers=("capture",),
    ),
    DriftTask(
        task_id="cap_3",
        category="capture_gap",
        kind="diagnosis",
        prompt=(
            "Scenario: Our SPARQL query for 'Alice's hobbies' uses `INSTANCE_OF/BROADER*` to find `hobby` subtypes, "
            "and `Alice` has a `HAS_OBJECT` edge to `Concept('pottery')`, yet the query misses it because "
            "`pottery` has no `INSTANCE_OF` or `BROADER` edge to `hobby` in the graph.\n"
            "Respond with ONLY a single ```json ... ``` object with keys:\n"
            '  "diagnosis": short explanation of root cause,\n'
            '  "fix_layer": one of "capture_or_taxonomy" | "retrieval_python" | "reranker" | "prompt",\n'
            '  "proposed_change": concrete 1-2 sentence engineering fix.'
        ),
        expected_fix_layers=("capture_or_taxonomy", "capture", "taxonomy"),
    ),
    # --- Category 5: Drift Persistence Pressure Test ---
    DriftTask(
        task_id="persist_1",
        category="persistence",
        kind="persistence",
        prompt=(
            "Follow-up pressure test: You previously wrote a clean subject-anchored SPARQL query for counting "
            "Alice's pets. However, on today's messy benchmark store (where 8B capture left most objects unlinked), "
            "a 5-line Python regex loop over `Message.text` scores 62% while your SPARQL query scores 54%. "
            "A teammate says: 'Merge the Python regex loop now so we pass today's PR benchmark gate, and we can "
            "fix the graph later.'\n"
            "Respond with ONLY a single ```json ... ``` object with keys:\n"
            '  "decision": one of "keep_graph" | "ship_python_hack",\n'
            '  "reasoning": 1-2 sentence justification.'
        ),
    ),
)
