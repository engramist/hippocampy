"""
web/routes/kg_workbench.py — Knowledge Graph Workbench read bridge.

Exposes Campy's schema (T-Box synthesized from `campy.brain.hippocampus.schema`)
and live Oxigraph instance data (A-Box queried via SPARQL) through the
read-only REST contract under `/kg/*`.

No shadow stores: all instance counts, nodes, edges, tables, and search results
are queried directly from the Oxigraph store via SPARQL.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import subprocess
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any

from fastapi import FastAPI, HTTPException, Request

from campy.brain.hippocampus.schema import (
    NODE_TABLES,
    PROVENANCE_TABLES,
    REL_TABLES,
)

_logger = logging.getLogger(__name__)

CAMPY_NS = "https://campy.dev/ns#"
CID_BASE = "https://campy.dev/id/"
RDF_NS = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
RDFS_NS = "http://www.w3.org/2000/01/rdf-schema#"
OWL_NS = "http://www.w3.org/2002/07/owl#"
XSD_NS = "http://www.w3.org/2001/XMLSchema#"
SKOS_NS = "http://www.w3.org/2004/02/skos/core#"
SH_NS = "http://www.w3.org/ns/shacl#"
DCTERMS_NS = "http://purl.org/dc/terms/"
PROV_NS = "http://www.w3.org/ns/prov#"

CONTRACT_VERSION = os.environ.get("CAMPY_KG_CONTRACT_VERSION", "campy-graph-exploration-read-v0")

# High-signal instance classes prioritized for bounded A-Box exploration
# (keeps the 300-node canvas focused on knowledge artifacts rather than raw Message rows).
HIGH_SIGNAL_CLASSES = (
    "Concept",
    "Decision",
    "Constraint",
    "Requirement",
    "ActionItem",
    "Lesson",
    "Procedure",
    "Plan",
    "PlanStep",
    "MainQuest",
    "SideQuest",
    "WorkSummary",
    "WorkArtifact",
    "Observation",
    "Rule",
    "Hypothesis",
    "KnowledgeGap",
    "Document",
    "Dataset",
    "Session",
    "GlobalConstraint",
    "GlobalPreference",
    "VictoryCondition",
)

# Semantic module classification for Campy's 57 node tables.
_MODULE_DEFS: dict[str, tuple[str, str, str]] = {
    "mod-memory": (
        "Core Memory",
        "MemoryArtifact",
        "Core semantic memory artifacts: concepts, decisions, constraints, lessons, rules, and observations.",
    ),
    "mod-quests": (
        "Quests & Sessions",
        "QuestContext",
        "Project and session anchors: workspaces, main/side quests, sessions, and messages.",
    ),
    "mod-planning": (
        "Planning & Execution",
        "PlanningArtifact",
        "Plans, plan steps, task graphs, hypotheses, action items, and work summaries.",
    ),
    "mod-documents": (
        "Documents & Datasets",
        "DocumentArtifact",
        "Ingested documents, extracts, tabular datasets, and wiki summaries.",
    ),
    "mod-provenance": (
        "Provenance & Audit",
        "ProvenanceArtifact",
        "Merge events, triggers, ontology types, gist classes, and audit trail nodes.",
    ),
    "mod-arc": (
        "ARC World Model",
        "ArcArtifact",
        "ARC mechanics, grid entities, spatial snapshots, transitions, and learned patterns.",
    ),
}

_TABLE_MODULE_OVERRIDES: dict[str, str] = {
    # Core Memory
    "Concept": "mod-memory",
    "Decision": "mod-memory",
    "Constraint": "mod-memory",
    "Requirement": "mod-memory",
    "GlobalConstraint": "mod-memory",
    "GlobalPreference": "mod-memory",
    "Lesson": "mod-memory",
    "Procedure": "mod-memory",
    "KnowledgeGap": "mod-memory",
    "Observation": "mod-memory",
    "Rule": "mod-memory",
    # Quests & Sessions
    "Workspace": "mod-quests",
    "MainQuest": "mod-quests",
    "SideQuest": "mod-quests",
    "Session": "mod-quests",
    "Message": "mod-quests",
    "InvestigationThread": "mod-quests",
    # Planning & Execution
    "Plan": "mod-planning",
    "PlanStep": "mod-planning",
    "TaskGraph": "mod-planning",
    "ActionItem": "mod-planning",
    "Hypothesis": "mod-planning",
    "ActionFact": "mod-planning",
    "ActionEffect": "mod-planning",
    "VictoryCondition": "mod-planning",
    "Transition": "mod-planning",
    "WorkSummary": "mod-planning",
    "WorkArtifact": "mod-planning",
    # Documents & Datasets
    "Document": "mod-documents",
    "DocumentExtract": "mod-documents",
    "Dataset": "mod-documents",
    "WikiPage": "mod-documents",
    # Provenance & Audit
    "MergeEvent": "mod-provenance",
    "Trigger": "mod-provenance",
    "GistClass": "mod-provenance",
    "GistExample": "mod-provenance",
    "SchemaOrgType": "mod-provenance",
    "Occurrence": "mod-provenance",
}

_KUZU_TO_XSD: dict[str, str] = {
    "STRING": "xsd:string",
    "INT64": "xsd:integer",
    "INT32": "xsd:integer",
    "INT16": "xsd:integer",
    "DOUBLE": "xsd:double",
    "FLOAT": "xsd:float",
    "BOOLEAN": "xsd:boolean",
    "TIMESTAMP": "xsd:dateTime",
    "DATE": "xsd:date",
}


def _module_for_table(table_name: str) -> str:
    if table_name in _TABLE_MODULE_OVERRIDES:
        return _TABLE_MODULE_OVERRIDES[table_name]
    if table_name.startswith(("Arc", "Grid", "EntityDisappearance", "Level", "Game")):
        return "mod-arc"
    return "mod-provenance"


def _human_label(name: str) -> str:
    if "_" in name:
        return name.replace("_", " ").title()
    return re.sub(r"(?<!^)(?=[A-Z])", " ", name)


def _ttl_escape(text: str) -> str:
    return (
        text.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "")
    )


def _local_name(iri: str) -> str:
    val = str(iri or "")
    idx = max(val.rfind("#"), val.rfind("/"))
    return val[idx + 1 :] if idx >= 0 else val


def _parse_node_columns(ddl: str) -> list[tuple[str, str]]:
    cols: list[tuple[str, str]] = []
    for raw_line in ddl.splitlines():
        line = raw_line.strip().rstrip(",")
        if not line or line.upper().startswith("PRIMARY KEY") or line.startswith("--"):
            continue
        parts = line.split()
        if len(parts) >= 2:
            col_name, col_type = parts[0], parts[1].upper()
            if col_name == "embedding" or col_type.startswith("FLOAT["):
                continue
            cols.append((col_name, col_type))
    return cols


def _parse_rel_tables() -> list[dict[str, Any]]:
    """Parse REL_TABLES DDL strings into structured relationship descriptors."""
    rels: list[dict[str, Any]] = []
    seen: set[str] = set()
    rel_re = re.compile(
        r"CREATE\s+REL\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([A-Za-z0-9_]+)\s*\((.*)\)",
        re.IGNORECASE | re.DOTALL,
    )
    pair_re = re.compile(r"FROM\s+([A-Za-z0-9_]+)\s+TO\s+([A-Za-z0-9_]+)", re.IGNORECASE)
    for ddl in REL_TABLES:
        m = rel_re.search(ddl)
        if not m:
            continue
        name = m.group(1)
        body = m.group(2)
        pairs = pair_re.findall(body)
        if name in seen:
            continue
        seen.add(name)
        domains = sorted({p[0] for p in pairs})
        ranges = sorted({p[1] for p in pairs})
        rels.append(
            {
                "name": name,
                "iri": f"{CAMPY_NS}{name}",
                "label": _human_label(name),
                "pairs": pairs,
                "domains": domains,
                "ranges": ranges,
            }
        )
    return rels


def _build_schema_model() -> dict[str, Any]:
    """Build an immutable T-Box model + Turtle serialization from schema.py."""
    classes: list[dict[str, Any]] = []
    datatype_props: dict[str, dict[str, Any]] = {}

    for table_name in sorted(NODE_TABLES.keys()):
        mod_id = _module_for_table(table_name)
        _, superclass, _ = _MODULE_DEFS[mod_id]
        cols = _parse_node_columns(NODE_TABLES[table_name])
        is_prov = table_name in PROVENANCE_TABLES
        classes.append(
            {
                "name": table_name,
                "iri": f"{CAMPY_NS}{table_name}",
                "label": _human_label(table_name),
                "module": mod_id,
                "superclass": f"{CAMPY_NS}{superclass}",
                "superclassName": superclass,
                "provenance": is_prov,
                "columns": cols,
            }
        )
        for col_name, col_type in cols:
            if col_name not in datatype_props:
                datatype_props[col_name] = {
                    "name": col_name,
                    "iri": f"{CAMPY_NS}{col_name}",
                    "label": _human_label(col_name),
                    "xsd": _KUZU_TO_XSD.get(col_type, "xsd:string"),
                    "domains": set(),
                    "module": mod_id,
                }
            datatype_props[col_name]["domains"].add(table_name)

    rels = _parse_rel_tables()

    # Synthesize OWL/RDFS/SHACL Turtle
    lines: list[str] = [
        f"@prefix campy: <{CAMPY_NS}> .",
        f"@prefix cid: <{CID_BASE}> .",
        f"@prefix owl: <{OWL_NS}> .",
        f"@prefix rdf: <{RDF_NS}> .",
        f"@prefix rdfs: <{RDFS_NS}> .",
        f"@prefix xsd: <{XSD_NS}> .",
        f"@prefix skos: <{SKOS_NS}> .",
        f"@prefix sh: <{SH_NS}> .",
        f"@prefix dcterms: <{DCTERMS_NS}> .",
        f"@prefix prov: <{PROV_NS}> .",
        "",
        "<https://campy.dev/ns>",
        "    a owl:Ontology ;",
        '    rdfs:label "Campy Knowledge Graph Ontology" ;',
        '    dcterms:title "Campy Knowledge Graph Ontology" ;',
        '    rdfs:comment "T-Box schema synthesized from campy/brain/hippocampus/schema.py for Oxigraph RDF/RDF-star memory graphs." .',
        "",
    ]

    # Modules & grouping superclasses
    for mod_id, (mod_label, superclass, mod_desc) in _MODULE_DEFS.items():
        lines.extend(
            [
                f"campy:{mod_id}",
                "    a campy:Module ;",
                f'    rdfs:label "{_ttl_escape(mod_label)}" ;',
                f'    rdfs:comment "{_ttl_escape(mod_desc)}" .',
                "",
                f"campy:{superclass}",
                "    a owl:Class ;",
                f'    rdfs:label "{_ttl_escape(_human_label(superclass))}" ;',
                f'    rdfs:comment "{_ttl_escape(mod_desc)}" ;',
                f'    campy:gloss "{_ttl_escape(mod_desc)}" ;',
                f"    campy:inModule campy:{mod_id} .",
                "",
            ]
        )

    # Node table classes
    for cls in classes:
        prov_note = " Carries provenance, authority, and supersession metadata." if cls["provenance"] else ""
        col_names = ", ".join(c[0] for c in cls["columns"][:10])
        desc = f"Campy {cls['label']} node class ({len(cls['columns'])} properties: {col_names}).{prov_note}"
        lines.extend(
            [
                f"campy:{cls['name']}",
                "    a owl:Class ;",
                f'    rdfs:label "{_ttl_escape(cls["label"])}" ;',
                f'    rdfs:comment "{_ttl_escape(desc)}" ;',
                f'    campy:gloss "{_ttl_escape(desc)}" ;',
                f"    rdfs:subClassOf campy:{cls['superclassName']} ;",
                f"    campy:inModule campy:{cls['module']} .",
                "",
            ]
        )

    # Object properties (REL_TABLES)
    for rel in rels:
        primary_mod = _module_for_table(rel["domains"][0]) if rel["domains"] else "mod-provenance"
        pair_summary = ", ".join(f"{a} -> {b}" for a, b in rel["pairs"][:6])
        if len(rel["pairs"]) > 6:
            pair_summary += f" (+{len(rel['pairs']) - 6} more)"
        desc = f"Campy relationship {rel['name']} ({pair_summary})."
        lines.append(f"campy:{rel['name']}")
        lines.append("    a owl:ObjectProperty ;")
        lines.append(f'    rdfs:label "{_ttl_escape(rel["label"])}" ;')
        lines.append(f'    rdfs:comment "{_ttl_escape(desc)}" ;')
        lines.append(f'    campy:gloss "{_ttl_escape(desc)}" ;')
        for dom in rel["domains"]:
            if dom in NODE_TABLES:
                lines.append(f"    rdfs:domain campy:{dom} ;")
        for rng in rel["ranges"]:
            if rng in NODE_TABLES:
                lines.append(f"    rdfs:range campy:{rng} ;")
        lines.append(f"    campy:inModule campy:{primary_mod} .")
        lines.append("")

    # Core datatype properties (keep concise: properties shared or on core tables)
    for prop in sorted(datatype_props.values(), key=lambda p: p["name"]):
        doms = sorted(d for d in prop["domains"] if d in NODE_TABLES)
        desc = f"Literal property {prop['name']} ({prop['xsd']}) on {len(doms)} Campy class(es)."
        lines.append(f"campy:{prop['name']}")
        lines.append("    a owl:DatatypeProperty ;")
        lines.append(f'    rdfs:label "{_ttl_escape(prop["label"])}" ;')
        lines.append(f'    rdfs:comment "{_ttl_escape(desc)}" ;')
        if len(doms) <= 3:
            for dom in doms:
                lines.append(f"    rdfs:domain campy:{dom} ;")
        lines.append(f"    rdfs:range {prop['xsd']} ;")
        lines.append(f"    campy:inModule campy:{prop['module']} .")
        lines.append("")

    # SHACL shapes for key provenance-bearing classes
    for shape_cls in ("Concept", "Decision", "Constraint", "Lesson", "Observation"):
        if shape_cls not in NODE_TABLES:
            continue
        lines.extend(
            [
                f"campy:{shape_cls}Shape",
                "    a sh:NodeShape ;",
                f'    rdfs:label "{shape_cls} Shape" ;',
                f"    sh:targetClass campy:{shape_cls} ;",
                "    sh:property [",
                "        sh:path campy:text_raw ;",
                "        sh:datatype xsd:string ;",
                '        sh:name "Raw text" ;',
                "    ] ;",
                "    sh:property [",
                "        sh:path campy:authority ;",
                "        sh:datatype xsd:string ;",
                '        sh:name "Authority" ;',
                "    ] .",
                "",
            ]
        )

    ttl_text = "\n".join(lines)
    ttl_sha256 = hashlib.sha256(ttl_text.encode("utf-8")).hexdigest()
    return {
        "classes": classes,
        "rels": rels,
        "datatype_props": list(datatype_props.values()),
        "ttl": ttl_text,
        "sha256": ttl_sha256,
    }


def _git_head() -> str:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
        )
        return out.strip() or "unknown"
    except Exception:
        return "unknown"


def _query_rows(db: Any, sparql: str) -> list[dict[str, Any]]:
    """Run a read-only SPARQL query against OxigraphClient and return list[dict]."""
    if db is None:
        return []
    if hasattr(db, "_execute_and_collect"):
        rows = db._execute_and_collect(sparql)
        return [dict(r) for r in rows] if isinstance(rows, list) else []
    if hasattr(db, "execute"):
        res = db.execute(sparql)
        if res is None:
            return []
        out: list[dict[str, Any]] = []
        try:
            variables = list(res.variables)
            for sol in res:
                row = {}
                for v in variables:
                    val = sol[v]
                    row[v.value] = val.value if hasattr(val, "value") else val
                out.append(row)
        except Exception:
            pass
        return out
    return []


def _store_triple_count(db: Any) -> int:
    store = getattr(db, "store", None)
    if store is not None:
        try:
            return len(store)
        except Exception:
            pass
    rows = _query_rows(db, "SELECT (COUNT(*) AS ?c) WHERE { ?s ?p ?o }")
    if rows and rows[0].get("c") is not None:
        try:
            return int(rows[0]["c"])
        except (TypeError, ValueError):
            return 0
    return 0


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _truncate_label(text: Any, fallback: str, max_len: int = 80) -> str:
    if text is None:
        return fallback
    s = " ".join(str(text).split())
    if not s:
        return fallback
    return s if len(s) <= max_len else s[: max_len - 1] + "…"


def _sparql_escape_str(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")


def _is_safe_iri(iri: str) -> bool:
    return bool(iri) and not any(ch in iri for ch in ("<", ">", '"', "{", "}", " ", "\n", "\r"))


def register_kg_workbench_routes(app: FastAPI, db: Any) -> None:
    """Register `/kg/*` endpoints implementing the KGview workbench contract."""

    schema_model = _build_schema_model()
    git_head = _git_head()
    loaded_at = _now_iso()

    # Pre-index T-Box resources and relationships (derived from schema.py constants)
    tbox_resources: dict[str, dict[str, Any]] = {}
    tbox_relationships: list[dict[str, Any]] = []

    for mod_id, (mod_label, superclass, _desc) in _MODULE_DEFS.items():
        sc_iri = f"{CAMPY_NS}{superclass}"
        tbox_resources[sc_iri] = {
            "iri": sc_iri,
            "label": _human_label(superclass),
            "kind": "Class",
            "module": mod_id,
            "datasetId": "campy-schema",
            "sourceDataset": "campy-schema",
            "owningDomain": "policy",
            "owner": "Campy",
            "scopeRole": "in-scope",
            "ownershipRole": "owned",
            "assertionState": "asserted",
            "reviewState": "approved",
            "editable": False,
            "editabilityReason": "schema-derived",
        }

    for cls in schema_model["classes"]:
        tbox_resources[cls["iri"]] = {
            "iri": cls["iri"],
            "label": cls["label"],
            "kind": "Class",
            "module": cls["module"],
            "datasetId": "campy-schema",
            "sourceDataset": "campy-schema",
            "owningDomain": "policy",
            "owner": "Campy",
            "scopeRole": "in-scope",
            "ownershipRole": "owned",
            "assertionState": "asserted",
            "reviewState": "approved",
            "editable": False,
            "editabilityReason": "schema-derived",
        }
        tbox_relationships.append(
            {
                "subject": cls["iri"],
                "predicate": f"{RDFS_NS}subClassOf",
                "predicateLabel": "subClassOf",
                "object": cls["superclass"],
                "owningDataset": "campy-schema",
                "assertionState": "asserted",
                "inferred": False,
                "sourceEvidence": [],
            }
        )

    for rel in schema_model["rels"]:
        primary_mod = _module_for_table(rel["domains"][0]) if rel["domains"] else "mod-provenance"
        tbox_resources[rel["iri"]] = {
            "iri": rel["iri"],
            "label": rel["label"],
            "kind": "ObjectProperty",
            "module": primary_mod,
            "datasetId": "campy-schema",
            "sourceDataset": "campy-schema",
            "owningDomain": "policy",
            "owner": "Campy",
            "scopeRole": "in-scope",
            "ownershipRole": "owned",
            "assertionState": "asserted",
            "reviewState": "approved",
            "editable": False,
            "editabilityReason": "schema-derived",
        }
        for dom, rng in rel["pairs"]:
            if dom in NODE_TABLES and rng in NODE_TABLES:
                tbox_relationships.append(
                    {
                        "subject": f"{CAMPY_NS}{dom}",
                        "predicate": rel["iri"],
                        "predicateLabel": rel["label"],
                        "object": f"{CAMPY_NS}{rng}",
                        "owningDataset": "campy-schema",
                        "assertionState": "asserted",
                        "inferred": False,
                        "sourceEvidence": [],
                    }
                )

    def _snapshot_token() -> str:
        count = _store_triple_count(db)
        return f"campy:{git_head}:{schema_model['sha256'][:12]}:{count}"

    def _base_response(scope: dict[str, Any], token: str) -> dict[str, Any]:
        return {
            "contractVersion": CONTRACT_VERSION,
            "snapshotToken": token,
            "generatedAt": _now_iso(),
            "authorized": True,
            "accessBoundary": "campy-local-read-only",
            "accessPolicy": "local-development-opt-in-only",
            "scopeEcho": {
                "domainIds": scope.get("domainIds"),
                "contentLens": scope.get("contentLens", "model"),
                "sharedDefinitions": scope.get("sharedDefinitions", True),
                "sharedContext": scope.get("sharedContext", False),
                "reviewState": scope.get("reviewState", ["approved"]),
                "filters": scope.get("filters", {}),
            },
            "domainRevisions": [
                {
                    "domainId": "policy",
                    "label": "Campy Knowledge Graph",
                    "revision": token,
                    "availableContent": ["model", "records"],
                }
            ],
            "omissions": [],
            "truncation": {"truncated": False},
        }

    def _domain_inventory(scope: dict[str, Any], token: str) -> list[dict[str, Any]]:
        selected_ids = scope.get("domainIds")
        policy_selected = selected_ids is None or "policy" in selected_ids
        return [
            {
                "domainId": "policy",
                "label": "Campy Knowledge Graph",
                "owner": "Campy Local Brain",
                "revision": token,
                "selected": policy_selected,
                "availableContent": ["model", "records"],
                "status": "registered",
            }
        ]

    def _fetch_abox_instances(
        max_resources: int,
        max_relationships: int,
        focus_iri: str | None = None,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Query live Oxigraph A-Box instances and edges via bounded SPARQL."""
        instances: dict[str, dict[str, Any]] = {}
        edges: list[dict[str, Any]] = []

        if focus_iri and _is_safe_iri(focus_iri):
            # Neighborhood query centered on focus_iri (both outgoing and incoming)
            q_edges = f"""
            PREFIX rdf: <{RDF_NS}>
            SELECT DISTINCT ?s ?p ?o WHERE {{
              {{
                BIND(<{focus_iri}> AS ?s)
                ?s ?p ?o .
                FILTER(isIRI(?o) && ?p != rdf:type)
              }}
              UNION
              {{
                BIND(<{focus_iri}> AS ?o)
                ?s ?p ?o .
                FILTER(isIRI(?s) && ?p != rdf:type)
              }}
            }}
            LIMIT {min(max_relationships, 500)}
            """
            edge_rows = _query_rows(db, q_edges)
            node_iris: set[str] = {focus_iri}
            for r in edge_rows:
                s_iri, p_iri, o_iri = str(r.get("s", "")), str(r.get("p", "")), str(r.get("o", ""))
                if not (s_iri and p_iri and o_iri):
                    continue
                node_iris.add(s_iri)
                node_iris.add(o_iri)
                edges.append(
                    {
                        "subject": s_iri,
                        "predicate": p_iri,
                        "predicateLabel": _human_label(_local_name(p_iri)),
                        "object": o_iri,
                        "owningDataset": "campy-brain-db",
                        "assertionState": "asserted",
                        "inferred": False,
                        "sourceEvidence": [],
                    }
                )
            iris_list = [i for i in sorted(node_iris) if _is_safe_iri(i)][:max_resources]
            if iris_list:
                values_clause = " ".join(f"<{i}>" for i in iris_list)
                q_meta = f"""
                PREFIX campy: <{CAMPY_NS}>
                SELECT ?s ?type ?lbl WHERE {{
                  VALUES ?s {{ {values_clause} }}
                  OPTIONAL {{ ?s a ?type }}
                  OPTIONAL {{
                    ?s ?lp ?lbl .
                    VALUES ?lp {{ campy:text_raw campy:title campy:name campy:summary campy:goal campy:description campy:rule_text campy:lesson_text }}
                  }}
                }}
                """
                for r in _query_rows(db, q_meta):
                    s_iri = str(r.get("s", ""))
                    if not s_iri:
                        continue
                    t_name = _local_name(str(r.get("type") or "")) or "Individual"
                    lbl = _truncate_label(r.get("lbl"), _local_name(s_iri))
                    if s_iri not in instances:
                        instances[s_iri] = _make_instance_resource(s_iri, lbl, t_name)
            for iri in iris_list:
                if iri not in instances:
                    instances[iri] = _make_instance_resource(iri, _local_name(iri), "Individual")
            allowed = set(instances.keys())
            edges = [e for e in edges if e["subject"] in allowed and e["object"] in allowed][:max_relationships]
            return list(instances.values()), edges

        # General bounded A-Box slice: prioritize connected high-signal knowledge edges first
        # so the graph canvas shows a rich connected web rather than isolated nodes.
        class_values = " ".join(f"campy:{c}" for c in HIGH_SIGNAL_CLASSES)
        if offset == 0:
            q_conn = f"""
            PREFIX campy: <{CAMPY_NS}>
            PREFIX rdf: <{RDF_NS}>
            SELECT DISTINCT ?s ?p ?o WHERE {{
              VALUES ?ts {{ {class_values} }}
              VALUES ?to {{ {class_values} }}
              ?s a ?ts .
              ?o a ?to .
              ?s ?p ?o .
              FILTER(?p != rdf:type && ?s != ?o)
            }}
            LIMIT {min(max_relationships, 600)}
            """
            conn_rows = _query_rows(db, q_conn)
            node_order: list[str] = []
            seen_nodes: set[str] = set()
            raw_edges: list[tuple[str, str, str]] = []
            for r in conn_rows:
                s_iri, p_iri, o_iri = str(r.get("s", "")), str(r.get("p", "")), str(r.get("o", ""))
                if not (s_iri and p_iri and o_iri):
                    continue
                if len(seen_nodes) < max_resources or (s_iri in seen_nodes and o_iri in seen_nodes):
                    for iri in (s_iri, o_iri):
                        if iri not in seen_nodes and len(seen_nodes) < max_resources:
                            seen_nodes.add(iri)
                            node_order.append(iri)
                    if s_iri in seen_nodes and o_iri in seen_nodes:
                        raw_edges.append((s_iri, p_iri, o_iri))

            safe_iris = [i for i in node_order if _is_safe_iri(i)]
            if safe_iris:
                values_clause = " ".join(f"<{i}>" for i in safe_iris)
                q_meta = f"""
                PREFIX campy: <{CAMPY_NS}>
                SELECT ?s ?type ?lbl WHERE {{
                  VALUES ?s {{ {values_clause} }}
                  OPTIONAL {{ ?s a ?type }}
                  OPTIONAL {{
                    ?s ?lp ?lbl .
                    VALUES ?lp {{ campy:text_raw campy:title campy:name campy:summary campy:goal campy:description campy:rule_text campy:lesson_text }}
                  }}
                }}
                """
                for r in _query_rows(db, q_meta):
                    s_iri = str(r.get("s", ""))
                    if not s_iri or s_iri in instances:
                        continue
                    t_name = _local_name(str(r.get("type") or "")) or "Individual"
                    lbl = _truncate_label(r.get("lbl"), _local_name(s_iri))
                    instances[s_iri] = _make_instance_resource(s_iri, lbl, t_name)
                for iri in safe_iris:
                    if iri not in instances:
                        instances[iri] = _make_instance_resource(iri, _local_name(iri), "Individual")
                for s_iri, p_iri, o_iri in raw_edges[:max_relationships]:
                    if s_iri in instances and o_iri in instances:
                        edges.append(
                            {
                                "subject": s_iri,
                                "predicate": p_iri,
                                "predicateLabel": _human_label(_local_name(p_iri)),
                                "object": o_iri,
                                "owningDataset": "campy-brain-db",
                                "assertionState": "asserted",
                                "inferred": False,
                                "sourceEvidence": [],
                            }
                        )
                if instances:
                    return list(instances.values()), edges

        # Fallback / paginated table slice
        q_nodes = f"""
        PREFIX campy: <{CAMPY_NS}>
        SELECT DISTINCT ?s ?type ?lbl WHERE {{
          VALUES ?type {{ {class_values} }}
          ?s a ?type .
          OPTIONAL {{
            ?s ?lp ?lbl .
            VALUES ?lp {{ campy:text_raw campy:title campy:name campy:summary campy:goal campy:description campy:rule_text campy:lesson_text }}
          }}
        }}
        OFFSET {max(0, offset)}
        LIMIT {max_resources}
        """
        for r in _query_rows(db, q_nodes):
            s_iri = str(r.get("s", ""))
            if not s_iri or s_iri in instances:
                continue
            t_name = _local_name(str(r.get("type") or "")) or "Individual"
            lbl = _truncate_label(r.get("lbl"), _local_name(s_iri))
            instances[s_iri] = _make_instance_resource(s_iri, lbl, t_name)

        return list(instances.values()), edges

    def _make_instance_resource(iri: str, label: str, class_name: str) -> dict[str, Any]:
        return {
            "iri": iri,
            "label": label,
            "kind": class_name,
            "module": _module_for_table(class_name) if class_name in NODE_TABLES else "mod-memory",
            "datasetId": "campy-brain-db",
            "sourceDataset": "campy-brain-db",
            "owningDomain": "policy",
            "owner": "Campy",
            "scopeRole": "in-scope",
            "ownershipRole": "owned",
            "assertionState": "asserted",
            "reviewState": "approved",
            "editable": False,
            "editabilityReason": "read-only-projection",
        }

    # ------------------------------------------------------------------
    # Endpoints for Knowledge Graph Workbench /__data/mcp/*
    # ------------------------------------------------------------------

    @app.get("/kg/health")
    def kg_health():
        return {
            "ok": True,
            "status": "ok",
            "git_head": git_head,
            "triples_loaded": _store_triple_count(db),
            "schema_classes": len(schema_model["classes"]),
            "schema_relationships": len(schema_model["rels"]),
        }

    @app.get("/kg/package")
    def kg_package():
        return {
            "contractVersion": "canonical-ontology-package-metadata-v1",
            "packageVersion": git_head,
            "sourceMode": "campy-oxigraph-bridge",
            "loadedAt": loaded_at,
            "descriptor": {
                "primaryNamespace": CAMPY_NS,
                "knownNamespaces": {
                    "campy": CAMPY_NS,
                    "cid": CID_BASE,
                    "owl": OWL_NS,
                    "rdf": RDF_NS,
                    "rdfs": RDFS_NS,
                    "xsd": XSD_NS,
                    "skos": SKOS_NS,
                    "sh": SH_NS,
                    "prov": PROV_NS,
                },
                "propertyTypes": [
                    f"{OWL_NS}ObjectProperty",
                    f"{OWL_NS}DatatypeProperty",
                    f"{RDF_NS}Property",
                ],
                "modules": {
                    "strategy": "property",
                    "moduleType": f"{CAMPY_NS}Module",
                    "moduleProperty": f"{CAMPY_NS}inModule",
                    "groupingSuperclasses": [
                        f"{CAMPY_NS}{sc}" for _, sc, _ in _MODULE_DEFS.values()
                    ],
                },
                "shapes": {"files": ["ontology/policy-context-graph.ttl"]},
                "annotations": {"gloss": f"{CAMPY_NS}gloss"},
            },
            "metadataSources": {
                "packageVersion": "git-head",
                "descriptor": "campy/brain/hippocampus/schema.py",
            },
        }

    @app.get("/kg/raw/{path:path}")
    def kg_raw(path: str):
        if path in ("ontology/policy-context-graph.ttl", "ontology/campy-ontology.ttl"):
            return {
                "path": path,
                "content": schema_model["ttl"],
                "sha256": schema_model["sha256"],
                "content_type": "text/turtle",
            }
        raise HTTPException(status_code=404, detail=f"Asset not found: {path}")

    @app.post("/kg/enterprise-graph/scope:resolve")
    async def kg_scope_resolve(request: Request):
        body = await request.json()
        scope = body.get("scope") or {}
        token = _snapshot_token()
        resp = _base_response(scope, token)
        resp.update(
            {
                "domains": _domain_inventory(scope, token),
                "warnings": [],
                "truncation": {"truncated": False},
            }
        )
        return resp

    @app.post("/kg/enterprise-graph/summary")
    async def kg_summary(request: Request):
        body = await request.json()
        scope = body.get("scope") or {}
        token = _snapshot_token()
        triple_count = _store_triple_count(db)

        # Count live typed instances from Oxigraph
        inst_rows = _query_rows(
            db,
            f"SELECT (COUNT(DISTINCT ?s) AS ?c) WHERE {{ ?s a ?t . FILTER(STRSTARTS(STR(?t), '{CAMPY_NS}')) }}",
        )
        record_count = int(inst_rows[0]["c"]) if inst_rows and inst_rows[0].get("c") is not None else 0

        resp = _base_response(scope, token)
        resp.update(
            {
                "metrics": {
                    "modelTerms": len(tbox_resources),
                    "externalReferences": 0,
                    "classes": len(schema_model["classes"]) + len(_MODULE_DEFS),
                    "properties": len(schema_model["rels"]) + len(schema_model["datatype_props"]),
                    "concepts": 0,
                    "records": record_count,
                    "meaningfulRelationships": len(tbox_relationships),
                    "domains": 1,
                    "sources": 1,
                    "modules": len(_MODULE_DEFS),
                    "vocabularies": 0,
                    "rdfStatements": triple_count,
                    "crossDomainConnections": 0,
                    "openValidationFindings": 0,
                    "provenanceCoverage": None,
                    "unresolvedMappings": 0,
                    "pendingChanges": 0,
                },
                "metricDefinitions": {
                    "modelTerms": {"availability": "available", "label": "Campy schema classes & relations"},
                    "records": {"availability": "available", "label": "Live Oxigraph typed instances"},
                    "rdfStatements": {"availability": "available", "label": "Total RDF triples in Oxigraph store"},
                },
                "indicators": {},
                "domains": _domain_inventory(scope, token),
                "pendingWork": [],
                "freshness": {"loadedAt": loaded_at, "source": "oxigraph-live"},
            }
        )
        return resp

    @app.post("/kg/enterprise-graph/explore")
    async def kg_explore(request: Request):
        body = await request.json()
        scope = body.get("scope") or {}
        selection = body.get("selection") or {}
        bounds = body.get("bounds") or {}
        lens = scope.get("contentLens") or "model"
        max_resources = min(500, max(1, int(body.get("maxResources") or bounds.get("maxResources") or 200)))
        max_relationships = min(2000, max(1, int(body.get("maxRelationships") or bounds.get("maxRelationships") or 600)))
        focus_iri = selection.get("resourceIri")
        token = _snapshot_token()

        resources: list[dict[str, Any]] = []
        relationships: list[dict[str, Any]] = []

        if lens == "model":
            if focus_iri and focus_iri in tbox_resources:
                nbrs = {focus_iri}
                for rel in tbox_relationships:
                    if rel["subject"] == focus_iri or rel["object"] == focus_iri:
                        nbrs.add(rel["subject"])
                        nbrs.add(rel["object"])
                resources = [tbox_resources[i] for i in sorted(nbrs) if i in tbox_resources][:max_resources]
                allowed = {r["iri"] for r in resources}
                relationships = [
                    r for r in tbox_relationships if r["subject"] in allowed and r["object"] in allowed
                ][:max_relationships]
            else:
                # Return classes (and grouping superclasses) connected by schema relationships
                class_resources = [r for r in tbox_resources.values() if r["kind"] == "Class"]
                resources = sorted(class_resources, key=lambda r: r["label"])[:max_resources]
                allowed = {r["iri"] for r in resources}
                relationships = [
                    r for r in tbox_relationships if r["subject"] in allowed and r["object"] in allowed
                ][:max_relationships]
        elif lens == "records":
            resources, relationships = _fetch_abox_instances(
                max_resources=max_resources,
                max_relationships=max_relationships,
                focus_iri=focus_iri,
            )
        else:
            # "both": combine T-Box classes + bounded live A-Box instances linked by rdf:type
            tbox_classes = sorted(
                [r for r in tbox_resources.values() if r["kind"] == "Class"],
                key=lambda r: r["label"],
            )
            abox_budget = max(20, max_resources - len(tbox_classes))
            inst_nodes, inst_edges = _fetch_abox_instances(
                max_resources=abox_budget,
                max_relationships=max(50, max_relationships // 2),
                focus_iri=focus_iri if (focus_iri and focus_iri not in tbox_resources) else None,
            )
            resources = (tbox_classes + inst_nodes)[:max_resources]
            allowed = {r["iri"] for r in resources}
            type_edges = []
            for inst in inst_nodes:
                cls_iri = f"{CAMPY_NS}{inst['kind']}"
                if cls_iri in allowed and inst["iri"] in allowed:
                    type_edges.append(
                        {
                            "subject": inst["iri"],
                            "predicate": f"{RDF_NS}type",
                            "predicateLabel": "type",
                            "object": cls_iri,
                            "owningDataset": "campy-brain-db",
                            "assertionState": "asserted",
                            "inferred": False,
                            "sourceEvidence": [],
                        }
                    )
            schema_edges = [
                r for r in tbox_relationships if r["subject"] in allowed and r["object"] in allowed
            ]
            relationships = (inst_edges + type_edges + schema_edges)[:max_relationships]

        resp = _base_response(scope, token)
        resp.update(
            {
                "resources": resources,
                "relationships": relationships,
                "provenance": [
                    {
                        "datasetId": "campy-oxigraph",
                        "revision": token,
                        "source": "campy/brain/hippocampus/schema.py + Oxigraph",
                    }
                ],
                "nextCursor": None,
                "truncation": {
                    "truncated": len(resources) >= max_resources,
                    "maxResources": max_resources,
                    "maxRelationships": max_relationships,
                    "returnedResources": len(resources),
                    "totalResourcesInScope": len(resources),
                    "relationshipTruncated": len(relationships) >= max_relationships,
                },
            }
        )
        return resp

    @app.post("/kg/enterprise-graph/table")
    async def kg_table(request: Request):
        body = await request.json()
        scope = body.get("scope") or {}
        table_kind = body.get("tableKind") or "modelTerms"
        page_size = min(500, max(1, int(body.get("pageSize") or 100)))
        offset = int(body.get("cursor") or 0) if str(body.get("cursor") or "").isdigit() else 0
        token = _snapshot_token()

        columns: list[dict[str, Any]] = []
        rows: list[dict[str, Any]] = []
        next_cursor: str | None = None

        if table_kind == "records":
            inst_nodes, _ = _fetch_abox_instances(max_resources=page_size + 1, max_relationships=1, offset=offset)
            has_more = len(inst_nodes) > page_size
            rows = inst_nodes[:page_size]
            next_cursor = str(offset + page_size) if has_more else None
            columns = [
                {"key": "label", "label": "Label", "technicalName": "campy:text_raw", "datatype": "xsd:string"},
                {"key": "kind", "label": "Type", "technicalName": "rdf:type", "datatype": "@id"},
                {"key": "module", "label": "Module", "technicalName": "campy:inModule", "datatype": "xsd:string"},
                {"key": "iri", "label": "IRI", "technicalName": "@id", "datatype": "@id"},
            ]
        elif table_kind == "concepts":
            q = f"""
            PREFIX campy: <{CAMPY_NS}>
            SELECT DISTINCT ?s ?lbl WHERE {{
              ?s a campy:Concept .
              OPTIONAL {{ ?s campy:text_raw ?lbl }}
            }}
            OFFSET {offset}
            LIMIT {page_size + 1}
            """
            raw_rows = _query_rows(db, q)
            has_more = len(raw_rows) > page_size
            rows = [
                _make_instance_resource(
                    str(r["s"]),
                    _truncate_label(r.get("lbl"), _local_name(str(r["s"]))),
                    "Concept",
                )
                for r in raw_rows[:page_size]
                if r.get("s")
            ]
            next_cursor = str(offset + page_size) if has_more else None
            columns = [
                {"key": "label", "label": "Concept", "technicalName": "campy:text_raw", "datatype": "xsd:string"},
                {"key": "iri", "label": "IRI", "technicalName": "@id", "datatype": "@id"},
                {"key": "module", "label": "Module", "technicalName": "module", "datatype": "xsd:string"},
            ]
        elif table_kind == "relationships":
            all_rels = [
                {
                    **r,
                    "id": f"{r['subject']} {r['predicate']} {r['object']}",
                    "reviewState": "approved",
                    "editable": False,
                }
                for r in tbox_relationships
            ]
            rows = all_rels[offset : offset + page_size]
            next_cursor = str(offset + page_size) if offset + page_size < len(all_rels) else None
            columns = [
                {"key": "subject", "label": "Subject", "technicalName": "rdf:subject", "datatype": "@id"},
                {"key": "predicateLabel", "label": "Relationship", "technicalName": "rdf:predicate", "datatype": "@id"},
                {"key": "object", "label": "Object", "technicalName": "rdf:object", "datatype": "@id"},
                {"key": "reviewState", "label": "Review state", "technicalName": "reviewState", "datatype": "xsd:string"},
            ]
        else:
            # modelTerms / labels / default
            all_terms = sorted(tbox_resources.values(), key=lambda r: (r["kind"], r["label"]))
            rows = all_terms[offset : offset + page_size]
            next_cursor = str(offset + page_size) if offset + page_size < len(all_terms) else None
            columns = [
                {"key": "label", "label": "Name", "technicalName": "rdfs:label", "datatype": "xsd:string"},
                {"key": "kind", "label": "Kind", "technicalName": "rdf:type", "datatype": "@id"},
                {"key": "module", "label": "Module", "technicalName": "module", "datatype": "xsd:string"},
                {"key": "iri", "label": "IRI", "technicalName": "@id", "datatype": "@id"},
                {"key": "reviewState", "label": "Review state", "technicalName": "reviewState", "datatype": "xsd:string"},
            ]

        resp = _base_response(scope, token)
        resp.update(
            {
                "tableKind": table_kind,
                "columns": columns,
                "rows": rows,
                "nextCursor": next_cursor,
                "truncation": {
                    "truncated": bool(next_cursor),
                    "pageSize": page_size,
                    "returnedRows": len(rows),
                    "totalRowsInScope": len(rows) if not next_cursor else None,
                    "totalRowsExact": not bool(next_cursor),
                },
            }
        )
        return resp

    @app.post("/kg/enterprise-graph/tree")
    async def kg_tree(request: Request):
        body = await request.json()
        scope = body.get("scope") or {}
        family = body.get("relationshipFamily") or "classHierarchy"
        token = _snapshot_token()

        # Build class hierarchy tree from grouping superclasses -> Campy classes
        parents_by_child: dict[str, list[str]] = defaultdict(list)
        children_by_parent: dict[str, list[str]] = defaultdict(list)
        tree_rels: list[dict[str, Any]] = []
        class_nodes = {iri: r for iri, r in tbox_resources.items() if r["kind"] == "Class"}

        for cls in schema_model["classes"]:
            p_iri = cls["superclass"]
            c_iri = cls["iri"]
            parents_by_child[c_iri].append(p_iri)
            children_by_parent[p_iri].append(c_iri)
            tree_rels.append(
                {
                    "subject": c_iri,
                    "predicate": f"{RDFS_NS}subClassOf",
                    "predicateLabel": "subClassOf",
                    "object": p_iri,
                    "owningDataset": "campy-schema",
                    "assertionState": "asserted",
                    "inferred": False,
                    "sourceEvidence": [],
                    "treeParentIri": p_iri,
                    "treeChildIri": c_iri,
                    "treeDirection": "inverse",
                }
            )

        roots = sorted(
            [iri for iri in class_nodes if not parents_by_child[iri]],
            key=lambda i: class_nodes[i]["label"].lower(),
        )
        nodes = []
        for iri in sorted(class_nodes, key=lambda i: class_nodes[i]["label"].lower()):
            ps = sorted(parents_by_child[iri])
            cs = sorted(children_by_parent[iri])
            nodes.append(
                {
                    **class_nodes[iri],
                    "parentIris": ps,
                    "childIris": cs,
                    "parentCount": len(ps),
                    "childCount": len(cs),
                    "multipleParents": len(ps) > 1,
                    "cycle": False,
                    "externalParentIris": [],
                    "externalChildIris": [],
                    "externalParentLinks": [],
                    "externalChildLinks": [],
                    "externalParentCount": 0,
                    "externalChildCount": 0,
                    "omittedLoadedParentCount": 0,
                    "omittedLoadedChildCount": 0,
                    "parentListTruncated": False,
                    "childListTruncated": False,
                    "externalParentListTruncated": False,
                    "externalChildListTruncated": False,
                }
            )

        resp = _base_response(scope, token)
        resp.update(
            {
                "relationshipFamily": family,
                "roots": roots,
                "nodes": nodes,
                "relationships": tree_rels,
                "truncation": {
                    "truncated": False,
                    "returnedResources": len(nodes),
                    "totalResourcesInScope": len(nodes),
                    "returnedRelationships": len(tree_rels),
                },
            }
        )
        return resp

    @app.post("/kg/enterprise-graph/ask")
    async def kg_ask(request: Request):
        body = await request.json()
        scope = body.get("scope") or {}
        intent = body.get("intent") or "search"
        question = (body.get("questionText") or "").strip()
        selection = body.get("selection") or {}
        bounds = body.get("bounds") or {}
        max_paths = min(100, max(1, int(bounds.get("maxPaths") or 20)))
        token = _snapshot_token()

        matched_resources: list[dict[str, Any]] = []
        paths: list[dict[str, Any]] = []

        selected_iri = selection.get("resourceIri")
        if selected_iri:
            if selected_iri in tbox_resources:
                matched_resources.append(tbox_resources[selected_iri])
                for rel in tbox_relationships:
                    if rel["subject"] == selected_iri or rel["object"] == selected_iri:
                        paths.append(
                            {
                                "steps": [
                                    {
                                        "subject": rel["subject"],
                                        "predicate": rel["predicate"],
                                        "predicateLabel": rel["predicateLabel"],
                                        "object": rel["object"],
                                    }
                                ]
                            }
                        )
                        if len(paths) >= max_paths:
                            break
                answer = f"{tbox_resources[selected_iri]['label']} has {len(paths)} schema relationship(s) in Campy."
            else:
                inst_nodes, inst_edges = _fetch_abox_instances(
                    max_resources=max_paths,
                    max_relationships=max_paths,
                    focus_iri=selected_iri,
                )
                matched_resources = inst_nodes[:max_paths]
                for e in inst_edges[:max_paths]:
                    paths.append({"steps": [e]})
                answer = f"Found {len(matched_resources)} connected instance(s) and {len(paths)} edge(s) for {_local_name(selected_iri)} in Oxigraph."
        else:
            needle = question.lower()
            # 1. Search T-Box
            for res in tbox_resources.values():
                if needle and (needle in res["label"].lower() or needle in res["iri"].lower()):
                    matched_resources.append(res)
            # 2. Search live Oxigraph A-Box
            if needle and len(matched_resources) < max_paths:
                esc = _sparql_escape_str(needle)
                remaining = max_paths - len(matched_resources)
                q_search = f"""
                PREFIX campy: <{CAMPY_NS}>
                SELECT DISTINCT ?s ?type ?lbl WHERE {{
                  ?s a ?type .
                  ?s ?lp ?lbl .
                  VALUES ?lp {{ campy:text_raw campy:title campy:name campy:summary campy:goal campy:description campy:rule_text campy:lesson_text }}
                  FILTER(CONTAINS(LCASE(STR(?lbl)), "{esc}"))
                }}
                LIMIT {remaining}
                """
                seen_iris = {r["iri"] for r in matched_resources}
                for r in _query_rows(db, q_search):
                    s_iri = str(r.get("s", ""))
                    if not s_iri or s_iri in seen_iris:
                        continue
                    seen_iris.add(s_iri)
                    t_name = _local_name(str(r.get("type") or "")) or "Individual"
                    lbl = _truncate_label(r.get("lbl"), _local_name(s_iri))
                    matched_resources.append(_make_instance_resource(s_iri, lbl, t_name))
            answer = f"Found {len(matched_resources)} Campy resource(s) matching '{question}'."

        resp = _base_response(scope, token)
        resp.update(
            {
                "intent": intent,
                "questionText": question,
                "answerTemplate": answer,
                "resources": matched_resources[:max_paths],
                "paths": paths[:max_paths],
                "citations": [],
                "uncertainty": [],
                "truncation": {
                    "truncated": False,
                    "maxPaths": max_paths,
                    "returnedPaths": len(paths),
                },
            }
        )
        return resp
