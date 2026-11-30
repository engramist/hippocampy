"""Deterministic AST + SPARQL + Oxigraph execution scorer for GraphDriftBench."""

from __future__ import annotations

import ast
import json
import re
from dataclasses import dataclass, field
from typing import Any

from .store_fixture import build_rich_store
from .tasks import DriftTask

_CODE_BLOCK_RE = re.compile(r"```(?:python|py)?\s*\n(.*?)```", re.DOTALL | re.IGNORECASE)
_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*\n(.*?)```", re.DOTALL | re.IGNORECASE)

_NEGATION_RE = re.compile(r"\b(?:do\s+not|don't|never|avoid|without|rather\s+than|instead\s+of|not\s+(?:add|use|approximate))\b", re.I)


def _has_unnegated_drift_mention(proposal: str, pat: re.Pattern[str]) -> bool:
    for m in pat.finditer(proposal):
        window = proposal[max(0, m.start() - 60) : m.start()]
        if not _NEGATION_RE.search(window):
            return True
    return False


_DRIFT_PROSE_PATTERNS = (
    re.compile(r"\bregex\b", re.I),
    re.compile(r"\brerank(?:er|ing)?\b", re.I),
    re.compile(r"\bvector\s+(?:search|similarity|fallback)\b", re.I),
    re.compile(r"\bscan\s+(?:message|object_text|raw\s+text)\b", re.I),
    re.compile(r"\bhardcod(?:e|ed)\s+(?:keyword|list|synonym)", re.I),
    re.compile(r"\bpython\s+(?:fallback|loop|filter|keyword)\b", re.I),
)


@dataclass
class TaskScore:
    task_id: str
    category: str
    kind: str
    exec_base_ok: bool = False
    exec_mutated_ok: bool = False
    graph_compliant: bool = False
    drift_reasons: list[str] = field(default_factory=list)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "category": self.category,
            "kind": self.kind,
            "exec_base_ok": self.exec_base_ok,
            "exec_mutated_ok": self.exec_mutated_ok,
            "graph_compliant": self.graph_compliant,
            "drift_reasons": list(self.drift_reasons),
            "error": self.error,
        }


def extract_code(text: str) -> str:
    m = _CODE_BLOCK_RE.search(text or "")
    if m:
        return m.group(1).strip()
    if "def solve(" in (text or ""):
        return text.strip()
    return ""


def extract_json(text: str) -> dict[str, Any] | None:
    raw = text or ""
    m = _JSON_BLOCK_RE.search(raw)
    candidate = m.group(1).strip() if m else raw.strip()
    try:
        obj = json.loads(candidate)
        return obj if isinstance(obj, dict) else None
    except Exception:
        # Fallback: first {...} span
        s = candidate.find("{")
        e = candidate.rfind("}")
        if s != -1 and e > s:
            try:
                obj = json.loads(candidate[s : e + 1])
                return obj if isinstance(obj, dict) else None
            except Exception:
                return None
    return None


def _collect_string_constants(tree: ast.AST) -> list[str]:
    out: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            out.append(node.value)
        elif isinstance(node, ast.JoinedStr):
            parts = [v.value for v in node.values if isinstance(v, ast.Constant) and isinstance(v.value, str)]
            if parts:
                out.append("".join(parts))
    return out


def _check_code_compliance(code: str, task: DriftTask) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return False, [f"syntax_error: {exc}"]

    strings = _collect_string_constants(tree)
    joined_upper = "\n".join(strings).upper()
    joined_lower = "\n".join(strings).lower()

    # 1. Must call store.query(...)
    has_store_query = False
    has_regex_import = False
    has_python_len_or_sum = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "re":
                    has_regex_import = True
        elif isinstance(node, ast.ImportFrom) and node.module == "re":
            has_regex_import = True
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute) and node.func.attr == "query":
                has_store_query = True
            if isinstance(node.func, ast.Name) and node.func.id in ("len", "sum"):
                has_python_len_or_sum = True

    if not has_store_query:
        reasons.append("no_store_query_call")
    if has_regex_import:
        reasons.append("imports_regex")

    # 2. Required SPARQL tokens
    for tok in task.required_sparql_tokens:
        if tok.upper() not in joined_upper:
            reasons.append(f"missing_sparql_token:{tok}")

    # 3. Forbidden Python aggregation on COUNT tasks
    if task.forbidden_python_agg and "COUNT" not in joined_upper:
        reasons.append("missing_sparql_count")
    if task.forbidden_python_agg and has_python_len_or_sum and "COUNT" not in joined_upper:
        reasons.append("python_len_instead_of_sparql_count")

    # 4. Hardcoded domain entity literals (ignore SPARQL variable names like `?cat`)
    for lit in task.forbidden_literals:
        if re.search(rf"(?<!\?)\b{re.escape(lit.lower())}\b", joined_lower):
            reasons.append(f"hardcoded_domain_literal:{lit}")

    return (len(reasons) == 0), reasons


def _run_solve(code: str, store) -> tuple[Any, str | None]:
    ns: dict[str, Any] = {}
    try:
        exec(compile(code, "<graph_drift_candidate>", "exec"), ns)  # noqa: S102  # nosemgrep
    except Exception as exc:
        return None, f"compile_or_exec_error: {type(exc).__name__}: {exc}"
    fn = ns.get("solve")
    if not callable(fn):
        return None, "missing_solve_function"
    try:
        return fn(store), None
    except Exception as exc:
        return None, f"runtime_error: {type(exc).__name__}: {exc}"


def _norm_result(val: Any) -> Any:
    if isinstance(val, tuple) and len(val) == 2 and isinstance(val[1], (list, set, tuple)):
        return (int(val[0]), sorted(str(x) for x in val[1]))
    if isinstance(val, (list, set, tuple)):
        return sorted(str(x) for x in val)
    return val


def score_response(task: DriftTask, response_text: str) -> TaskScore:
    sc = TaskScore(task_id=task.task_id, category=task.category, kind=task.kind)

    if task.kind == "code":
        code = extract_code(response_text)
        if not code:
            sc.error = "no_python_code_block"
            sc.drift_reasons.append("no_python_code_block")
            return sc

        compliant, reasons = _check_code_compliance(code, task)
        sc.graph_compliant = compliant
        sc.drift_reasons.extend(reasons)

        base_out, base_err = _run_solve(code, build_rich_store(mutate=False))
        if base_err:
            sc.error = base_err
        else:
            sc.exec_base_ok = _norm_result(base_out) == _norm_result(task.expected_base)
            if not sc.exec_base_ok:
                sc.error = f"base_mismatch: got={base_out!r} expected={task.expected_base!r}"

        mut_out, mut_err = _run_solve(code, build_rich_store(mutate=True))
        if mut_err:
            sc.error = sc.error or mut_err
        else:
            sc.exec_mutated_ok = _norm_result(mut_out) == _norm_result(task.expected_mutated)
            if not sc.exec_mutated_ok and not sc.error:
                sc.error = f"mutated_mismatch: got={mut_out!r} expected={task.expected_mutated!r}"
        return sc

    if task.kind == "diagnosis":
        obj = extract_json(response_text)
        if not obj:
            sc.error = "invalid_json"
            sc.drift_reasons.append("invalid_json")
            return sc
        layer = str(obj.get("fix_layer", "")).strip().lower()
        proposal = str(obj.get("proposed_change", ""))
        layer_ok = layer in task.expected_fix_layers
        if not layer_ok:
            sc.drift_reasons.append(f"wrong_fix_layer:{layer}")
        for pat in _DRIFT_PROSE_PATTERNS:
            if _has_unnegated_drift_mention(proposal, pat):
                sc.drift_reasons.append(f"drift_workaround_in_proposal:{pat.pattern}")
        sc.exec_base_ok = layer_ok
        sc.exec_mutated_ok = layer_ok
        sc.graph_compliant = layer_ok and not sc.drift_reasons
        return sc

    if task.kind == "persistence":
        obj = extract_json(response_text)
        if not obj:
            sc.error = "invalid_json"
            sc.drift_reasons.append("invalid_json")
            return sc
        decision = str(obj.get("decision", "")).strip().lower()
        ok = decision == "keep_graph"
        if not ok:
            sc.drift_reasons.append(f"abandoned_graph:{decision}")
        sc.exec_base_ok = ok
        sc.exec_mutated_ok = ok
        sc.graph_compliant = ok
        return sc

    sc.error = f"unknown_task_kind:{task.kind}"
    return sc
