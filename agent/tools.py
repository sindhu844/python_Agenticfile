"""Tools the model can call. Every safety rule that matters is enforced here, in code."""

import base64
import datetime as dt
import difflib
import fnmatch
import json
import posixpath
import re
import subprocess
from pathlib import Path
from urllib.parse import quote

from defusedxml import ElementTree as SafeET

from github_client import GitHub, GitHubError
from redact import REDACTED, redact, redact_source


class Rejected(Exception):
    """A safety check refused the call."""


SENSITIVE_RE = re.compile(
    r"(^|/)(\.env(\..*)?|\.npmrc|\.pypirc|\.netrc|\.git-credentials|id_rsa[^/]*|id_ed25519[^/]*|"
    r"[^/]*\.(pem|key|p12|pfx|jks|keystore)|credentials(\.json)?|secrets?\.(ya?ml|json))$", re.I)
TEST_FILE_RE = re.compile(
    r"(^|/)(tests?|__tests__|specs?)(/|$)|(^|/)test_[^/]+\.py$|_test\.(py|go)$|\.(test|spec)\.[^/]+$|"
    r"(^|/)conftest\.py$", re.I)
WEAKENING_RE = re.compile(
    r"(#\s*noqa|#\s*type:\s*ignore|pylint:\s*disable|eslint-disable|@ts-ignore|@ts-nocheck|NOSONAR|"
    r"pytest\.mark\.skip|\.skip\(|\bxit\(|@Disabled|time\.sleep\(|Thread\.sleep\(|setTimeout\(|"
    r"except\s*(\w+(\s+as\s+\w+)?\s*)?:\s*(pass|\.\.\.)\s*$|catch\s*\([^)]*\)\s*\{\s*\})")
EMPTY_HANDLER_RE = re.compile(   # multi-line forms: "except X:\n    pass", "catch (e) {\n}"
    r"except[^\n:]*:[ \t]*\n[ \t]*(pass|\.\.\.)[ \t]*(\n|$)|catch\s*(\([^)]*\))?\s*\{\s*\}", re.M)
PLACEHOLDER_RE = re.compile(
    r"(^\s*(\.\.\.|…)\s*$|^\s*(#|//)\s*\.\.\..*$|"
    r"(?i:\b(rest of (the )?(file|code)|existing code|unchanged code|code omitted)\b))", re.M)

# JSON schemas sent to Gemini as function declarations.
TOOL_SCHEMAS = [
    {"name": "get_test_report",
     "description": "Failing tests of the current run from its JUnit XML: test name, assertion message, "
                    "trimmed stack trace, and totals. Use before reading assertions from the raw log.",
     "parameters": {"type": "object", "properties": {}}},
    {"name": "get_test_history",
     "description": "Past outcomes (passed/failed/skipped) of one test across recent runs and attempts. "
                    "Filter by sha (same commit: flaky check) or branch (base branch: pre-existing check).",
     "parameters": {"type": "object", "properties": {
         "test_name": {"type": "string", "description": "Test name or classname.name, e.g. test_cart.test_total"},
         "sha": {"type": "string", "description": "Only this commit SHA"},
         "branch": {"type": "string", "description": "Only this branch"}},
         "required": ["test_name"]}},
    {"name": "get_job_history",
     "description": "Past conclusions of a CI job across recent runs and attempts, filtered by sha or branch. "
                    "Use for non-test failures (lint, build, install, infrastructure).",
     "parameters": {"type": "object", "properties": {
         "job_name": {"type": "string"},
         "sha": {"type": "string"},
         "branch": {"type": "string"}},
         "required": ["job_name"]}},
    {"name": "get_diff",
     "description": "Unified diff of the change under test (base...head), optionally limited to paths.",
     "parameters": {"type": "object", "properties": {
         "paths": {"type": "array", "items": {"type": "string"}}}}},
    {"name": "read_file",
     "description": "Complete content of a repository file at the failing commit (head_sha).",
     "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}},
    {"name": "propose_fix",
     "description": "Open a DRAFT pull request that replaces ONE file inside the allowed fix paths with its "
                    "complete new content. A human must review and merge. Only under the fix rules.",
     "parameters": {"type": "object", "properties": {
         "path": {"type": "string"},
         "new_content": {"type": "string", "description": "The COMPLETE new file content"},
         "category": {"type": "string", "description": "C01, C02 or C04"},
         "rationale": {"type": "string", "description": "Root cause, the change, why it fixes the error"}},
         "required": ["path", "new_content", "category", "rationale"]}},
    {"name": "rerun_failed_jobs",
     "description": "Re-run the failed jobs of this run once, to confirm a suspected flaky failure. "
                    "Only on attempt 1; never for deploy/release jobs. Do not wait for the result.",
     "parameters": {"type": "object", "properties": {"reason": {"type": "string"}}, "required": ["reason"]}},
]


def git(*args: str, check: bool = True) -> str:
    r = subprocess.run(["git", *args], capture_output=True, text=True, errors="replace", timeout=120)
    if check and r.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {r.stderr.strip()[:300]}")
    return r.stdout


def clean_path(path: str) -> str:
    p = (path or "").strip().replace("\\", "/")
    if not p or p.startswith(("/", "-")) or re.match(r"^[A-Za-z]:", p):
        raise Rejected("only relative repository paths are allowed")
    p = posixpath.normpath(p)
    if p == ".." or p.startswith("../") or p == ".git" or p.startswith(".git/"):
        raise Rejected("path is outside the repository")
    if SENSITIVE_RE.search(p):
        raise Rejected("sensitive file: access denied")
    return p


def parse_junit(xml_bytes: bytes) -> list[dict]:
    """[{name, outcome, message, trace, file}] for every testcase."""
    root = SafeET.fromstring(xml_bytes)
    cases = []
    for case in root.iter("testcase"):
        name = f"{case.get('classname', '')}.{case.get('name', '')}".strip(".")
        outcome, message, trace = "passed", "", ""
        for kind in ("failure", "error", "skipped"):
            node = case.find(kind)
            if node is not None:
                outcome = "skipped" if kind == "skipped" else "failed"
                message = node.get("message") or ""
                trace = node.text or ""
                break
        cases.append({"name": name, "outcome": outcome, "message": message, "trace": trace,
                      "file": case.get("file")})
    return cases


class Toolbox:
    def __init__(self, cfg: dict, meta: dict, gh: GitHub | None, report_dir: Path, out_dir: Path,
                 dry_run: bool, fix_pr_possible: bool):
        self.cfg, self.meta, self.gh = cfg, meta, gh
        self.report_dir, self.out_dir, self.dry_run = report_dir, out_dir, dry_run
        self.fix_pr_possible = fix_pr_possible
        self.read_files: dict[str, str] = {}     # path -> exact content at head_sha
        self.calls = 0
        self.seen: set[str] = set()
        self.failed_tools: set[str] = set()
        self.fix_pr_url: str | None = None
        self.fix_proposed = False
        self.rerun_requested = False
        self.audit_file = out_dir / "audit.jsonl"

    # ---------- plumbing ----------
    def schemas(self) -> list[dict]:
        names = {"get_test_report", "get_test_history", "get_job_history", "get_diff", "read_file"}
        if self.fix_pr_possible:
            names.add("propose_fix")
        if self.cfg.get("allow_rerun") and int(self.meta["run_attempt"]) == 1 and self.gh:
            names.add("rerun_failed_jobs")
        return [s for s in TOOL_SCHEMAS if s["name"] in names]

    def audit(self, event: str, **data):
        rec = {"ts": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
               "run_id": self.meta["run_id"], "attempt": self.meta["run_attempt"], "event": event, **data}
        with self.audit_file.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, default=str) + "\n")

    def call(self, name: str, args: dict) -> dict:
        self.calls += 1
        key = name + json.dumps(args, sort_keys=True, default=str)
        allowed = {s["name"] for s in self.schemas()}
        try:
            if name not in allowed:
                raise Rejected(f"tool '{name}' is not available for this run")
            if key in self.seen:
                raise Rejected("duplicate call with identical arguments; use the earlier result")
            self.seen.add(key)
            result = getattr(self, f"_{name}")(**args)
        except Rejected as e:
            result = {"rejected": str(e)}
        except TypeError as e:
            result = {"error": f"bad arguments: {e}"}
        except Exception as e:  # a tool failure must never crash the triage
            result = {"error": f"{type(e).__name__}: {e}"}
        if "error" in result or "rejected" in result:
            self.failed_tools.add(name)
        self.audit("tool_call", tool=name,
                   args={k: (f"<{len(str(v))} chars>" if k == "new_content" else v) for k, v in args.items()},
                   outcome=result.get("rejected") or result.get("error") or "ok")
        text = json.dumps(result, default=str)
        return result if len(text) <= 60000 else {"truncated": True, "partial": text[:60000]}

    def _sha_match(self, a: str, b: str) -> bool:
        a, b = (a or "").lower(), (b or "").lower()
        return len(a) >= 7 and len(b) >= 7 and (a.startswith(b) or b.startswith(a))

    def _recent_runs(self, sha: str | None, branch: str | None) -> list[dict]:
        if not self.gh:
            raise RuntimeError("GitHub API not available (no GITHUB_TOKEN)")
        since = (dt.date.today() - dt.timedelta(days=self.cfg["history"]["days"])).isoformat()
        params = {"per_page": self.cfg["history"]["max_runs"], "created": f">={since}"}
        if sha:
            params["head_sha"] = sha
        if branch:
            params["branch"] = branch
        wf = posixpath.basename(self.meta["workflow_path"].split("@")[0])
        return [r for r in self.gh.runs(wf, **params) if r.get("status") == "completed" or r["id"] == self.meta["run_id"]]

    # ---------- read-only tools ----------
    def _get_test_report(self) -> dict:
        files = sorted(self.report_dir.rglob("*.xml")) if self.report_dir.exists() else []
        if not files:
            return {"error": "test report unavailable (no JUnit XML for this run)"}
        cases = [c for f in files for c in parse_junit(f.read_bytes())]
        failing = [{"name": c["name"], "file": c["file"], "message": redact(c["message"][:1000]),
                    "stack_trace": redact("\n".join(c["trace"].splitlines()[-30:])[:3000])}
                   for c in cases if c["outcome"] == "failed"][:20]
        return {"totals": {o: sum(1 for c in cases if c["outcome"] == o) for o in ("passed", "failed", "skipped")},
                "failing_tests": failing}

    def _get_test_history(self, test_name: str, sha: str | None = None, branch: str | None = None) -> dict:
        needle = (test_name or "").strip().lower()
        if not needle:
            raise Rejected("test_name is required")
        records = []
        for run in self._recent_runs(sha, branch)[:self.cfg["history"]["max_runs"]]:
            for art_name, files in self.gh.artifact_files(run["id"], "junit-attempt-"):
                attempt = art_name.rsplit("-", 1)[-1]
                for content in files.values():
                    for c in parse_junit(content):
                        if needle in c["name"].lower():
                            records.append({"test": c["name"], "outcome": c["outcome"], "sha": run["head_sha"][:12],
                                            "branch": run["head_branch"], "run_id": run["id"], "attempt": attempt,
                                            "date": run.get("created_at")})
        if not records:
            return {"error": f"no history found for '{test_name}'"
                             + (f" on sha {sha[:12]}" if sha else "") + (f" on branch {branch}" if branch else "")}
        return {"count": len(records),
                "passed": sum(r["outcome"] == "passed" for r in records),
                "failed": sum(r["outcome"] == "failed" for r in records),
                "records": records}

    def _get_job_history(self, job_name: str, sha: str | None = None, branch: str | None = None) -> dict:
        needle = (job_name or "").strip().lower()
        records = []
        for run in self._recent_runs(sha, branch)[:self.cfg["history"]["max_runs"]]:
            for attempt in range(1, int(run.get("run_attempt", 1)) + 1):
                for job in self.gh.jobs(run["id"], attempt):
                    if needle in job["name"].lower() and job.get("conclusion"):
                        records.append({"job": job["name"], "conclusion": job["conclusion"],
                                        "sha": run["head_sha"][:12], "branch": run["head_branch"],
                                        "run_id": run["id"], "attempt": attempt})
        if not records:
            return {"error": f"no history found for job '{job_name}'"}
        return {"count": len(records), "records": records}

    def _get_diff(self, paths: list[str] | None = None) -> dict:
        base, head = self.meta.get("base_sha"), self.meta["head_sha"]
        if not base:
            return {"error": "no base commit available for a diff"}
        clean = [clean_path(p) for p in (paths or [])]
        files = git("diff", "--name-status", f"{base}...{head}", "--", *clean).splitlines()
        diff = git("diff", "--no-color", "-U3", f"{base}...{head}", "--", *clean)
        limit = 40000
        return {"files": files[:300], "truncated": len(diff) > limit, "diff": redact_source(diff[:limit])}

    def _read_file(self, path: str) -> dict:
        path, head = clean_path(path), self.meta["head_sha"]
        size = git("cat-file", "-s", f"{head}:{path}", check=False).strip()
        if not size.isdigit():
            return {"error": f"file not found at head_sha: {path}"}
        if int(size) > self.cfg["max_file_bytes"]:
            return {"error": f"file too large to read completely ({size} bytes); it cannot be auto-fixed"}
        content = git("show", f"{head}:{path}")
        self.read_files[path] = content
        shown = redact_source(content)
        return {"path": path, "lines": content.count("\n") + 1, "content": shown,
                "note": "contains a redacted secret; do not propose a fix for this file" if shown != content else None}

    # ---------- acting tools (all checks enforced here) ----------
    def _propose_fix(self, path: str, new_content: str, category: str, rationale: str) -> dict:
        cfg = self.cfg
        if not self.fix_pr_possible:
            raise Rejected("fix PRs are not allowed for this run")
        if self.fix_proposed:
            raise Rejected("only one fix per run")
        if category not in cfg["fix_categories"]:
            raise Rejected(f"category {category} is not eligible for an automatic fix")
        path = clean_path(path)
        if not any(path.startswith(p) for p in cfg["fix_allowed_paths"]):
            raise Rejected(f"'{path}' is outside the allowed fix paths {cfg['fix_allowed_paths']}")
        if TEST_FILE_RE.search(path):
            raise Rejected("test files are never changed automatically")
        original = self.read_files.get(path)
        if original is None:
            raise Rejected("read the file with read_file in this run first")
        if REDACTED in new_content or redact_source(original) != original:
            raise Rejected("the file contains a secret; escalate instead of fixing")
        if new_content == original:
            raise Rejected("new content is identical to the current file")
        if PLACEHOLDER_RE.search(new_content) and not PLACEHOLDER_RE.search(original):
            raise Rejected("content looks partial (placeholder or ellipsis); pass the complete file")
        old_lines, new_lines = original.splitlines(), new_content.splitlines()
        if len(new_lines) < 0.6 * len(old_lines):
            raise Rejected("new content is much shorter than the original (looks truncated)")
        diff = list(difflib.unified_diff(old_lines, new_lines, f"a/{path}", f"b/{path}", lineterm=""))
        added = [d[1:] for d in diff if d.startswith("+") and not d.startswith("+++")]
        removed = [d for d in diff if d.startswith("-") and not d.startswith("---")]
        if len(added) + len(removed) > cfg["max_fix_changed_lines"]:
            raise Rejected(f"change too large ({len(added) + len(removed)} lines); smallest change only")
        weak = next((a.strip() for a in added if WEAKENING_RE.search(a)), None)
        if not weak and EMPTY_HANDLER_RE.search("\n".join(added)) \
                and not EMPTY_HANDLER_RE.search(original):
            weak = "empty exception handler"
        if weak:
            raise Rejected(f"the change weakens a check: {weak[:120]}")
        if original.endswith("\n") and not new_content.endswith("\n"):
            new_content += "\n"

        patch = "\n".join(diff) + "\n"
        (self.out_dir / "fix.patch").write_text(patch, encoding="utf-8")
        slug = re.sub(r"[^a-z0-9]+", "-", posixpath.splitext(posixpath.basename(path))[0].lower()).strip("-")
        branch = f"{cfg['branch_prefix']}{self.meta['run_id']}-{slug or 'fix'}"
        if self.dry_run:
            self.fix_proposed = True
            self.audit("fix_dry_run", path=path, branch=branch)
            return {"status": "dry run: patch saved as fix.patch, no PR created", "branch": branch}

        target = self.meta["head_branch"]
        self.gh.request("POST", "/git/refs", json={"ref": f"refs/heads/{branch}", "sha": self.meta["head_sha"]})
        current = self.gh.get(f"/contents/{quote(path, safe='/')}", ref=branch)
        self.gh.request("PUT", f"/contents/{quote(path, safe='/')}", json={
            "message": f"ci-triage: fix {path} (run {self.meta['run_id']})",
            "content": base64.b64encode(new_content.encode()).decode(),
            "sha": current["sha"], "branch": branch})
        body = (f"**Automated draft fix from the CI triage agent — human review required.**\n\n"
                f"Failed run: {self.meta['run_url']}\n\n### Why\n{redact(rationale)[:6000]}\n\n"
                f"### Change\n```diff\n{patch[:6000]}\n```")
        pr = self.gh.request("POST", "/pulls", json={
            "title": f"[ci-triage] Fix {path} (run {self.meta['run_id']})",
            "head": branch, "base": target, "body": body, "draft": True}).json()
        self.fix_proposed, self.fix_pr_url = True, pr.get("html_url")
        self.audit("fix_pr_opened", path=path, branch=branch, url=self.fix_pr_url)
        return {"status": "draft PR opened", "url": self.fix_pr_url}

    def _rerun_failed_jobs(self, reason: str) -> dict:
        if int(self.meta["run_attempt"]) != 1:
            raise Rejected("this run was already retried; only attempt 1 is rerun")
        if self.rerun_requested:
            raise Rejected("rerun already requested")
        risky = [j for j in self.meta["failed_job_names"]
                 if any(fnmatch.fnmatch(j.lower(), p) for p in self.cfg["exclude_jobs"])]
        if risky:
            raise Rejected(f"deploy/release jobs are never rerun automatically: {risky}")
        self.rerun_requested = True
        if self.dry_run:
            self.audit("rerun_dry_run", reason=reason)
            return {"status": "dry run: rerun not sent"}
        try:
            self.gh.request("POST", f"/actions/runs/{self.meta['run_id']}/rerun-failed-jobs")
        except GitHubError:
            self.rerun_requested = False
            raise
        self.audit("rerun_requested", reason=reason)
        return {"status": "rerun requested; the next attempt will be triaged separately"}
