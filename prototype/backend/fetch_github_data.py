"""Fetch a bounded, useful GitHub history dataset concurrently.

The defaults collect recent commits, merged pull requests, and issues using
concurrent HTTP requests with connection pooling so ingestion completes in a
few seconds instead of tens of seconds sequentially.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import re
import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

try:
    import httpx
except ImportError:  # pragma: no cover - fallback if httpx is not installed
    httpx = None


API_ROOT = "https://api.github.com"
API_VERSION = "2026-03-10"
DEFAULT_OWNER = "pallets"
DEFAULT_REPO = "click"
BODY_LIMIT = 5000
MAX_PAGE_SIZE = 100
MAX_WORKERS = 10


def parse_args():
    parser = argparse.ArgumentParser(
        description="Fetch normalized commits, merged PRs, and issues from GitHub."
    )
    parser.add_argument("--owner", default=DEFAULT_OWNER, help="GitHub owner (default: pallets)")
    parser.add_argument("--repo", default=DEFAULT_REPO, help="GitHub repository (default: click)")
    parser.add_argument("--commits", type=int, default=30, help="Recent commits to fetch (default: 30)")
    parser.add_argument("--pull-requests", type=int, default=20, help="Merged pull requests to fetch (default: 20)")
    parser.add_argument("--issues", type=int, default=30, help="Issues to fetch (default: 30)")
    parser.add_argument(
        "--commit-details",
        type=int,
        default=15,
        help="How many recent commits to fetch detailed changed-file lists for (default: 15)",
    )
    parser.add_argument(
        "--linked-issue-details",
        type=int,
        default=10,
        help="Maximum extra API calls to fetch issues linked by PR closing text (default: 10)",
    )
    parser.add_argument(
        "--output",
        help="Output JSON path (default: data/<owner>_<repo>_final.json)",
    )
    args = parser.parse_args()

    for name in ("commits", "pull_requests", "issues", "commit_details", "linked_issue_details"):
        value = getattr(args, name)
        if value < 0 or value > MAX_PAGE_SIZE:
            parser.error(f"--{name.replace('_', '-')} must be between 0 and {MAX_PAGE_SIZE}")

    if not args.owner.strip() or not args.repo.strip():
        parser.error("--owner and --repo cannot be empty")

    return args


class GitHubClient:
    """Thread-safe GitHub REST API client with connection pooling."""

    def __init__(self, owner: str, repo: str) -> None:
        self.owner = owner
        self.repo = repo
        self.base_url = f"{API_ROOT}/repos/{owner}/{repo}"
        self.request_count = 0
        self._lock = threading.Lock()
        self.token = os.getenv("GITHUB_TOKEN")

        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "codeinsight-public-repository-ingestion",
            "X-GitHub-Api-Version": API_VERSION,
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        self._headers = headers
        self._client = (
            httpx.Client(
                headers=headers,
                timeout=20.0,
                limits=httpx.Limits(max_connections=MAX_WORKERS + 4, max_keepalive_connections=MAX_WORKERS),
            )
            if httpx is not None
            else None
        )

    def close(self) -> None:
        if self._client is not None:
            self._client.close()

    def __enter__(self) -> "GitHubClient":
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()

    def get_json(self, path: str, params: Optional[Dict[str, Any]] = None) -> Any:
        url = f"{self.base_url}{path}"
        with self._lock:
            self.request_count += 1

        if self._client is not None:
            try:
                response = self._client.get(url, params=params)
                if response.status_code in (403, 429):
                    raise RuntimeError(
                        "GitHub API rate limit reached. Wait and try again, or set "
                        "GITHUB_TOKEN to raise the API limit."
                    )
                if response.status_code == 404:
                    raise RuntimeError(
                        f"GitHub could not find {self.owner}/{self.repo}{path}. "
                        "Check the owner and repository spelling."
                    )
                if response.status_code >= 400:
                    raise RuntimeError(
                        f"GitHub API returned HTTP {response.status_code} for {path}."
                    )
                return response.json()
            except httpx.HTTPError as error:
                raise RuntimeError(f"Could not connect to GitHub: {error}") from error

        if params:
            url = f"{url}?{urlencode(params)}"
        request = Request(url, headers=self._headers)
        try:
            with urlopen(request, timeout=20) as response:
                return json.load(response)
        except HTTPError as error:
            if error.code in (403, 429):
                raise RuntimeError(
                    "GitHub API rate limit reached. Wait and try again, or set "
                    "GITHUB_TOKEN to raise the API limit."
                ) from error
            if error.code == 404:
                raise RuntimeError(
                    f"GitHub could not find {self.owner}/{self.repo}{path}. "
                    "Check the owner and repository spelling."
                ) from error
            raise RuntimeError(f"GitHub API returned HTTP {error.code} for {path}.") from error
        except URLError as error:
            raise RuntimeError(f"Could not connect to GitHub: {error.reason}") from error


def author_login(record: Dict[str, Any]) -> Optional[str]:
    user = record.get("user") or record.get("author") or {}
    return user.get("login")


def make_issue(issue: Dict[str, Any], repository_id: str) -> Dict[str, Any]:
    return {
        "id": f"{repository_id}#{issue['number']}",
        "number": issue["number"],
        "title": issue.get("title") or "",
        "body": (issue.get("body") or "")[:BODY_LIMIT],
        "author_login": author_login(issue),
        "created_at": issue.get("created_at"),
        "updated_at": issue.get("updated_at"),
        "url": issue.get("html_url"),
        "source_url": issue.get("html_url"),
    }


def commit_record(item: Dict[str, Any], repository_id: str) -> Dict[str, Any]:
    commit_details = item.get("commit") or {}
    author_details = commit_details.get("author") or {}
    return {
        "id": f"{repository_id}@{item['sha']}",
        "sha": item["sha"],
        "message": commit_details.get("message") or "",
        "author_login": author_login(item),
        "committed_at": author_details.get("date"),
        "url": item.get("html_url"),
        "source_url": item.get("html_url"),
        "files": [],
        "pull_request_ids": [],
    }


def add_commit(
    item: Dict[str, Any],
    repository_id: str,
    commits_by_sha: Dict[str, Dict[str, Any]],
    pull_request_id: Optional[str] = None,
) -> Dict[str, Any]:
    sha = item["sha"]
    if sha not in commits_by_sha:
        commits_by_sha[sha] = commit_record(item, repository_id)

    commit = commits_by_sha[sha]
    if pull_request_id and pull_request_id not in commit["pull_request_ids"]:
        commit["pull_request_ids"].append(pull_request_id)
    return commit


def fetch_matching(
    client: GitHubClient,
    path: str,
    params: Dict[str, Any],
    desired_count: int,
    predicate: Callable[[Dict[str, Any]], bool],
) -> List[Dict[str, Any]]:
    """Read pages until enough matching records are collected or results end."""
    if desired_count <= 0:
        return []

    matches: List[Dict[str, Any]] = []
    page = 1
    per_page = MAX_PAGE_SIZE

    while len(matches) < desired_count:
        page_params = {**params, "per_page": per_page, "page": page}
        batch = client.get_json(path, page_params)
        if not batch:
            break

        matches.extend(item for item in batch if predicate(item))
        if len(batch) < per_page:
            break
        page += 1

    return matches[:desired_count]


def fetch_repository_dataset(
    owner: str,
    repo: str,
    *,
    commits: int = 20,
    pull_requests: int = 10,
    issues: int = 15,
    commit_details: int = 8,
    linked_issue_details: int = 5,
) -> tuple[Dict[str, Any], int]:
    """Fetch normalized repository history concurrently and return (data, request_count)."""
    repository_id = f"{owner}/{repo}"

    with GitHubClient(owner, repo) as client:
        with ThreadPoolExecutor(max_workers=4) as pool:
            repo_future = pool.submit(client.get_json, "")
            commits_future = (
                pool.submit(
                    client.get_json,
                    "/commits",
                    {"per_page": max(commits, 1), "page": 1},
                )
                if commits > 0
                else None
            )
            prs_future = pool.submit(
                fetch_matching,
                client,
                "/pulls",
                {"state": "closed", "sort": "updated", "direction": "desc"},
                pull_requests,
                lambda pr: bool(pr.get("merged_at")),
            )
            issues_future = pool.submit(
                fetch_matching,
                client,
                "/issues",
                {"state": "all", "sort": "updated", "direction": "desc"},
                issues,
                lambda item: not item.get("pull_request"),
            )

            repository_info = repo_future.result()
            commit_summaries = commits_future.result() if commits_future else []
            merged_prs = prs_future.result()
            issue_summaries = issues_future.result()

        data: Dict[str, Any] = {
            "repository": {
                "id": repository_id,
                "name": repository_info.get("name") or repo,
                "url": repository_info.get("html_url"),
                "source_url": repository_info.get("html_url"),
            },
            "commits": [],
            "pull_requests": [],
            "issues": [],
        }

        commits_by_sha: Dict[str, Dict[str, Any]] = {}
        issues_by_id: Dict[str, Dict[str, Any]] = {}

        for item in commit_summaries[:commits]:
            add_commit(item, repository_id, commits_by_sha)

        for issue in issue_summaries:
            record = make_issue(issue, repository_id)
            issues_by_id[record["id"]] = record

        closing_issue_pattern = re.compile(
            r"(?i)\b(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?)\s+#(\d+)\b"
        )

        detail_targets = commit_summaries[: min(commit_details, len(commit_summaries))]
        pr_commit_results: Dict[int, List[Dict[str, Any]]] = {}
        commit_detail_results: Dict[str, Dict[str, Any]] = {}

        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            detail_futures = {
                pool.submit(client.get_json, f"/commits/{item['sha']}"): item["sha"]
                for item in detail_targets
            }
            pr_futures = {
                pool.submit(
                    client.get_json,
                    f"/pulls/{pr['number']}/commits",
                    {"per_page": MAX_PAGE_SIZE, "page": 1},
                ): pr["number"]
                for pr in merged_prs
            }

            for future in as_completed(detail_futures):
                sha = detail_futures[future]
                commit_detail_results[sha] = future.result()

            for future in as_completed(pr_futures):
                pr_number = pr_futures[future]
                pr_commit_results[pr_number] = future.result()

        for sha, detailed in commit_detail_results.items():
            record = add_commit(detailed, repository_id, commits_by_sha)
            record["files"] = [
                changed_file["filename"]
                for changed_file in detailed.get("files", [])
                if changed_file.get("filename")
            ]

        linked_issue_numbers: List[int] = []
        for pull_request in merged_prs:
            pr_number = pull_request["number"]
            pull_request_id = f"{repository_id}#{pr_number}"
            pr_commits = pr_commit_results.get(pr_number, [])
            commit_ids: List[str] = []

            for item in pr_commits:
                commit = add_commit(
                    item,
                    repository_id,
                    commits_by_sha,
                    pull_request_id=pull_request_id,
                )
                if commit["id"] not in commit_ids:
                    commit_ids.append(commit["id"])

            body = pull_request.get("body") or ""
            issue_numbers = list(
                dict.fromkeys(
                    int(number) for number in closing_issue_pattern.findall(body)
                )
            )
            linked_issue_numbers.extend(issue_numbers)

            data["pull_requests"].append(
                {
                    "id": pull_request_id,
                    "number": pr_number,
                    "title": pull_request.get("title") or "",
                    "body": body[:BODY_LIMIT],
                    "author_login": author_login(pull_request),
                    "created_at": pull_request.get("created_at"),
                    "merged_at": pull_request.get("merged_at"),
                    "url": pull_request.get("html_url"),
                    "source_url": pull_request.get("html_url"),
                    "commit_ids": commit_ids,
                    "issue_ids": [],
                    "closing_issue_numbers": issue_numbers,
                }
            )

        missing_issue_numbers = [
            number
            for number in dict.fromkeys(linked_issue_numbers)
            if f"{repository_id}#{number}" not in issues_by_id
        ][:linked_issue_details]

        if missing_issue_numbers:
            with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
                issue_futures = {
                    pool.submit(client.get_json, f"/issues/{number}"): number
                    for number in missing_issue_numbers
                }
                for future in as_completed(issue_futures):
                    issue = future.result()
                    if not issue.get("pull_request"):
                        record = make_issue(issue, repository_id)
                        issues_by_id[record["id"]] = record

        for pull_request in data["pull_requests"]:
            for number in pull_request.pop("closing_issue_numbers"):
                issue_id = f"{repository_id}#{number}"
                if issue_id in issues_by_id and issue_id not in pull_request["issue_ids"]:
                    pull_request["issue_ids"].append(issue_id)

        data["commits"] = list(commits_by_sha.values())
        data["issues"] = list(issues_by_id.values())
        return data, client.request_count


def main():
    args = parse_args()
    repository_id = f"{args.owner}/{args.repo}"
    print(f"Fetching public GitHub history for {repository_id}...")

    data, request_count = fetch_repository_dataset(
        args.owner,
        args.repo,
        commits=args.commits,
        pull_requests=args.pull_requests,
        issues=args.issues,
        commit_details=args.commit_details,
        linked_issue_details=args.linked_issue_details,
    )

    if args.output:
        output_path = Path(args.output).expanduser()
    else:
        filename = f"{args.owner}_{args.repo}_final.json".replace("/", "_")
        output_path = Path(__file__).parent / "data" / filename
    if not output_path.is_absolute():
        output_path = Path(__file__).parent / output_path
    output_path.parent.mkdir(parents=True, exist_ok=True)

    with output_path.open("w", encoding="utf-8") as output_file:
        json.dump(data, output_file, indent=2, ensure_ascii=False)

    detailed_commit_count = sum(bool(commit["files"]) for commit in data["commits"])
    print(f"Saved normalized final dataset to: {output_path}")
    print(
        f"Repository: {repository_id} | Commits: {len(data['commits'])} "
        f"({detailed_commit_count} with changed-file details) | "
        f"Merged pull requests: {len(data['pull_requests'])} | "
        f"Issues: {len(data['issues'])} | API requests: {request_count}"
    )
    if not os.getenv("GITHUB_TOKEN"):
        print("Using GitHub's public unauthenticated API; no paid service is involved.")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, KeyError, ValueError) as error:
        raise SystemExit(f"Ingestion stopped: {error}") from error
