"""Regression tests for observed provenance, branching, and graph export."""

import json
import subprocess
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

import networkx as nx

from matrace.dependency import build_dependency_graph, candidate_subgraph, upstream_state_provenance
from matrace.transitions.schema import TransitionUnit


ROOT = Path(__file__).resolve().parents[2]
START = datetime(2026, 11, 15, tzinfo=timezone.utc)


def unit(identifier, step, agent, *, parent=None, route=None, reads=None, writes=(),
         status="completed", resume=None, retry_count=0, execution="execution-1", start=None):
    reads = reads or {}
    started_at = START + timedelta(seconds=2 * step if start is None else start)
    resumes = [{"event_id": f"resume-{identifier}", "interrupted_transition_id": resume,
                "reply": "yes", "received_at": started_at}] if resume else []
    return TransitionUnit(
        trace_id=f"trace-{execution}", execution_id=execution, task_id="TASK-1",
        transition_id=identifier, invocation_id=f"node-{identifier}", step=step, agent=agent,
        observation={}, belief=None, action={"route": {"source": agent, "destination": route}, "tools": []},
        feedback={"agent_output": {}, "tools": [], "interrupts": [], "resumes": resumes, "error": None},
        state_delta={"fields": {}}, reads=list(reads), writes=writes, control_parent_id=parent,
        state_producers=reads, parent_ids=sorted(({parent, resume} | set(reads.values())) - {None}),
        status=status, started_at=started_at, ended_at=started_at + timedelta(seconds=1),
        latency_ms=1000, retry_count=retry_count,
    )


class DependencyGraphTests(unittest.TestCase):
    def test_actual_writer_is_preserved_across_self_loop_overwrite_and_router(self):
        first = unit("first", 1, "order", route="order", writes=("record", "policy"))
        overwrite = unit("overwrite", 2, "order", parent="first", route="supervisor",
                         reads={"record": "first"}, writes=("record",))
        router = unit("router", 3, "supervisor", parent="overwrite", route="policy", writes=("policy",))
        decision = unit("decision", 4, "policy", parent="router", route="__end__",
                        reads={"record": "overwrite", "policy": "first", "user_id": None})
        graph = build_dependency_graph([decision, router, overwrite, first])

        self.assertIsInstance(graph, nx.MultiDiGraph)
        self.assertEqual(graph.nodes["decision"]["invocation_id"], decision.invocation_id)
        self.assertEqual(graph.nodes["decision"]["action"]["route"]["destination"], "__end__")
        self.assertEqual(set(graph["first"]["overwrite"]), {"temporal", "control", "data:record"})
        self.assertEqual(set(graph["first"]["decision"]), {"data:policy"})
        self.assertEqual(set(graph["router"]["decision"]), {"control", "temporal"})
        self.assertEqual(graph.edges["overwrite", "decision", "data:record"]["state_version"], "overwrite")
        self.assertEqual(upstream_state_provenance(graph, "decision", "record"), ["overwrite", "first"])
        self.assertEqual(upstream_state_provenance(graph, "decision", "policy"), ["first"])
        self.assertEqual(upstream_state_provenance(graph, "decision", "user_id"), [])
        self.assertEqual(set(graph.predecessors("decision")), {"first", "overwrite", "router"})
        self.assertEqual(set(graph.successors("first")), {"overwrite", "decision"})
        self.assertEqual(nx.ancestors(graph, "decision"), {"first", "overwrite", "router"})
        self.assertEqual(nx.descendants(graph, "first"), {"decision", "overwrite", "router"})
        self.assertIn([("first", "decision", "data:policy")],
                      list(nx.all_simple_edge_paths(graph, "first", "decision")))

        candidate = candidate_subgraph(graph, "decision", edge_types={"data"}, max_depth=1)
        self.assertEqual(set(candidate), {"first", "overwrite", "decision"})
        self.assertEqual({edge["type"] for _, _, edge in candidate.edges(data=True)}, {"data"})
        downstream = candidate_subgraph(graph, "overwrite", direction="downstream", edge_types={"control"})
        self.assertEqual(set(downstream), {"overwrite", "router", "decision"})

    def test_separate_branches_remain_unrelated_even_when_their_times_are_ordered(self):
        root = unit("root", 1, "supervisor", route="order")
        left = unit("left", 2, "order", parent="root", writes=("lookup",))
        right = unit("right", 2, "policy", parent="root", route="supervisor", writes=("policy",), start=4.5)
        join = unit("join", 3, "supervisor", parent="right", reads={"lookup": "left", "policy": "right"})
        graph = build_dependency_graph([join, left, root, right])
        self.assertFalse(nx.has_path(graph, "left", "right"))
        self.assertFalse(nx.has_path(graph, "right", "left"))
        self.assertEqual(set(graph["root"]["right"]), {"temporal"})
        self.assertEqual(set(graph["left"]["join"]), {"data:lookup"})
        self.assertEqual(set(graph["right"]["join"]), {"temporal", "control", "data:policy"})

    def test_human_resume_and_failed_attempt_have_temporal_evidence(self):
        paused = unit("paused", 1, "supervisor", status="interrupted")
        resumed = unit("resumed", 2, "supervisor", parent="paused", resume="paused", route="order")
        failed = unit("failed", 3, "order", parent="resumed", status="failed")
        retry = unit("retry", 4, "order", parent="failed", retry_count=1, route="__end__")
        graph = build_dependency_graph([paused, resumed, failed, retry])
        self.assertEqual(set(graph["paused"]["resumed"]), {"temporal"})
        self.assertEqual(graph["paused"]["resumed"]["temporal"]["resume_event_ids"], ["resume-resumed"])
        self.assertEqual(set(graph["failed"]["retry"]), {"temporal"})
        self.assertEqual(graph.nodes["retry"]["retry_count"], 1)

    def test_invalid_evidence_is_rejected(self):
        first = unit("first", 1, "order")
        with self.assertRaisesRegex(ValueError, "unknown predecessors"):
            build_dependency_graph([first, unit("child", 2, "policy", parent="missing")])
        with self.assertRaisesRegex(ValueError, "did not write"):
            build_dependency_graph([first, unit("child", 2, "policy", reads={"policy": "first"})])
        with self.assertRaisesRegex(ValueError, "before its source ends"):
            build_dependency_graph([first, unit("early", 2, "policy", parent="first", start=2)])
        with self.assertRaisesRegex(ValueError, "dependency cycle"):
            build_dependency_graph([unit("first", 1, "order", parent="child"),
                                    unit("child", 2, "policy", parent="first")])

    def test_cli_exports_interleaved_executions_and_one_dot_diagram(self):
        root = unit("root", 1, "supervisor", route="order")
        child = unit("child", 2, "order", parent="root", route="__end__")
        other = unit("other", 1, "supervisor", route="__end__", execution="execution-2")
        with TemporaryDirectory() as directory:
            directory = Path(directory)
            source = directory / "transitions.jsonl"
            source.write_text("".join(row.model_dump_json() + "\n" for row in (child, other, root)))
            command = [sys.executable, str(ROOT / "scripts/build_dependency_graphs.py"), str(source)]
            output = directory / "graphs.jsonl"
            subprocess.run([*command, "-o", str(output)], cwd=directory, check=True, capture_output=True, text=True)
            contents = output.read_bytes()
            graphs = [nx.node_link_graph(json.loads(line), edges="edges") for line in contents.splitlines()]
            self.assertEqual([graph.graph["execution_id"] for graph in graphs], ["execution-1", "execution-2"])
            self.assertEqual(set(graphs[0]["root"]["child"]), {"temporal", "control"})
            self.assertEqual(set(graphs[1]), {"other"})
            dot = directory / "graph.dot"
            subprocess.run([*command, "-o", str(dot), "--format", "dot", "--execution-id", "execution-1"],
                           cwd=directory, check=True, capture_output=True, text=True)
            self.assertIn('label="control"', dot.read_text())

            invalid_output = directory / "invalid.jsonl"
            source.write_text(source.read_text() + "{}\n")
            result = subprocess.run([*command, "-o", str(invalid_output)], cwd=directory,
                                    check=False, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("invalid Transition Unit", result.stderr)
            self.assertFalse(invalid_output.exists())
            self.assertEqual(output.read_bytes(), contents)
