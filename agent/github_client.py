"""Minimal GitHub REST client with retries."""

import io
import os
import time
import zipfile

import requests


class GitHubError(Exception):
    pass


class GitHub:
    def __init__(self, repo: str, token: str):
        self.repo = repo
        self.api = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        })

    def request(self, method: str, path: str, **kw) -> requests.Response:
        url = path if path.startswith("http") else f"{self.api}/repos/{self.repo}{path}"
        resp = None
        for attempt in range(3):
            resp = self.session.request(method, url, timeout=30, **kw)
            transient = resp.status_code in (502, 503, 504) or (
                resp.status_code in (403, 429) and "rate limit" in resp.text.lower())
            if not transient:
                break
            time.sleep(2 ** attempt * 2)
        if resp.status_code >= 400:
            raise GitHubError(f"{method} {path} -> HTTP {resp.status_code}: {resp.text[:300]}")
        return resp

    def get(self, path: str, **params):
        return self.request("GET", path, params=params).json()

    # ---- convenience ----
    def jobs(self, run_id: int, attempt: int) -> list[dict]:
        return self.get(f"/actions/runs/{run_id}/attempts/{attempt}/jobs", per_page=100).get("jobs", [])

    def runs(self, workflow_file: str, **params) -> list[dict]:
        return self.get(f"/actions/workflows/{workflow_file}/runs", **params).get("workflow_runs", [])

    def artifact_files(self, run_id: int, name_prefix: str) -> list[tuple[str, dict[str, bytes]]]:
        """Download artifacts of a run whose name starts with name_prefix -> [(name, {file: bytes})]."""
        out = []
        for art in self.get(f"/actions/runs/{run_id}/artifacts", per_page=100).get("artifacts", []):
            if not art["name"].startswith(name_prefix) or art.get("expired"):
                continue
            data = self.request("GET", art["archive_download_url"]).content
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                out.append((art["name"], {n: zf.read(n) for n in zf.namelist()
                                          if n.endswith(".xml") and zf.getinfo(n).file_size < 5_000_000}))
        return out
