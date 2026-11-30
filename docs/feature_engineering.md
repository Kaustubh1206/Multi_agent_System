# Phase 7 feature engineering

Export one row of numerical features per Transition Unit from a completed
collection. The extractor checks that each stored graph matches the observed
Transition Units. The collection manifest keeps scenario-level split assignments.

## Create the master dataset

```bash
uv run --frozen python scripts/extract_features.py --collection retail-v2-batch-001 --master
```

This writes `master.jsonl`, `master.csv`, and `schema.json` under
`data/features/retail-v2-batch-001/master/`. The CSV has four identifier columns
followed by the 51 named numeric features. Each execution appears in the
manifest, including any execution without Transition Units.

Reuse an existing split JSONL export to create the master files.

```bash
uv run --frozen python scripts/extract_features.py --collection retail-v2-batch-001 --master --from-jsonl
```

Use `--output-dir PATH` for a custom base directory. Pass that same base path
to the downstream split command and set `MATRACE_FEATURE_DIR` to it in Jupyter.

## Run EDA, then export the splits

Open the notebook and run all cells. It reads the master CSV with split
assignments from the manifest.

```bash
uv run --frozen --group eda jupyter lab notebooks/01_feature_eda.ipynb
```

Use the full view for coverage and descriptive EDA. Set
`RELATIONSHIP_SCOPE = "train"` for decisions that will affect the model. The
Z-score and IQR references use verified clean training executions.
[EDA notebook](../notebooks/01_feature_eda.ipynb)

After EDA, write `train.csv`, `validation.csv`, and `test.csv` in the master
directory. The command verifies execution IDs and row counts and uses the
manifest's split for every row of the scenario. A split with zero rows still
gets a CSV header.

```bash
uv run --frozen python scripts/extract_features.py --collection retail-v2-batch-001 --split-master
```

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

Use the named feature columns in `schema.json` to select the numeric matrix.
The extractor reads observable Transition Units and graph files. Task outcome,
injection status, expected outcomes, and authored scenario categories stay
outside the model input. The categorical vocabulary and feature definitions are
fixed, and Phase 7 has no fitted preprocessing step.

```python
import csv
import json
from pathlib import Path

import numpy as np

directory = Path("data/features/retail-v2-batch-001/master")
schema = json.loads((directory / "schema.json").read_text())
columns = schema["columns"]
with (directory / "train.csv").open(encoding="utf-8", newline="") as source:
    rows = [[float(row[column]) for column in columns] for row in csv.DictReader(source)]
matrix = np.asarray(rows, dtype=float).reshape(len(rows), len(columns))
```

Join labels separately by execution ID when selecting clean successful
training runs or evaluating the detector. Fit any learned preprocessing on
the selected training rows before applying it to validation and test.

For a direct split export, run the extractor with just `--collection`. Use
`--from-jsonl` on its own to add CSVs to an older split JSONL export.

Fit and evaluate the initial Isolation Forest on the exported splits.
[Phase 8 anomaly detection guide](anomaly_detection.md)
