from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from breakfix.ingest import github_sample
from breakfix.ingest.github_sample import (
    DEFAULT_SECONDARY_WAIT_SECONDS,
    GitHubAPIError,
    GitHubClient,
    extract_linked_pr_numbers,
    fetch_probe_sample,
    main,
    make_cache_key,
)

FAKE_TOKEN = "ghp_FAKE_TEST_TOKEN"


@dataclass
class FakeResponse:
    status_code: int
    body: Any = None
    headers: dict[str, str] = field(default_factory=dict)
    text: str = ""
    url: str = "https://api.github.com/repos/pandas-dev/pandas/issues"

    def json(self) -> Any:
        return self.body


class FakeSession:
    def __init__(self, responses: list[FakeResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def get(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 30.0,
    ) -> FakeResponse:
        self.calls.append(
            {"url": url, "params": dict(params or {}), "headers": dict(headers or {})}
        )
        if not self._responses:
            raise AssertionError(f"Unexpected extra call to {url}")
        return self._responses.pop(0)


def test_cache_key_changes_with_params() -> None:
    k1 = make_cache_key("/repos/pandas-dev/pandas/issues", {"page": 1, "state": "closed"})
    k2 = make_cache_key("/repos/pandas-dev/pandas/issues", {"state": "closed", "page": 1})
    k3 = make_cache_key("/repos/pandas-dev/pandas/issues", {"page": 2, "state": "closed"})
    assert k1 == k2
    assert k1 != k3


def test_cache_hit_avoids_refetch_and_refresh_bypasses(tmp_path: Path) -> None:
    session = FakeSession(
        [
            FakeResponse(200, body=[{"id": 1}]),
            FakeResponse(200, body=[{"id": 2}]),
        ]
    )
    client = GitHubClient(cache_dir=tmp_path, token=FAKE_TOKEN, session=session)
    first = client.get_json("/repos/pandas-dev/pandas/labels", {"per_page": 100})
    second = client.get_json("/repos/pandas-dev/pandas/labels", {"per_page": 100})
    assert first == second
    assert len(session.calls) == 1
    assert client.cache_hits == 1

    refresher = GitHubClient(cache_dir=tmp_path, token=FAKE_TOKEN, session=session, refresh=True)
    third = refresher.get_json("/repos/pandas-dev/pandas/labels", {"per_page": 100})
    assert third is not None
    assert third["body"] == [{"id": 2}]
    assert len(session.calls) == 2


def test_token_never_appears_in_cache_logs_or_exceptions(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    session = FakeSession(
        [
            FakeResponse(
                200,
                body=[{"id": 1}],
                headers={"Authorization": f"Bearer {FAKE_TOKEN}", "ETag": '"abc"'},
                url=f"https://api.github.com/repos/pandas-dev/pandas/labels?token={FAKE_TOKEN}",
            ),
            FakeResponse(
                403,
                text=f"Forbidden for token {FAKE_TOKEN}",
                headers={"X-RateLimit-Remaining": "4999"},
            ),
        ]
    )
    client = GitHubClient(cache_dir=tmp_path, token=FAKE_TOKEN, session=session)
    client.get_json("/repos/pandas-dev/pandas/labels", {"per_page": 100})

    for cache_file in tmp_path.glob("*.json"):
        assert FAKE_TOKEN not in cache_file.read_text(encoding="utf-8")

    with pytest.raises(GitHubAPIError) as exc_info:
        client.get_json("/repos/pandas-dev/pandas/issues", {"per_page": 100})

    assert FAKE_TOKEN not in str(exc_info.value)
    assert FAKE_TOKEN not in caplog.text


def test_pagination_filters_prs_and_preserves_fields(tmp_path: Path) -> None:
    issue_page_1 = [
        {"number": 10, "pull_request": {"url": "https://api.github.com/pr/10"}},
        {
            "number": 11,
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-02T00:00:00Z",
            "closed_at": "2026-01-03T00:00:00Z",
            "labels": [{"name": "Bug"}],
            "body": "boom",
        },
    ]
    issue_page_2 = [
        {
            "number": 12,
            "created_at": "2026-01-04T00:00:00Z",
            "updated_at": "2026-01-05T00:00:00Z",
            "closed_at": "2026-01-06T00:00:00Z",
            "labels": [{"name": "Regression"}],
            "body": "bang",
        }
    ]
    session = FakeSession(
        [
            FakeResponse(200, body=[{"name": "Bug"}]),  # labels
            FakeResponse(
                200,
                body=issue_page_1,
                headers={
                    "Link": (
                        '<https://api.github.com/repos/pandas-dev/pandas/issues'
                        '?state=closed&per_page=100&page=2>; rel="next"'
                    )
                },
            ),
            FakeResponse(200, body=issue_page_2),
            FakeResponse(200, body=[{"id": 100}]),  # comments #11
            FakeResponse(200, body=[{"event": "closed"}]),  # timeline #11
            FakeResponse(200, body=[]),  # comments #12
            FakeResponse(200, body=[{"event": "marked_as_duplicate"}]),  # timeline #12
        ]
    )
    client = GitHubClient(cache_dir=tmp_path, token=FAKE_TOKEN, session=session)
    manifest = fetch_probe_sample(client, max_issues=2)
    assert manifest["issue_numbers"] == [11, 12]
    assert manifest["counts"]["comments"] == 1
    assert manifest["counts"]["timeline_events"] == 2

    envelopes = [json.loads(p.read_text(encoding="utf-8")) for p in tmp_path.glob("*.json")]
    saved_issue_11 = next(
        item
        for env in envelopes
        if isinstance(env["body"], list)
        for item in env["body"]
        if isinstance(item, dict) and item.get("number") == 11
    )
    assert saved_issue_11["created_at"] == "2026-01-01T00:00:00Z"
    assert saved_issue_11["updated_at"] == "2026-01-02T00:00:00Z"
    assert saved_issue_11["closed_at"] == "2026-01-03T00:00:00Z"
    assert saved_issue_11["labels"] == [{"name": "Bug"}]


def test_backoff_only_on_rate_limit_signals_with_injected_sleep(tmp_path: Path) -> None:
    sleeps: list[float] = []
    session = FakeSession(
        [
            FakeResponse(429, headers={"Retry-After": "3"}, text="slow down"),
            FakeResponse(
                403,
                headers={"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1010"},
                text="API rate limit exceeded",
            ),
            FakeResponse(403, headers={}, text="You have exceeded a secondary rate limit"),
            FakeResponse(200, body=[{"ok": True}]),
        ]
    )
    client = GitHubClient(
        cache_dir=tmp_path,
        token=FAKE_TOKEN,
        session=session,
        max_retries=3,
        sleep=sleeps.append,
        clock=lambda: 1000.0,
    )
    envelope = client.get_json("/repos/pandas-dev/pandas/labels", {"per_page": 100})
    assert envelope is not None
    assert envelope["body"] == [{"ok": True}]
    assert sleeps == [3.0, 11.0, 240.0]


def test_non_rate_limit_403_fails_loudly_without_sleeping(tmp_path: Path) -> None:
    sleeps: list[float] = []
    cache_dir = tmp_path / "cache"
    errors_dir = tmp_path / "errors"
    session = FakeSession(
        [
            FakeResponse(
                403,
                body={"message": f"Bad credentials {FAKE_TOKEN}"},
                headers={
                    "Authorization": f"Bearer {FAKE_TOKEN}",
                    "X-RateLimit-Remaining": "4999",
                },
                text=f'{{"message": "Bad credentials {FAKE_TOKEN}"}}',
            ),
        ]
    )
    client = GitHubClient(
        cache_dir=cache_dir,
        errors_dir=errors_dir,
        token=FAKE_TOKEN,
        session=session,
        sleep=sleeps.append,
    )
    with pytest.raises(GitHubAPIError):
        client.get_json("/repos/pandas-dev/pandas/labels", {"per_page": 100})
    assert sleeps == []
    assert list(cache_dir.glob("*.json")) == []
    error_files = list(errors_dir.glob("*.json"))
    assert len(error_files) == 1
    raw = error_files[0].read_text(encoding="utf-8")
    assert FAKE_TOKEN not in raw
    assert "authorization" not in raw.lower()
    env = json.loads(raw)
    assert env["status"] == 403
    assert env["headers"]["x-ratelimit-remaining"] == "4999"
    assert env["body"]["message"] == "Bad credentials [REDACTED]"


@pytest.mark.parametrize("status_code", [404, 410])
def test_404_and_410_recorded_and_not_cached_as_success(tmp_path: Path, status_code: int) -> None:
    cache_dir = tmp_path / "cache"
    errors_dir = tmp_path / "errors"
    session = FakeSession(
        [
            FakeResponse(
                status_code,
                body={"message": f"Gone {FAKE_TOKEN}"},
                headers={
                    "Authorization": f"Bearer {FAKE_TOKEN}",
                    "ETag": '"err-tag"',
                    "X-RateLimit-Remaining": "4998",
                },
                text=f'{{"message": "Gone {FAKE_TOKEN}"}}',
            )
        ]
    )
    client = GitHubClient(
        cache_dir=cache_dir,
        errors_dir=errors_dir,
        token=FAKE_TOKEN,
        session=session,
    )
    result = client.get_json("/repos/pandas-dev/pandas/issues/999999/timeline")
    assert result is None
    assert list(cache_dir.glob("*.json")) == []
    assert len(client.errors) == 1
    assert client.errors[0]["status"] == status_code
    error_path = Path(client.errors[0]["error_file"])
    assert error_path.exists()
    raw = error_path.read_text(encoding="utf-8")
    assert FAKE_TOKEN not in raw
    assert "authorization" not in raw.lower()
    env = json.loads(raw)
    assert env["status"] == status_code
    assert env["headers"]["etag"] == '"err-tag"'
    assert env["headers"]["x-ratelimit-remaining"] == "4998"
    assert env["body"] == {"message": "Gone [REDACTED]"}
    assert env["body_text"] == '{"message": "Gone [REDACTED]"}'


def test_extract_linked_pr_numbers_deduplicates_and_filters_repo() -> None:
    events = [
        {
            "event": "cross-referenced",
            "source": {
                "issue": {
                    "number": 42,
                    "html_url": "https://github.com/pandas-dev/pandas/pull/42",
                    "pull_request": {"url": "https://api.github.com/repos/pandas-dev/pandas/pulls/42"},
                }
            },
        },
        {
            "event": "cross-referenced",
            "source": {
                "issue": {
                    "number": 42,
                    "html_url": "https://github.com/pandas-dev/pandas/pull/42",
                    "pull_request": {"url": "https://api.github.com/repos/pandas-dev/pandas/pulls/42"},
                }
            },
        },
        {
            "event": "cross-referenced",
            "source": {
                "issue": {
                    "number": 99,
                    "html_url": "https://github.com/other-org/other-repo/pull/99",
                    "pull_request": {"url": "https://api.github.com/repos/other-org/other-repo/pulls/99"},
                }
            },
        },
        {
            "event": "cross-referenced",
            "source": {
                "issue": {
                    "number": 77,
                    "html_url": "https://github.com/pandas-dev/pandas/issues/77",
                }
            },
        },
    ]
    assert extract_linked_pr_numbers(events, "pandas-dev", "pandas") == [42]


def test_fetch_probe_sample_fetches_linked_pr_once(tmp_path: Path) -> None:
    pr_event = {
        "event": "cross-referenced",
        "source": {
            "issue": {
                "number": 500,
                "html_url": "https://github.com/pandas-dev/pandas/pull/500",
                "pull_request": {
                    "url": "https://api.github.com/repos/pandas-dev/pandas/pulls/500"
                },
            }
        },
    }
    session = FakeSession(
        [
            FakeResponse(200, body=[]),  # labels
            FakeResponse(
                200,
                body=[
                    {"number": 1, "comments": 1},
                    {"number": 2, "comments": 1},
                ],
            ),
            FakeResponse(200, body=[{"id": 1}]),  # comments #1
            FakeResponse(200, body=[pr_event]),  # timeline #1
            FakeResponse(200, body=[{"id": 2}]),  # comments #2
            FakeResponse(200, body=[pr_event]),  # timeline #2 (same PR)
            FakeResponse(200, body={"number": 500, "title": "Fix"}),  # pulls/500 once
        ]
    )
    client = GitHubClient(cache_dir=tmp_path, token=FAKE_TOKEN, session=session)
    manifest = fetch_probe_sample(client, max_issues=2)
    assert manifest["linked_pr_numbers"] == [500]
    assert manifest["counts"]["linked_prs"] == 1
    pr_calls = [c for c in session.calls if c["url"].endswith("/pulls/500")]
    assert len(pr_calls) == 1


def test_cross_referenced_event_preserved_verbatim(tmp_path: Path) -> None:
    raw_event = {
        "event": "cross-referenced",
        "created_at": "2026-01-02T00:00:00Z",
        "source": {"issue": {"number": 123, "html_url": "https://github.com/pandas-dev/pandas/issues/123"}},
    }
    session = FakeSession(
        [
            FakeResponse(200, body=[]),  # labels
            FakeResponse(200, body=[{"number": 1, "comments": 0}]),  # issues
            FakeResponse(200, body=[raw_event]),  # timeline
        ]
    )
    client = GitHubClient(cache_dir=tmp_path, token=FAKE_TOKEN, session=session)
    fetch_probe_sample(client, max_issues=1)
    envelopes = [json.loads(p.read_text(encoding="utf-8")) for p in tmp_path.glob("*.json")]
    assert any(env["body"] == [raw_event] for env in envelopes)


def test_early_pagination_stops_before_following_next_link(tmp_path: Path) -> None:
    session = FakeSession(
        [
            FakeResponse(200, body=[]),  # labels
            FakeResponse(
                200,
                body=[{"number": 1, "comments": 0}],
                headers={
                    "Link": (
                        '<https://api.github.com/repos/pandas-dev/pandas/issues'
                        '?state=closed&per_page=100&page=2>; rel="next"'
                    )
                },
            ),
            FakeResponse(200, body=[]),  # timeline #1
        ]
    )
    client = GitHubClient(cache_dir=tmp_path, token=FAKE_TOKEN, session=session)
    manifest = fetch_probe_sample(client, max_issues=1)
    assert manifest["issue_numbers"] == [1]
    assert len(session.calls) == 3


def test_skips_comments_request_when_issue_has_zero_comments(tmp_path: Path) -> None:
    session = FakeSession(
        [
            FakeResponse(200, body=[]),  # labels
            FakeResponse(200, body=[{"number": 1, "comments": 0}]),
            FakeResponse(200, body=[]),  # timeline #1 only
        ]
    )
    client = GitHubClient(cache_dir=tmp_path, token=FAKE_TOKEN, session=session)
    manifest = fetch_probe_sample(client, max_issues=1)
    assert manifest["counts"]["comments"] == 0
    assert not any("/comments" in c["url"] for c in session.calls)


@pytest.mark.parametrize("reset_headers", [{}, {"X-RateLimit-Reset": "not-a-number"}])
def test_rate_limit_remaining_zero_missing_or_invalid_reset(
    tmp_path: Path,
    reset_headers: dict[str, str],
) -> None:
    sleeps: list[float] = []
    cache_dir = tmp_path / "cache"
    errors_dir = tmp_path / "errors"
    headers = {"X-RateLimit-Remaining": "0", **reset_headers}
    session = FakeSession([FakeResponse(403, headers=headers, text="rate limit")])
    client = GitHubClient(
        cache_dir=cache_dir,
        errors_dir=errors_dir,
        token=FAKE_TOKEN,
        session=session,
        sleep=sleeps.append,
    )
    with pytest.raises(GitHubAPIError, match="X-RateLimit-Reset"):
        client.get_json("/repos/pandas-dev/pandas/labels")
    assert sleeps == []
    assert list(cache_dir.glob("*.json")) == []
    assert len(list(errors_dir.glob("*.json"))) == 1


@pytest.mark.parametrize(
    ("retry_after", "reset_epoch", "expected_sleep"),
    [
        ("0", "1010", 11.0),
        ("5", "1010", 11.0),
        ("30", "1010", 30.0),
    ],
)
def test_primary_reset_and_retry_after_uses_longer_wait(
    tmp_path: Path,
    retry_after: str,
    reset_epoch: str,
    expected_sleep: float,
) -> None:
    sleeps: list[float] = []
    session = FakeSession(
        [
            FakeResponse(
                403,
                headers={
                    "Retry-After": retry_after,
                    "X-RateLimit-Remaining": "0",
                    "X-RateLimit-Reset": reset_epoch,
                },
                text="API rate limit exceeded",
            ),
            FakeResponse(200, body=[{"ok": True}]),
        ]
    )
    client = GitHubClient(
        cache_dir=tmp_path,
        token=FAKE_TOKEN,
        session=session,
        sleep=sleeps.append,
        clock=lambda: 1000.0,
    )
    result = client.get_json("/repos/pandas-dev/pandas/labels")
    assert result is not None
    assert sleeps == [expected_sleep]


def test_secondary_rate_limit_preserves_60s_exponential_backoff(tmp_path: Path) -> None:
    sleeps: list[float] = []
    session = FakeSession(
        [
            FakeResponse(
                403,
                headers={"X-RateLimit-Remaining": "4999"},
                text="secondary rate limit",
            ),
            FakeResponse(
                403,
                headers={"X-RateLimit-Remaining": "4999"},
                text="secondary rate limit",
            ),
            FakeResponse(200, body=[{"ok": True}]),
        ]
    )
    client = GitHubClient(
        cache_dir=tmp_path,
        token=FAKE_TOKEN,
        session=session,
        max_retries=3,
        sleep=sleeps.append,
    )
    result = client.get_json("/repos/pandas-dev/pandas/labels")
    assert result is not None
    assert sleeps == [DEFAULT_SECONDARY_WAIT_SECONDS, DEFAULT_SECONDARY_WAIT_SECONDS * 2]


def test_rate_limit_retry_exhaustion_raises(tmp_path: Path) -> None:
    sleeps: list[float] = []
    cache_dir = tmp_path / "cache"
    errors_dir = tmp_path / "errors"
    session = FakeSession(
        [
            FakeResponse(429, headers={"Retry-After": "1"}, text="slow down"),
            FakeResponse(429, headers={"Retry-After": "2"}, text="slow down"),
            FakeResponse(429, headers={"Retry-After": "4"}, text="slow down"),
        ]
    )
    client = GitHubClient(
        cache_dir=cache_dir,
        errors_dir=errors_dir,
        token=FAKE_TOKEN,
        session=session,
        max_retries=2,
        sleep=sleeps.append,
    )
    with pytest.raises(GitHubAPIError, match="Rate limit persisted"):
        client.get_json("/repos/pandas-dev/pandas/labels")
    assert sleeps == [1.0, 2.0]
    assert list(cache_dir.glob("*.json")) == []
    assert len(list(errors_dir.glob("*.json"))) == 1


@pytest.mark.parametrize("bad_value", ["0", "-1", "abc"])
def test_cli_rejects_non_positive_max_issues(
    bad_value: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exc_info:
        main(["--max-issues", bad_value])
    assert exc_info.value.code == 2
    assert "must be a positive integer" in capsys.readouterr().err


def test_cli_dry_run_prints_budget_without_token_or_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    cache_dir = tmp_path / "cache"
    manifest_path = tmp_path / "manifest.json"
    probe_manifest_path = tmp_path / "probe_manifest.json"

    rc = main(
        [
            "--dry-run",
            "--max-issues",
            "20",
            "--cache-dir",
            str(cache_dir),
            "--manifest-path",
            str(manifest_path),
            "--probe-manifest-path",
            str(probe_manifest_path),
        ]
    )
    assert rc == 0
    output = json.loads(capsys.readouterr().out)
    assert output["dry_run"] is True
    assert output["max_issues"] == 20
    assert "estimated_calls" in output
    assert not cache_dir.exists()
    assert not manifest_path.exists()
    assert not probe_manifest_path.exists()


def test_cli_requires_github_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    with pytest.raises(SystemExit, match="GITHUB_TOKEN"):
        main(["--max-issues", "20"])


def test_cli_writes_manifests_using_temp_dirs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", FAKE_TOKEN)
    session = FakeSession(
        [
            FakeResponse(200, body=[]),  # labels
            FakeResponse(200, body=[{"number": 7, "comments": 0, "body": "secret raw text"}]),
            FakeResponse(200, body=[]),  # timeline #7
        ]
    )
    monkeypatch.setattr(github_sample, "_build_default_session", lambda: session)

    cache_dir = tmp_path / "cache"
    manifest_path = tmp_path / "manifest.json"
    probe_manifest_path = tmp_path / "probe_manifest.json"

    rc = main(
        [
            "--max-issues",
            "1",
            "--cache-dir",
            str(cache_dir),
            "--manifest-path",
            str(manifest_path),
            "--probe-manifest-path",
            str(probe_manifest_path),
        ]
    )
    assert rc == 0
    assert manifest_path.exists()
    assert probe_manifest_path.exists()

    full_text = manifest_path.read_text(encoding="utf-8")
    probe_text = probe_manifest_path.read_text(encoding="utf-8")
    assert FAKE_TOKEN not in full_text
    assert FAKE_TOKEN not in probe_text
    assert "secret raw text" not in probe_text

    probe_data = json.loads(probe_text)
    assert probe_data["not_for_eval"] is True
    assert probe_data["issue_numbers"] == [7]
