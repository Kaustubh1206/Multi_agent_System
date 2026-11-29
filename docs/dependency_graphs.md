# Phase 6 dependency graphs

Build one NetworkX `MultiDiGraph` for each execution in a Transition Unit JSONL file.

```bash
uv run --frozen python scripts/build_dependency_graphs.py \
  data/transitions/phase5-pilot.jsonl \
  --output data/graphs/phase5-pilot.jsonl
```

The output contains one graph per line in NetworkX node-link format. Read the
execution, trace, and task IDs under `graph`. Each node keeps the full observed
Transition Unit, including tool event IDs, status, retries, and state deltas.
The output path must be new. The builder checks all input before publishing.

## Edges

| Edge type | Evidence |
|---|---|
| `temporal` | An explicit invocation parent or interrupted invocation linked by a recorded human resume. A resume keeps its event ID on this edge. |
| `control` | The recorded parent invocation selected a route to the downstream invocation's agent. An observed self-loop links distinct invocations of the same agent. Entry and termination remain part of the trace and the outgoing route remains on the node. |
| `data` | The consumer's `state_producers` identifies the exact transition that wrote a field the consumer read. Each field gets its own edge and `state_version` is the producer's transition ID. A read with a null producer stays on the node. |

Multiple edges can connect the same nodes. The builder checks references and
acyclicity, and verifies that a source ends by the time its dependent invocation
starts. This matches the current graph's checkpoint-level state writes.
Timestamps and step numbers order the output for inspection. A sibling that
finishes earlier gains no dependency on another sibling from that timing alone.
If parallel execution is instrumented later, the recorder must capture the
actual parents and consumed state versions.

The graph records observable dependencies. A candidate upstream path provides
evidence for investigation. Evaluator ground truth remains in its separate file
and can be joined offline by execution ID.

## Query and inspect

```python
import json
from pathlib import Path

import networkx as nx

from matrace.dependency import candidate_subgraph, upstream_state_provenance

path = Path("data/graphs/phase5-pilot.jsonl")
with path.open(encoding="utf-8") as source:
    graph = nx.node_link_graph(json.loads(next(source)), edges="edges")

root = next(iter(nx.topological_sort(graph)))
target = list(nx.topological_sort(graph))[-1]
parents = list(graph.predecessors(target))
children = list(graph.successors(root))
ancestors = nx.ancestors(graph, target)
descendants = nx.descendants(graph, root)
paths = nx.all_simple_edge_paths(graph, root, target)
versions = upstream_state_provenance(graph, target, "runtime_database")
candidate = candidate_subgraph(graph, target, edge_types={"data"}, max_depth=2)
```

`upstream_state_provenance` follows recorded producers of the specified field,
newest first. `candidate_subgraph` defaults to upstream traversal and accepts
`direction="downstream"`. Use edge keys in path results to distinguish the
evidence along a path.

## Visualize an execution

Open the local browser viewer with a Transition Unit or dependency graph JSONL
file. The transition picker highlights the selected invocation in the graph and
opens its tool evidence and state details in the Transition Units tab. The graph
can show the full execution or the selected transition's upstream or downstream
dependencies, filtered by edge type.

```bash
uv run --frozen streamlit run scripts/view_execution.py \
  --server.address 127.0.0.1 -- data/transitions/phase5-pilot.jsonl
```

Omit the file argument to select a JSONL file in the browser. The viewer uses
the observable exports and runs without an Ollama or LangSmith connection.

Take an execution ID from the graph JSONL and export its Graphviz diagram.
With Graphviz installed, render the DOT file to SVG.

```bash
uv run --frozen python scripts/build_dependency_graphs.py \
  data/transitions/phase5-pilot.jsonl --execution-id EXECUTION_ID \
  --format dot --output data/graphs/execution.dot

dot -Tsvg data/graphs/execution.dot -o data/graphs/execution.svg
```

The diagram labels the edges by type and groups data fields between the same
pair of nodes. The JSONL retains the individual data edges. For the Phase 5
pilot, inspect the Identity-to-Order data dependency before the V2-01 timeout
and the confirmation path to the V2-21 cancellation attempt. In the faulted
V2-21 graph, the action receipt is observable alongside the empty order delta.
