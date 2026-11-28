"""Run the offline retail pilot and fixture validation."""
import sys
from pathlib import Path
from zoneinfo import ZoneInfoNotFoundError

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dataset.validators.scenario_validator import validate_pilot


def main():
    try:
        cases = validate_pilot()
    except (OSError, ValueError, KeyError, StopIteration, ZoneInfoNotFoundError) as exc:
        raise SystemExit(f"Pilot validation failed: {exc}") from None
    for case in cases:
        print(f"{case.id}  {case.title}")
    print(f"Validated {len(cases)} authored pilot specifications against {cases[0].fixture}.")


if __name__ == "__main__":
    main()
