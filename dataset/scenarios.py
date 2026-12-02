"""Join authored task inputs with evaluator-only labels by scenario ID."""

from .paths import resolve_dataset_paths
from .schemas.scenario import ScenarioSuite
from .utils.file_utils import DATA_DIR, read_json, read_jsonl, records_by_id


def load_scenario_suite(data_dir=DATA_DIR, *, version=None):
    paths = resolve_dataset_paths(data_dir, version=version)
    manifest = read_json(paths.manifest)
    tasks = records_by_id(read_jsonl(paths.reference(manifest.pop("tasks_file"))), "id")
    outcomes = records_by_id(read_jsonl(paths.reference(manifest.pop("outcomes_file"))), "id")
    if tasks.keys() != outcomes.keys():
        raise ValueError(f"Task and ground-truth IDs differ: {sorted(tasks.keys() ^ outcomes.keys())}")

    scenarios = []
    for case_id, task in tasks.items():
        outcome = outcomes[case_id]
        overlap = (task.keys() & outcome.keys()) - {"id"}
        if overlap:
            raise ValueError(f"{case_id} has fields in both task and ground truth: {sorted(overlap)}")
        scenarios.append({**task, **outcome})
    suite = {**manifest, "scenarios": scenarios}
    ScenarioSuite.model_validate(suite)
    return suite
