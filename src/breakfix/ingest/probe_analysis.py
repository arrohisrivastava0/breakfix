"""Read-only Stage 0 analysis of cached GitHub probe responses.

Reads only existing cache and manifest files; makes no network requests or LLM calls,
and never emits raw issue or comment text.
"""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import re
import subprocess
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from breakfix.ingest.github_sample import make_cache_key, parse_next_link

_ISSUE_LIST_RE = re.compile(r"^/(?:repos/[^/]+/[^/]+|repositories/\d+)/issues$")
_COMMENTS_RE = re.compile(r"^/(?:repos/[^/]+/[^/]+|repositories/\d+)/issues/(\d+)/comments$")
_TIMELINE_RE = re.compile(r"^/(?:repos/[^/]+/[^/]+|repositories/\d+)/issues/(\d+)/timeline$")

COMMENT_PATTERN_FAMILIES: dict[str, re.Pattern[str]] = {
    "duplicate_of_hash": re.compile(r"\bduplicate\s+of\s+#(\d+)\b", re.IGNORECASE),
    "dup_or_dupe_of_hash": re.compile(r"\bdup(?:e)?\s+of\s+#(\d+)\b", re.IGNORECASE),
    "closing_in_favor_of_hash": re.compile(
        r"\bclos(?:e[ds]?|ing)\s+in\s+favor\s+of\s+#(\d+)\b", re.IGNORECASE
    ),
    "same_as_hash": re.compile(r"\bsame\s+as\s+#(\d+)\b", re.IGNORECASE),
    "pandas_issue_url": re.compile(
        r"https?://github\.com/pandas-dev/pandas/issues/(\d+)\b", re.IGNORECASE
    ),
}


def _parse_iso_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _get_git_commit() -> str:
    try:
        res = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        )
        return res.stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def _login_of(user_obj: Any) -> str | None:
    if isinstance(user_obj, dict):
        login = user_obj.get("login")
        return str(login) if login is not None else None
    return None


def analyze_probe_cache(
    cache_dir: Path,
    manifest_path: Path,
    *,
    errors_dir: Path | None = None,
) -> dict[str, Any]:
    """Analyze cached GitHub probe responses without network calls or raw text output."""
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest_sha256 = _sha256_file(manifest_path)
    manifest_issue_numbers = [int(n) for n in manifest.get("issue_numbers", [])]
    resolved_errors_dir = errors_dir if errors_dir is not None else cache_dir.parent / "errors"

    cache_files = sorted(cache_dir.glob("*.json"))
    issues_by_num: dict[int, dict[str, Any]] = {}
    comments_by_num: dict[int, list[dict[str, Any]]] = {}
    timeline_by_num: dict[int, list[dict[str, Any]]] = {}

    issues_early_stop_next_links: list[str] = []
    unexpected_missing_next_pages: list[dict[str, str]] = []

    for cache_file in cache_files:
        envelope = json.loads(cache_file.read_text(encoding="utf-8"))
        url_path = urlparse(str(envelope.get("url") or "")).path
        body = envelope.get("body")

        next_url = parse_next_link(envelope.get("headers", {}).get("link"))
        if next_url:
            parsed_next = urlparse(next_url)
            next_params = {k: v[0] for k, v in parse_qs(parsed_next.query).items()}
            expected_next_file = cache_dir / f"{make_cache_key(parsed_next.path, next_params)}.json"
            if not expected_next_file.exists():
                if _ISSUE_LIST_RE.match(url_path):
                    issues_early_stop_next_links.append(cache_file.name)
                else:
                    unexpected_missing_next_pages.append(
                        {"source_cache_file": cache_file.name, "endpoint": parsed_next.path}
                    )

        if _ISSUE_LIST_RE.match(url_path) and isinstance(body, list):
            for item in body:
                if isinstance(item, dict) and "pull_request" not in item and "number" in item:
                    issues_by_num[int(item["number"])] = item
        elif (m := _COMMENTS_RE.match(url_path)) and isinstance(body, list):
            num = int(m.group(1))
            comments_by_num.setdefault(num, []).extend(
                c for c in body if isinstance(c, dict)
            )
        elif (m := _TIMELINE_RE.match(url_path)) and isinstance(body, list):
            num = int(m.group(1))
            timeline_by_num.setdefault(num, []).extend(
                ev for ev in body if isinstance(ev, dict)
            )

    # Focus analysis on manifest issue numbers (preserving order)
    analyzed_numbers = manifest_issue_numbers or sorted(issues_by_num)
    state_reason_counts: Counter[str] = Counter()
    dup_label_counts: Counter[str] = Counter()
    timeline_event_counts: Counter[str] = Counter()
    marked_dup_fields: set[str] = set()
    cross_ref_fields: set[str] = set()
    cross_ref_with_pr = 0
    connected_with_pr = 0
    referenced_with_commit_or_pr = 0

    family_comment_counts: Counter[str] = Counter()
    family_issue_sets: dict[str, set[int]] = {name: set() for name in COMMENT_PATTERN_FAMILIES}
    any_comment_match_count = 0
    any_comment_match_issues: set[int] = set()
    comment_closure_comparisons: list[dict[str, Any]] = []

    pair_signals: dict[tuple[int, int], set[str]] = {}
    self_ref_signals: dict[tuple[int, int], set[str]] = {}
    overlap_counts: Counter[str] = Counter()

    for num in analyzed_numbers:
        issue = issues_by_num.get(num, {})
        if "state_reason" not in issue:
            state_reason_counts["<missing>"] += 1
            sig_state_reason = False
        elif issue["state_reason"] is None:
            state_reason_counts["<null>"] += 1
            sig_state_reason = False
        else:
            sr_val = str(issue["state_reason"])
            state_reason_counts[sr_val] += 1
            sig_state_reason = sr_val == "duplicate"

        sig_label = False
        for lbl in issue.get("labels", []) or []:
            if isinstance(lbl, dict) and "name" in lbl:
                name = str(lbl["name"])
                if "dup" in name.lower():
                    dup_label_counts[name] += 1
                    sig_label = True

        events = timeline_by_num.get(num, [])
        sig_timeline = False
        closed_events: list[dict[str, Any]] = []
        for ev in events:
            ev_type = str(ev.get("event") or "<missing>")
            timeline_event_counts[ev_type] += 1
            if ev_type == "marked_as_duplicate":
                sig_timeline = True
                marked_dup_fields.update(ev.keys())
            elif ev_type == "cross-referenced":
                cross_ref_fields.update(ev.keys())
                src = ev.get("source")
                if isinstance(src, dict) and isinstance(src.get("issue"), dict):
                    src_issue = src["issue"]
                    if "pull_request" in src_issue:
                        cross_ref_with_pr += 1
                    target_num = src_issue.get("number")
                    if isinstance(target_num, int):
                        target_map = self_ref_signals if target_num == num else pair_signals
                        target_map.setdefault((num, target_num), set()).add("cross-referenced")
            elif ev_type == "connected":
                if "pull_request" in ev or isinstance(ev.get("source"), dict):
                    connected_with_pr += 1
            elif ev_type == "referenced":
                if ev.get("commit_id") or ev.get("commit_url"):
                    referenced_with_commit_or_pr += 1
            elif ev_type == "closed":
                closed_events.append(ev)

        latest_closed_ev = closed_events[-1] if closed_events else None
        closed_actor = _login_of(latest_closed_ev.get("actor")) if latest_closed_ev else None
        closed_at_str = (
            latest_closed_ev.get("created_at") if latest_closed_ev else issue.get("closed_at")
        )
        closed_dt = _parse_iso_dt(closed_at_str)

        sig_comment = False
        for comment in comments_by_num.get(num, []):
            body_text = str(comment.get("body") or "")
            matched_families: list[str] = []
            for family_name, pattern in COMMENT_PATTERN_FAMILIES.items():
                targets_in_comment = {int(m.group(1)) for m in pattern.finditer(body_text)}
                if targets_in_comment:
                    matched_families.append(family_name)
                    family_comment_counts[family_name] += 1
                    family_issue_sets[family_name].add(num)
                    for target_num in targets_in_comment:
                        target_map = self_ref_signals if target_num == num else pair_signals
                        target_map.setdefault((num, target_num), set()).add(
                            f"comment:{family_name}"
                        )
            if matched_families:
                sig_comment = True
                any_comment_match_count += 1
                any_comment_match_issues.add(num)

                c_author = _login_of(comment.get("user"))
                c_created_str = comment.get("created_at")
                c_dt = _parse_iso_dt(c_created_str)
                delta_seconds: float | None = None
                precedes_closure: bool | None = None
                if c_dt is not None and closed_dt is not None:
                    delta_seconds = (c_dt - closed_dt).total_seconds()
                    precedes_closure = c_dt <= closed_dt

                comment_closure_comparisons.append(
                    {
                        "issue_number": num,
                        "matched_families": matched_families,
                        "comment_author": c_author,
                        "closed_actor": closed_actor,
                        "author_matches": (
                            c_author is not None
                            and closed_actor is not None
                            and c_author == closed_actor
                        ),
                        "comment_created_at": c_created_str,
                        "closed_at": closed_at_str,
                        "delta_seconds": delta_seconds,
                        "precedes_closure": precedes_closure,
                    }
                )

        combo_key = (
            f"sr={int(sig_state_reason)},tl={int(sig_timeline)},"
            f"lbl={int(sig_label)},cmt={int(sig_comment)}"
        )
        overlap_counts[combo_key] += 1

    # Build full 16-row overlap table
    overlap_table: list[dict[str, Any]] = []
    for sr, tl, lbl, cmt in itertools.product([False, True], repeat=4):
        key = f"sr={int(sr)},tl={int(tl)},lbl={int(lbl)},cmt={int(cmt)}"
        overlap_table.append(
            {
                "state_reason_duplicate": sr,
                "timeline_marked_as_duplicate": tl,
                "label_dup": lbl,
                "comment_pattern": cmt,
                "issue_count": overlap_counts.get(key, 0),
            }
        )

    candidate_pairs = [
        {
            "query_issue": q_num,
            "target_number": t_num,
            "signal_types": sorted(sigs),
            "target_lower_than_query": t_num < q_num,
            "relationship_status": "unverified",
        }
        for (q_num, t_num), sigs in sorted(pair_signals.items())
    ]
    self_references = [
        {
            "query_issue": q_num,
            "target_number": t_num,
            "signal_types": sorted(sigs),
            "relationship_status": "unverified",
        }
        for (q_num, t_num), sigs in sorted(self_ref_signals.items())
    ]

    error_files = sorted(resolved_errors_dir.glob("*.json")) if resolved_errors_dir.exists() else []
    failed_404_410_envelopes: list[dict[str, Any]] = []
    for err_file in error_files:
        err_env = json.loads(err_file.read_text(encoding="utf-8"))
        if err_env.get("status") in (404, 410):
            failed_404_410_envelopes.append(
                {
                    "file": err_file.name,
                    "status": err_env.get("status"),
                    "endpoint": err_env.get("endpoint"),
                }
            )

    cached_issue_set = set(issues_by_num)
    manifest_issue_set = set(manifest_issue_numbers)
    missing_timeline_issues = [n for n in analyzed_numbers if n not in timeline_by_num]

    return {
        "analysis_timestamp": datetime.now(UTC).isoformat(),
        "git_commit": _get_git_commit(),
        "manifest_sha256": manifest_sha256,
        "cache_file_count": len(cache_files),
        "issue_numbers": analyzed_numbers,
        "state_reason_distribution": dict(sorted(state_reason_counts.items())),
        "four_signal_overlap_table": overlap_table,
        "timeline_event_counts": dict(sorted(timeline_event_counts.items())),
        "duplicate_events": {
            "marked_as_duplicate": timeline_event_counts.get("marked_as_duplicate", 0),
            "unmarked_as_duplicate": timeline_event_counts.get("unmarked_as_duplicate", 0),
        },
        "reference_events": {
            "cross_referenced": timeline_event_counts.get("cross-referenced", 0),
            "cross_referenced_with_pr": cross_ref_with_pr,
            "connected": timeline_event_counts.get("connected", 0),
            "connected_with_pr": connected_with_pr,
            "referenced": timeline_event_counts.get("referenced", 0),
            "referenced_with_commit_or_url": referenced_with_commit_or_pr,
        },
        "event_field_names": {
            "marked_as_duplicate": sorted(marked_dup_fields),
            "cross_referenced": sorted(cross_ref_fields),
        },
        "dup_labels": dict(sorted(dup_label_counts.items())),
        "comment_patterns": {
            "total_matching_comments": any_comment_match_count,
            "total_matching_issues": len(any_comment_match_issues),
            "by_family": {
                name: {
                    "comment_count": family_comment_counts.get(name, 0),
                    "issue_count": len(family_issue_sets[name]),
                }
                for name in COMMENT_PATTERN_FAMILIES
            },
        },
        "comment_closure_comparisons": {
            "total_matching_comments": len(comment_closure_comparisons),
            "author_matches_count": sum(
                1 for row in comment_closure_comparisons if row["author_matches"]
            ),
            "precedes_closure_count": sum(
                1 for row in comment_closure_comparisons if row["precedes_closure"] is True
            ),
            "items": comment_closure_comparisons,
        },
        "candidate_pairs": candidate_pairs,
        "self_references": self_references,
        "data_quality": {
            "manifest_errors_count": len(manifest.get("errors", [])),
            "failed_404_410_envelopes": failed_404_410_envelopes,
            "issues_early_stop_next_links": issues_early_stop_next_links,
            "unexpected_missing_next_pages": unexpected_missing_next_pages,
            "manifest_vs_cached_issues": {
                "manifest_count": len(manifest_issue_numbers),
                "cached_non_pr_issues_count": len(cached_issue_set),
                "in_manifest_missing_from_cache": sorted(manifest_issue_set - cached_issue_set),
                "in_cache_not_in_manifest": sorted(cached_issue_set - manifest_issue_set),
                "missing_timeline_issues": missing_timeline_issues,
            },
        },
    }


def format_summary(report: dict[str, Any]) -> str:
    """Return a concise human-readable summary with no raw issue/comment text."""
    lines = [
        f"Probe Analysis ({report['analysis_timestamp']})",
        f"  Cache files: {report['cache_file_count']} | Issues: {len(report['issue_numbers'])}",
        f"  state_reason: {report['state_reason_distribution']}",
        f"  dup_labels: {report['dup_labels']}",
        (
            "  duplicate events: "
            f"marked={report['duplicate_events']['marked_as_duplicate']}, "
            f"unmarked={report['duplicate_events']['unmarked_as_duplicate']}"
        ),
        (
            "  reference events: "
            f"cross-referenced={report['reference_events']['cross_referenced']} "
            f"(with_pr={report['reference_events']['cross_referenced_with_pr']}), "
            f"connected={report['reference_events']['connected']}, "
            f"referenced={report['reference_events']['referenced']}"
        ),
        (
            "  comment patterns: "
            f"issues={report['comment_patterns']['total_matching_issues']}, "
            f"comments={report['comment_patterns']['total_matching_comments']}"
        ),
        f"  candidate pairs (unverified): {len(report['candidate_pairs'])}",
        f"  self references (excluded): {len(report['self_references'])}",
        (
            "  data quality: "
            f"404/410={len(report['data_quality']['failed_404_410_envelopes'])}, "
            f"missing_next_pages={len(report['data_quality']['unexpected_missing_next_pages'])}, "
            "missing_from_cache="
            f"{len(report['data_quality']['manifest_vs_cached_issues']['in_manifest_missing_from_cache'])}"
        ),
    ]
    return "\n".join(lines)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Read-only Stage 0 analysis of cached GitHub probe responses.",
    )
    parser.add_argument("--cache-dir", type=Path, default=Path("data/raw/cache"))
    parser.add_argument("--manifest-path", type=Path, default=Path("data/raw/manifest.json"))
    parser.add_argument("--errors-dir", type=Path, default=None)
    parser.add_argument("--output-path", type=Path, default=Path("data/probe_report.json"))
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    report = analyze_probe_cache(
        args.cache_dir,
        args.manifest_path,
        errors_dir=args.errors_dir,
    )
    args.output_path.parent.mkdir(parents=True, exist_ok=True)
    args.output_path.write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(format_summary(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
