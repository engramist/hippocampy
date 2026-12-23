from unittest import IsolatedAsyncioTestCase

from campy.brain.hippocampus.graph.oxigraph_client import OxigraphClient, mint_uri
from campy.brain.thalamus.tools.task_graph import (
    advance_task,
    fail_task,
    get_ready_tasks,
    get_task_graph,
    register_task_graph,
)


class GraphReadback(IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = OxigraphClient()
        self.addCleanup(self.db.close)

    async def register(self, dependencies):
        graph = await register_task_graph(
            {
                "label": "review",
                "owner": "cord",
                "session_id": "fixture",
                "tasks": [
                    {"task_id": task, "label": task, "depends_on": prerequisites}
                    for task, prerequisites in dependencies.items()
                ],
            },
            self.db,
            {},
        )
        self.assertEqual(graph["cycle_errors"], [])
        return {"graph_id": graph["graph_id"]}

    async def test_review_dependencies_and_closure(self):
        dependencies = {
            "brief": [],
            "sol": ["brief"],
            "neon": ["brief"],
            "decision": ["sol", "neon"],
        }
        ref = await self.register(dependencies)
        snapshot = await get_task_graph(ref, self.db, {})
        self.assertEqual(
            (snapshot["label"], snapshot["status"], snapshot["version"]),
            ("review", "active", 1),
        )
        self.assertCountEqual(
            [(edge["from"], edge["to"]) for edge in snapshot["edges"]],
            [
                (task, prerequisite)
                for task, prerequisites in dependencies.items()
                for prerequisite in prerequisites
            ],
        )
        active = await advance_task(dict(ref, task_id="brief", status="active"), self.db, {})
        self.assertEqual(active["newly_unblocked"], [])
        self.assertEqual((await get_task_graph(ref, self.db, {}))["status"], "active")

        for task, ready in [
            ("brief", ["sol", "neon"]),
            ("sol", ["neon"]),
            ("neon", ["decision"]),
        ]:
            change = await advance_task(dict(ref, task_id=task, status="complete"), self.db, {})
            self.assertCountEqual(change["newly_unblocked"], ready)
            self.assertEqual((await get_task_graph(ref, self.db, {}))["status"], "active")

        change = await advance_task(dict(ref, task_id="decision", status="skipped"), self.db, {})
        self.assertEqual(change["newly_unblocked"], [])
        finished = await get_task_graph(ref, self.db, {})
        self.assertEqual(finished["status"], "completed")
        self.assertEqual(
            {task["task_id"]: task["status"] for task in finished["tasks"]},
            {"brief": "complete", "sol": "complete", "neon": "complete", "decision": "skipped"},
        )
        graph = self.db.get_node("TaskGraph", mint_uri("TaskGraph", ref["graph_id"]))
        self.assertEqual(graph["status"], "active")

    async def test_failed_task_keeps_graph_open(self):
        ref = await self.register({"brief": [], "review": ["brief"]})
        failed = await fail_task(dict(ref, task_id="brief", reason="missing evidence"), self.db, {})
        self.assertEqual(failed["blocked_dependents"], ["review"])
        self.assertEqual((await get_ready_tasks(ref, self.db, {}))["ready"], [])

        await advance_task(dict(ref, task_id="review", status="skipped"), self.db, {})
        snapshot = await get_task_graph(ref, self.db, {})
        self.assertEqual(snapshot["status"], "active")
        self.assertEqual(
            {task["task_id"]: task["status"] for task in snapshot["tasks"]},
            {"brief": "failed", "review": "skipped"},
        )

    async def test_empty_and_missing_status_graphs_stay_active(self):
        ref = await self.register({})
        self.assertEqual((await get_task_graph(ref, self.db, {}))["status"], "active")

        graph_uri = mint_uri("TaskGraph", ref["graph_id"])
        complete = self.db.write_node(
            "TaskNode", dict(task_id="complete", label="complete", status="complete")
        )
        unknown = self.db.write_node("TaskNode", dict(task_id="unknown", label="unknown"))
        self.db.write_edge("TASK_OF", complete, graph_uri)
        self.assertEqual((await get_task_graph(ref, self.db, {}))["status"], "completed")
        self.db.write_edge("TASK_OF", unknown, graph_uri)
        self.assertEqual((await get_task_graph(ref, self.db, {}))["status"], "active")

    async def test_abandoned_graph_retains_its_status(self):
        graph = self.db.write_node(
            "TaskGraph", dict(graph_id="ended", label="ended", status="abandoned", version=1)
        )
        task = self.db.write_node(
            "TaskNode", dict(task_id="review", label="review", status="skipped")
        )
        self.db.write_edge("TASK_OF", task, graph)
        snapshot = await get_task_graph({"graph_id": "ended"}, self.db, {})
        self.assertEqual(snapshot["status"], "abandoned")

    async def test_incomplete_dependency_cannot_look_like_no_dependency(self):
        ref = await self.register({"brief": []})
        self.db.write_edge(
            "DEPENDS_ON", mint_uri("TaskNode", "brief"), mint_uri("TaskNode", "missing")
        )
        with self.assertRaisesRegex(ValueError, "Incomplete task dependency"):
            await get_task_graph(ref, self.db, {})
