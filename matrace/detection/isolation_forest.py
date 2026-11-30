"""Fit a clean reference model and score transitions with a frozen threshold."""

from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

import joblib
import numpy as np
from sklearn import __version__ as sklearn_version
from sklearn.ensemble import IsolationForest

from matrace.features.dataset import ROW_METADATA
from matrace.features.extractor import AGENTS, FEATURE_COLUMNS, FEATURE_GROUPS


FEATURE_SETS = {
    "graph-aware": FEATURE_COLUMNS,
    "transition-only": tuple(column for column in FEATURE_COLUMNS if column not in FEATURE_GROUPS["graph"]),
}
CALIBRATION_QUANTILE = .95


def feature_matrix(rows, columns):
    matrix = np.asarray([row["features"] for row in rows], dtype=float).reshape(len(rows), len(FEATURE_COLUMNS))
    return matrix[:, [FEATURE_COLUMNS.index(column) for column in columns]]


@dataclass(frozen=True)
class Detector:
    model: IsolationForest
    collection: str
    dataset_version: str
    feature_set: str
    columns: tuple[str, ...]
    threshold: float
    training_executions: int
    training_transitions: int
    calibration_executions: int
    calibration_transitions: int
    sklearn_version: str

    def scores(self, rows):
        if not rows:
            return np.empty(0, dtype=float)
        return -self.model.score_samples(feature_matrix(rows, self.columns))

    def score_transitions(self, rows):
        """Return observable evidence and scores without access to evaluator labels."""
        results = []
        for row, score in zip(rows, self.scores(rows), strict=True):
            values = dict(zip(FEATURE_COLUMNS, row["features"], strict=True))
            encodings = {agent: values[f"agent_{agent}"] for agent in (*AGENTS, "other")}
            active = [agent for agent, value in encodings.items() if value == 1]
            if len(active) != 1 or any(value not in (0, 1) for value in encodings.values()):
                raise ValueError(f"Invalid agent encoding for {row['transition_id']}")
            results.append({
                **{key: row[key] for key in ROW_METADATA},
                "agent": active[0], "anomaly_score": float(score), "anomaly_flag": bool(score > self.threshold),
                "observable_features": {column: values[column] for column in self.columns},
            })
        return results

    def metadata(self):
        return {
            "collection": self.collection, "dataset_version": self.dataset_version, "feature_set": self.feature_set,
            "feature_columns": list(self.columns), "threshold": self.threshold,
            "calibration_quantile": CALIBRATION_QUANTILE, "training_executions": self.training_executions,
            "training_transitions": self.training_transitions, "calibration_executions": self.calibration_executions,
            "calibration_transitions": self.calibration_transitions, "random_state": self.model.random_state,
            "sklearn_version": self.sklearn_version, "mode": "post_execution",
        }


def fit_detector(training, validation, *, collection, dataset_version, feature_set="graph-aware", seed=42):
    """Fit with verified clean training and validation rows supplied by the evaluator."""
    if not training:
        raise ValueError("No verified clean successful transitions in the training split.")
    if not validation:
        raise ValueError("No verified clean successful transitions in the validation split for calibration.")
    columns = FEATURE_SETS[feature_set]
    model = IsolationForest(n_estimators=100, random_state=seed)
    model.fit(feature_matrix(training, columns))
    calibration = -model.score_samples(feature_matrix(validation, columns))
    return Detector(
        model=model, collection=collection, dataset_version=dataset_version, feature_set=feature_set,
        columns=columns, threshold=float(np.quantile(calibration, CALIBRATION_QUANTILE)),
        training_executions=len({row["execution_id"] for row in training}), training_transitions=len(training),
        calibration_executions=len({row["execution_id"] for row in validation}), calibration_transitions=len(validation),
        sklearn_version=sklearn_version,
    )


def save_detector(detector, path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
    try:
        joblib.dump(detector, temporary)
        path.hardlink_to(temporary)
    finally:
        temporary.unlink(missing_ok=True)


def load_detector(path):
    """Load a trusted local artifact produced by the Phase 8 trainer."""
    detector = joblib.load(path)
    if (not isinstance(detector, Detector) or detector.sklearn_version != sklearn_version
            or detector.columns != FEATURE_SETS.get(detector.feature_set)):
        raise ValueError("Detector artifact is incompatible with this feature schema or scikit-learn version.")
    return detector
