# Phase 8 anomaly detection

The initial detector uses scikit-learn Isolation Forest to score individual
Transition Units after execution. Use the split feature CSVs, their schema,
and the collection manifest. [Phase 7 export guide](feature_engineering.md)

## Train and calibrate

```bash
uv run --frozen python -m experiments.train_detector --collection retail-v2-batch-001
```

The trainer joins evaluator records by execution ID and selects verified
clean, successful training executions. Model fitting takes only the numeric
feature columns. The trainer scores the verified clean, successful validation
transitions and freezes the 95th percentile as the anomaly threshold. A
collection needs clean successes in both splits to fit and calibrate.

The saved `detector.joblib` contains the fitted model, feature order, threshold,
seed, and reference counts. It lives under
`models/anomaly_detection/COLLECTION/graph-aware/` by default. Load only trusted
model files produced by the trainer.

## Score the test split

```bash
uv run --frozen python -m experiments.evaluate_detection --collection retail-v2-batch-001
```

Scoring uses `anomaly_score = -model.score_samples(X)`. Higher scores mean
more unusual behavior relative to the training reference. A transition is
flagged when its score is strictly above the frozen threshold. Interpret
the scores as rankings and the flags as leads for investigation.

Under `results/anomaly_detection/COLLECTION/graph-aware/`, the test output
includes `test_scores.csv` with one row per transition and
`test_evaluation.json` with the frozen threshold and metrics. The score CSV
contains the execution and transition IDs, the recorded agent, the score and
flag, and the observable feature values used by the detector.

Use `--score-only` to write scores independently of evaluator labels. Use
`--split validation` to inspect validation scores with the same frozen
threshold. For repeat exports, choose a fresh `--output-dir`.

## Interpret the metrics

Verified clean successful executions supply the reference negatives. Applied
fault locations supply known target steps, including locations in runs that
completed successfully. Other transitions in a faulted execution and
transitions from natural failures or harness errors are scored and excluded
from step-level classification metrics. A recorded injection location is
experimental evidence for localization. Causal attribution requires a
separate analysis.

The report includes the clean false-positive rate, recall at the frozen
threshold for injected transitions, and Hit@1, Hit@3, and Hit@5 within each
injected execution. Equal scores keep the feature CSV row order. Average
precision and F1 use only clean reference and injected-location rows, and
require both groups. Unavailable metrics appear as `null`. The initial
40-execution split plan reserves its faulted scenarios in training and
validation, so the test split can measure clean false positives.

## Add faults to the held-out test set

Collect a separate extension of the original test scenarios. The default
plan targets the five existing held-out tasks and reuses their recorded
clean test runs as controls. Each new fault links to a control that reached
the intended tool call. The original collection and detector stay on disk
as the experiment reference. [Held-out fault plan](../configs/heldout_faults.json)

```bash
uv run --frozen python -m experiments.collect_heldout_faults \
  --base-collection retail-v2-batch-001 --collection retail-v2-batch-001-heldout

uv run --frozen python scripts/extract_features.py --collection retail-v2-batch-001-heldout

uv run --frozen python -m experiments.evaluate_detection --collection retail-v2-batch-001-heldout
```

The evaluation command reads the saved detector from the base collection
and uses its frozen threshold. The extension writes its own scores and
evaluation summary under
`results/anomaly_detection/retail-v2-batch-001-heldout/graph-aware/`.
Use `--model-dir PATH` if the base model lives outside its default path.

The collector checks the fixture and authored scenario hashes and compares
Ollama model digests when they are recorded. It reports how many planned
faults were verified. To target a different set of test scenarios, pass a
custom `--fault-plan`. Use `--repeats N` for repeated faulted executions.

## Compare feature sets

Run both commands with `--feature-set transition-only` for the ablation. The
graph-aware detector uses all 51 features. The transition-only detector uses
the 42 non-graph features. Each fits and calibrates independently on the same
clean training and validation splits and writes its own model and results.

By default the commands use the master feature directory when it contains
a schema, then use the original split export when no master schema exists.
Set `--features-dir PATH` to select a specific directory containing
`schema.json` and the split CSVs.

Use the saved score CSV and dependency graphs to build the analyst’s
candidate evidence. [Phase 9 region guide](candidate_regions.md)
