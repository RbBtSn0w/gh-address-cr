from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from gh_address_cr.core import protocol_codes
from gh_address_cr.core.runtime_kernel.stack import StackContext, project_stack_context, unavailable_stack_context
from gh_address_cr.github.diagnostics import classify_github_failure
from gh_address_cr.github.errors import (
    GitHubAuthError,
    GitHubEnvironmentError,
    GitHubError,
    GitHubNetworkError,
    GitHubNoChecksError,
    GitHubNotFoundError,
    GitHubRateLimitError,
    GitHubRequestNotSent,
    GitHubTransientError,
)
from gh_address_cr.github.pr_checks import pr_checks_result
from gh_address_cr.github.throttle import gh_call_gate, is_rate_limit_result, record_rate_limit
from gh_address_cr.github.transient_failures import backoff_seconds, is_transient_github_failure_text

Runner = Callable[[list[str]], subprocess.CompletedProcess]

# Idempotent reads are retried on transient failures; mutations never are (a reply is not idempotent).
READ_ATTEMPTS = 3
MUTATION_ATTEMPTS = 1
# Right after a push GitHub briefly serves `headRef.target` from the previous commit (#365, Spec 046).
HEAD_REF_LAG_READS = 3
HEAD_REF_OID_LAG = "head_ref_oid_lag"
# A hung `gh` must not block the pipeline forever; GitHub itself cuts GraphQL requests off at 10s.
GH_COMMAND_TIMEOUT_SECONDS = 60.0
# Categories that are deterministic: retrying cannot change the outcome.
_NON_RETRYABLE_CATEGORIES = frozenset({"auth", "not_found", "rate_limit", "environment", "sandbox"})

class GitHubClient:
    # Clients on the real `gh` runner share the authenticated login within one process, so the several
    # clients one invocation builds issue a single `gh api user`. Injected runners (tests) never touch it.
    _process_viewer_login: str | None = None

    def __init__(self, *, runner: Runner | None = None):
        self._uses_default_runner = runner is None
        self._runner = runner or self._default_runner
        # Authenticated login is stable within one invocation; only successful reads are cached.
        self._viewer_login: str | None = None

    def get_stack_context(self, repo: str, pr_number: str) -> StackContext:
        """Read and validate GitHub's current stack facts for one pull request.

        The stack query is deliberately separate from review-thread reads so a
        host without stacked PRs (for example an older GitHub Enterprise Server)
        can report stack context as unavailable without disabling the
        established PR-scoped resolution flow.

        A read whose only defect is a post-push ``headRef`` lag is repeated a
        bounded number of times (Spec 046). A lag that never converges is
        ``unavailable`` for an unstacked PR, whose head tree gates nothing, and
        stays ``invalid`` for a stacked read, whose evidence binds to the head
        tree. Every other invariant failure is returned after one read.
        """
        for attempt in range(HEAD_REF_LAG_READS):
            pull_requests: list[dict[str, Any]] = []
            context = self._read_stack_context(repo, pr_number, pull_requests)
            if not _is_head_ref_lag(context, pull_requests):
                if attempt:
                    _record_head_ref_lag(attempt + 1, "invalid" if context.availability == "invalid" else "converged")
                return context
            if attempt < HEAD_REF_LAG_READS - 1:
                time.sleep(backoff_seconds(attempt))
        _record_head_ref_lag(HEAD_REF_LAG_READS, "exhausted")
        if pull_requests[0].get("stack") is not None:
            # Fail closed: a stacked request issued without a head tree would carry no revision binding.
            return _invalid_stack_context(repo, pr_number, context.observed_at, HEAD_REF_OID_LAG)
        return unavailable_stack_context(repo, str(pr_number), observed_at=context.observed_at, cause=HEAD_REF_OID_LAG)

    def _read_stack_context(self, repo: str, pr_number: str, pull_requests: list[dict[str, Any]]) -> StackContext:
        """Read one stack observation, collecting every pull request payload it saw into ``pull_requests``."""
        owner, name = _split_repo(repo)
        query = """query($owner:String!,$name:String!,$number:Int!,$after:String){
  repository(owner:$owner,name:$name){
    pullRequest(number:$number){
      number state isDraft baseRefName headRefName headRefOid
      headRef{ target{ ... on Commit{ oid tree{ oid } } } }
      mergeQueueEntry{ state }
      stackEntry{ position }
      stack{
        id number baseRefName size
        entries(first:100,after:$after){
          pageInfo{ hasNextPage endCursor }
          nodes{
            position
            pullRequest{
              number state isDraft baseRefName headRefName headRefOid
              headRef{ target{ ... on Commit{ oid tree{ oid } } } }
              mergeQueueEntry{ state }
            }
          }
        }
      }
    }
  }
}"""
        observed_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        cursor: str | None = None
        seen_cursors: set[str] = set()
        selected_pr: dict[str, Any] | None = None
        stack_payload: dict[str, Any] | None = None
        member_rows: list[dict[str, Any]] = []
        while True:
            cmd = [
                "api",
                "graphql",
                "-f",
                f"query={query}",
                "-F",
                f"owner={owner}",
                "-F",
                f"name={name}",
                "-F",
                f"number={pr_number}",
            ]
            if cursor:
                cmd.extend(["-F", f"after={cursor}"])
            try:
                payload = self._read_json(cmd)
            except GitHubError as exc:
                if _is_stack_capability_error(str(exc)):
                    return project_stack_context(
                        {
                            "schema_version": "stack_observation.v1",
                            "availability": "unavailable",
                            "repo": repo,
                            "selected_pr_number": str(pr_number),
                            "observed_at": observed_at,
                            "diagnostic_code": protocol_codes.STACK_CONTEXT_UNAVAILABLE,
                            "members": [],
                        }
                    )
                raise
            pr_payload = ((payload.get("data") or {}).get("repository") or {}).get("pullRequest")
            if not isinstance(pr_payload, dict):
                raise GitHubError(
                    protocol_codes.GITHUB_INCOMPLETE_RESPONSE,
                    "GitHub stack response did not include pullRequest.",
                )
            pull_requests.append(pr_payload)
            if selected_pr is None:
                selected_pr = pr_payload
                raw_stack = pr_payload.get("stack")
                if raw_stack is None:
                    selected_member = _stack_member_from_pull_request(
                        pr_payload,
                        position=1,
                    )
                    return project_stack_context(
                        {
                            "schema_version": "stack_observation.v1",
                            "availability": "absent",
                            "repo": repo,
                            "selected_pr_number": str(pr_number),
                            "observed_at": observed_at,
                            "selected_pr": selected_member,
                            "members": [],
                        }
                    )
                if not isinstance(raw_stack, dict):
                    return _invalid_stack_context(repo, pr_number, observed_at, "stack_not_object")
                stack_payload = raw_stack
            current_stack, page_invariant = _validated_stack_page(
                pr_payload,
                initial_stack=stack_payload,
                initial_selected_pr=selected_pr,
            )
            if page_invariant:
                return _invalid_stack_context(repo, pr_number, observed_at, page_invariant)
            assert current_stack is not None
            entries = current_stack.get("entries")
            if not isinstance(entries, dict):
                return _invalid_stack_context(repo, pr_number, observed_at, "entries_not_object")
            for node in _connection_nodes(entries):
                member_pr = node.get("pullRequest")
                if not isinstance(member_pr, dict):
                    return _invalid_stack_context(repo, pr_number, observed_at, "member_pull_request_missing")
                pull_requests.append(member_pr)
                member_rows.append(_stack_member_from_pull_request(member_pr, position=node.get("position")))
            has_next_page, next_cursor = _comment_page_state(entries)
            if not has_next_page:
                break
            if not next_cursor or next_cursor in seen_cursors:
                return _invalid_stack_context(repo, pr_number, observed_at, "pagination_cursor_invalid")
            seen_cursors.add(next_cursor)
            cursor = next_cursor

        assert stack_payload is not None
        return _project_complete_stack_context(
            repo,
            str(pr_number),
            observed_at,
            stack_payload=stack_payload,
            selected_pr=selected_pr,
            member_rows=member_rows,
        )

    def list_threads(self, repo: str, pr_number: str) -> list[dict[str, Any]]:
        owner, name = _split_repo(repo)
        try:
            viewer_login = self.viewer_login()
        except GitHubError:
            viewer_login = ""

        query = """query($owner:String!,$name:String!,$number:Int!,$after:String){
  repository(owner:$owner,name:$name){
    pullRequest(number:$number){
      reviewThreads(first:100, after:$after){
        pageInfo{ hasNextPage endCursor }
        nodes{
          id
          isResolved
          isOutdated
          path
          line
          comments(first:100){
            pageInfo{ hasNextPage endCursor }
            nodes{ url author{ login } }
          }
          firstComment: comments(first:1){ nodes{ url body author{ login } } }
          latestComment: comments(last:1){ nodes{ url body author{ login } } }
        }
      }
    }
  }
}"""

        threads: list[dict[str, Any]] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        while True:
            cmd = [
                "api",
                "graphql",
                "-f",
                f"query={query}",
                "-F",
                f"owner={owner}",
                "-F",
                f"name={name}",
                "-F",
                f"number={pr_number}",
            ]
            if cursor:
                cmd.extend(["-F", f"after={cursor}"])
            payload = self._read_json(cmd)
            review_threads = _review_threads(payload)
            nodes, cursor = _review_page(review_threads, seen_cursors)
            for node in nodes:
                if not isinstance(node.get("id"), str) or not node["id"] or type(node.get("isResolved")) is not bool:
                    raise GitHubError(protocol_codes.GITHUB_INCOMPLETE_RESPONSE, "Incomplete GitHub thread identity or state.")
                comments = self._load_thread_comments(str(node["id"]), node.get("comments"))
                latest = _connection_nodes(node.get("latestComment"))
                first = _connection_nodes(node.get("firstComment"))
                latest_node = latest[0] if latest else {}
                first_node = first[0] if first else {}
                viewer_reply_checked, viewer_reply_url = _viewer_reply_evidence(comments, viewer_login)
                row = {
                    "id": node["id"],
                    "isResolved": node.get("isResolved"),
                    "isOutdated": node.get("isOutdated"),
                    "path": node.get("path"),
                    "line": node.get("line"),
                    "url": latest_node.get("url") or first_node.get("url"),
                    "body": latest_node.get("body") or first_node.get("body"),
                    "comment_source": "latest" if latest else ("first" if first else "none"),
                    "first_url": first_node.get("url"),
                    "latest_url": latest_node.get("url"),
                    "first_body": first_node.get("body"),
                    "latest_body": latest_node.get("body"),
                    "viewer_reply_checked": viewer_reply_checked,
                    "viewer_replied": viewer_reply_url is not None,
                    "viewer_reply_url": viewer_reply_url,
                }
                first_author_login = _comment_author_login(first_node)
                latest_author_login = _comment_author_login(latest_node)
                if first_author_login:
                    row["first_author_login"] = first_author_login
                if latest_author_login:
                    row["latest_author_login"] = latest_author_login
                threads.append(row)
            if cursor is None:
                break
        return threads

    def evaluation_observations(self, repo: str, pr_number: str, run_id: str) -> list[dict[str, Any]]:
        """Read public review facts and emit privacy-safe, concern-correlated observations."""
        pr = self._read_json(["api", f"repos/{repo}/pulls/{pr_number}"])
        reviews = self._read_json(["api", f"repos/{repo}/pulls/{pr_number}/reviews", "--paginate"])
        threads = self.list_threads(repo, pr_number)
        head_sha = str(((pr.get("head") or {}).get("sha")) or "unknown") if isinstance(pr, dict) else "unknown"
        rows: list[dict[str, Any]] = []
        if not isinstance(reviews, list):
            return rows
        for review in reviews:
            if not isinstance(review, dict) or str(review.get("state") or "").upper() != "APPROVED":
                continue
            reviewer = _review_login(review)
            review_id = str(review.get("id") or review.get("node_id") or "")
            observed_at = str(
                review.get("submitted_at")
                or datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
            )
            for thread in threads:
                relation = "original_concern_author" if reviewer and reviewer == thread.get("first_author_login") else "other_reviewer"
                if relation != "original_concern_author":
                    continue
                thread_id = str(thread.get("id") or "")
                rows.append(
                    {
                        "schema_version": "evaluation-observation.v1",
                        "repo": repo,
                        "pr_number": str(pr_number),
                        "run_id": run_id,
                        "observed_at": observed_at,
                        "observed_head_sha": head_sha,
                        "review_round_id": review_id,
                        "review_state": "APPROVED",
                        "reviewer_relation": relation,
                        "item_id": f"github-thread:{thread_id}",
                        "observed_thread_id": thread_id,
                        "outcome_kind": "no_reopen",
                        "correlation_method": "thread_id",
                        "source": "github",
                        "source_url": review.get("html_url"),
                    }
                )
        return rows

    def post_reply(self, repo: str, pr_number: str, thread_id: str, body: str) -> str:
        _ = (repo, pr_number)
        query = (
            "mutation($threadId:ID!,$body:String!){ "
            "addPullRequestReviewThreadReply(input:{pullRequestReviewThreadId:$threadId,body:$body}){ "
            "comment{ url } } }"
        )
        payload = self._read_json(
            [
                "api",
                "graphql",
                "-f",
                f"query={query}",
                "-F",
                f"threadId={thread_id}",
                "-F",
                f"body={body}",
            ],
            retries=MUTATION_ATTEMPTS,
        )
        reply_url = payload.get("data", {}).get("addPullRequestReviewThreadReply", {}).get("comment", {}).get("url")
        if not isinstance(reply_url, str) or not reply_url.strip():
            raise GitHubError(
                protocol_codes.GITHUB_INCOMPLETE_RESPONSE, "GitHub reply response did not include comment.url."
            )
        return reply_url

    def resolve_thread(self, repo: str, pr_number: str, thread_id: str) -> bool:
        _ = (repo, pr_number)
        query = (
            "mutation($threadId:ID!){ resolveReviewThread(input:{threadId:$threadId}) { thread { id isResolved } } }"
        )
        payload = self._read_json(
            [
                "api",
                "graphql",
                "-f",
                f"query={query}",
                "-F",
                f"threadId={thread_id}",
            ],
            retries=MUTATION_ATTEMPTS,
        )
        resolved = payload.get("data", {}).get("resolveReviewThread", {}).get("thread", {}).get("isResolved")
        if resolved is not True:
            raise GitHubError(
                protocol_codes.GITHUB_INCOMPLETE_RESPONSE, "GitHub resolve response did not confirm isResolved=true."
            )
        return True

    def is_thread_resolved(self, thread_id: str) -> bool:
        """Cheap single-node read of one review thread's resolved state."""
        query = "query($threadId:ID!){ node(id:$threadId){ ... on PullRequestReviewThread{ isResolved } } }"
        payload = self._read_json(["api", "graphql", "-f", f"query={query}", "-F", f"threadId={thread_id}"])
        node = (payload.get("data") or {}).get("node") if isinstance(payload, dict) else None
        return bool(isinstance(node, dict) and node.get("isResolved") is True)

    def list_pending_reviews(self, repo: str, pr_number: str, login: str | None = None) -> list[dict[str, Any]]:
        page = 1
        pending: list[dict[str, Any]] = []
        while True:
            payload = self._read_json(["api", f"repos/{repo}/pulls/{pr_number}/reviews?per_page=100&page={page}"])
            if not isinstance(payload, list):
                raise GitHubError(
                    protocol_codes.GITHUB_INCOMPLETE_RESPONSE, "GitHub reviews response must be a JSON array."
                )
            for review in payload:
                if not isinstance(review, dict):
                    continue
                if str(review.get("state") or "").upper() != "PENDING":
                    continue
                review_login = _review_login(review)
                if login and review_login != login:
                    continue
                pending.append(review)
            if len(payload) < 100:
                return pending
            page += 1

    def list_pr_checks(self, repo: str, pr_number: str, *, required: bool = False) -> list[dict[str, Any]]:
        cmd = [
            "pr",
            "checks",
            str(pr_number),
            "-R",
            repo,
            "--json",
            "name,state,bucket,link,workflow",
        ]
        if required:
            cmd.append("--required")
        result = self._run_gh(cmd)
        outcome = pr_checks_result(result.returncode, result.stdout, result.stderr)
        if outcome == "no_checks":
            raise GitHubNoChecksError(
                f"Pull request #{pr_number} has no check runs.",
                diagnostics=classify_github_failure(
                    result.stderr, result.stdout, result.returncode, _completed_command(result)
                ),
            )
        if outcome == "error":
            _raise_classified_error(result.stderr, result.stdout, result.returncode, _completed_command(result))
        try:
            payload = json.loads(result.stdout or "[]")
        except json.JSONDecodeError as exc:
            raise GitHubError(
                "GITHUB_INVALID_JSON",
                f"GitHub checks response was not valid JSON: {exc}",
                diagnostics=classify_github_failure(
                    result.stderr,
                    result.stdout,
                    result.returncode,
                    _completed_command(result),
                ),
            ) from exc
        if not isinstance(payload, list):
            raise GitHubError(protocol_codes.GITHUB_INCOMPLETE_RESPONSE, "GitHub checks response must be a JSON array.")
        return [row for row in payload if isinstance(row, dict)]

    def list_pr_files(self, repo: str, pr_number: str) -> list[dict[str, Any]]:
        page = 1
        files: list[dict[str, Any]] = []
        while True:
            payload = self._read_json(["api", f"repos/{repo}/pulls/{pr_number}/files?per_page=100&page={page}"])
            if not isinstance(payload, list):
                raise GitHubError(
                    protocol_codes.GITHUB_INCOMPLETE_RESPONSE,
                    "GitHub pull request files response must be a JSON array.",
                )
            if not payload:
                return files
            for row in payload:
                if not isinstance(row, dict) or not row.get("filename"):
                    continue
                files.append(
                    {
                        "path": str(row["filename"]),
                        "status": row.get("status"),
                        "additions": row.get("additions"),
                        "deletions": row.get("deletions"),
                        "changes": row.get("changes"),
                    }
                )
            if len(payload) < 100:
                return files
            page += 1

    def list_pr_commit_shas(self, repo: str, pr_number: str) -> list[str]:
        """SHAs of the commits in the pull request (GitHub lists at most 250)."""
        page = 1
        shas: list[str] = []
        while True:
            payload = self._read_json(["api", f"repos/{repo}/pulls/{pr_number}/commits?per_page=100&page={page}"])
            if not isinstance(payload, list):
                raise GitHubError(
                    protocol_codes.GITHUB_INCOMPLETE_RESPONSE,
                    "GitHub pull request commits response must be a JSON array.",
                )
            shas.extend(str(row["sha"]) for row in payload if isinstance(row, dict) and row.get("sha"))
            if len(payload) < 100:
                return shas
            page += 1

    def viewer_login(self) -> str:
        if self._viewer_login is not None:
            return self._viewer_login
        if self._uses_default_runner and GitHubClient._process_viewer_login is not None:
            self._viewer_login = GitHubClient._process_viewer_login
            return self._viewer_login
        payload = self._read_json(["api", "user"])
        login = payload.get("login")
        if not isinstance(login, str) or not login.strip():
            raise GitHubError(protocol_codes.GITHUB_INCOMPLETE_RESPONSE, "GitHub user response did not include login.")
        self._viewer_login = login
        if self._uses_default_runner:
            GitHubClient._process_viewer_login = login
        return login

    @classmethod
    def reset_process_cache(cls) -> None:
        cls._process_viewer_login = None

    def _load_thread_comments(self, thread_id: str, initial_connection: dict[str, Any] | None) -> list[dict[str, Any]]:
        seen_cursors: set[str] = set()
        comments, cursor = _review_page(initial_connection, seen_cursors)
        if cursor is None:
            return comments

        query = """query($threadId:ID!,$after:String){
  node(id:$threadId){
    ... on PullRequestReviewThread{
      comments(first:100, after:$after){
        pageInfo{ hasNextPage endCursor }
        nodes{ url author{ login } }
      }
    }
  }
}"""
        while cursor is not None:
            cmd = ["api", "graphql", "-f", f"query={query}", "-F", f"threadId={thread_id}"]
            cmd.extend(["-F", f"after={cursor}"])
            payload = self._read_json(cmd)
            try:
                connection = payload["data"]["node"]["comments"]
            except (TypeError, KeyError) as exc:
                raise GitHubError(protocol_codes.GITHUB_INCOMPLETE_RESPONSE, "Missing GitHub comment page.") from exc
            nodes, cursor = _review_page(connection, seen_cursors)
            comments.extend(nodes)
        return comments

    def _read_json(self, args: list[str], *, retries: int = READ_ATTEMPTS) -> Any:
        attempts = max(1, retries)
        for attempt in range(attempts):
            try:
                return self._read_json_once(args)
            except GitHubError as exc:
                if attempt >= attempts - 1 or not _is_retryable_failure(exc):
                    raise
                _record_retry(attempt, exc)
                time.sleep(backoff_seconds(attempt))
        raise AssertionError("unreachable: the final attempt returns or raises")

    def _read_json_once(self, args: list[str]) -> Any:
        result = self._run_gh(args)
        if result.returncode != 0:
            _raise_classified_error(result.stderr, result.stdout, result.returncode, _completed_command(result))
        try:
            payload = json.loads(result.stdout or "{}")
        except json.JSONDecodeError as exc:
            raise GitHubError(
                "GITHUB_INVALID_JSON",
                f"GitHub response was not valid JSON: {exc}",
                diagnostics=classify_github_failure(
                    result.stderr,
                    result.stdout,
                    result.returncode,
                    _completed_command(result),
                ),
            ) from exc
        if isinstance(payload, dict):
            errors = payload.get("errors")
            if errors:
                _raise_classified_error(
                    _format_graphql_errors(errors),
                    result.stdout,
                    result.returncode,
                    _completed_command(result),
                )
        return payload

    def _run_gh(self, args: list[str]) -> subprocess.CompletedProcess:
        cmd = ["gh", *args]
        try:
            return self._runner(cmd)
        except FileNotFoundError as exc:
            raise GitHubRequestNotSent(
                "Missing GitHub CLI `gh` on PATH.",
                diagnostics=classify_github_failure(
                    "Missing GitHub CLI `gh` on PATH.",
                    "",
                    None,
                    cmd,
                ),
            ) from exc

    @staticmethod
    def _default_runner(cmd: list[str]) -> subprocess.CompletedProcess:
        from gh_address_cr.core.command_runner import ProcessNotStarted, run_cmd

        with gh_call_gate(cmd):
            result = run_cmd(cmd, retries=1, timeout=GH_COMMAND_TIMEOUT_SECONDS)
        if isinstance(result, ProcessNotStarted):
            raise GitHubRequestNotSent(
                result.stderr, diagnostics=classify_github_failure(result.stderr, result.stdout, result.returncode, cmd)
            )
        category = None
        if result.returncode != 0:
            category = classify_github_failure(result.stderr, result.stdout, result.returncode, cmd)["stderr_category"]
        if is_rate_limit_result(category, result.returncode, result.stdout):
            record_rate_limit()
        return result


def _split_repo(repo: str) -> tuple[str, str]:
    if "/" not in repo:
        raise GitHubError("INVALID_REPOSITORY", f"Repository must be owner/name: {repo}")
    owner, name = repo.split("/", 1)
    if not owner or not name:
        raise GitHubError("INVALID_REPOSITORY", f"Repository must be owner/name: {repo}")
    return owner, name


def _stack_member_from_pull_request(payload: dict[str, Any], *, position: Any) -> dict[str, Any]:
    queue_entry = payload.get("mergeQueueEntry")
    queue_state = queue_entry.get("state") if isinstance(queue_entry, dict) else None
    return {
        "position": position,
        "pr_number": payload.get("number"),
        "state": payload.get("state"),
        "is_draft": payload.get("isDraft"),
        "base_ref_name": payload.get("baseRefName"),
        "head_ref_name": payload.get("headRefName"),
        "head_oid": payload.get("headRefOid"),
        "head_tree_oid": _head_tree_oid(payload),
        "merge_queue_state": queue_state,
    }


def _head_tree_oid(payload: dict[str, Any]) -> str | None:
    """Return the head tree only when it was read from the same commit as ``headRefOid``."""
    head_ref = payload.get("headRef")
    target = head_ref.get("target") if isinstance(head_ref, dict) else None
    if not isinstance(target, dict) or target.get("oid") != payload.get("headRefOid"):
        return None
    tree = target.get("tree")
    tree_oid = tree.get("oid") if isinstance(tree, dict) else None
    return str(tree_oid) if tree_oid else None


def _is_head_ref_lag(context: StackContext, pull_requests: list[dict[str, Any]]) -> bool:
    """Return whether every missing head tree in this read is explained by a post-push ``headRef`` lag.

    One lagging PR must not relabel a genuinely missing tree on another member as lag.
    """
    if context.invalid_invariant != "missing_head_tree_oid":
        return False
    missing = [
        payload
        for payload in pull_requests
        if str(payload.get("state") or "").upper() != "MERGED" and _head_tree_oid(payload) is None
    ]
    return bool(missing) and all(_head_ref_lagging(payload) for payload in missing)


def _head_ref_lagging(payload: dict[str, Any]) -> bool:
    """Return whether ``headRef`` still points at another commit than ``headRefOid`` on an open PR.

    A merged or closed PR's head branch may legitimately move afterwards, so a mismatch there is permanent.
    """
    if str(payload.get("state") or "").upper() != "OPEN":
        return False
    head_ref = payload.get("headRef")
    target = head_ref.get("target") if isinstance(head_ref, dict) else None
    target_oid = target.get("oid") if isinstance(target, dict) else None
    # Both sides must be present: a missing `headRefOid` is a malformed read, not a lag to wait out.
    head_ref_oid = payload.get("headRefOid")
    return bool(target_oid) and bool(head_ref_oid) and target_oid != head_ref_oid


def _record_head_ref_lag(reads: int, outcome: str) -> None:
    from gh_address_cr.otel_tracing import add_current_span_event

    add_current_span_event(
        "gh_address_cr.github.stack.head_ref_lag",
        {
            "gh_address_cr.github.stack.head_ref_lag.reads": reads,
            "gh_address_cr.github.stack.head_ref_lag.outcome": outcome,
        },
    )


def _stack_page_identity(payload: dict[str, Any]) -> tuple[Any, ...]:
    return (
        payload.get("id"),
        payload.get("number"),
        payload.get("baseRefName"),
        payload.get("size"),
    )


def _validated_stack_page(
    pr_payload: dict[str, Any],
    *,
    initial_stack: dict[str, Any] | None,
    initial_selected_pr: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, str | None]:
    current_stack = pr_payload.get("stack")
    if not isinstance(current_stack, dict):
        return None, "stack_missing_during_pagination"
    if initial_stack is not None and _stack_page_identity(current_stack) != _stack_page_identity(initial_stack):
        return None, "pagination_stack_changed"
    if initial_selected_pr is not None and _selected_pr_page_identity(pr_payload) != _selected_pr_page_identity(
        initial_selected_pr
    ):
        return None, "pagination_stack_changed"
    return current_stack, None


def _selected_pr_page_identity(payload: dict[str, Any]) -> tuple[Any, ...]:
    stack_entry = payload.get("stackEntry")
    queue_entry = payload.get("mergeQueueEntry")
    return (
        payload.get("number"),
        payload.get("state"),
        payload.get("isDraft"),
        payload.get("baseRefName"),
        payload.get("headRefName"),
        payload.get("headRefOid"),
        stack_entry.get("position") if isinstance(stack_entry, dict) else None,
        queue_entry.get("state") if isinstance(queue_entry, dict) else None,
    )


def _selected_stack_entry_invariant(
    selected_pr: dict[str, Any], member_rows: list[dict[str, Any]], pr_number: str
) -> str | None:
    selected_entry = selected_pr.get("stackEntry")
    selected_position = selected_entry.get("position") if isinstance(selected_entry, dict) else None
    if not isinstance(selected_position, int) or isinstance(selected_position, bool) or selected_position < 1:
        return "selected_stack_entry_invalid"
    selected_member = next(
        (row for row in member_rows if str(row.get("pr_number") or "") == str(pr_number)),
        None,
    )
    if selected_member is not None and selected_member.get("position") != selected_position:
        return "selected_position_mismatch"
    return None


def _project_complete_stack_context(
    repo: str,
    pr_number: str,
    observed_at: str,
    *,
    stack_payload: dict[str, Any],
    selected_pr: dict[str, Any],
    member_rows: list[dict[str, Any]],
) -> StackContext:
    selected_invariant = _selected_stack_entry_invariant(selected_pr, member_rows, pr_number)
    if selected_invariant:
        return _invalid_stack_context(repo, pr_number, observed_at, selected_invariant)
    return project_stack_context(
        {
            "schema_version": "stack_observation.v1",
            "availability": "present",
            "repo": repo,
            "selected_pr_number": pr_number,
            "observed_at": observed_at,
            "stack_node_id": stack_payload.get("id"),
            "stack_number": stack_payload.get("number"),
            "trunk_ref_name": stack_payload.get("baseRefName"),
            "reported_size": stack_payload.get("size"),
            "members": member_rows,
        }
    )


def _invalid_stack_context(repo: str, pr_number: str, observed_at: str, invariant: str) -> StackContext:
    return project_stack_context(
        {
            "schema_version": "stack_observation.v1",
            "availability": "invalid",
            "repo": repo,
            "selected_pr_number": str(pr_number),
            "observed_at": observed_at,
            "invalid_invariant": invariant,
            "members": [],
        }
    )


def _is_stack_capability_error(detail: str) -> bool:
    normalized = detail.lower()
    stack_fields = ("stack", "stackentry", "entries")
    return any(
        marker in normalized
        for field in stack_fields
        for marker in (
            f"field '{field}' doesn't exist",
            f'field "{field}" doesn\'t exist',
            f"cannot query field '{field}'",
            f'cannot query field "{field}"',
        )
    )


def _review_threads(payload: dict[str, Any]) -> dict[str, Any]:
    try:
        review_threads = payload["data"]["repository"]["pullRequest"]["reviewThreads"]
    except (KeyError, TypeError) as exc:
        raise GitHubError(
            protocol_codes.GITHUB_INCOMPLETE_RESPONSE, "GitHub response did not include reviewThreads."
        ) from exc
    if not isinstance(review_threads, dict):
        raise GitHubError(protocol_codes.GITHUB_INCOMPLETE_RESPONSE, "GitHub reviewThreads response must be an object.")
    return review_threads


def _review_page(connection: Any, seen: set[str]) -> tuple[list[dict[str, Any]], str | None]:
    nodes = connection.get("nodes") if isinstance(connection, dict) else None
    info = connection.get("pageInfo") if isinstance(connection, dict) else None
    if not isinstance(nodes, list) or not all(isinstance(node, dict) for node in nodes):
        raise GitHubError(protocol_codes.GITHUB_INCOMPLETE_RESPONSE, "GitHub review page has invalid nodes.")
    if not isinstance(info, dict) or type(info.get("hasNextPage")) is not bool:
        raise GitHubError(protocol_codes.GITHUB_INCOMPLETE_RESPONSE, "GitHub review page has invalid pageInfo.")
    if not info["hasNextPage"]:
        return nodes, None
    cursor = info.get("endCursor")
    if not isinstance(cursor, str) or not cursor.strip() or cursor in seen:
        raise GitHubError(protocol_codes.GITHUB_INCOMPLETE_RESPONSE, "GitHub review page cursor did not advance.")
    seen.add(cursor)
    return nodes, cursor


def _connection_nodes(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, dict):
        return []
    nodes = value.get("nodes")
    if not isinstance(nodes, list):
        return []
    return [node for node in nodes if isinstance(node, dict)]


def _comment_page_state(connection: dict[str, Any] | None) -> tuple[bool, str | None]:
    if not isinstance(connection, dict):
        return False, None
    page_info = connection.get("pageInfo")
    if not isinstance(page_info, dict):
        return False, None
    cursor = page_info.get("endCursor")
    return bool(page_info.get("hasNextPage")), cursor if isinstance(cursor, str) and cursor else None


def _viewer_reply_evidence(comments: list[dict[str, Any]], viewer_login: str) -> tuple[bool, str | None]:
    if not viewer_login or not comments:
        return False, None
    checked = True
    viewer_reply_url = None
    for comment in comments[1:]:
        author = _comment_author_login(comment)
        url = _nonblank_string(comment.get("url"))
        if author is None or url is None:
            checked = False
        elif author == viewer_login:
            viewer_reply_url = url
    return checked, viewer_reply_url


def _nonblank_string(value: Any) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _comment_author_login(comment: dict[str, Any]) -> str | None:
    author = comment.get("author")
    return _nonblank_string(author.get("login")) if isinstance(author, dict) else None


def _review_login(review: dict[str, Any]) -> str | None:
    for key in ("author_login", "login"):
        value = review.get(key)
        if isinstance(value, str) and value:
            return value
    user = review.get("user")
    if isinstance(user, dict) and isinstance(user.get("login"), str):
        return user["login"]
    author = review.get("author")
    if isinstance(author, dict) and isinstance(author.get("login"), str):
        return author["login"]
    return None


def _format_graphql_errors(errors: Any) -> str:
    if not isinstance(errors, list):
        return str(errors)
    messages = [str(error.get("message") or "").strip() for error in errors if isinstance(error, dict)]
    return "; ".join(message for message in messages if message) or "GraphQL request failed."


def _raise_classified_error(
    stderr: str | None,
    stdout: str | None,
    returncode: int | None,
    command: list[str] | tuple[str, ...] | None = None,
) -> None:
    detail = (stderr or stdout or "GitHub command failed.").strip()
    diagnostics = classify_github_failure(stderr, stdout, returncode, command)
    category = diagnostics["stderr_category"]
    if category == "auth":
        raise GitHubAuthError(detail, diagnostics=diagnostics)
    if category == "network":
        raise GitHubNetworkError(detail, diagnostics=diagnostics)
    if category in {"environment", "sandbox"}:
        raise GitHubEnvironmentError(detail, diagnostics=diagnostics)
    if category == "rate_limit":
        raise GitHubRateLimitError(detail, diagnostics=diagnostics)
    if category == "not_found":
        raise GitHubNotFoundError(detail, diagnostics=diagnostics)
    if _is_transient(stderr, stdout):
        raise GitHubTransientError(detail, diagnostics=diagnostics)
    raise GitHubError("GITHUB_API_FAILED", detail, retryable=False, diagnostics=diagnostics)


def _completed_command(result: subprocess.CompletedProcess) -> list[str]:
    args = result.args
    if isinstance(args, (list, tuple)):
        return [str(part) for part in args]
    if isinstance(args, str):
        return [args]
    return []


def _is_transient(stderr: str | None, stdout: str | None) -> bool:
    return is_transient_github_failure_text(stderr, stdout)


def _is_retryable_failure(error: GitHubError) -> bool:
    """Only transient transport/server failures are worth another read attempt."""
    if error.reason_code not in {"GITHUB_TRANSIENT_ERROR", "GITHUB_NETWORK_FAILED"}:
        return False
    if _is_stack_capability_error(str(error)):
        return False
    return error.diagnostics.get("stderr_category") not in _NON_RETRYABLE_CATEGORIES


def _record_retry(attempt: int, error: GitHubError) -> None:
    from gh_address_cr.otel_tracing import add_current_span_event

    add_current_span_event(
        "gh_address_cr.github.retry",
        {
            "gh_address_cr.github.retry.attempt": attempt + 1,
            "gh_address_cr.github.retry.reason_code": error.reason_code,
        },
    )
