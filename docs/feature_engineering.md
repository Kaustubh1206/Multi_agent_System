# Phase 7 feature engineering

Export one row of numerical features per Transition Unit from a completed collection.
The extractor checks that each stored graph matches the observed Transition
Units and keeps the scenario splits from the collection manifest.

```bash
uv run --frozen python scripts/extract_features.py --collection retail-v2-batch-001
```

Open `train.csv`, `validation.csv`, and `test.csv` under
`data/features/retail-v2-batch-001/` in Excel or another spreadsheet app. Each
CSV has four identifier columns followed by the 51 named numeric features.
The export also includes the JSONL vectors and `schema.json`. A split with
zero rows still has a CSV header. An execution with no Transition Units is
counted in the schema summary.

If you already extracted the JSONL vectors, add the CSV files from the saved
vectors and schema.

```bash
uv run --frozen python scripts/extract_features.py --collection retail-v2-batch-001 --from-jsonl
```

Use `--output-dir PATH` to specify a custom feature directory. Choose the same
directory as the existing export when adding CSVs.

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

directory = Path("data/features/retail-v2-batch-001")
schema = json.loads((directory / "schema.json").read_text())
columns = schema["columns"]
with (directory / "train.csv").open(encoding="utf-8", newline="") as source:
    rows = [[float(row[column]) for column in columns] for row in csv.DictReader(source)]
matrix = np.asarray(rows, dtype=float).reshape(len(rows), len(columns))
```

Join labels separately by execution ID when selecting clean successful
training runs or evaluating the detector. Fit any learned preprocessing on
the selected training rows before applying it to validation and test.

## Explore the features

After exporting the CSVs, open the notebook with the optional `eda` dependencies.

```bash
uv run --frozen --group eda jupyter lab notebooks/01_feature_eda.ipynb
```

The notebook audits all three splits and profiles their feature distributions.
Relationship plots use the training split by default. Its Z-score and IQR
thresholds use verified clean training executions from the evaluator labels.
Excess kurtosis summarizes tail shape. [EDA notebook](../notebooks/01_feature_eda.ipynb)
