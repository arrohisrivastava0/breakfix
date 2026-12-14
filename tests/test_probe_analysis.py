from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from breakfix.ingest.github_sample import make_cache_key
from breakfix.ingest.probe_analysis import analyze_probe_cache, main


def _write_envelope(
    directory: Path,
    endpoint: str,
    params: dict[str, Any],
    body: Any,
    *,
    status: int = 200,
    headers: dict[str, str] | None = None,
) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{make_cache_key(endpoint, params)}.json"
    envelope = {
        "url": f"https://api.github.com{endpoint}",
        "endpoint": endpoint,
        "params": params,
        "status": status,
        "retrieved_at": "2026-12-14T12:00:00+00:00",
        "headers": headers or {},
        "body": body,
    }
    path.write_text(json.dumps(envelope, indent=2), encoding="utf-8")
    return path


def _build_synthetic_probe(tmp_path: Path) -> tuple[Path, Path, Path]:
    cache_dir = tmp_path / "raw" / "cache"
    errors_dir = tmp_path / "raw" / "errors"
    manifest_path = tmp_path / "raw" / "manifest.json"

    issues = [
        {
            "number": 100,
            "body": "SYNTHETIC_ISSUE_BODY_SECRET_100",
            "state_reason": "duplicate",
            "closed_at": "2026-12-01T10:00:00Z",
            "labels": [{"name": "Duplicate"}],
        },
        {
            "number": 101,
            "body": "SYNTHETIC_ISSUE_BODY_SECRET_101",
            "state_reason": None,
            "closed_at": "2026-12-02T10:00:00Z",
            "labels": [{"name": "Bug"}],
        },
        {
            "number": 102,
            "body": "SYNTHETIC_ISSUE_BODY_SECRET_102",
            "closed_at": "2026-12-03T10:00:00Z",
            "labels": [],
        },
    ]
    _write_envelope(
        cache_dir,
        "/repos/pandas-dev/pandas/issues",
        {"page": 1, "per_page": 100, "state": "closed"},
        issues,
        headers={
            "link": (
                '<https://api.github.com/repos/pandas-dev/pandas/issues'
                '?state=closed&per_page=100&page=2>; rel="next"'
            )
        },
    )

    _write_envelope(
        cache_dir,
        "/repos/pandas-dev/pandas/issues/100/comments",
        {"page": 1, "per_page": 100},
        [
            {
                "id": 1,
                "user": {"login": "alice"},
                "created_at": "2026-12-01T09:55:00Z",
                "body": "SYNTHETIC_COMMENT_BODY_SECRET Duplicate of #50 and duplicate of #50",
            },
            {
                "id": 2,
                "user": {"login": "bob"},
                "created_at": "2026-12-01T10:05:00Z",
                "body": "closing in favor of #51 https://github.com/pandas-dev/pandas/issues/52",
            },
        ],
    )
    _write_envelope(
        cache_dir,
        "/repos/pandas-dev/pandas/issues/101/comments",
        {"page": 1, "per_page": 100},
        [
            {
                "id": 3,
                "user": {"login": "carol"},
                "created_at": "2026-12-02T09:00:00Z",
                "body": "dupe of #60 same as #61",
            }
        ],
        headers={
            "link": (
                '<https://api.github.com/repos/pandas-dev/pandas/issues/101/comments'
                '?per_page=100&page=2>; rel="next"'
            )
        },
    )

    _write_envelope(
        cache_dir,
        "/repos/pandas-dev/pandas/issues/100/timeline",
        {"page": 1, "per_page": 100},
        [
            {"event": "marked_as_duplicate", "actor": {"login": "alice"}, "id": 10},
            {"event": "closed", "actor": {"login": "alice"}, "created_at": "2026-12-01T10:00:00Z"},
            {
                "event": "cross-referenced",
                "source": {
                    "issue": {
                        "number": 200,
                        "pull_request": {"url": "https://api.github.com/pr/200"},
                    }
                },
            },
        ],
    )
    _write_envelope(
        cache_dir,
        "/repos/pandas-dev/pandas/issues/101/timeline",
        {"page": 1, "per_page": 100},
        [
            {"event": "unmarked_as_duplicate"},
            {"event": "connected", "pull_request": {"url": "https://api.github.com/pr/201"}},
            {"event": "referenced", "commit_id": "abc123"},
            {"event": "closed", "actor": {"login": "dave"}, "created_at": "2026-12-02T10:00:00Z"},
        ],
    )

    _write_envelope(
        errors_dir,
        "/repos/pandas-dev/pandas/issues/102/timeline",
        {"page": 1, "per_page": 100},
        {"message": "Not Found"},
        status=404,
    )

    manifest_path.write_text(
        json.dumps({"issue_numbers": [100, 101, 102], "errors": []}),
        encoding="utf-8",
    )
    return cache_dir, errors_dir, manifest_path


def test_probe_analysis_signals_patterns_and_quality(tmp_path: Path) -> None:
    cache_dir, errors_dir, manifest_path = _build_synthetic_probe(tmp_path)
    report = analyze_probe_cache(cache_dir, manifest_path, errors_dir=errors_dir)

    assert report["state_reason_distribution"] == {
        "<missing>": 1,
        "<null>": 1,
        "duplicate": 1,
    }
    assert len(report["four_signal_overlap_table"]) == 16
    assert sum(row["issue_count"] for row in report["four_signal_overlap_table"]) == 3

    # Family counts (comment #1 has duplicate of #50 twice -> counted once)
    assert report["comment_patterns"]["total_matching_comments"] == 3
    assert report["comment_patterns"]["total_matching_issues"] == 2
    by_family = report["comment_patterns"]["by_family"]
    assert by_family["duplicate_of_hash"] == {"comment_count": 1, "issue_count": 1}
    assert by_family["dup_or_dupe_of_hash"] == {"comment_count": 1, "issue_count": 1}
    assert by_family["closing_in_favor_of_hash"] == {"comment_count": 1, "issue_count": 1}
    assert by_family["same_as_hash"] == {"comment_count": 1, "issue_count": 1}
    assert by_family["pandas_issue_url"] == {"comment_count": 1, "issue_count": 1}

    # Author/timestamp comparison
    comp = report["comment_closure_comparisons"]
    assert comp["author_matches_count"] == 1
    assert comp["precedes_closure_count"] == 2

    # Candidate pairs & unverified marker
    pairs = {(p["query_issue"], p["target_number"]): p for p in report["candidate_pairs"]}
    assert pairs[(100, 50)]["target_lower_than_query"] is True
    assert pairs[(100, 200)]["target_lower_than_query"] is False
    assert all(p["relationship_status"] == "unverified" for p in report["candidate_pairs"])

    # Event field names only
    assert "actor" in report["event_field_names"]["marked_as_duplicate"]
    assert "source" in report["event_field_names"]["cross_referenced"]

    # Data quality checks
    dq = report["data_quality"]
    assert len(dq["failed_404_410_envelopes"]) == 1
    assert len(dq["issues_early_stop_next_links"]) == 1
    assert len(dq["unexpected_missing_next_pages"]) == 1
    assert dq["manifest_vs_cached_issues"]["missing_timeline_issues"] == [102]


def test_probe_analysis_never_leaks_raw_text(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cache_dir, errors_dir, manifest_path = _build_synthetic_probe(tmp_path)
    output_path = tmp_path / "probe_report.json"

    rc = main(
        [
            "--cache-dir",
            str(cache_dir),
            "--manifest-path",
            str(manifest_path),
            "--errors-dir",
            str(errors_dir),
            "--output-path",
            str(output_path),
        ]
    )
    assert rc == 0
    stdout = capsys.readouterr().out
    report_text = output_path.read_text(encoding="utf-8")

    for secret in ("SYNTHETIC_ISSUE_BODY_SECRET_100", "SYNTHETIC_COMMENT_BODY_SECRET"):
        assert secret not in stdout
        assert secret not in report_text


def test_probe_analysis_supports_repositories_id_url_and_flags_self_references(
    tmp_path: Path,
) -> None:
    cache_dir = tmp_path / "raw" / "cache"
    manifest_path = tmp_path / "raw" / "manifest.json"

    # Page 1 under /repos/..., pointing to /repositories/999999/issues?page=2
    _write_envelope(
        cache_dir,
        "/repos/pandas-dev/pandas/issues",
        {"page": 1, "per_page": 100, "state": "closed"},
        [{"number": 200, "state_reason": "completed", "labels": []}],
        headers={
            "link": (
                '<https://api.github.com/repositories/999999/issues'
                '?state=closed&per_page=100&page=2>; rel="next"'
            )
        },
    )
    # Page 2 under /repositories/999999/issues, with an early-stop next link to page 3
    _write_envelope(
        cache_dir,
        "/repositories/999999/issues",
        {"page": "2", "per_page": "100", "state": "closed"},
        [{"number": 201, "state_reason": "not_planned", "labels": []}],
        headers={
            "link": (
                '<https://api.github.com/repositories/999999/issues'
                '?state=closed&per_page=100&page=3>; rel="next"'
            )
        },
    )
    # Self-reference comment on issue 201 + valid reference to 150
    _write_envelope(
        cache_dir,
        "/repos/pandas-dev/pandas/issues/201/comments",
        {"page": 1, "per_page": 100},
        [
            {
                "id": 1,
                "user": {"login": "alice"},
                "created_at": "2026-12-01T10:00:00Z",
                "body": "https://github.com/pandas-dev/pandas/issues/201 Duplicate of #150",
            }
        ],
    )
    _write_envelope(
        cache_dir,
        "/repos/pandas-dev/pandas/issues/200/timeline",
        {"page": 1, "per_page": 100},
        [],
    )
    _write_envelope(
        cache_dir,
        "/repos/pandas-dev/pandas/issues/201/timeline",
        {"page": 1, "per_page": 100},
        [],
    )

    manifest_path.write_text(
        json.dumps({"issue_numbers": [200, 201], "errors": []}),
        encoding="utf-8",
    )
    report = analyze_probe_cache(cache_dir, manifest_path)

    dq = report["data_quality"]
    assert dq["unexpected_missing_next_pages"] == []
    assert len(dq["issues_early_stop_next_links"]) == 1
    assert dq["manifest_vs_cached_issues"]["in_manifest_missing_from_cache"] == []
    assert report["state_reason_distribution"] == {"completed": 1, "not_planned": 1}

    assert report["candidate_pairs"] == [
        {
            "query_issue": 201,
            "target_number": 150,
            "signal_types": ["comment:duplicate_of_hash"],
            "target_lower_than_query": True,
            "relationship_status": "unverified",
        }
    ]
    assert report["self_references"] == [
        {
            "query_issue": 201,
            "target_number": 201,
            "signal_types": ["comment:pandas_issue_url"],
            "relationship_status": "unverified",
        }
    ]
