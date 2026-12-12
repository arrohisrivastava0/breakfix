"""Stage 0 Phase 1 probe: fetch a small sample of closed pandas issues via GitHub REST API.

Note: This is a data-shape probe, not an unbiased evaluation sample.
No /pulls endpoint is called, and cross-referenced timeline events are stored verbatim
without assuming they represent fixing PRs.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import tempfile
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import parse_qs, urlparse

DEFAULT_BASE_URL = "https://api.github.com"
DEFAULT_API_VERSION = "2022-11-28"
DEFAULT_OWNER = "pandas-dev"
DEFAULT_REPO = "pandas"
DEFAULT_MAX_ISSUES = 200
DEFAULT_MAX_RETRIES = 3
DEFAULT_SECONDARY_WAIT_SECONDS = 60.0

KEPT_HEADERS = (
    "link",
    "etag",
    "x-ratelimit-remaining",
    "x-ratelimit-reset",
    "retry-after",
)

_LINK_NEXT_RE = re.compile(r'<([^>]+)>;\s*rel="next"')

logger = logging.getLogger(__name__)


class ResponseLike(Protocol):
    status_code: int
    headers: Mapping[str, str]
    text: str
    url: str

    def json(self) -> Any: ...


class SessionLike(Protocol):
    def get(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 30.0,
    ) -> ResponseLike: ...


class GitHubAPIError(RuntimeError):
    """Raised on non-retryable GitHub API failures or exhausted retries."""


class ResourceNotFoundError(GitHubAPIError):
    """Raised or recorded for HTTP 404/410 responses without caching as success."""

    def __init__(self, status: int, endpoint: str, params: dict[str, Any], message: str) -> None:
        super().__init__(message)
        self.status = status
        self.endpoint = endpoint
        self.params = params


def redact_token(text: str, token: str | None) -> str:
    """Remove any occurrence of the secret token from a string."""
    if not token:
        return text
    return text.replace(token, "[REDACTED]")


def make_cache_key(endpoint: str, params: Mapping[str, Any] | None = None) -> str:
    """Return SHA-256 hex digest of canonical (endpoint, sorted params)."""
    normalized_params = sorted(
        (str(k), str(v)) for k, v in (params or {}).items() if v is not None
    )
    payload = json.dumps(
        {"endpoint": endpoint, "params": normalized_params},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def parse_next_link(link_header: str | None) -> str | None:
    """Extract the `rel=\"next\"` URL from a GitHub Link header, if present."""
    if not link_header:
        return None
    match = _LINK_NEXT_RE.search(link_header)
    return match.group(1) if match else None


def _atomic_write_json(path: Path, data: Any) -> None:
    """Atomically write JSON to path using a temporary file and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def _redact_value(value: Any, token: str | None) -> Any:
    """Recursively redact any occurrence of token from JSON-like values."""
    if not token:
        return value
    if isinstance(value, str):
        return redact_token(value, token)
    if isinstance(value, list):
        return [_redact_value(item, token) for item in value]
    if isinstance(value, dict):
        return {k: _redact_value(v, token) for k, v in value.items()}
    return value


def _extract_safe_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Keep only allowed metadata headers; never store Authorization."""
    lower = {k.lower(): v for k, v in headers.items()}
    return {name: lower[name] for name in KEPT_HEADERS if name in lower}


def _rate_limit_wait_seconds(
    response: ResponseLike,
    now_epoch: float,
    attempt: int,
) -> float | None:
    """Return seconds to sleep if response signals a primary/secondary rate limit, else None.

    Raises GitHubAPIError when X-RateLimit-Remaining is 0 and X-RateLimit-Reset
    is missing or invalid.
    """
    if response.status_code not in (403, 429):
        return None

    lower_headers = {k.lower(): v for k, v in response.headers.items()}
    retry_after_wait: float | None = None
    retry_after_raw = lower_headers.get("retry-after")
    if retry_after_raw is not None:
        try:
            retry_after_wait = max(0.0, float(retry_after_raw))
        except ValueError:
            retry_after_wait = None

    remaining = lower_headers.get("x-ratelimit-remaining")
    if remaining == "0":
        reset_raw = lower_headers.get("x-ratelimit-reset")
        if reset_raw is None:
            raise GitHubAPIError(
                "Primary rate limit exhausted (X-RateLimit-Remaining: 0) "
                "with missing X-RateLimit-Reset header"
            )
        try:
            reset_epoch = float(reset_raw)
        except ValueError:
            raise GitHubAPIError(
                "Primary rate limit exhausted (X-RateLimit-Remaining: 0) "
                "with invalid X-RateLimit-Reset header"
            ) from None
        primary_wait = max(1.0, reset_epoch - now_epoch + 1.0)
        if retry_after_wait is not None:
            return max(retry_after_wait, primary_wait)
        return primary_wait

    if retry_after_wait is not None:
        return retry_after_wait

    if "secondary rate limit" in (response.text or "").lower():
        return DEFAULT_SECONDARY_WAIT_SECONDS * (2**attempt)

    return None


def _build_default_session() -> SessionLike:
    """Lazily import requests and return a Session."""
    import requests

    return requests.Session()


class GitHubClient:
    """Minimal caching GitHub REST client with rate-limit backoff and token redaction."""

    def __init__(
        self,
        cache_dir: Path,
        token: str | None = None,
        *,
        errors_dir: Path | None = None,
        session: SessionLike | None = None,
        base_url: str = DEFAULT_BASE_URL,
        api_version: str = DEFAULT_API_VERSION,
        refresh: bool = False,
        max_retries: int = DEFAULT_MAX_RETRIES,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.cache_dir = cache_dir
        self.errors_dir = errors_dir if errors_dir is not None else cache_dir.parent / "errors"
        self._token = token
        self._session = session or _build_default_session()
        self.base_url = base_url.rstrip("/")
        self.api_version = api_version
        self.refresh = refresh
        self.max_retries = max_retries
        self._sleep = sleep
        self._clock = clock
        self.errors: list[dict[str, Any]] = []
        self.network_calls = 0
        self.cache_hits = 0

    def _request_headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": self.api_version,
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def _cache_path(self, endpoint: str, params: dict[str, Any]) -> Path:
        return self.cache_dir / f"{make_cache_key(endpoint, params)}.json"

    def _error_path(self, endpoint: str, params: dict[str, Any]) -> Path:
        return self.errors_dir / f"{make_cache_key(endpoint, params)}.json"

    def _save_error_envelope(
        self,
        endpoint: str,
        params: dict[str, Any],
        response: ResponseLike,
        fallback_url: str,
    ) -> Path:
        """Atomically preserve failed response body and safe headers outside success cache."""
        raw_text = redact_token(response.text or "", self._token)
        parsed_body: Any = None
        if response.text:
            try:
                parsed_body = _redact_value(response.json(), self._token)
            except Exception:
                parsed_body = None
        safe_url = redact_token(response.url or fallback_url, self._token)
        envelope = {
            "url": safe_url,
            "endpoint": endpoint,
            "params": params,
            "status": response.status_code,
            "retrieved_at": datetime.now(UTC).isoformat(),
            "headers": _extract_safe_headers(response.headers),
            "body": parsed_body,
            "body_text": raw_text,
        }
        error_path = self._error_path(endpoint, params)
        _atomic_write_json(error_path, envelope)
        return error_path

    def get_json(
        self,
        endpoint: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Fetch an endpoint with persistent atomic caching (never expires unless refresh=True).

        Returns the cached/saved envelope dict on HTTP 200.
        Records HTTP 404/410 in `self.errors` and returns None without caching as success.
        """
        clean_params = {k: v for k, v in (params or {}).items() if v is not None}
        cache_path = self._cache_path(endpoint, clean_params)

        if not self.refresh and cache_path.exists():
            self.cache_hits += 1
            with cache_path.open("r", encoding="utf-8") as fh:
                return json.load(fh)

        url = f"{self.base_url}{endpoint}"
        headers = self._request_headers()

        for attempt in range(self.max_retries + 1):
            self.network_calls += 1
            try:
                response = self._session.get(
                    url,
                    params=clean_params,
                    headers=headers,
                    timeout=30.0,
                )
            except Exception as exc:
                safe_msg = redact_token(str(exc), self._token)
                raise GitHubAPIError(f"Request failed for {endpoint}: {safe_msg}") from None

            if response.status_code in (404, 410):
                error_path = self._save_error_envelope(endpoint, clean_params, response, url)
                record = {
                    "endpoint": endpoint,
                    "params": clean_params,
                    "status": response.status_code,
                    "retrieved_at": datetime.now(UTC).isoformat(),
                    "error": "gone_or_not_found",
                    "error_file": str(error_path),
                }
                self.errors.append(record)
                logger.warning(
                    "GitHub %s for %s (%s); preserved in errors dir, not cached as success",
                    response.status_code,
                    endpoint,
                    redact_token(str(clean_params), self._token),
                )
                return None

            try:
                wait_seconds = _rate_limit_wait_seconds(response, self._clock(), attempt)
            except GitHubAPIError as exc:
                self._save_error_envelope(endpoint, clean_params, response, url)
                raise GitHubAPIError(redact_token(str(exc), self._token)) from None
            if wait_seconds is not None:
                if attempt >= self.max_retries:
                    self._save_error_envelope(endpoint, clean_params, response, url)
                    msg = redact_token(
                        f"Rate limit persisted after {self.max_retries} retries for {endpoint} "
                        f"(status {response.status_code})",
                        self._token,
                    )
                    raise GitHubAPIError(msg)
                logger.warning(
                    "Rate limit on %s (status %s); sleeping %.1fs (attempt %d/%d)",
                    endpoint,
                    response.status_code,
                    wait_seconds,
                    attempt + 1,
                    self.max_retries,
                )
                self._sleep(wait_seconds)
                continue

            if response.status_code >= 400:
                self._save_error_envelope(endpoint, clean_params, response, url)
                safe_body = redact_token((response.text or "")[:300], self._token)
                msg = redact_token(
                    f"GitHub API error {response.status_code} for {endpoint}: {safe_body}",
                    self._token,
                )
                raise GitHubAPIError(msg)

            safe_url = redact_token(response.url or url, self._token)
            envelope = {
                "url": safe_url,
                "params": clean_params,
                "status": response.status_code,
                "retrieved_at": datetime.now(UTC).isoformat(),
                "headers": _extract_safe_headers(response.headers),
                "body": response.json(),
            }
            _atomic_write_json(cache_path, envelope)
            return envelope

        raise GitHubAPIError(f"Exhausted retries for {endpoint}")

    def get_paginated(
        self,
        endpoint: str,
        params: dict[str, Any] | None = None,
        *,
        stop_check: Callable[[list[Any]], bool] | None = None,
    ) -> list[Any]:
        """Follow Link rel='next' pagination across cached JSON envelopes."""
        items: list[Any] = []
        current_endpoint = endpoint
        current_params = dict(params or {})

        while True:
            envelope = self.get_json(current_endpoint, current_params)
            if envelope is None:
                break

            body = envelope.get("body", [])
            if isinstance(body, list):
                items.extend(body)
            else:
                items.append(body)

            if stop_check is not None and stop_check(items):
                break

            next_url = parse_next_link(envelope.get("headers", {}).get("link"))
            if not next_url:
                break

            parsed = urlparse(next_url)
            current_endpoint = parsed.path
            current_params = {k: v[0] for k, v in parse_qs(parsed.query).items()}

        return items


def extract_linked_pr_numbers(
    timeline_events: list[Any],
    owner: str,
    repo: str,
) -> list[int]:
    """Extract deduplicated same-repo PR numbers from cross-referenced timeline events.

    Note: Discovery does NOT imply the PR fixes the issue; raw PR details are stored only.
    """
    target_prefix = f"/{owner}/{repo}/pull/".lower()
    target_api_prefix = f"/repos/{owner}/{repo}/issues/".lower()
    pr_numbers: list[int] = []
    seen: set[int] = set()

    for event in timeline_events:
        if not isinstance(event, dict) or event.get("event") != "cross-referenced":
            continue
        source = event.get("source")
        if not isinstance(source, dict):
            continue
        issue = source.get("issue")
        if not isinstance(issue, dict) or "pull_request" not in issue:
            continue

        number = issue.get("number")
        if not isinstance(number, int) or number in seen:
            continue

        html_url = str(issue.get("html_url") or "")
        api_url = str(issue.get("url") or "")
        html_path = urlparse(html_url).path.lower()
        api_path = urlparse(api_url).path.lower()
        if html_path.startswith(target_prefix) or api_path.startswith(target_api_prefix):
            seen.add(number)
            pr_numbers.append(number)

    return pr_numbers


def estimate_call_budget(max_issues: int) -> dict[str, str]:
    """Return a rough call-budget breakdown for the Phase 1 probe."""
    low_issues = max(1, (max_issues + 49) // 50)
    high_issues = max(1, (max_issues + 24) // 25)
    low_prs = max_issues // 2
    high_prs = int(max_issues * 1.5)
    total_low = 2 + low_issues + (2 * max_issues) + low_prs
    total_high = 5 + high_issues + (3 * max_issues) + high_prs
    return {
        "labels": "2-5",
        "closed_issues_pages": f"{low_issues}-{high_issues}",
        "comments": f"{max_issues}-{int(max_issues * 1.5)}",
        "timeline": f"{max_issues}-{int(max_issues * 1.5)}",
        "linked_prs": f"{low_prs}-{high_prs}",
        "total_estimate": f"{total_low}-{total_high}",
    }


def fetch_probe_sample(
    client: GitHubClient,
    *,
    owner: str = DEFAULT_OWNER,
    repo: str = DEFAULT_REPO,
    max_issues: int = DEFAULT_MAX_ISSUES,
    since: str | None = None,
) -> dict[str, Any]:
    """Fetch labels, closed issues (PRs filtered out), comments, and timeline events."""
    labels = client.get_paginated(
        f"/repos/{owner}/{repo}/labels",
        {"per_page": 100, "page": 1},
    )

    issue_params: dict[str, Any] = {
        "state": "closed",
        "sort": "updated",
        "direction": "desc",
        "per_page": 100,
        "page": 1,
    }
    if since:
        issue_params["since"] = since

    sampled_issues: list[dict[str, Any]] = []

    def _collect_and_check(raw_items: list[Any]) -> bool:
        seen = {item["number"] for item in sampled_issues}
        for item in raw_items:
            if isinstance(item, dict) and "pull_request" not in item:
                if item["number"] not in seen:
                    sampled_issues.append(item)
                    seen.add(item["number"])
                    if len(sampled_issues) >= max_issues:
                        return True
        return False

    client.get_paginated(
        f"/repos/{owner}/{repo}/issues",
        issue_params,
        stop_check=_collect_and_check,
    )

    issue_numbers: list[int] = []
    comments_count = 0
    timeline_count = 0
    linked_pr_numbers: list[int] = []
    seen_prs: set[int] = set()

    for issue in sampled_issues[:max_issues]:
        num = int(issue["number"])
        issue_numbers.append(num)
        if issue.get("comments") != 0:
            comments = client.get_paginated(
                f"/repos/{owner}/{repo}/issues/{num}/comments",
                {"per_page": 100, "page": 1},
            )
            comments_count += len(comments)
        timeline = client.get_paginated(
            f"/repos/{owner}/{repo}/issues/{num}/timeline",
            {"per_page": 100, "page": 1},
        )
        timeline_count += len(timeline)
        for pr_num in extract_linked_pr_numbers(timeline, owner, repo):
            if pr_num not in seen_prs:
                seen_prs.add(pr_num)
                linked_pr_numbers.append(pr_num)

    for pr_num in linked_pr_numbers:
        client.get_json(f"/repos/{owner}/{repo}/pulls/{pr_num}")

    retrieved_at = datetime.now(UTC).isoformat()
    params = {
        "owner": owner,
        "repo": repo,
        "state": "closed",
        "sort": "updated",
        "direction": "desc",
        "since": since,
        "max_issues": max_issues,
    }
    return {
        "phase": "probe",
        "not_for_eval": True,
        "api_version": client.api_version,
        "retrieved_at": retrieved_at,
        "params": params,
        "counts": {
            "labels": len(labels),
            "issues": len(issue_numbers),
            "comments": comments_count,
            "timeline_events": timeline_count,
            "linked_prs": len(linked_pr_numbers),
            "network_calls": client.network_calls,
            "cache_hits": client.cache_hits,
            "errors": len(client.errors),
        },
        "issue_numbers": issue_numbers,
        "linked_pr_numbers": linked_pr_numbers,
        "errors": list(client.errors),
    }


def _positive_int(value: str) -> int:
    """Parse a positive integer CLI argument."""
    try:
        parsed = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a positive integer") from None
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Stage 0 Phase 1 probe: fetch closed GitHub issues with atomic caching.",
    )
    parser.add_argument("--owner", default=DEFAULT_OWNER)
    parser.add_argument("--repo", default=DEFAULT_REPO)
    parser.add_argument("--max-issues", type=_positive_int, default=DEFAULT_MAX_ISSUES)
    parser.add_argument(
        "--since",
        default=None,
        help="ISO-8601 timestamp; filters on updated_at (not created_at).",
    )
    parser.add_argument("--dry-run", action="store_true", help="Print call budget and exit.")
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="Bypass existing cache entries (cache never expires by default).",
    )
    parser.add_argument("--cache-dir", type=Path, default=Path("data/raw/cache"))
    parser.add_argument("--manifest-path", type=Path, default=Path("data/raw/manifest.json"))
    parser.add_argument(
        "--probe-manifest-path",
        type=Path,
        default=Path("data/probe_manifest.json"),
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.dry_run:
        budget = estimate_call_budget(args.max_issues)
        print(
            json.dumps(
                {
                    "dry_run": True,
                    "owner": args.owner,
                    "repo": args.repo,
                    "max_issues": args.max_issues,
                    "since": args.since,
                    "refresh": args.refresh,
                    "estimated_calls": budget,
                },
                indent=2,
            )
        )
        return 0

    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        raise SystemExit("GITHUB_TOKEN environment variable is required (or pass --dry-run).")

    client = GitHubClient(cache_dir=args.cache_dir, token=token, refresh=args.refresh)
    manifest = fetch_probe_sample(
        client,
        owner=args.owner,
        repo=args.repo,
        max_issues=args.max_issues,
        since=args.since,
    )
    _atomic_write_json(args.manifest_path, manifest)

    probe_summary = {
        "phase": "probe",
        "not_for_eval": True,
        "api_version": manifest["api_version"],
        "retrieved_at": manifest["retrieved_at"],
        "params": manifest["params"],
        "issue_numbers": manifest["issue_numbers"],
    }
    _atomic_write_json(args.probe_manifest_path, probe_summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
