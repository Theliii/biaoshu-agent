from __future__ import annotations

import json
from pathlib import Path

from evaluation import run_evaluation

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "demo_data/evaluation/scoring-v1/manifest.json"


def test_scoring_evaluation_writes_raw_and_summary_reports(tmp_path: Path) -> None:
    result = run_evaluation(manifest_path=MANIFEST, output_dir=tmp_path)

    raw_path = Path(result["raw_predictions_path"])
    summary_path = Path(result["summary_metrics_path"])
    assert raw_path.exists()
    assert summary_path.exists()

    raw = json.loads(raw_path.read_text(encoding="utf-8"))
    summary = json.loads(summary_path.read_text(encoding="utf-8"))

    assert raw["data_origin"] == "synthetic"
    assert raw["data_classification"] == "PUBLIC"
    assert summary["sample_count"] == 11
    assert summary["experiment_count"] == 5
    assert len(raw["results"]) == 55

    baseline = next(
        experiment
        for experiment in summary["experiments"]
        if experiment["experiment_id"] == "single_agent_hybrid_reranker_rules"
    )
    assert baseline["metrics"]["private_mode_external_request_count"] == 0
    assert baseline["metrics"]["cross_project_error_recall_count"] == 1
    assert baseline["failure_count"] > 0
    assert any(
        failure["sample_id"] == "cross_project_bad_recall" for failure in baseline["failures"]
    )


def test_scoring_evaluation_supports_single_experiment_selection(tmp_path: Path) -> None:
    result = run_evaluation(
        manifest_path=MANIFEST,
        output_dir=tmp_path,
        experiment_ids=["current_workflow_hybrid_reranker_no_rules"],
    )

    summary = json.loads(Path(result["summary_metrics_path"]).read_text(encoding="utf-8"))
    raw = json.loads(Path(result["raw_predictions_path"]).read_text(encoding="utf-8"))

    assert summary["experiment_count"] == 1
    assert summary["experiments"][0]["experiment_id"] == "current_workflow_hybrid_reranker_no_rules"
    assert len(raw["results"]) == summary["sample_count"]
    assert summary["experiments"][0]["metrics"]["groundless_generation_rate"] is not None
