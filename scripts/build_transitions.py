"""Convert one or more Phase 3 trace files into Transition Unit JSONL."""

import argparse
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from matrace.transitions.builder import build_transitions, read_trace


def main():
    parser = argparse.ArgumentParser(description="Build Transition Units from Phase 3 JSONL traces.")
    parser.add_argument("traces", nargs="+", type=Path, help="Trace files, one execution per file.")
    parser.add_argument("-o", "--output", required=True, type=Path, help="New JSONL output path.")
    args = parser.parse_args()
    count = 0
    trace_ids = set()
    transition_ids = set()
    temporary = None
    try:
        if args.output.exists():
            raise FileExistsError(f"Output already exists: {args.output}")
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=args.output.parent, delete=False) as output:
            temporary = Path(output.name)
            for source in args.traces:
                try:
                    units = build_transitions(read_trace(source))
                    trace_id = units[0].trace_id
                    if trace_id in trace_ids:
                        raise ValueError(f"Duplicate input trace ID {trace_id}")
                    ids = {unit.transition_id for unit in units}
                    if collision := ids & transition_ids:
                        raise ValueError(f"Repeated invocation IDs across traces: {sorted(collision)}")
                except (OSError, ValueError) as exc:
                    raise ValueError(f"{source}: {exc}") from exc
                trace_ids.add(trace_id)
                transition_ids.update(ids)
                for unit in units:
                    output.write(unit.model_dump_json() + "\n")
                count += len(units)
        args.output.hardlink_to(temporary)
    except (OSError, ValueError) as exc:
        raise SystemExit(f"Transition construction failed: {exc}") from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    print(f"Wrote {count} Transition Units from {len(trace_ids)} traces to {args.output}")


if __name__ == "__main__":
    main()
