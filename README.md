# CI Triage Demo — AI agent for failed GitHub Actions runs

A small Python app with normal CI, plus an AI agent (Gemini) that runs automatically
whenever CI fails. The agent:

1. **Reads the failed pipeline log** and finds the first real error.
2. **Finds the root cause**, using the test results, the code diff and the files.
3. **Separates flaky failures from real ones**, by checking the same test across
   attempts of the same commit and on the base branch (and can rerun once to confirm).
4. **Suggests a fix, or opens a draft fix PR** for clear code bugs in `src/`.
   A human always reviews and merges.

It posts a report on the pull request (and in the run summary) every time CI fails.

## Repository structure

```
ci-triage-demo/
├── .github/workflows/
│   ├── ci.yml              # the app's CI: lint + tests; uploads JUnit test results
│   └── ci-triage.yml       # runs the agent whenever the CI workflow fails
├── agent/
│   ├── main.py             # entry point: collects run data, runs Gemini, posts the report
│   ├── prompts.py          # system prompt (the rules) + per-run message
│   ├── tools.py            # the agent's tools, and all safety checks
│   ├── github_client.py    # small GitHub REST client
│   ├── redact.py           # secret redaction + log trimming (before Gemini sees anything)
│   ├── config.yaml         # settings: mode (off / report / pr), model, limits
│   └── requirements.txt
├── src/shop/cart.py        # sample application code
├── tests/
│   ├── test_cart.py        # normal tests
│   └── test_flaky_demo.py  # a deliberately flaky test (off unless FLAKY_DEMO=1)
├── pyproject.toml
├── requirements-dev.txt
└── README.md
```

## Setup (one time)

1. Push this project to a new GitHub repository (`main` branch).
2. **Gemini key as a secret:** Settings → Secrets and variables → Actions → *New repository
   secret* → name `GEMINI_API_KEY`. Never put the key in a file in the repository.
3. **Allow the agent to open PRs:** Settings → Actions → General → Workflow permissions →
   tick *Allow GitHub Actions to create and approve pull requests*.
4. **Protect `main`:** Settings → Branches → add a rule requiring a pull request review, so
   nothing reaches `main` without a human.
5. Optional repository variables (Settings → Secrets and variables → Actions → Variables):
   - `GEMINI_MODEL` — overrides the model in `agent/config.yaml`
   - `TRIAGE_DRY_RUN` = `1` — report only, no PRs and no reruns (good for a first try)

## Try it

| Scenario | What to change (in a new branch + PR) | What the agent should do |
|---|---|---|
| **Real bug** | In `src/shop/cart.py` change `range(len(items))` to `range(len(items) - 1)` | C02, *Consistent failure*, opens a **draft PR** restoring the loop |
| **Lint error** | Add `import os` at the top of `src/shop/cart.py` | C04, opens a draft PR removing the import |
| **Flaky test** | Set the repository variable `FLAKY_DEMO` = `1`, then push any change | C03, *Possible flaky failure*; on attempt 1 it reruns the job once; no PR |
| **Pipeline config** | In `ci.yml` change `requirements-dev.txt` to `requirements-missing.txt` | C06, report only, "Manual action required" |
| **Bad fix attempt** | Change an expected value in `tests/test_cart.py` | C02, no PR (test files are never changed); recommends the manual fix |

The report appears as a comment on the PR, and in the summary of the **CI Triage** run.
Its artifact also holds `report.json`, `audit.jsonl` and any `fix.patch`.

## Settings (`agent/config.yaml`)

| Setting | Meaning |
|---|---|
| `mode` | `off` (kill switch), `report` (never opens PRs), `pr` (may open draft fix PRs) |
| `model` | Gemini model name |
| `fix_allowed_paths` | Folders the agent may change (default `src/`) |
| `fix_categories` | Failure types it may fix: C01 build, C02 real test failure, C04 lint |
| `allow_rerun` | Rerun failed jobs once on attempt 1 to confirm flakiness |
| `max_tool_calls`, `max_fix_changed_lines`, `history`, `logs` | Limits |

## Safety built in (enforced in code, not only in the prompt)

- Secrets are redacted from logs **before** they go to Gemini, and again before posting.
- Logs and files are treated as untrusted data; instructions inside them are ignored.
- Fix PRs are always **drafts** on a `ci-triage/…` branch. The agent never merges or pushes to `main`.
- A fix is rejected unless: the file is in `src/`, is not a test file, was read in full in
  this run, the change is small, it has no placeholders, and it does not weaken a check
  (no skipped tests, `noqa`, empty `except`, sleeps…). Only one fix per run.
- Reruns: only on attempt 1, at most once, never for deploy/release jobs.
- Fork pull requests get a report only.
- The agent code always comes from `main`, so a pull request cannot change its own reviewer.
- Every tool call and action is written to `audit.jsonl`.

## Run locally

```bash
pip install -r agent/requirements.txt
export GEMINI_API_KEY=...            # from a secret store, not a file in the repo
pytest --junitxml=test-reports/junit.xml > ci.log 2>&1   # produce a failure first
python agent/main.py --log ci.log --reports test-reports --out triage-out --dry-run
```
Without `GITHUB_TOKEN`, the history tools report themselves unavailable and the verdict
will be *Insufficient data*. That is expected.

## Known limits

- PRs opened with the default `GITHUB_TOKEN` do **not** trigger CI. To have CI run on the
  fix PR automatically, use a GitHub App token instead.
- After a rerun that passes, no new report is posted (only failures start the agent).
- Only GitHub Actions is supported.
