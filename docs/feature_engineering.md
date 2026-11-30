# Phase 7 feature engineering

Export one numerical vector per Transition Unit from a completed collection.
The extractor checks that each stored graph matches the observed Transition
Units and keeps the scenario splits from the collection manifest.

```bash
uv run --frozen python scripts/extract_features.py --collection retail-v2-batch-001
```

The command writes to `data/features/retail-v2-batch-001/`. Use
`--output-dir PATH` for another destination. Each split has its own JSONL file
and uses the column order in `schema.json`. A split can be empty for a small
collection. An execution with no Transition Units has no feature rows and is
counted in the schema summary.

## Feature schema

| Group | Observable signals |
|---|---|
| Execution | Latency in milliseconds, tool and model call counts, retries, resumes, recorded errors, empty and missing outputs, action attempts, and reported action receipts |
| State | Counts of consumed, written, and modified state fields and modified order fields |
| Consistency | Missing tool fields, known tool contract violations, conflicting order or owner references, observable policy contradictions, action and eligibility disagreements, receipt and recorded state disagreements, and refund amount or payment contradictions |
| Categorical | One-hot agent and Transition Unit status, plus multi-hot tool and attempted action types. Known categories use a fixed vocabulary with an extra column for unfamiliar agent, tool, and action types |
| Graph | Distinct predecessor and successor counts, incoming data and control edges, ancestor and descendant counts, longest dependency path from a root, and upstream transitions with recorded errors or consistency flags |

A tool error counts separately from an empty response or an error-free missing
response. Action receipts describe what the tool reported. The receipt/state
check compares the reported order change and ledger effect with the observed
transition, accounting for replayed receipts. Ownership checks compare
references when both are observable. Schema checks cover known tool response
shapes and the retail v2 order record. An invalid input trace schema or graph
fails collection validation before feature export.

State and consistency features use recorded inputs, outputs, and before/after
values. A plausible tool result can remain internally consistent even when it
is wrong. For example, if an incorrect policy string is returned and carried
unchanged into a decision, comparing those two strings alone cannot establish
a fault.

The schema describes **post-execution diagnosis** because successor and
descendant counts use the completed graph. Use the named feature groups in
`schema.json` for transition-only and graph-aware comparisons.

## Load a numerical matrix

Identifiers sit outside the `features` array so it can be loaded directly.
The extractor reads observable Transition Units and graph files. Task outcome,
injection status, expected outcomes, and authored scenario categories stay
outside the model input. The categorical vocabulary and feature definitions are
fixed, and Phase 7 has no fitted preprocessing step.

```python
import json
from pathlib import Path

import numpy as np

directory = Path("data/features/retail-v2-batch-001")
schema = json.loads((directory / "schema.json").read_text())
with (directory / "train.jsonl").open(encoding="utf-8") as source:
    rows = [json.loads(line) for line in source]
matrix = np.asarray([row["features"] for row in rows], dtype=float).reshape(len(rows), len(schema["columns"]))
```

Join labels separately by execution ID when selecting clean successful
training runs or evaluating the detector. Fit any learned preprocessing on
the selected training rows before applying it to validation and test.
