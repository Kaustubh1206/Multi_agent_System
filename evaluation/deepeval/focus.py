"""Run the MAS once per task and focus on completion and answer correctness."""
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from evaluation.deepeval.runner import main

if __name__ == "__main__":
    main(["Task Completion", "Answer Correctness"])
