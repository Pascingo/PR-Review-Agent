# Task D: Evaluation

This folder contains Larissa's evaluation work. Existing project files are not modified.

## Dataset

`dataset.json` contains 16 fixed PR cases:

- 13 buggy PRs with one planted bug each, including an invalid Python syntax case
- 3 clean PRs

The runner materializes each case into a temporary repository and sends the unified diff to the existing review agent.

Results distinguish finding the right location from explaining the bug correctly. A location hit requires the matching file and a line within two lines of the planted line. A correct diagnosis additionally requires the expected finding category and at least one case-specific reason signal in the message. These are automatic proxy metrics, so examples should still be manually checked.

After changing the dataset or scoring rules, rerun each configuration before comparing its results with other runs. Existing result JSON files from earlier versions use the previous scoring schema and 15-case dataset.

## Run a live comparison

Create a `.env` file in the repository root as described in the main README, with `LLM_PROVIDER`, `LLM_MODEL`, and the matching provider API key. The runner loads that file automatically. Environment variables already set in the shell take precedence.

Run one model/tools configuration:

```bash
python -m evaluation.evaluate --model MODEL_NAME --provider gemini --tools --output evaluation/results/gemma-tools.json
python -m evaluation.evaluate --model MODEL_NAME --provider gemini --no-tools --output evaluation/results/gemma-no-tools.json
```

The script uses `LLM_PROVIDER`, `LLM_MODEL`, `LLM_BASE_URL`, and the provider-specific API key environment variable unless command-line values are supplied.

## Metrics

Each run reports:

- location detection rate and diagnosis rate
- false positives per PR
- findings at the right location with an incorrect reason
- LLM requests per PR
- runtime per PR
- per-PR findings and errors
- provider, model, and tools configuration

Raw agent traces are written below `evaluation/traces/` for failed and successful runs.

## Tests

```bash
python -m pytest evaluation/test_evaluation.py -q
```
