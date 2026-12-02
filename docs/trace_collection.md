# Execution corpus collection

Run a named collection from the repository root with the retail Ollama models
`qwen3:4b` and `qwen3:0.6b` available. The default collects a baseline for
each of the 32 supported scenarios, then runs the planned F1–F5 faults on their
eight target scenarios. Each fault run links to its baseline and starts a
fresh conversation with a fresh copy of the fixture. [Fault plan](../configs/fault_collection.json)

```bash
uv run --frozen python -m experiments.collect_traces --collection retail-v2-batch-001
```

For a smaller run, add `--case V2-01 --case V2-08 --case V2-21`. Use
`--repeats N` to collect each selected baseline and fault combination multiple
times. A repeat is another execution of the same scenario. Use
`--fault-plan PATH` to provide a custom plan or `--clean-only` to collect
without faults. Use a new collection name for each batch.

## Artifacts

| Path under `data/` | Contents |
|---|---|
| `traces/collections/NAME/` | Raw observable JSONL, one file per execution |
| `transitions/collections/NAME.jsonl` | Validated Transition Units |
| `graphs/collections/NAME.jsonl` | One dependency graph per valid execution |
| `ground_truth/execution_labels/NAME.jsonl` | Deterministic verdicts, applied fault evidence, and baseline links |
| `manifests/collections/NAME.json` | Fixture and policy versions, reference file hashes, Ollama model digests, execution IDs, artifact paths, and scenario splits |

The manifest uses paths relative to the data directory. It assigns the full
scenario catalog approximately 70% train, 15% validation, and 15% test using the
split seed. Runs of the same scenario, including clean and faulted repeats,
share a split. Keep the catalog version and split seed consistent across
batches that you intend to combine. Generated collections are stored locally.

### Collection layout compatibility

The collectors write the legacy layout above with collection manifest schema
version `1`. Readers also accept schema version `2` under
`data/executions/NAME/collection_manifest.json`. A collection name can appear in
one layout per data root. Both schemas store artifact references relative to
`--data-dir`.

Schema version `2` resolves traces under `executions/NAME/raw_traces/`, labels
under `executions/NAME/ground_truth/`, and derived Transition Units and graphs
under `processed/NAME/transition_units/` and `processed/NAME/dependency_graphs/`.
When present, its processed feature schema is `processed/NAME/features/schema.json`
and its split CSVs live under `processed/NAME/ml_datasets/`. Feature export
commands continue to use their existing default destination and `--output-dir`.

Dataset readers prefer the active legacy fixture and can read a copy under
`data/dataset/retail-v2.0/` with the same internal paths. A named version can be
selected with `resolve_dataset_paths(data_dir, version=...)` or
`load_scenario_suite(data_dir, version=...)`. A dataset with `dataset_manifest.json`
at its root uses `policies/policies.json`. Historical reference hashes retain
their names relative to the archived dataset root.

The evaluator records clean successes, natural failures, fault-injected
successes, and fault-injected failures as separate categories. Missed targets
and execution errors stay in the label file for audit. An execution error
before any node starts can have only a raw trace and a label. If a collection
is interrupted, completed raw traces and flushed label rows can be imported
into a new named collection.

Generate features from the observable Transition Units and graphs. Use
`execution_id` to join the labels for evaluation. Fit any learned transforms
on the training split, and use the audit categories when choosing which
executions to score.

## Import the existing Phase 5 pilot

Import the raw traces and their matching run labels without rerunning the MAS.

```bash
uv run --frozen python -m experiments.collect_traces --collection phase5-pilot-v1 \
  --from-traces data/traces/phase5 \
  --from-labels data/ground_truth/execution_labels/phase5-pilot.jsonl
```

Only executions with matching labels are included. Imported manifests leave
historical model digests unknown. The collector checks the labels against the
current authored scenarios and records the reference files used for that check.

Open any resulting Transition Unit or dependency graph export in the local
viewer. [Dependency graph guide](dependency_graphs.md#visualize-an-execution)

Export numerical rows from the collection. [Phase 7 feature guide](feature_engineering.md)

Collect and verify the two development pairs for Phase 10.5. [Paired development pilot](development_pilot.md)
