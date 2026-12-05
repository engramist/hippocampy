"""Unit tests for the read-only Knowledge Graph Workbench routes (/kg/*)."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from campy.brain.hippocampus.graph.oxigraph_client import OxigraphClient
from web.server import create_app


@pytest.fixture()
def kg_client(tmp_path):
    db = OxigraphClient(tmp_path / "brain.db")
    now = datetime.now(timezone.utc).isoformat()
    db.write_node(
        "Concept",
        {
            "concept_id": "c_oxigraph",
            "text_raw": "Oxigraph",
            "ner_label": "PRODUCT",
            "gist_class": "Software",
            "schema_org_type": "SoftwareApplication",
            "created_at": now,
            "archived": False,
        },
    )
    db.write_node(
        "Concept",
        {
            "concept_id": "c_sparql",
            "text_raw": "SPARQL",
            "ner_label": "TECH",
            "gist_class": "Specification",
            "schema_org_type": "Thing",
            "created_at": now,
            "archived": False,
        },
    )
    app = create_app(db, config={"server": {"auth": "none"}})
    with TestClient(app) as client:
        yield client
    db.close()


def test_kg_health_and_package(kg_client: TestClient):
    r_health = kg_client.get("/kg/health")
    assert r_health.status_code == 200
    assert r_health.json()["status"] == "ok"

    r_pkg = kg_client.get("/kg/package")
    assert r_pkg.status_code == 200
    pkg = r_pkg.json()
    assert pkg["packageVersion"]
    assert pkg["contractVersion"]
    assert "descriptor" in pkg


def test_kg_raw_allowlist_and_404(kg_client: TestClient):
    r_ok = kg_client.get("/kg/raw/ontology/campy-ontology.ttl")
    assert r_ok.status_code == 200
    body = r_ok.json()
    assert body["content_type"] == "text/turtle"
    assert "campy:" in body["content"]

    r_bad = kg_client.get("/kg/raw/../../etc/passwd")
    assert r_bad.status_code == 404


def test_kg_exploration_endpoints(kg_client: TestClient):
    r_scope = kg_client.post("/kg/enterprise-graph/scope:resolve", json={"scope": {}})
    assert r_scope.status_code == 200
    assert "domains" in r_scope.json()

    r_sum = kg_client.post("/kg/enterprise-graph/summary", json={"scope": {}})
    assert r_sum.status_code == 200
    summary = r_sum.json()
    assert "metrics" in summary and "domains" in summary

    r_exp = kg_client.post("/kg/enterprise-graph/explore", json={"scope": {}, "limit": 50})
    assert r_exp.status_code == 200
    exp = r_exp.json()
    assert "resources" in exp and "relationships" in exp

    r_tbl = kg_client.post("/kg/enterprise-graph/table", json={"scope": {}, "limit": 20})
    assert r_tbl.status_code == 200
    assert "columns" in r_tbl.json() and "rows" in r_tbl.json()

    r_tree = kg_client.post("/kg/enterprise-graph/tree", json={"scope": {}})
    assert r_tree.status_code == 200
    assert "roots" in r_tree.json() and "nodes" in r_tree.json()

    r_ask = kg_client.post("/kg/enterprise-graph/ask", json={"scope": {}, "question": "Oxigraph"})
    assert r_ask.status_code == 200
    ask = r_ask.json()
    assert "resources" in ask and "citations" in ask
