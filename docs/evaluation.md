# Evaluation Workflow

## Scope

This evaluation suite is limited to public or synthetic data. It does not use real enterprise, customer, or internal tender material.

The current repository has `ScoringAgent`, `PolicyEngine`, provider abstractions, the scoring LangGraph node skeleton, document parsing/storage, hybrid retrieval application orchestration, and a local reranker provider/service. OCR, production vector store/index infrastructure, qualification-agent extraction, rejection-agent extraction, response matrix persistence, and export workflows are not implemented yet. The scoring evaluation therefore runs a repeatable synthetic scoring harness through the implemented `ScoringAgent` path and records missing components as experiment limitations instead of reporting invented numbers.

## Dataset

Dataset manifest:

```bash
demo_data/evaluation/scoring-v1/manifest.json
```

The manifest contains:

- `data_origin: synthetic`
- `data_classification: PUBLIC`
- `data_version: scoring-v1`
- `model_version: fake-scoring-v1`
- Synthetic document blocks and table references
- Gold labels separated from fake provider responses
- Experiment configuration for ablations

Coverage includes:

- Ordinary text PDF content
- Scanned PDF represented as synthetic OCR text blocks
- Table scoring method
- Cross-page clause
- Negation and rejection-risk wording
- Missing score value
- Duplicate scoring item
- Prompt Injection text
- Qualification condition extraction metrics
- PRIVATE-mode external request counter
- Cross-project erroneous recall counter

## Metrics

The runner writes both per-sample raw predictions and aggregated metrics.

Implemented metrics:

- Qualification condition Precision
- Qualification condition Recall
- Qualification condition F1
- Scoring item extraction accuracy
- Score value extraction accuracy
- Rejection item miss rate
- Citation correctness
- Citation coverage
- Groundless generation rate
- Average processing latency in milliseconds
- Average token cost as total tokens per sample
- PRIVATE mode external request count
- Cross-project error recall count

`null` means the denominator for that metric is zero for the selected sample set or experiment.

## Experiments

Configured experiments:

- `single_agent_hybrid_reranker_rules`
- `current_workflow_hybrid_reranker_rules`
- `current_workflow_vector_only_reranker_rules`
- `current_workflow_hybrid_no_reranker_rules`
- `current_workflow_hybrid_reranker_no_rules`

Important limitation: the scoring harness still treats vector retrieval, hybrid retrieval, reranker, and multi-agent workflows as experiment flags because it evaluates scoring behavior, not the retrieval service. Reranker behavior has a separate synthetic harness documented in `docs/reranker-evaluation.md`.

The `rules=false` ablation records schema-valid raw model items before `ScoringAgent` source-reference, score-presence, and duplicate-item filtering. The rules-enabled experiments use the implemented `ScoringAgent.extract(...)` path.

## Run

Run all configured experiments:

```bash
python3 -m cli.evaluate
```

Run one experiment:

```bash
python3 -m cli.evaluate --experiment-id single_agent_hybrid_reranker_rules
```

Use custom paths:

```bash
python3 -m cli.evaluate \
  --manifest demo_data/evaluation/scoring-v1/manifest.json \
  --output-dir reports/evaluation
```

## Outputs

The runner writes:

```bash
reports/evaluation/raw_predictions.json
reports/evaluation/summary_metrics.json
```

`raw_predictions.json` contains every sample prediction, including failed samples and validation errors. `summary_metrics.json` contains aggregate metrics, experiment configuration, data version, model version, failure cases, and limitations.

Failed samples are retained. Do not delete or filter them out when reporting results.

The reranker runner writes a separate report set:

```bash
python3 -m cli.evaluate_reranker --output-dir reports/reranker
```

```bash
reports/reranker/raw_results.jsonl
reports/reranker/summary_metrics.json
```

## CI

The evaluation is deterministic because it uses `FakeLLMProvider` responses embedded in the synthetic manifest. It makes no external model, OCR, embedding, reranker, or tracing calls.

Recommended CI commands:

```bash
python3 -m pytest
python3 -m cli.evaluate --output-dir reports/evaluation
```

If ruff and mypy are installed in the environment, also run:

```bash
python3 -m ruff check .
python3 -m ruff format --check .
python3 -m mypy .
```

## Cleanup

Generated reports can be removed and regenerated:

```bash
rm -f reports/evaluation/raw_predictions.json reports/evaluation/summary_metrics.json
python3 -m cli.evaluate
```
