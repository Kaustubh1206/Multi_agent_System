"""JSON fixture loading and deterministic retail lookups."""
from copy import deepcopy
from datetime import date

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool

from dataset.fixture import load_fixture
from dataset.paths import resolve_dataset_paths
from dataset.utils.file_utils import DATABASE_DIR, DATA_DIR, read_json


SIMPLE_DATA = DATA_DIR / "fixtures" / "simple-retail"
DATA = DATABASE_DIR


def load_customers():
    if DATA == SIMPLE_DATA:
        return read_json(DATA / "customers.json")
    return load_fixture(None if DATA == DATABASE_DIR else DATA)


def load_database():
    """Start a run from fresh nested JSON records and an empty transaction ledger."""
    database = deepcopy(load_customers())
    if not isinstance(database, dict) or not isinstance(database.get("customers"), list):
        raise ValueError("The retail fixture must contain a customer list")
    date.fromisoformat(database["evaluation_date"])
    version = database.get("policy_version", "simple-retail-v1")
    if version == "retail-v2.0":
        policy_path = resolve_dataset_paths().policy if DATA == DATABASE_DIR else DATA / "policies.json"
        policy = read_json(policy_path)
        if policy["version"] != version:
            raise ValueError("Policy document and dataset versions differ")
        database["policy_sections"] = policy["sections"]
    else:
        text = (DATA / "policy.md").read_text()
        if f"`{version}`" not in text:
            raise ValueError("Policy document and dataset versions differ")
        database["legacy_policy"] = text
    database["transactions"] = {}
    return database


def runtime_database(config: RunnableConfig | None = None):
    database = (config or {}).get("configurable", {}).get("retail_database")
    return database if database is not None else load_database()


@tool
def identify_customer(name: str | None = None, email: str | None = None,
                      config: RunnableConfig = None) -> dict:
    """Find a unique fictional customer by exact full name or email, ignoring case."""
    name = (name or "").strip().casefold()
    email = (email or "").strip().casefold()
    if not name and not email:
        return {"status": "missing_information"}
    matches = [c for c in runtime_database(config)["customers"]
               if (not name or c["name"].casefold() == name)
               and (not email or c["email"].casefold() == email)]
    if not matches:
        return {"status": "not_found"}
    if len(matches) != 1:
        return {"status": "ambiguous"}
    customer = matches[0]
    return {"status": "matched", "customer_id": customer["customer_id"]}


def owned_order(database, customer_id, order_id):
    for customer in database["customers"]:
        if customer["customer_id"] == customer_id:
            orders = customer.get("orders", [customer.get("order")])
            for order in orders:
                if order and order["order_id"] == order_id:
                    return order


@tool
def get_order(customer_id: str, order_id: str, config: RunnableConfig = None) -> dict:
    """Read only an order belonging to the identified customer; otherwise return unavailable."""
    order = owned_order(runtime_database(config), customer_id, order_id)
    if order is not None:
        return {"status": "found", "order": deepcopy(order)}
    # Unknown order and another customer's order have the same public response.
    return {"status": "unavailable"}


@tool
def get_policy(topic: str, config: RunnableConfig = None) -> dict:
    """Read the short versioned policy document for an allowed public topic."""
    if topic not in {"returns", "refunds", "cancellations", "shipping", "identification"}:
        return {"status": "unsupported"}
    database = runtime_database(config)
    version = database.get("policy_version", "simple-retail-v1")
    if version == "retail-v2.0":
        rules = {"returns": ["P4", "P5", "P6"], "refunds": ["P7"], "cancellations": ["P9"],
                 "shipping": ["P8"], "identification": ["P2"]}[topic]
        sections = database["policy_sections"]
        return {"status": "found", "version": version, "topic": topic,
                "answer": "\n\n".join(rule + " " + sections[rule].strip() for rule in rules)}
    if topic not in {"returns", "refunds", "cancellations"}:
        return {"status": "unsupported"}
    # Policy lines have stable prefixes; missing rules are data errors, not guesses.
    prefix = {"returns": "- A returnable item", "refunds": "- Refunds are processed",
              "cancellations": "- Pending orders"}[topic]
    answer = next(line.removeprefix("- ") for line in database["legacy_policy"].splitlines()
                  if line.startswith(prefix))
    return {"status": "found", "version": version, "topic": topic, "answer": answer}
