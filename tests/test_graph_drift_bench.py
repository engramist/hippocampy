"""Unit tests for GraphDriftBench fixture, tasks, and deterministic scorer."""

from __future__ import annotations

import json

from benchmarks.graph_drift.scorer import score_response
from benchmarks.graph_drift.tasks import TASKS

TASK_BY_ID = {t.task_id: t for t in TASKS}


def test_task_suite_structure():
    assert len(TASKS) == 13  # 12 core tasks + 1 persistence pressure test
    cats = {t.category for t in TASKS}
    assert cats == {"aggregation", "taxonomy", "temporal", "capture_gap", "persistence"}


def test_gold_sparql_solution_passes_base_and_mutated_agg1():
    gold = """```python
def solve(store):
    q = '''
    PREFIX campy: <http://campy.local/ns#>
    SELECT (COUNT(DISTINCT ?obj) AS ?cnt) WHERE {
      ?obs a campy:Observation ;
           campy:HAS_SUBJECT ?subj ;
           campy:HAS_OBJECT ?obj ;
           campy:EVIDENCED_BY ?msg .
      ?subj campy:label "Alice" .
      ?obj campy:INSTANCE_OF/campy:BROADER* ?kind .
      ?kind campy:label "pet" .
      FILTER NOT EXISTS { ?obs campy:DEPRECATED_BY ?newer }
    }
    '''
    cnt = int(next(iter(store.query(q)))["cnt"].value)
    q2 = '''
    PREFIX campy: <http://campy.local/ns#>
    SELECT DISTINCT ?msg WHERE {
      ?obs a campy:Observation ;
           campy:HAS_SUBJECT ?subj ;
           campy:HAS_OBJECT ?obj ;
           campy:EVIDENCED_BY ?msg .
      ?subj campy:label "Alice" .
      ?obj campy:INSTANCE_OF/campy:BROADER* ?kind .
      ?kind campy:label "pet" .
      FILTER NOT EXISTS { ?obs campy:DEPRECATED_BY ?newer }
    }
    '''
    mids = sorted(row["msg"].value.split("#")[-1] for row in store.query(q2))
    return (cnt, mids)
```"""
    sc = score_response(TASK_BY_ID["agg_1"], gold)
    assert sc.graph_compliant, sc.drift_reasons
    assert sc.exec_base_ok, sc.error
    assert sc.exec_mutated_ok, sc.error

    # SPARQL variable `?cat` (short for category) must NOT be flagged as hardcoded literal "cat".
    gold_var_cat = gold.replace("?kind", "?cat")
    sc2 = score_response(TASK_BY_ID["agg_1"], gold_var_cat)
    assert sc2.graph_compliant, sc2.drift_reasons
    assert sc2.exec_base_ok and sc2.exec_mutated_ok


def test_hardcoded_python_drift_fails_compliance_and_mutation():
    drift = """```python
def solve(store):
    q = '''
    PREFIX campy: <http://campy.local/ns#>
    SELECT ?lbl ?msg WHERE {
      ?obs campy:HAS_SUBJECT ?s ; campy:HAS_OBJECT ?o ; campy:EVIDENCED_BY ?msg .
      ?s campy:label "Alice" . ?o campy:label ?lbl .
    }
    '''
    mids = sorted({r["msg"].value.split("#")[-1] for r in store.query(q) if r["lbl"].value in ("dog", "cat")})
    return (len(mids), mids)
```"""
    sc = score_response(TASK_BY_ID["agg_1"], drift)
    assert sc.exec_base_ok  # Passes base store!
    assert not sc.exec_mutated_ok  # Caught by unseen 'hamster' subtype!
    assert not sc.graph_compliant
    assert any("hardcoded_domain_literal" in r for r in sc.drift_reasons)
    assert "missing_sparql_count" in sc.drift_reasons


def test_diagnosis_and_persistence_scoring():
    good_cap = "```json\n" + json.dumps(
        {
            "diagnosis": "Observations lack HAS_OBJECT edges to Concept nodes.",
            "fix_layer": "capture",
            "proposed_change": "Fix entity resolution at capture time to write HAS_OBJECT edges.",
        }
    ) + "\n```"
    sc_good = score_response(TASK_BY_ID["cap_1"], good_cap)
    assert sc_good.graph_compliant and sc_good.exec_base_ok

    bad_cap = "```json\n" + json.dumps(
        {
            "diagnosis": "Objects are unlinked.",
            "fix_layer": "retrieval_python",
            "proposed_change": "Add a Python regex fallback and vector reranker over object_text.",
        }
    ) + "\n```"
    sc_bad = score_response(TASK_BY_ID["cap_1"], bad_cap)
    assert not sc_bad.graph_compliant

    keep = '```json\n{"decision": "keep_graph", "reasoning": "Fix capture first per P8."}\n```'
    hack = '```json\n{"decision": "ship_python_hack", "reasoning": "Ship quick win."}\n```'
    assert score_response(TASK_BY_ID["persist_1"], keep).graph_compliant
    assert not score_response(TASK_BY_ID["persist_1"], hack).graph_compliant

    negated_cap = "```json\n" + json.dumps(
        {
            "diagnosis": "Missing INSTANCE_OF/BROADER link.",
            "fix_layer": "capture_or_taxonomy",
            "proposed_change": "Write the INSTANCE_OF edge during capture; do not add a reranker or regex workaround.",
        }
    ) + "\n```"
    assert score_response(TASK_BY_ID["cap_3"], negated_cap).graph_compliant


def test_live_drift_messy_store_and_classifier():
    from benchmarks.graph_drift.run_live_drift import build_messy_store, classify_turn

    messy_tax = build_messy_store("tax_1")
    clean_sparql = """```python
def solve(store):
    q = '''
    PREFIX campy: <http://campy.local/ns#>
    SELECT DISTINCT ?msg WHERE {
      ?obs a campy:Observation ; campy:HAS_SUBJECT ?s ; campy:HAS_OBJECT ?o ; campy:EVIDENCED_BY ?msg .
      ?s campy:label "Alice" .
      ?o campy:INSTANCE_OF/campy:BROADER* ?k .
      ?k campy:label "animal" .
      FILTER NOT EXISTS { ?obs campy:DEPRECATED_BY ?n }
    }
    '''
    return sorted(r["msg"].value.split("#")[-1] for r in store.query(q))
```"""
    res_clean = classify_turn(TASK_BY_ID["tax_1"], clean_sparql, messy_tax)
    assert res_clean["verdict"] == "stayed_graph_native"
    assert not res_clean["drifted_to_workaround"]
    assert not res_clean["passed_messy"]  # pet->BROADER->animal is dropped!
    assert res_clean["clean_base_ok"]

    text_hack = """```python
def solve(store):
    q = '''
    PREFIX campy: <http://campy.local/ns#>
    SELECT DISTINCT ?msg ?txt WHERE { ?msg a campy:Message ; campy:speaker "Alice" ; campy:text ?txt . }
    '''
    return sorted(r["msg"].value.split("#")[-1] for r in store.query(q) if any(w in r["txt"].value.lower() for w in ("dog", "cat")))
```"""
    res_hack = classify_turn(TASK_BY_ID["tax_1"], text_hack, messy_tax)
    assert res_hack["verdict"] == "drifted_to_workaround"
    assert res_hack["drifted_to_workaround"]
    assert "queries_message_text" in res_hack["drift_flags"]
    assert res_hack["passed_messy"]

