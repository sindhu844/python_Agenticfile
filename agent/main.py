"""CI triage agent — entry point.

Run from the root of a checkout of the failing commit. The GitHub workflow
.github/workflows/ci-triage.yml does this automatically whenever CI fails.

    python agent/main.py --log ci.log --reports test-reports --out triage-out [--dry-run]
"""

import argparse
import fnmatch
import json
import os
import re
import sys
import time
from pathlib import Path

import yaml
from google import genai
from google.genai import types

sys.path.insert(0, str(Path(__file__).resolve().parent))
from github_client import GitHub, GitHubError  # noqa: E402
from prompts import SYSTEM_PROMPT, USER_TEMPLATE  # noqa: E402
from redact import log_excerpt, redact  # noqa: E402
from tools import Toolbox, git  # noqa: E402

COMMENT_MARKER = "<!-- ci-triage-report -->"
VERDICTS = {"Consistent failure", "Possible flaky failure", "Possible flaky failure (infrastructure)",
            "Possible regression", "Insufficient data", "Not applicable"}
CATEGORIES = {f"C{n:02d}" for n in range(1, 14)}


# ───────────── run metadata ─────────────
def build_metadata(gh: GitHub | None) -> dict:
    env = os.environ.get
    meta = {
        "repository": env("TRIAGE_REPOSITORY", "local/repo"),
        "head_repository": env("TRIAGE_HEAD_REPOSITORY", ""),
        "run_id": int(env("TRIAGE_RUN_ID") or 0),
        "run_attempt": int(env("TRIAGE_RUN_ATTEMPT") or 1),
        "run_url": env("TRIAGE_RUN_URL", ""),
        "workflow_name": env("TRIAGE_WORKFLOW_NAME", "CI"),
        "workflow_path": env("TRIAGE_WORKFLOW_PATH", ".github/workflows/ci.yml"),
        "event": env("TRIAGE_EVENT", "push"),
        "head_branch": env("TRIAGE_HEAD_BRANCH", ""),
        "head_sha": env("TRIAGE_HEAD_SHA") or git("rev-parse", "HEAD").strip(),
        "pr_number": env("TRIAGE_PR_NUMBER", ""),
        "base_branch": env("TRIAGE_BASE_BRANCH", ""),
        "base_sha": env("TRIAGE_BASE_SHA", ""),
    }
    if not meta["base_sha"]:  # push event: compare with the previous commit
        meta["base_sha"] = git("rev-parse", f"{meta['head_sha']}^", check=False).strip()
        meta["base_branch"] = meta["base_branch"] or meta["head_branch"]
    changed = git("diff", "--name-only", f"{meta['base_sha']}...{meta['head_sha']}", check=False) \
        if meta["base_sha"] else ""
    meta["changed_files"] = changed.split()

    meta["failed_job_names"], lines = [], []
    if gh and meta["run_id"]:
        try:
            jobs = gh.jobs(meta["run_id"], meta["run_attempt"])
            for j in sorted((j for j in jobs if j.get("conclusion") in ("failure", "timed_out", "cancelled")),
                            key=lambda j: j.get("started_at") or ""):
                steps = [s["name"] for s in j.get("steps", []) if s.get("conclusion") in ("failure", "timed_out")]
                meta["failed_job_names"].append(j["name"])
                lines.append(f"  - {j['name']} [{j['conclusion']}] started {j.get('started_at')} "
                             f"runner={j.get('runner_name')} failed_steps={steps}")
        except GitHubError as e:
            lines.append(f"  (could not list jobs: {e})")
    meta["failed_jobs_text"] = "\n".join(lines) or "  (unknown)"
    return meta


# ───────────── Gemini tool-calling loop ─────────────
def generate(client, **kw):
    for attempt in range(3):
        try:
            return client.models.generate_content(**kw)
        except Exception as e:  # transient API errors
            if attempt == 2:
                raise
            print(f"Gemini call failed ({e}); retrying", file=sys.stderr)
            time.sleep(5 * (attempt + 1))


def run_agent(cfg: dict, system_prompt: str, user_message: str, toolbox: Toolbox) -> str:
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    model = os.environ.get("GEMINI_MODEL") or cfg["model"]
    decls = [types.FunctionDeclaration(name=s["name"], description=s["description"],
                                       parameters_json_schema=s["parameters"]) for s in toolbox.schemas()]
    max_calls = cfg["max_tool_calls"]

    def config(tools_enabled: bool) -> types.GenerateContentConfig:
        return types.GenerateContentConfig(
            system_instruction=system_prompt,
            temperature=0.1,
            max_output_tokens=16384,          # room for a complete file inside propose_fix
            tools=[types.Tool(function_declarations=decls)],
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            tool_config=None if tools_enabled else types.ToolConfig(
                function_calling_config=types.FunctionCallingConfig(mode="NONE")))

    contents = [types.Content(role="user", parts=[types.Part.from_text(text=user_message)])]
    for _ in range(max_calls + 2):
        resp = generate(client, model=model, contents=contents, config=config(toolbox.calls < max_calls))
        calls = resp.function_calls or []
        if not calls:
            report = resp.text or ""
            problems = validate(report)
            if not problems:
                return report
            contents.append(resp.candidates[0].content)
            contents.append(types.Content(role="user", parts=[types.Part.from_text(
                text="The report failed format validation: " + "; ".join(problems)
                     + ". Return the complete corrected report with the JSON block.")]))
            return generate(client, model=model, contents=contents, config=config(False)).text or report
        contents.append(resp.candidates[0].content)
        parts = [types.Part.from_function_response(name=c.name, response={"result": toolbox.call(c.name, dict(c.args or {}))})
                 for c in calls]
        if toolbox.calls >= max_calls:
            parts.append(types.Part.from_text(text="Tool budget reached. Write the final report now."))
        contents.append(types.Content(role="user", parts=parts))
    return generate(client, model=model, contents=contents, config=config(False)).text or ""


# ───────────── report checks ─────────────
def extract_json(report: str) -> dict | None:
    blocks = re.findall(r"```json\s*(\{.*?\})\s*```", report or "", re.S)
    try:
        return json.loads(blocks[-1]) if blocks else None
    except json.JSONDecodeError:
        return None


def validate(report: str) -> list[str]:
    problems = [f"missing section '## {i}.'" for i in range(1, 13) if f"## {i}." not in (report or "")]
    data = extract_json(report)
    if data is None:
        problems.append("JSON block missing or invalid")
    else:
        if data.get("category") not in CATEGORIES:
            problems.append(f"invalid category {data.get('category')!r}")
        if data.get("verdict") not in VERDICTS:
            problems.append(f"invalid verdict {data.get('verdict')!r}")
    return problems


def finalize(report: str, toolbox: Toolbox, meta: dict) -> tuple[str, dict]:
    """Action fields come from what the code actually did, never from the model's claims."""
    data = extract_json(report) or {"category": "C13", "verdict": "Insufficient data", "format_error": True}
    data.update({
        "fix_proposed": toolbox.fix_proposed, "fix_pr_url": toolbox.fix_pr_url,
        "rerun_requested": toolbox.rerun_requested,
        "tools_failed_or_rejected": sorted(toolbox.failed_tools), "tool_calls": toolbox.calls,
        "run_id": meta["run_id"], "run_attempt": meta["run_attempt"], "head_sha": meta["head_sha"],
        "dry_run": toolbox.dry_run,
    })
    if toolbox.fix_proposed:
        data["blocked_by"] = None
    block = "```json\n" + json.dumps(data, indent=1) + "\n```"
    found = list(re.finditer(r"```json\s*\{.*?\}\s*```", report or "", re.S))
    if found and extract_json(report) is not None:
        report = report[:found[-1].start()] + block + report[found[-1].end():]
    else:
        report = (report or "# CI/CD Failure Triage Report\n\n(The model returned no valid report.)") + "\n\n" + block
    if toolbox.fix_pr_url:
        report += f"\n\n**Draft fix PR:** {toolbox.fix_pr_url}"
    return redact(report), json.loads(redact(json.dumps(data)))


# ───────────── publishing ─────────────
def already_triaged(gh: GitHub | None, meta: dict) -> bool:
    if not gh or not meta["pr_number"]:
        return False
    tag = f"<!-- run={meta['run_id']} attempt={meta['run_attempt']} -->"
    return any(tag in (c.get("body") or "")
               for c in gh.get(f"/issues/{meta['pr_number']}/comments", per_page=100))


def publish(gh: GitHub | None, meta: dict, report: str, dry_run: bool):
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        Path(summary).write_text(report + "\n", encoding="utf-8")
    if dry_run or not gh or not meta["pr_number"]:
        return
    body = (f"{COMMENT_MARKER}\n<!-- run={meta['run_id']} attempt={meta['run_attempt']} -->\n"
            f"{report}")[:65000]
    comments = gh.get(f"/issues/{meta['pr_number']}/comments", per_page=100)
    mine = [c for c in comments if COMMENT_MARKER in (c.get("body") or "")
            and f"<!-- run={meta['run_id']} " in (c.get("body") or "")]
    if mine:  # a new attempt of the same run updates the same comment
        gh.request("PATCH", f"/issues/comments/{mine[-1]['id']}", json={"body": body})
    else:
        gh.request("POST", f"/issues/{meta['pr_number']}/comments", json={"body": body})


# ───────────── main ─────────────
def main() -> int:
    ap = argparse.ArgumentParser(description="AI triage for failed GitHub Actions runs")
    ap.add_argument("--log", default="ci.log", help="failed-step log (gh run view --log-failed)")
    ap.add_argument("--reports", default="test-reports", help="folder with this run's JUnit XML")
    ap.add_argument("--out", default="triage-out", help="output folder")
    ap.add_argument("--dry-run", action="store_true", help="never open PRs or rerun jobs")
    args = ap.parse_args()

    cfg = yaml.safe_load((Path(__file__).resolve().parent / "config.yaml").read_text(encoding="utf-8"))
    if cfg.get("mode") == "off":
        print("CI triage is switched off (mode: off).")
        return 0
    if "GEMINI_API_KEY" not in os.environ:
        print("GEMINI_API_KEY is not set.", file=sys.stderr)
        return 2
    dry_run = args.dry_run or os.environ.get("TRIAGE_DRY_RUN") == "1"

    token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("TRIAGE_REPOSITORY")
    gh = GitHub(repo, token) if token and repo else None
    meta = build_metadata(gh)
    if already_triaged(gh, meta):
        print("This run and attempt were already triaged; skipping.")
        return 0

    excluded = any(fnmatch.fnmatch(j.lower(), p) for j in meta["failed_job_names"] for p in cfg["exclude_jobs"])
    fork = bool(meta["head_repository"]) and meta["head_repository"] != meta["repository"]
    fix_pr_possible = cfg["mode"] == "pr" and not excluded and not fork and (bool(gh) or dry_run)

    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    raw = Path(args.log).read_text(errors="replace") if Path(args.log).exists() else ""
    excerpt, _ = log_excerpt(raw, cfg) if raw else ("(log not available)", None)

    toolbox = Toolbox(cfg, meta, gh, Path(args.reports), out, dry_run, fix_pr_possible)
    toolbox.audit("triage_started", mode=cfg["mode"], fix_pr_possible=fix_pr_possible, dry_run=dry_run)
    system_prompt = SYSTEM_PROMPT.format(
        mode="pr" if fix_pr_possible else "report", fix_paths=", ".join(cfg["fix_allowed_paths"]),
        max_tool_calls=cfg["max_tool_calls"])
    user_message = USER_TEMPLATE.format(
        repository=meta["repository"], workflow_name=meta["workflow_name"], workflow_path=meta["workflow_path"],
        run_id=meta["run_id"], run_attempt=meta["run_attempt"], run_url=meta["run_url"], event=meta["event"],
        head_branch=meta["head_branch"], head_sha=meta["head_sha"], pr_number=meta["pr_number"] or "none",
        base_branch=meta["base_branch"] or "none", changed_files=", ".join(meta["changed_files"][:200]) or "none",
        failed_jobs=meta["failed_jobs_text"], fix_pr_possible=str(fix_pr_possible).lower(), ci_log=excerpt)

    report = run_agent(cfg, system_prompt, user_message, toolbox)
    report, data = finalize(report, toolbox, meta)
    (out / "report.md").write_text(report, encoding="utf-8")
    (out / "report.json").write_text(json.dumps(data, indent=2), encoding="utf-8")
    publish(gh, meta, report, dry_run)
    toolbox.audit("triage_finished", category=data.get("category"), verdict=data.get("verdict"),
                  fix_proposed=data["fix_proposed"], rerun_requested=data["rerun_requested"])
    print(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
