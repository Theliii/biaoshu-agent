"""Run repeatable synthetic/public evaluations."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from evaluation import run_evaluation

DEFAULT_MANIFEST = Path("demo_data/evaluation/scoring-v1/manifest.json")
DEFAULT_OUTPUT_DIR = Path("reports/evaluation")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run synthetic/public scoring evaluations.")
    parser.add_argument(
        "--manifest",
        type=Path,
        default=DEFAULT_MANIFEST,
        help="Path to the evaluation manifest JSON.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_OUTPUT_DIR,
        help="Directory where raw_predictions.json and summary_metrics.json are written.",
    )
    parser.add_argument(
        "--experiment-id",
        action="append",
        dest="experiment_ids",
        help="Experiment ID to run. Repeat to select multiple experiments. Defaults to all.",
    )
    args = parser.parse_args()

    result = run_evaluation(
        manifest_path=args.manifest,
        output_dir=args.output_dir,
        experiment_ids=args.experiment_ids,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
