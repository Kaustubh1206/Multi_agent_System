"""Run the local LLM Analyst on saved candidate failure regions."""

import argparse
from collections import Counter
from pathlib import Path

from langchain_ollama import ChatOllama
from ollama import ResponseError

from dataset.utils.file_utils import DATA_DIR, ROOT, publish_artifacts
from matrace.analyst.diagnose import analyze_region
from matrace.analyst.evidence import load_analysis_inputs
from matrace.analyst.prompt import DEFAULT_PROMPT_VERSION, SYSTEM_PROMPTS
from matrace.detection.dataset import load_collection
from matrace.detection.isolation_forest import FEATURE_SETS


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collection", required=True, help="Collection analyzed in Phase 9.")
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR, help="Manifest and trace root. Defaults to data/.")
    parser.add_argument("--split", choices=("test", "validation", "train"), default="test")
    parser.add_argument("--feature-set", choices=tuple(FEATURE_SETS), default="graph-aware")
    parser.add_argument("--regions", type=Path, help="Phase 9 candidate JSONL. Defaults to the standard results path.")
    parser.add_argument("--execution-id", action="append", help="Analyze a single execution. Repeat to select several.")
    parser.add_argument("--model", default="qwen3:4b", help="Installed Ollama model name.")
    parser.add_argument("--prompt-version", type=int, choices=tuple(SYSTEM_PROMPTS), default=DEFAULT_PROMPT_VERSION,
                        help="Analyst prompt version. Defaults to the Phase 10 prompt (2).")
    parser.add_argument("--require-direct-evidence", action="store_true",
                        help="Require direct citations for tool errors and action-state mismatches.")
    parser.add_argument("--citation-only-retry", action="store_true",
                        help="Retry just the citations when supporting evidence exists at the selected transition.")
    parser.add_argument("--context-window", type=int, default=16384, help="Ollama context size in tokens.")
    parser.add_argument("--max-output-tokens", type=int, default=2048, help="Ollama response budget in tokens.")
    parser.add_argument("--output-dir", type=Path, help="Destination for the diagnosis JSONL.")
    args = parser.parse_args()
    if args.citation_only_retry and not args.require_direct_evidence:
        parser.error("--citation-only-retry requires --require-direct-evidence.")
    if not 0 < args.max_output_tokens < args.context_window:
        parser.error("--max-output-tokens must be positive and smaller than --context-window.")

    try:
        collection, _ = load_collection(args.data_dir, args.collection)
        results = ROOT / "results"
        regions_path = args.regions or (
            results / "candidate_regions" / args.collection / args.feature_set / f"{args.split}_regions.jsonl"
        )
        output = args.output_dir or results / "analyst" / args.collection / args.feature_set
        diagnoses_path = output / f"{args.split}_diagnoses.jsonl"
        if diagnoses_path.exists():
            raise FileExistsError(f"Diagnosis output already exists: {diagnoses_path}. Choose another --output-dir.")
        inputs = load_analysis_inputs(regions_path, collection, args.data_dir, args.split, args.execution_id)
        analyst = ChatOllama(
            model=args.model, temperature=0, reasoning=False, num_ctx=args.context_window,
            num_predict=args.max_output_tokens,
        )

        output.mkdir(parents=True, exist_ok=True)
        statuses = Counter()
        sources = Counter()

        def diagnoses():
            for region, context in inputs:
                report = analyze_region(
                    region, context, analyst, model_name=args.model, prompt_version=args.prompt_version,
                    require_direct_evidence=args.require_direct_evidence, citation_only_retry=args.citation_only_retry,
                )
                statuses[report.diagnosis.status] += 1
                sources[report.source] += 1
                print(f"{region.execution_id}: {report.diagnosis.status} ({report.source})", flush=True)
                for issue in report.attempt_issues:
                    print(f"  Attempt {issue.attempt} ({issue.kind}) {issue.detail}", flush=True)
                yield report.model_dump_json()

        publish_artifacts([(diagnoses_path, diagnoses())])
    except (OSError, ValueError, KeyError, TypeError, AttributeError, ResponseError) as error:
        parser.error(str(error))

    print(f"Analyzed {len(inputs)} executions ({', '.join(f'{key}={value}' for key, value in sorted(statuses.items()))}).")
    print(f"Unusable model responses after retry: {sources['invalid_model_output']}.")
    print(f"Diagnoses: {diagnoses_path}")


if __name__ == "__main__":
    main()
