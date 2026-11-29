"""Export one observed dependency graph per execution from Transition Unit JSONL."""

import argparse
import json
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

import networkx as nx

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from matrace.dependency import build_dependency_graphs
from matrace.dependency.builder import read_transition_units
from matrace.dependency.visualization import to_dot


def write_output(path, graphs, output_format):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as output:
            temporary = Path(output.name)
            if output_format == "dot":
                output.write(to_dot(graphs[0]))
            else:
                for graph in graphs:
                    record = nx.node_link_data(graph, edges="edges")
                    output.write(json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n")
        path.hardlink_to(temporary)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("transitions", type=Path, help="Input JSONL produced by build_transitions.py.")
    parser.add_argument("-o", "--output", type=Path, required=True, help="New output file.")
    parser.add_argument("--execution-id", help="Select a single execution by ID.")
    parser.add_argument("--format", choices=("jsonl", "dot"), default="jsonl", help="DOT exports one execution.")
    args = parser.parse_args()
    try:
        if args.output.exists():
            raise FileExistsError(f"Output already exists: {args.output}")
        graphs = build_dependency_graphs(read_transition_units(args.transitions))
        if args.execution_id:
            graphs = [graph for graph in graphs if graph.graph["execution_id"] == args.execution_id]
            if not graphs:
                raise ValueError(f"Unknown execution ID: {args.execution_id}")
        if args.format == "dot" and len(graphs) != 1:
            raise ValueError("Use --execution-id to select one graph for DOT export")
        write_output(args.output, graphs, args.format)
    except (OSError, ValueError) as error:
        raise SystemExit(f"Dependency graph construction failed: {error}") from None
    print(f"Wrote {len(graphs)} dependency graph(s) to {args.output}")


if __name__ == "__main__":
    main()
