"""Read the versioned data artifacts used by the runtime and evaluators."""
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = ROOT / "data"
DATABASE_DIR = DATA_DIR / "database"
DATABASE_FILES = ("customers.json", "products.json", "orders.json", "payments.json", "policies.json", "transactions.json")


def read_json(path):
    return json.loads(path.read_bytes())


def read_jsonl(path):
    with path.open(encoding="utf-8") as source:
        for line_number, line in enumerate(source, start=1):
            try:
                yield json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{path}:{line_number}: {exc.msg}") from exc


def records_by_id(records, field):
    indexed = {}
    for record in records:
        key = record[field]
        if key in indexed:
            raise ValueError(f"Duplicate {field}: {key}")
        indexed[key] = record
    return indexed
