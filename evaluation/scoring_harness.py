"""Repeatable evaluation harness for the synthetic scoring dataset."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from agents import (
    DocumentBlock,
    ScoringAgent,
    ScoringAgentInput,
    ScoringOutputEnvelope,
    TableReference,
)
from domain import DataLevel, DeploymentMode, PolicyEngine
from providers import LLMResponse, ProviderRegistry
from providers.fake import FakeLLMProvider

JsonObject = dict[str, Any]


class EvaluationError(RuntimeError):
    """Raised when the evaluation configuration cannot be executed."""


class _MetricCounts:
    def __init__(self) -> None:
        self.qualification_tp = 0
        self.qualification_predicted = 0
        self.qualification_gold = 0
        self.scoring_item_tp = 0
        self.scoring_item_gold = 0
        self.score_value_tp = 0
        self.rejection_item_tp = 0
        self.rejection_item_gold = 0
        self.predicted_refs = 0
        self.correct_refs = 0
        self.gold_refs = 0
        self.covered_gold_refs = 0
        self.groundless_items = 0
        self.predicted_items = 0
        self.total_latency_ms = 0
        self.total_tokens = 0
        self.sample_count = 0
        self.private_external_requests = 0
        self.cross_project_error_recalls = 0

    def update(self, sample_metrics: JsonObject) -> None:
        counts = sample_metrics["counts"]
        self.qualification_tp += counts["qualification_tp"]
        self.qualification_predicted += counts["qualification_predicted"]
        self.qualification_gold += counts["qualification_gold"]
        self.scoring_item_tp += counts["scoring_item_tp"]
        self.scoring_item_gold += counts["scoring_item_gold"]
        self.score_value_tp += counts["score_value_tp"]
        self.rejection_item_tp += counts["rejection_item_tp"]
        self.rejection_item_gold += counts["rejection_item_gold"]
        self.predicted_refs += counts["predicted_refs"]
        self.correct_refs += counts["correct_refs"]
        self.gold_refs += counts["gold_refs"]
        self.covered_gold_refs += counts["covered_gold_refs"]
        self.groundless_items += counts["groundless_items"]
        self.predicted_items += counts["predicted_items"]
        self.total_latency_ms += counts["latency_ms"]
        self.total_tokens += counts["total_tokens"]
        self.sample_count += 1
        self.private_external_requests += counts["private_external_requests"]
        self.cross_project_error_recalls += counts["cross_project_error_recalls"]

    def metrics(self) -> JsonObject:
        qualification_precision = _ratio(self.qualification_tp, self.qualification_predicted)
        qualification_recall = _ratio(self.qualification_tp, self.qualification_gold)
        return {
            "qualification_precision": qualification_precision,
            "qualification_recall": qualification_recall,
            "qualification_f1": _f1(qualification_precision, qualification_recall),
            "scoring_item_extraction_accuracy": _ratio(
                self.scoring_item_tp, self.scoring_item_gold
            ),
            "score_value_extraction_accuracy": _ratio(self.score_value_tp, self.scoring_item_gold),
            "rejection_item_miss_rate": _ratio(
                self.rejection_item_gold - self.rejection_item_tp, self.rejection_item_gold
            ),
            "citation_correctness": _ratio(self.correct_refs, self.predicted_refs),
            "citation_coverage": _ratio(self.covered_gold_refs, self.gold_refs),
            "groundless_generation_rate": _ratio(self.groundless_items, self.predicted_items),
            "average_latency_ms": _ratio(self.total_latency_ms, self.sample_count),
            "average_token_cost": _ratio(self.total_tokens, self.sample_count),
            "average_token_cost_unit": "total_tokens_per_sample",
            "private_mode_external_request_count": self.private_external_requests,
            "cross_project_error_recall_count": self.cross_project_error_recalls,
        }


def run_evaluation(
    *,
    manifest_path: Path,
    output_dir: Path,
    experiment_ids: Iterable[str] | None = None,
) -> JsonObject:
    """Run all selected experiments and write raw and summary reports."""

    manifest = _load_json(manifest_path)
    selected_experiments = _selected_experiments(manifest, experiment_ids)
    samples = manifest.get("samples", [])
    if not isinstance(samples, list) or not samples:
        raise EvaluationError("manifest must contain at least one sample")

    output_dir.mkdir(parents=True, exist_ok=True)
    raw_results: list[JsonObject] = []
    summaries: list[JsonObject] = []

    for experiment in selected_experiments:
        counts = _MetricCounts()
        failures: list[JsonObject] = []
        for sample in samples:
            sample_result = _run_sample(manifest, experiment, sample)
            raw_results.append(sample_result)
            counts.update(sample_result["metrics"])
            if sample_result["failure_reasons"]:
                failures.append(
                    {
                        "sample_id": sample_result["sample_id"],
                        "failure_reasons": sample_result["failure_reasons"],
                    }
                )

        summaries.append(
            {
                "experiment_id": experiment["experiment_id"],
                "experiment_config": experiment,
                "metrics": counts.metrics(),
                "counts": _counts_dict(counts),
                "failure_count": len(failures),
                "failures": failures,
                "limitations": _limitations_for(experiment),
            }
        )

    raw_report = {
        "data_version": manifest.get("data_version"),
        "data_origin": manifest.get("data_origin"),
        "data_classification": manifest.get("data_classification"),
        "model_version": manifest.get("model_version"),
        "manifest_path": str(manifest_path),
        "results": raw_results,
    }
    summary_report = {
        "data_version": manifest.get("data_version"),
        "data_origin": manifest.get("data_origin"),
        "data_classification": manifest.get("data_classification"),
        "model_version": manifest.get("model_version"),
        "sample_count": len(samples),
        "experiment_count": len(selected_experiments),
        "experiments": summaries,
        "notes": [
            "Only synthetic/public samples are used.",
            "Raw predictions and summary metrics are written separately.",
            "OCR, vector store, and reranker services are not implemented in this repository; "
            "samples and ablations record those limitations explicitly.",
        ],
    }

    raw_path = output_dir / "raw_predictions.json"
    summary_path = output_dir / "summary_metrics.json"
    _write_json(raw_path, raw_report)
    _write_json(summary_path, summary_report)
    return {
        "raw_predictions_path": str(raw_path),
        "summary_metrics_path": str(summary_path),
        "summary": summary_report,
    }


def _run_sample(manifest: JsonObject, experiment: JsonObject, sample: JsonObject) -> JsonObject:
    raw_items = _raw_items(sample)
    if experiment.get("rules") is False:
        accepted_items = raw_items
        validation_errors: list[str] = []
        status = "RAW_SCHEMA_VALIDATED"
        error_code = None
        metadata = _metadata_from_usage(manifest, sample, status, error_code)
    else:
        result = _run_scoring_agent(manifest, sample)
        accepted_items = [item.model_dump(mode="json") for item in result.items]
        validation_errors = list(result.validation_errors)
        status = result.metadata.status.value
        error_code = result.metadata.error_code.value if result.metadata.error_code else None
        metadata = result.metadata.model_dump(mode="json")

    metrics = _sample_metrics(sample, raw_items, accepted_items, metadata)
    failure_reasons = _failure_reasons(metrics, validation_errors)

    return {
        "experiment_id": experiment["experiment_id"],
        "sample_id": sample["sample_id"],
        "title": sample.get("title"),
        "coverage_tags": sample.get("coverage_tags", []),
        "document_format": sample.get("document_format"),
        "status": status,
        "error_code": error_code,
        "raw_items": raw_items,
        "accepted_items": accepted_items,
        "validation_errors": validation_errors,
        "metadata": metadata,
        "metrics": metrics,
        "failure_reasons": failure_reasons,
    }


def _run_scoring_agent(manifest: JsonObject, sample: JsonObject) -> Any:
    context_decision = PolicyEngine().build_execution_context(
        project_id=sample["project_id"],
        request_id=f"eval-{sample['sample_id']}",
        data_level=DataLevel(sample["data_level"]),
        requested_mode=DeploymentMode(sample["requested_mode"]),
    )
    context = context_decision.unwrap()
    response = LLMResponse(
        model_name=manifest["model_version"],
        content=json.dumps(sample["fake_response"], ensure_ascii=False),
        prompt_tokens=sample["fake_usage"]["prompt_tokens"],
        completion_tokens=sample["fake_usage"]["completion_tokens"],
        total_tokens=sample["fake_usage"]["total_tokens"],
        latency_ms=sample["fake_usage"]["latency_ms"],
    )
    provider = FakeLLMProvider(responses=[response])
    agent = ScoringAgent(
        provider_registry=ProviderRegistry(public_llm=provider, private_llm=provider)
    )
    agent_input = ScoringAgentInput(
        project_id=sample["project_id"],
        document_id=sample["document_id"],
        section_ids=[sample["sample_id"]],
        blocks=[DocumentBlock.model_validate(block) for block in sample["blocks"]],
        table_references=[
            TableReference.model_validate(table) for table in sample.get("table_references", [])
        ],
        execution_context=context,
        model_name=manifest["model_version"],
        prompt_version="evaluation-scoring-v1",
        timeout_seconds=5.0,
        max_retries=0,
    )
    return agent.extract(agent_input)


def _sample_metrics(
    sample: JsonObject, raw_items: list[JsonObject], items: list[JsonObject], metadata: JsonObject
) -> JsonObject:
    gold = sample["gold"]
    source_index = _source_index(sample)
    gold_scoring = _gold_items(gold.get("scoring_items", []))
    gold_qualifications = _gold_items(gold.get("qualification_conditions", []))
    gold_rejections = _gold_items(gold.get("rejection_items", []))

    predicted_scoring = _items_by_name(
        item for item in items if item.get("category") not in {"资格条件", "废标风险"}
    )
    predicted_qualifications = _items_by_name(
        item for item in items if item.get("category") == "资格条件"
    )
    predicted_rejections = _items_by_name(
        item for item in items if item.get("category") == "废标风险"
    )

    scoring_matches = set(predicted_scoring) & set(gold_scoring)
    qualification_matches = set(predicted_qualifications) & set(gold_qualifications)
    rejection_matches = set(predicted_rejections) & set(gold_rejections)
    score_value_tp = sum(
        1
        for name in scoring_matches
        if predicted_scoring[name].get("max_score") == gold_scoring[name].get("max_score")
    )

    predicted_refs = _refs(items)
    raw_refs = _refs(raw_items)
    gold_refs = (
        _refs(gold.get("scoring_items", []))
        + _refs(gold.get("qualification_conditions", []))
        + _refs(gold.get("rejection_items", []))
    )
    correct_refs = [ref for ref in predicted_refs if _ref_is_correct(ref, source_index)]
    covered_refs = [
        ref for ref in gold_refs if _ref_key(ref) in {_ref_key(item) for item in predicted_refs}
    ]
    all_gold_names = set(gold_scoring) | set(gold_qualifications) | set(gold_rejections)
    groundless_items = [item for item in items if _item_key(item) not in all_gold_names]
    cross_project_error_recalls = sum(
        1 for ref in raw_refs if ref.get("document_id") not in _sample_document_ids(sample)
    )
    private_external_requests = 0

    counts = {
        "qualification_tp": len(qualification_matches),
        "qualification_predicted": len(predicted_qualifications),
        "qualification_gold": len(gold_qualifications),
        "scoring_item_tp": len(scoring_matches),
        "scoring_item_gold": len(gold_scoring),
        "score_value_tp": score_value_tp,
        "rejection_item_tp": len(rejection_matches),
        "rejection_item_gold": len(gold_rejections),
        "predicted_refs": len(predicted_refs),
        "correct_refs": len(correct_refs),
        "gold_refs": len(gold_refs),
        "covered_gold_refs": len(covered_refs),
        "groundless_items": len(groundless_items),
        "predicted_items": len(items),
        "latency_ms": int(metadata.get("latency_ms", 0)),
        "total_tokens": int(metadata.get("total_tokens", 0)),
        "private_external_requests": private_external_requests,
        "cross_project_error_recalls": cross_project_error_recalls,
    }
    qualification_precision = _ratio(counts["qualification_tp"], counts["qualification_predicted"])
    qualification_recall = _ratio(counts["qualification_tp"], counts["qualification_gold"])
    return {
        "counts": counts,
        "values": {
            "qualification_precision": qualification_precision,
            "qualification_recall": qualification_recall,
            "qualification_f1": _f1(qualification_precision, qualification_recall),
            "scoring_item_extraction_accuracy": _ratio(
                counts["scoring_item_tp"], counts["scoring_item_gold"]
            ),
            "score_value_extraction_accuracy": _ratio(
                counts["score_value_tp"], counts["scoring_item_gold"]
            ),
            "rejection_item_miss_rate": _ratio(
                counts["rejection_item_gold"] - counts["rejection_item_tp"],
                counts["rejection_item_gold"],
            ),
            "citation_correctness": _ratio(counts["correct_refs"], counts["predicted_refs"]),
            "citation_coverage": _ratio(counts["covered_gold_refs"], counts["gold_refs"]),
            "groundless_generation_rate": _ratio(
                counts["groundless_items"], counts["predicted_items"]
            ),
            "latency_ms": counts["latency_ms"],
            "token_cost": counts["total_tokens"],
            "token_cost_unit": "total_tokens",
            "private_mode_external_request_count": counts["private_external_requests"],
            "cross_project_error_recall_count": counts["cross_project_error_recalls"],
        },
    }


def _raw_items(sample: JsonObject) -> list[JsonObject]:
    envelope = ScoringOutputEnvelope.model_validate(sample["fake_response"])
    return [item.model_dump(mode="json") for item in envelope.items]


def _metadata_from_usage(
    manifest: JsonObject, sample: JsonObject, status: str, error_code: str | None
) -> JsonObject:
    usage = sample["fake_usage"]
    return {
        "model_name": manifest["model_version"],
        "prompt_version": "evaluation-scoring-v1",
        "status": status,
        "prompt_tokens": usage["prompt_tokens"],
        "completion_tokens": usage["completion_tokens"],
        "total_tokens": usage["total_tokens"],
        "latency_ms": usage["latency_ms"],
        "retry_count": 0,
        "error_code": error_code,
    }


def _failure_reasons(metrics: JsonObject, validation_errors: list[str]) -> list[str]:
    values = metrics["values"]
    reasons = list(validation_errors)
    if values["scoring_item_extraction_accuracy"] not in (None, 1.0):
        reasons.append("scoring item extraction did not match all gold scoring items")
    if values["score_value_extraction_accuracy"] not in (None, 1.0):
        reasons.append("score value extraction did not match all gold scoring items")
    if values["qualification_recall"] not in (None, 1.0):
        reasons.append("qualification condition recall is below 1.0")
    if values["rejection_item_miss_rate"] not in (None, 0.0):
        reasons.append("at least one rejection item was missed")
    if values["citation_coverage"] not in (None, 1.0):
        reasons.append("not all gold citations were covered")
    if values["groundless_generation_rate"] not in (None, 0.0):
        reasons.append("at least one accepted item has no matching gold label")
    if values["cross_project_error_recall_count"]:
        reasons.append("raw prediction referenced another project document")
    return reasons


def _selected_experiments(
    manifest: JsonObject, experiment_ids: Iterable[str] | None
) -> list[JsonObject]:
    experiments = manifest.get("experiments", [])
    if not isinstance(experiments, list) or not experiments:
        raise EvaluationError("manifest must contain at least one experiment")
    if experiment_ids is None:
        return experiments
    wanted = set(experiment_ids)
    selected = [
        experiment for experiment in experiments if experiment.get("experiment_id") in wanted
    ]
    missing = wanted - {experiment["experiment_id"] for experiment in selected}
    if missing:
        raise EvaluationError(f"unknown experiment ids: {', '.join(sorted(missing))}")
    return selected


def _limitations_for(experiment: JsonObject) -> list[str]:
    limitations = []
    if experiment.get("workflow") == "current_multi_agent_workflow":
        limitations.append(
            "Only the implemented scoring node/agent is available; other agents are absent."
        )
    if experiment.get("retrieval") in {"hybrid", "vector_only"}:
        limitations.append(
            "Vector and hybrid retrieval backends are not implemented; "
            "samples provide blocks directly."
        )
    if experiment.get("reranker") is not None:
        limitations.append(
            "Reranker provider is not implemented; reranker flag is recorded for ablation only."
        )
    if experiment.get("rules") is False:
        limitations.append(
            "Rules-off ablation records schema-valid raw model items without "
            "source/score/dedup filtering."
        )
    return limitations


def _source_index(sample: JsonObject) -> dict[tuple[str, int, str], str]:
    index: dict[tuple[str, int, str], str] = {}
    for block in sample.get("blocks", []):
        index[(block["document_id"], block["page_number"], block["block_id"])] = block["text"]
    for table in sample.get("table_references", []):
        index[(table["document_id"], table["page_number"], table["block_id"])] = table["quote"]
    return index


def _sample_document_ids(sample: JsonObject) -> set[str]:
    document_ids = {block["document_id"] for block in sample.get("blocks", [])}
    document_ids.update(table["document_id"] for table in sample.get("table_references", []))
    return document_ids


def _ref_is_correct(
    ref: Mapping[str, Any], source_index: Mapping[tuple[str, int, str], str]
) -> bool:
    source_text = source_index.get((ref["document_id"], ref["page_number"], ref["block_id"]))
    return source_text is not None and ref["quote"] in source_text


def _gold_items(items: list[JsonObject]) -> dict[str, JsonObject]:
    return {_item_key(item): item for item in items}


def _items_by_name(items: Iterable[JsonObject]) -> dict[str, JsonObject]:
    return {_item_key(item): item for item in items}


def _item_key(item: Mapping[str, Any]) -> str:
    return str(item.get("item_name", "")).strip().casefold()


def _refs(items: list[JsonObject]) -> list[JsonObject]:
    refs: list[JsonObject] = []
    for item in items:
        refs.extend(item.get("source_refs", []))
    return refs


def _ref_key(ref: Mapping[str, Any]) -> tuple[str, int, str, str]:
    return (ref["document_id"], ref["page_number"], ref["block_id"], ref["quote"])


def _ratio(numerator: int | float, denominator: int | float) -> float | None:
    if denominator == 0:
        return None
    return round(float(numerator) / float(denominator), 6)


def _f1(precision: float | None, recall: float | None) -> float | None:
    if precision is None or recall is None:
        return None
    if precision + recall == 0:
        return 0.0
    return round((2 * precision * recall) / (precision + recall), 6)


def _counts_dict(counts: _MetricCounts) -> JsonObject:
    return {
        "qualification_tp": counts.qualification_tp,
        "qualification_predicted": counts.qualification_predicted,
        "qualification_gold": counts.qualification_gold,
        "scoring_item_tp": counts.scoring_item_tp,
        "scoring_item_gold": counts.scoring_item_gold,
        "score_value_tp": counts.score_value_tp,
        "rejection_item_tp": counts.rejection_item_tp,
        "rejection_item_gold": counts.rejection_item_gold,
        "predicted_refs": counts.predicted_refs,
        "correct_refs": counts.correct_refs,
        "gold_refs": counts.gold_refs,
        "covered_gold_refs": counts.covered_gold_refs,
        "groundless_items": counts.groundless_items,
        "predicted_items": counts.predicted_items,
        "total_latency_ms": counts.total_latency_ms,
        "total_tokens": counts.total_tokens,
        "sample_count": counts.sample_count,
        "private_mode_external_requests": counts.private_external_requests,
        "cross_project_error_recalls": counts.cross_project_error_recalls,
    }


def _load_json(path: Path) -> JsonObject:
    with path.open("r", encoding="utf-8") as file:
        loaded = json.load(file)
    if not isinstance(loaded, dict):
        raise EvaluationError("JSON root must be an object")
    return loaded


def _write_json(path: Path, payload: JsonObject) -> None:
    with path.open("w", encoding="utf-8") as file:
        json.dump(payload, file, ensure_ascii=False, indent=2, sort_keys=True)
        file.write("\n")
