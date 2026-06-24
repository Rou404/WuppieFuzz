#!/usr/bin/env python3
"""Generate paper metrics and LaTeX fragments from WuppieFuzz reports."""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Iterable


ELIGIBLE_ORACLE_IDS = {
    f"BUG-{number:03d}" for number in range(1, 16) if number != 9
}
RUN_PATTERN = re.compile(r"run-(\d+)$")
BENCHMARK_MODES = ("forward", "reverse", "representative")
PETSTORE_TEX_FILES = (
    "petstore_macros.tex",
    "petstore_per_run_table.tex",
    "petstore_minimization_table.tex",
)
LEGACY_TEX_FILES = (
    "oracle_per_run_rows.tex",
    "petstore_per_run_rows.tex",
    "petstore_minimization_rows.tex",
)


class ResultsError(ValueError):
    """Raised when an input report cannot support the requested result."""


def load_json(path: Path) -> dict[str, Any]:
    value = load_json_object(path)
    if not isinstance(value.get("clusters"), list):
        raise ResultsError(f"{path} must contain a top-level clusters array")
    return value


def load_json_object(path: Path) -> dict[str, Any]:
    try:
        with path.open("r", encoding="utf-8") as handle:
            value = json.load(handle)
    except FileNotFoundError as error:
        raise ResultsError(f"report does not exist: {path}") from error
    except json.JSONDecodeError as error:
        raise ResultsError(f"invalid JSON in {path}: {error}") from error
    if not isinstance(value, dict):
        raise ResultsError(f"{path} must contain a top-level JSON object")
    return value


def run_directories(root: Path) -> list[Path]:
    if not root.is_dir():
        raise ResultsError(f"benchmark root is not a directory: {root}")
    runs = [
        child
        for child in root.iterdir()
        if child.is_dir() and RUN_PATTERN.fullmatch(child.name)
    ]
    return sorted(runs, key=lambda path: int(RUN_PATTERN.fullmatch(path.name).group(1)))


def report_candidates(run_dir: Path, mode: str) -> list[Path]:
    return [
        run_dir / f"crash_dedup-{mode}" / "clusters.json",
        run_dir / f"crash_dedup_{mode}" / "clusters.json",
        run_dir / mode / "clusters.json",
    ]


def report_mode(report: dict[str, Any]) -> str | None:
    modes = {
        cluster.get("minimization", {}).get("mode")
        for cluster in report["clusters"]
        if isinstance(cluster, dict)
        and isinstance(cluster.get("minimization"), dict)
    }
    modes.discard(None)
    if len(modes) > 1:
        raise ResultsError(f"report contains multiple minimization modes: {modes}")
    return next(iter(modes), None)


def find_mode_report(run_dir: Path, mode: str) -> tuple[Path, dict[str, Any]] | None:
    for path in report_candidates(run_dir, mode):
        if path.is_file():
            report = load_json(path)
            embedded_mode = report_mode(report)
            if embedded_mode not in (None, mode):
                raise ResultsError(
                    f"{path} is named for {mode} but records {embedded_mode}"
                )
            return path, report

    legacy = run_dir / "crash_dedup" / "clusters.json"
    if legacy.is_file():
        report = load_json(legacy)
        if report_mode(report) == mode:
            return legacy, report
    return None


def find_oracle_report(run_dir: Path) -> tuple[Path, dict[str, Any]]:
    candidates = [run_dir / "crash_dedup" / "clusters.json"]
    candidates.extend(report_candidates(run_dir, "representative"))
    candidates.extend(report_candidates(run_dir, "all"))
    for path in candidates:
        if path.is_file():
            return path, load_json(path)
    raise ResultsError(f"{run_dir.name} has no deduplication report")


def require_int(value: Any, label: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ResultsError(f"{label} must be a non-negative integer")
    return value


def report_summary(report: dict[str, Any], path: Path) -> dict[str, int]:
    summary = report.get("summary")
    if not isinstance(summary, dict):
        raise ResultsError(f"{path} has no summary object")
    result = {}
    for name in (
        "total_files",
        "reproduced",
        "unique_clusters",
        "non_reproducible",
        "skipped",
    ):
        result[name] = require_int(summary.get(name, 0), f"{path}: summary.{name}")
    if result["unique_clusters"] != len(report["clusters"]):
        raise ResultsError(
            f"{path}: summary.unique_clusters does not match clusters array"
        )
    return result


def cluster_oracle_ids(cluster: dict[str, Any], label: str) -> set[str]:
    raw_ids = cluster.get("oracle_crash_ids")
    if raw_ids is None:
        counts = cluster.get("oracle_crash_id_counts", {})
        raw_ids = list(counts) if isinstance(counts, dict) else []
    if not isinstance(raw_ids, list) or not all(
        isinstance(value, str) and value for value in raw_ids
    ):
        raise ResultsError(f"{label}: invalid oracle_crash_ids")
    return set(raw_ids)


def representative_coverage_bounds(cluster_ids: Iterable[set[str]]) -> tuple[int, int]:
    """Return min/max bug coverage when one oracle ID is chosen per cluster."""
    possibilities = {frozenset()}
    for ids in cluster_ids:
        if not ids:
            continue
        possibilities = {
            covered | {choice}
            for covered in possibilities
            for choice in ids
        }
    if not possibilities:
        return 0, 0
    sizes = [len(covered) for covered in possibilities]
    return min(sizes), max(sizes)


def oracle_metrics(report: dict[str, Any], path: Path) -> dict[str, Any]:
    summary = report_summary(report, path)
    cluster_ids = []
    locations: dict[str, int] = Counter()
    mixed = 0
    for index, cluster in enumerate(report["clusters"]):
        if not isinstance(cluster, dict):
            raise ResultsError(f"{path}: cluster {index} is not an object")
        ids = cluster_oracle_ids(cluster, f"{path}: cluster {index}")
        unknown = ids - ELIGIBLE_ORACLE_IDS
        if unknown:
            raise ResultsError(f"{path}: unexpected oracle IDs: {sorted(unknown)}")
        cluster_ids.append(ids)
        if len(ids) > 1:
            mixed += 1
        for bug_id in ids:
            locations[bug_id] += 1

    observed = set(locations)
    representative_min, representative_max = representative_coverage_bounds(
        cluster_ids
    )
    false_splits = sum(count > 1 for count in locations.values())
    reproduced = summary["reproduced"]
    reduction = (
        1 - summary["unique_clusters"] / reproduced if reproduced else None
    )
    return {
        **summary,
        "dedup_reduction": reduction,
        "eligible_bug_ids": len(ELIGIBLE_ORACLE_IDS),
        "bug_ids_observed": len(observed),
        "missing_bug_ids": sorted(ELIGIBLE_ORACLE_IDS - observed),
        "representative_coverage_min": representative_min,
        "representative_coverage_max": representative_max,
        "representative_coverage_publishable": (
            representative_min == representative_max
        ),
        "false_merge_clusters": mixed,
        "false_split_bug_ids": false_splits,
    }


def cluster_signature(report: dict[str, Any], path: Path) -> dict[str, tuple[str, ...]]:
    signature = {}
    for index, cluster in enumerate(report["clusters"]):
        if not isinstance(cluster, dict):
            raise ResultsError(f"{path}: cluster {index} is not an object")
        key = cluster.get("key")
        members = cluster.get("members")
        if not isinstance(key, str) or not isinstance(members, list):
            raise ResultsError(f"{path}: cluster {index} has an invalid key or members")
        if not all(isinstance(member, str) for member in members):
            raise ResultsError(f"{path}: cluster {index} has invalid members")
        if key in signature:
            raise ResultsError(f"{path}: duplicate cluster key {key!r}")
        signature[key] = tuple(sorted(members))
    return signature


def assert_paired_reports(
    representative: tuple[Path, dict[str, Any]],
    all_files: tuple[Path, dict[str, Any]],
) -> None:
    rep_path, rep_report = representative
    all_path, all_report = all_files
    rep_summary = report_summary(rep_report, rep_path)
    all_summary = report_summary(all_report, all_path)
    for name in (
        "total_files",
        "reproduced",
        "unique_clusters",
        "non_reproducible",
        "skipped",
    ):
        if rep_summary[name] != all_summary[name]:
            raise ResultsError(
                f"{rep_path} and {all_path} disagree on summary.{name}"
            )
    if cluster_signature(rep_report, rep_path) != cluster_signature(
        all_report, all_path
    ):
        raise ResultsError(
            f"{rep_path} and {all_path} do not contain identical clusters"
        )


def benchmark_config(root: Path) -> dict[str, str]:
    path = root / "benchmark_config.txt"
    if not path.is_file():
        return {}
    config = {}
    for line_number, raw_line in enumerate(
        path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        line = raw_line.strip()
        if not line:
            continue
        if "=" not in line:
            raise ResultsError(f"{path}:{line_number}: expected key=value")
        key, value = line.split("=", 1)
        if not key:
            raise ResultsError(f"{path}:{line_number}: empty configuration key")
        config[key] = value
    return config


def evaluation_metrics(
    path: Path,
    evaluation: dict[str, Any],
    report_path: Path,
    report: dict[str, Any],
) -> dict[str, Any]:
    recorded_input = evaluation.get("input")
    if recorded_input is not None and (
        not isinstance(recorded_input, str)
        or Path(recorded_input).name != report_path.name
        or Path(recorded_input).parent.name != report_path.parent.name
    ):
        raise ResultsError(
            f"{path}: input does not identify {report_path.parent.name}/"
            f"{report_path.name}"
        )
    metrics = evaluation.get("metrics")
    if not isinstance(metrics, dict):
        raise ResultsError(f"{path} has no metrics object")
    summary = report_summary(report, report_path)
    expected = {
        "total_files": summary["total_files"],
        "reproduced": summary["reproduced"],
        "dedup_clusters": summary["unique_clusters"],
        "non_reproducible": summary["non_reproducible"],
    }
    for name, value in expected.items():
        if require_int(metrics.get(name), f"{path}: metrics.{name}") != value:
            raise ResultsError(
                f"{path}: metrics.{name} disagrees with {report_path}"
            )
    for name in (
        "false_merge_clusters",
        "false_split_bug_ids",
        "oracle_bug_ids_observed",
        "oracle_labeled_clusters",
        "oracle_labeled_crashes",
        "oracle_unlabeled_crashes",
    ):
        require_int(metrics.get(name), f"{path}: metrics.{name}")
    reduction = metrics.get("dedup_reduction")
    if not isinstance(reduction, (int, float)) or isinstance(reduction, bool):
        raise ResultsError(f"{path}: metrics.dedup_reduction must be numeric")
    purity = metrics.get("weighted_cluster_purity")
    labeled_crashes = metrics["oracle_labeled_crashes"]
    if labeled_crashes == 0:
        if purity is not None:
            raise ResultsError(
                f"{path}: metrics.weighted_cluster_purity must be null "
                "without labeled crashes"
            )
    elif not isinstance(purity, (int, float)) or isinstance(purity, bool):
        raise ResultsError(
            f"{path}: metrics.weighted_cluster_purity must be numeric"
        )
    expected_reduction = (
        1 - summary["unique_clusters"] / summary["reproduced"]
        if summary["reproduced"]
        else 0.0
    )
    if abs(metrics["dedup_reduction"] - expected_reduction) > 1e-12:
        raise ResultsError(
            f"{path}: metrics.dedup_reduction disagrees with {report_path}"
        )
    return metrics


def aggregate_benchmark_metrics(runs: list[dict[str, Any]], mode: str) -> dict[str, Any]:
    mode_runs = [run["methods"][mode] for run in runs]
    metrics = [run["metrics"] for run in mode_runs]
    reproduced = sum(item["reproduced"] for item in metrics)
    clusters = sum(item["dedup_clusters"] for item in metrics)
    labeled_crashes = sum(item["oracle_labeled_crashes"] for item in metrics)
    purity_numerator = sum(
        (item["weighted_cluster_purity"] or 0) * item["oracle_labeled_crashes"]
        for item in metrics
    )
    timings = [run["seconds"] for run in mode_runs if run["seconds"] is not None]
    return {
        "runs": len(mode_runs),
        "total_files": sum(item["total_files"] for item in metrics),
        "reproduced": reproduced,
        "non_reproducible": sum(item["non_reproducible"] for item in metrics),
        "dedup_clusters": clusters,
        "dedup_reduction": 1 - clusters / reproduced if reproduced else None,
        "false_merge_clusters": sum(
            item["false_merge_clusters"] for item in metrics
        ),
        "false_split_bug_ids": sum(
            item["false_split_bug_ids"] for item in metrics
        ),
        "oracle_labeled_crashes": labeled_crashes,
        "oracle_unlabeled_crashes": sum(
            item["oracle_unlabeled_crashes"] for item in metrics
        ),
        "weighted_cluster_purity": (
            purity_numerator / labeled_crashes if labeled_crashes else None
        ),
        "wall_clock_seconds": (
            sum(timings) if len(timings) == len(mode_runs) else None
        ),
    }


def minimization_records(
    report: dict[str, Any], path: Path, expected_mode: str
) -> list[dict[str, Any]]:
    records = []
    for index, cluster in enumerate(report["clusters"]):
        minimization = cluster.get("minimization")
        if not isinstance(minimization, dict):
            raise ResultsError(f"{path}: cluster {index} has no minimization object")
        if minimization.get("mode") != expected_mode:
            raise ResultsError(
                f"{path}: cluster {index} does not use {expected_mode} mode"
            )
        files = minimization.get("files")
        if not isinstance(files, dict):
            raise ResultsError(f"{path}: cluster {index} has no minimization files")
        for file_id, record in files.items():
            if not isinstance(file_id, str) or not isinstance(record, dict):
                raise ResultsError(f"{path}: cluster {index} has an invalid file record")
            records.append(record)
    return records


def aggregate_minimization(
    reports: Iterable[tuple[Path, dict[str, Any]]], mode: str
) -> dict[str, Any]:
    counts = Counter()
    original = final = removed = replays = 0
    for path, report in reports:
        for record in minimization_records(report, path, mode):
            status = record.get("status")
            if status not in {"minimized", "unchanged", "failed"}:
                raise ResultsError(f"{path}: invalid minimization status {status!r}")
            counts[status] += 1
            original += require_int(
                record.get("original_request_count", 0),
                f"{path}: original_request_count",
            )
            final += require_int(
                record.get("minimized_request_count", 0),
                f"{path}: minimized_request_count",
            )
            removed += require_int(
                record.get("removed_request_count", 0),
                f"{path}: removed_request_count",
            )
            replays += require_int(
                record.get("candidate_replays", 0),
                f"{path}: candidate_replays",
            )
    if original - final != removed:
        raise ResultsError(
            f"{mode} minimization totals are inconsistent: "
            f"{original} - {final} != {removed}"
        )
    return {
        "attempted": sum(counts.values()),
        "minimized": counts["minimized"],
        "unchanged": counts["unchanged"],
        "failed": counts["failed"],
        "original_requests": original,
        "final_requests": final,
        "removed_requests": removed,
        "request_reduction": removed / original if original else None,
        "candidate_replays": replays,
    }


def read_seconds(run_dir: Path, mode: str) -> float | None:
    candidates = [
        run_dir / f"dedup-{mode}-seconds.txt",
        run_dir / f"crash_dedup-{mode}-seconds.txt",
    ]
    for path in candidates:
        if path.is_file():
            try:
                return float(path.read_text(encoding="utf-8").strip())
            except ValueError as error:
                raise ResultsError(f"invalid timing value in {path}") from error
    return None


def key_statistics(key_sets: list[set[str]]) -> dict[str, Any]:
    if not key_sets:
        return {
            "intersection": 0,
            "union": 0,
            "recurrence": {},
        }
    intersection = set.intersection(*key_sets)
    union = set.union(*key_sets)
    recurrence_counts = Counter(
        sum(key in keys for keys in key_sets) for key in union
    )
    return {
        "intersection": len(intersection),
        "union": len(union),
        "recurrence": {
            str(frequency): count
            for frequency, count in sorted(recurrence_counts.items())
        },
    }


def format_percent(value: float | None) -> str:
    return "n/a" if value is None else f"{100 * value:.2f}\\%"


def replay_rate(metrics: dict[str, Any]) -> float | None:
    total_files = metrics["total_files"]
    return metrics["reproduced"] / total_files if total_files else None


def format_decimal(value: float | None, places: int = 3) -> str:
    return "n/a" if value is None else f"{value:.{places}f}"


def oracle_table(runs: list[dict[str, Any]]) -> str:
    lines = [
        r"\begin{tabular}{lrrrrrr}",
        r"\toprule",
        (
            r"Run & Files & Replay & Cl. & Red. & "
            r"Member bugs & Rep. bugs \\"
        ),
        r"\midrule",
    ]
    for run in runs:
        metrics = run["metrics"]
        if not metrics["representative_coverage_publishable"]:
            raise ResultsError(
                f"{run['run']} has ambiguous representative bug coverage"
            )
        lines.append(
            " & ".join(
                [
                    run["run"].removeprefix("run-"),
                    f"{metrics['total_files']:,}",
                    f"{metrics['reproduced']:,}",
                    str(metrics["unique_clusters"]),
                    format_percent(metrics["dedup_reduction"]),
                    (
                        f"{metrics['bug_ids_observed']}/"
                        f"{metrics['eligible_bug_ids']}"
                    ),
                    (
                        f"{metrics['representative_coverage_min']}/"
                        f"{metrics['eligible_bug_ids']}"
                    ),
                ]
            )
            + r" \\"
        )
    lines.extend((r"\bottomrule", r"\end{tabular}"))
    return "\n".join(lines) + "\n"


def petstore_table(runs: list[dict[str, Any]]) -> str:
    lines = [
        r"\begin{tabular}{lrrrrrr}",
        r"\toprule",
        (
            r"Run & Files & Replay & Cl. & Red. & "
            r"Rep.\ rm./orig. & All rm./orig. \\"
        ),
        r"\midrule",
    ]
    for run in runs:
        summary = run["summary"]
        rep = run["representative_minimization"]
        all_files = run["all_minimization"]
        reduction = (
            1 - summary["unique_clusters"] / summary["reproduced"]
            if summary["reproduced"]
            else None
        )
        lines.append(
            " & ".join(
                [
                    run["run"].removeprefix("run-"),
                    f"{summary['total_files']:,}",
                    f"{summary['reproduced']:,}",
                    str(summary["unique_clusters"]),
                    format_percent(reduction),
                    f"{rep['removed_requests']}/{rep['original_requests']}",
                    (
                        f"{all_files['removed_requests']}/"
                        f"{all_files['original_requests']}"
                    ),
                ]
            )
            + r" \\"
        )
    lines.extend((r"\bottomrule", r"\end{tabular}"))
    return "\n".join(lines) + "\n"


def minimization_table(aggregates: dict[str, dict[str, Any]]) -> str:
    metrics = (
        ("Attempted files", "attempted", False),
        ("Minimized", "minimized", False),
        ("Unchanged", "unchanged", False),
        ("Failed", "failed", False),
        ("Original requests", "original_requests", False),
        ("Final requests", "final_requests", False),
        ("Removed requests", "removed_requests", False),
        ("Request reduction", "request_reduction", True),
        ("Candidate replays", "candidate_replays", False),
        ("Wall-clock time", "wall_clock_seconds", False),
    )
    lines = [
        r"\begin{tabular}{lrr}",
        r"\toprule",
        r"Metric & Representative & All files \\",
        r"\midrule",
    ]
    for label, key, is_percent in metrics:
        values = []
        for mode in ("representative", "all"):
            value = aggregates[mode].get(key)
            if is_percent:
                values.append(format_percent(value))
            elif key == "wall_clock_seconds":
                values.append("Not recorded" if value is None else f"{value:.3f}\\,s")
            elif isinstance(value, int):
                values.append(f"{value:,}")
            else:
                values.append(str(value))
        lines.append(f"{label} & {values[0]} & {values[1]} \\\\")
    lines.extend((r"\bottomrule", r"\end{tabular}"))
    return "\n".join(lines) + "\n"


def benchmark_per_run_table(runs: list[dict[str, Any]]) -> str:
    lines = [
        r"\begin{tabular}{llrrrrr}",
        r"\toprule",
        r"Run & Method & Files & Replay & Cl. & Red. & Time (s) \\",
        r"\midrule",
    ]
    for run in runs:
        for mode in BENCHMARK_MODES:
            method = run["methods"][mode]
            metrics = method["metrics"]
            seconds = method["seconds"]
            lines.append(
                " & ".join(
                    [
                        run["run"].removeprefix("run-"),
                        (
                            "Forward+rep. min."
                            if mode == "representative"
                            else mode.capitalize()
                        ),
                        f"{metrics['total_files']:,}",
                        f"{metrics['reproduced']:,}",
                        f"{metrics['dedup_clusters']:,}",
                        format_percent(metrics["dedup_reduction"]),
                        "n/a" if seconds is None else f"{seconds:.3f}",
                    ]
                )
                + r" \\"
            )
    lines.extend((r"\bottomrule", r"\end{tabular}"))
    return "\n".join(lines) + "\n"


def benchmark_method_table(aggregates: dict[str, dict[str, Any]]) -> str:
    lines = [
        r"\begin{tabular}{lrrrrrr}",
        r"\toprule",
        (
            r"Order & Files & Repro. & Replay rate & Cl. & Red. & "
            r"Time (s) \\"
        ),
        r"\midrule",
    ]
    for mode in ("forward", "reverse"):
        metrics = aggregates[mode]
        seconds = metrics["wall_clock_seconds"]
        lines.append(
            " & ".join(
                [
                    mode.capitalize(),
                    f"{metrics['total_files']:,}",
                    f"{metrics['reproduced']:,}",
                    format_percent(replay_rate(metrics)),
                    f"{metrics['dedup_clusters']:,}",
                    format_percent(metrics["dedup_reduction"]),
                    format_decimal(seconds),
                ]
            )
            + r" \\"
        )
    lines.extend((r"\bottomrule", r"\end{tabular}"))
    return "\n".join(lines) + "\n"


def fastapi_representative_table(runs: list[dict[str, Any]]) -> str:
    lines = [
        r"\begin{tabular}{lrrrrrr}",
        r"\toprule",
        (
            r"Run & Files & Repro. & Non-repro. & Cl. & IDs & Red. \\"
        ),
        r"\midrule",
    ]
    for run in runs:
        method = run["methods"]["representative"]
        metrics = method["metrics"]
        lines.append(
            " & ".join(
                [
                    run["run"].removeprefix("run-"),
                    f"{metrics['total_files']:,}",
                    f"{metrics['reproduced']:,}",
                    f"{metrics['non_reproducible']:,}",
                    f"{metrics['dedup_clusters']:,}",
                    f"{metrics['oracle_bug_ids_observed']:,}",
                    format_percent(metrics["dedup_reduction"]),
                ]
            )
            + r" \\"
        )
    lines.extend((r"\bottomrule", r"\end{tabular}"))
    return "\n".join(lines) + "\n"


def swagger_replay_order_stats(runs: list[dict[str, Any]]) -> dict[str, int]:
    reverse_wins = 0
    forward_wins = 0
    ties = 0
    for run in runs:
        forward = run["methods"]["forward"]["metrics"]["reproduced"]
        reverse = run["methods"]["reverse"]["metrics"]["reproduced"]
        if reverse > forward:
            reverse_wins += 1
        elif forward > reverse:
            forward_wins += 1
        else:
            ties += 1
    return {
        "reverse_wins": reverse_wins,
        "forward_wins": forward_wins,
        "ties": ties,
    }


def swagger_replay_order_table(runs: list[dict[str, Any]]) -> str:
    lines = [
        r"\begin{tabular}{lrrr}",
        r"\toprule",
        r"Run & Forward & Reverse & $\Delta$ \\",
        r"\midrule",
    ]
    for run in runs:
        forward = run["methods"]["forward"]["metrics"]["reproduced"]
        reverse = run["methods"]["reverse"]["metrics"]["reproduced"]
        delta = reverse - forward
        sign = "+" if delta > 0 else ""
        lines.append(
            " & ".join(
                [
                    run["run"].removeprefix("run-"),
                    f"{forward:,}",
                    f"{reverse:,}",
                    f"{sign}{delta:,}",
                ]
            )
            + r" \\"
        )
    lines.extend((r"\bottomrule", r"\end{tabular}"))
    return "\n".join(lines) + "\n"


def swagger_representative_table(runs: list[dict[str, Any]]) -> str:
    lines = [
        r"\begin{tabular}{lrrrrr}",
        r"\toprule",
        (
            r"Run & Files & Repro. & Non-repro. & Cl. & Red. \\"
        ),
        r"\midrule",
    ]
    for run in runs:
        method = run["methods"]["representative"]
        metrics = method["metrics"]
        lines.append(
            " & ".join(
                [
                    run["run"].removeprefix("run-"),
                    f"{metrics['total_files']:,}",
                    f"{metrics['reproduced']:,}",
                    f"{metrics['non_reproducible']:,}",
                    f"{metrics['dedup_clusters']:,}",
                    format_percent(metrics["dedup_reduction"]),
                ]
            )
            + r" \\"
        )
    lines.extend((r"\bottomrule", r"\end{tabular}"))
    return "\n".join(lines) + "\n"


def benchmark_macro_prefix(name: str) -> str:
    base_name = re.sub(r"_\d+x\d+[a-z]*$", "", name, flags=re.IGNORECASE)
    words = re.findall(r"[A-Za-z]+", base_name)
    return "".join(word.capitalize() for word in words)


def is_oracle_labelled_run_metrics(run_metrics: list[dict[str, Any]]) -> bool:
    return any(item["oracle_labeled_crashes"] for item in run_metrics)


def benchmark_macros(
    name: str,
    runs: list[dict[str, Any]],
    aggregates: dict[str, dict[str, Any]],
    keys: dict[str, Any],
    oracle_ids: set[str],
) -> dict[str, Any]:
    def format_seconds(value: float | None) -> str:
        return "n/a" if value is None else f"{value:.3f}"

    prefix = benchmark_macro_prefix(name)
    representative = aggregates["representative"]
    minimization = representative["minimization"]
    run_metrics = [
        run["methods"]["representative"]["metrics"] for run in runs
    ]
    values = {
        "RunCount": len(runs),
        "TotalFiles": f"{representative['total_files']:,}",
        "Reproduced": f"{representative['reproduced']:,}",
        "NonReproducible": f"{representative['non_reproducible']:,}",
        "Clusters": f"{representative['dedup_clusters']:,}",
        "Reduction": format_percent(representative["dedup_reduction"]),
        "MinFiles": f"{min(item['total_files'] for item in run_metrics):,}",
        "MaxFiles": f"{max(item['total_files'] for item in run_metrics):,}",
        "MinClusters": min(item["dedup_clusters"] for item in run_metrics),
        "MaxClusters": max(item["dedup_clusters"] for item in run_metrics),
        "FalseMergeClusters": representative["false_merge_clusters"],
        "FalseSplitBugInstances": representative["false_split_bug_ids"],
        "OracleBugUnion": len(oracle_ids),
        "StableKeys": keys["intersection"],
        "UnionKeys": keys["union"],
        "RepresentativeAttempted": minimization["attempted"],
        "RepresentativeMinimized": minimization["minimized"],
        "RepresentativeUnchanged": minimization["unchanged"],
        "RepresentativeFailed": minimization["failed"],
        "RepresentativeOriginalRequests": minimization["original_requests"],
        "RepresentativeFinalRequests": minimization["final_requests"],
        "RepresentativeRemovedRequests": minimization["removed_requests"],
        "RepresentativeReduction": format_percent(
            minimization["request_reduction"]
        ),
        "RepresentativeCandidateReplays": minimization["candidate_replays"],
        "RepresentativeSeconds": format_seconds(
            representative["wall_clock_seconds"]
        ),
        "ForwardSeconds": format_seconds(
            aggregates["forward"]["wall_clock_seconds"]
        ),
        "ReverseSeconds": format_seconds(
            aggregates["reverse"]["wall_clock_seconds"]
        ),
    }
    if not is_oracle_labelled_run_metrics(run_metrics):
        order_stats = swagger_replay_order_stats(runs)
        values.update(
            {
                "ReverseWins": order_stats["reverse_wins"],
                "ForwardWins": order_stats["forward_wins"],
                "ReplayTies": order_stats["ties"],
            }
        )
    return {f"{prefix}{name}": value for name, value in values.items()}


def write_text(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")


def write_macros(path: Path, macros: dict[str, Any]) -> None:
    lines = ["% Generated by scripts/generate_results.py; do not edit."]
    for name, value in macros.items():
        lines.append(f"\\newcommand{{\\{name}}}{{{value}}}")
    write_text(path, "\n".join(lines) + "\n")


def generate_benchmark(
    benchmark_root: Path,
    output_dir: Path,
    expected_runs: int | None = None,
) -> dict[str, Any]:
    config = benchmark_config(benchmark_root)
    run_dirs = run_directories(benchmark_root)
    if not run_dirs:
        raise ResultsError(
            f"benchmark root contains no run-NNN directories: {benchmark_root}"
        )
    configured_runs = None
    if "runs" in config:
        try:
            configured_runs = int(config["runs"])
        except ValueError as error:
            raise ResultsError(
                f"{benchmark_root / 'benchmark_config.txt'}: runs must be an integer"
            ) from error
        if configured_runs <= 0:
            raise ResultsError("benchmark_config.txt: runs must be positive")
    expected = expected_runs if expected_runs is not None else configured_runs
    if expected is None:
        expected = len(run_dirs)
    if len(run_dirs) != expected:
        raise ResultsError(
            f"Benchmark root has {len(run_dirs)} runs; expected {expected}"
        )

    runs = []
    representative_reports = []
    representative_key_sets = []
    oracle_ids = set()
    for run_dir in run_dirs:
        methods = {}
        for mode in BENCHMARK_MODES:
            report_path = run_dir / f"crash_dedup-{mode}" / "clusters.json"
            evaluation_path = run_dir / f"results-{mode}.json"
            report = load_json(report_path)
            evaluation = load_json_object(evaluation_path)
            methods[mode] = {
                "report": str(report_path),
                "evaluation": str(evaluation_path),
                "metrics": evaluation_metrics(
                    evaluation_path, evaluation, report_path, report
                ),
                "seconds": read_seconds(run_dir, mode),
            }
            if mode == "representative":
                methods[mode]["minimization"] = aggregate_minimization(
                    [(report_path, report)], mode
                )
                representative_reports.append((report_path, report))
                representative_key_sets.append(
                    set(cluster_signature(report, report_path))
                )
                for index, cluster in enumerate(report["clusters"]):
                    oracle_ids.update(
                        cluster_oracle_ids(
                            cluster, f"{report_path}: cluster {index}"
                        )
                    )
        runs.append({"run": run_dir.name, "methods": methods})

    aggregates = {
        mode: aggregate_benchmark_metrics(runs, mode)
        for mode in BENCHMARK_MODES
    }
    aggregates["representative"]["minimization"] = aggregate_minimization(
        representative_reports, "representative"
    )
    keys = key_statistics(representative_key_sets)
    is_oracle = any(
        run["methods"]["representative"]["metrics"]["oracle_labeled_crashes"]
        for run in runs
    )
    result = {
        "schema_version": 2,
        "benchmark": {
            "name": benchmark_root.name,
            "root": str(benchmark_root),
            "expected_runs": expected,
            "runs_found": len(run_dirs),
            "config": config,
            "methods": aggregates,
            "key_statistics": keys,
            "oracle_bug_ids": sorted(oracle_ids),
            "runs": runs,
        },
    }

    output_dir.mkdir(parents=True, exist_ok=True)
    for legacy_row in (
        "benchmark_minimization_row.tex",
        "benchmark_oracle_quality_row.tex",
    ):
        legacy_path = output_dir / legacy_row
        if legacy_path.exists():
            legacy_path.unlink()
    write_text(
        output_dir / "benchmark_per_run_table.tex",
        "% Generated by scripts/generate_results.py; do not edit.\n"
        + benchmark_per_run_table(runs),
    )
    write_text(
        output_dir / "benchmark_method_table.tex",
        "% Generated by scripts/generate_results.py; do not edit.\n"
        + benchmark_method_table(aggregates),
    )
    write_text(
        output_dir / "benchmark_representative_table.tex",
        "% Generated by scripts/generate_results.py; do not edit.\n"
        + (
            fastapi_representative_table(runs)
            if is_oracle
            else swagger_representative_table(runs)
        ),
    )
    if not is_oracle:
        write_text(
            output_dir / "benchmark_replay_order_table.tex",
            "% Generated by scripts/generate_results.py; do not edit.\n"
            + swagger_replay_order_table(runs),
        )
    write_macros(
        output_dir / "benchmark_macros.tex",
        benchmark_macros(
            benchmark_root.name, runs, aggregates, keys, oracle_ids
        ),
    )
    write_text(
        output_dir / "results.json",
        json.dumps(result, indent=2, sort_keys=True) + "\n",
    )
    return result


def generate(
    oracle_root: Path,
    petstore_root: Path,
    expected_runs: int,
    output_dir: Path,
    allow_partial: bool,
) -> dict[str, Any]:
    output_dir.mkdir(parents=True, exist_ok=True)
    oracle_dirs = run_directories(oracle_root)
    petstore_dirs = run_directories(petstore_root)
    if len(oracle_dirs) != expected_runs:
        raise ResultsError(
            f"Oracle root has {len(oracle_dirs)} runs; expected {expected_runs}"
        )
    if not allow_partial and len(petstore_dirs) != expected_runs:
        raise ResultsError(
            f"Petstore root has {len(petstore_dirs)} runs; expected {expected_runs}"
        )
    if allow_partial and len(petstore_dirs) > expected_runs:
        raise ResultsError(
            f"Petstore root has {len(petstore_dirs)} runs; expected at most "
            f"{expected_runs}"
        )

    oracle_runs = []
    for run_dir in oracle_dirs:
        path, report = find_oracle_report(run_dir)
        metrics = oracle_metrics(report, path)
        if metrics["missing_bug_ids"]:
            raise ResultsError(
                f"{run_dir.name} is missing Oracle IDs "
                f"{metrics['missing_bug_ids']}"
            )
        oracle_runs.append(
            {"run": run_dir.name, "report": str(path), "metrics": metrics}
        )

    write_text(
        output_dir / "oracle_per_run_table.tex",
        "% Generated by scripts/generate_results.py; do not edit.\n"
        + oracle_table(oracle_runs),
    )
    write_macros(
        output_dir / "oracle_macros.tex",
        {
            "OracleRunCount": len(oracle_runs),
            "OracleEligibleBugs": len(ELIGIBLE_ORACLE_IDS),
            "OracleMinFiles": min(
                run["metrics"]["total_files"] for run in oracle_runs
            ),
            "OracleMaxFiles": max(
                run["metrics"]["total_files"] for run in oracle_runs
            ),
            "OracleMinReduction": format_percent(
                min(run["metrics"]["dedup_reduction"] for run in oracle_runs)
            ),
            "OracleMaxReduction": format_percent(
                max(run["metrics"]["dedup_reduction"] for run in oracle_runs)
            ),
            "OracleMembershipCoverage": (
                f"{oracle_runs[0]['metrics']['bug_ids_observed']}/"
                f"{len(ELIGIBLE_ORACLE_IDS)}"
            ),
            "OracleRepresentativeCoverage": (
                f"{oracle_runs[0]['metrics']['representative_coverage_min']}/"
                f"{len(ELIGIBLE_ORACLE_IDS)}"
            ),
            "OracleFalseMergeRate": (
                f"{oracle_runs[0]['metrics']['false_merge_clusters']}/"
                f"{oracle_runs[0]['metrics']['unique_clusters']}"
            ),
            "OracleFalseSplitRate": (
                f"{oracle_runs[0]['metrics']['false_split_bug_ids']}/"
                f"{len(ELIGIBLE_ORACLE_IDS)}"
            ),
        },
    )

    petstore_runs = []
    incomplete = []
    for run_dir in petstore_dirs:
        representative = find_mode_report(run_dir, "representative")
        all_files = find_mode_report(run_dir, "all")
        if representative is None or all_files is None:
            missing = []
            if representative is None:
                missing.append("representative")
            if all_files is None:
                missing.append("all")
            incomplete.append({"run": run_dir.name, "missing_modes": missing})
            if not allow_partial:
                raise ResultsError(
                    f"{run_dir.name} is missing minimization mode(s): "
                    f"{', '.join(missing)}"
                )
            if representative is None:
                continue
            rep_path, rep_report = representative
            summary = report_summary(rep_report, rep_path)
            petstore_runs.append(
                {
                    "run": run_dir.name,
                    "representative_report": str(rep_path),
                    "summary": summary,
                    "keys": sorted(cluster_signature(rep_report, rep_path)),
                    "representative_minimization": aggregate_minimization(
                        [representative], "representative"
                    ),
                    "all_minimization": None,
                }
            )
            continue

        assert_paired_reports(representative, all_files)
        rep_path, rep_report = representative
        all_path, _ = all_files
        rep_metrics = aggregate_minimization([representative], "representative")
        all_metrics = aggregate_minimization([all_files], "all")
        petstore_runs.append(
            {
                "run": run_dir.name,
                "representative_report": str(rep_path),
                "all_report": str(all_path),
                "summary": report_summary(rep_report, rep_path),
                "keys": sorted(cluster_signature(rep_report, rep_path)),
                "representative_minimization": rep_metrics,
                "all_minimization": all_metrics,
                "representative_seconds": read_seconds(
                    run_dir, "representative"
                ),
                "all_seconds": read_seconds(run_dir, "all"),
            }
        )

    publication_ready = (
        len(petstore_dirs) == expected_runs
        and not incomplete
        and all(run["all_minimization"] is not None for run in petstore_runs)
    )
    key_stats = key_statistics([set(run["keys"]) for run in petstore_runs])
    petstore_result: dict[str, Any] = {
        "publication_ready": publication_ready,
        "runs_found": len(petstore_dirs),
        "incomplete_runs": incomplete,
        "key_statistics": key_stats,
        "runs": petstore_runs,
    }

    if publication_ready:
        aggregates = {}
        for mode in ("representative", "all"):
            aggregate = aggregate_minimization(
                [
                    (
                        Path(
                            run[
                                "representative_report"
                                if mode == "representative"
                                else "all_report"
                            ]
                        ),
                        load_json(
                            Path(
                                run[
                                    "representative_report"
                                    if mode == "representative"
                                    else "all_report"
                                ]
                            )
                        ),
                    )
                    for run in petstore_runs
                ],
                mode,
            )
            timings = [
                run[f"{mode}_seconds"]
                for run in petstore_runs
                if run[f"{mode}_seconds"] is not None
            ]
            aggregate["wall_clock_seconds"] = (
                sum(timings) if len(timings) == expected_runs else None
            )
            aggregates[mode] = aggregate
        petstore_result["minimization"] = aggregates
        write_text(
            output_dir / "petstore_per_run_table.tex",
            "% Generated by scripts/generate_results.py; do not edit.\n"
            + petstore_table(petstore_runs),
        )
        write_text(
            output_dir / "petstore_minimization_table.tex",
            "% Generated by scripts/generate_results.py; do not edit.\n"
            + minimization_table(aggregates),
        )
        recurrence = key_stats["recurrence"]
        write_macros(
            output_dir / "petstore_macros.tex",
            {
                "PetstoreRunCount": expected_runs,
                "PetstoreTotalFiles": f"{sum(run['summary']['total_files'] for run in petstore_runs):,}",
                "PetstoreReproduced": f"{sum(run['summary']['reproduced'] for run in petstore_runs):,}",
                "PetstoreClusterInstances": f"{sum(run['summary']['unique_clusters'] for run in petstore_runs):,}",
                "PetstoreStableKeys": key_stats["intersection"],
                "PetstoreUnionKeys": key_stats["union"],
                "PetstoreRecurrenceDistribution": ", ".join(
                    f"{count} in {frequency} runs"
                    for frequency, count in recurrence.items()
                ),
                "PetstoreRepresentativeReduction": format_percent(
                    aggregates["representative"]["request_reduction"]
                ),
                "PetstoreAllReduction": format_percent(
                    aggregates["all"]["request_reduction"]
                ),
            },
        )
    else:
        for filename in PETSTORE_TEX_FILES:
            path = output_dir / filename
            if path.exists():
                path.unlink()

    for filename in LEGACY_TEX_FILES:
        path = output_dir / filename
        if path.exists():
            path.unlink()

    result = {
        "schema_version": 1,
        "expected_runs": expected_runs,
        "allow_partial": allow_partial,
        "oracle": {"runs": oracle_runs},
        "petstore": petstore_result,
        "inputs": {
            "oracle_root": str(oracle_root),
            "petstore_root": str(petstore_root),
        },
    }
    write_text(
        output_dir / "results.json",
        json.dumps(result, indent=2, sort_keys=True) + "\n",
    )
    return result


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "benchmark_root",
        nargs="?",
        type=Path,
        help="benchmark dataset containing run-NNN directories",
    )
    parser.add_argument("--oracle-root", type=Path)
    parser.add_argument("--petstore-root", type=Path)
    parser.add_argument("--expected-runs", type=int)
    parser.add_argument("--out", type=Path)
    parser.add_argument(
        "--allow-partial",
        action="store_true",
        help="validate incomplete Petstore data without emitting publication LaTeX",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    if args.expected_runs is not None and args.expected_runs <= 0:
        print("error: --expected-runs must be positive", file=sys.stderr)
        raise SystemExit(2)
    legacy_roots = (args.oracle_root, args.petstore_root)
    if args.benchmark_root is not None and any(legacy_roots):
        print(
            "error: benchmark_root cannot be combined with legacy root options",
            file=sys.stderr,
        )
        raise SystemExit(2)
    if args.benchmark_root is None and not all(legacy_roots):
        print(
            "error: provide benchmark_root, or both --oracle-root and "
            "--petstore-root",
            file=sys.stderr,
        )
        raise SystemExit(2)

    try:
        if args.benchmark_root is not None:
            output_dir = args.out or Path("generated") / args.benchmark_root.name
            result = generate_benchmark(
                args.benchmark_root, output_dir, args.expected_runs
            )
            print(f"wrote {output_dir / 'results.json'}")
            print(f"Benchmark runs: {result['benchmark']['runs_found']}")
            return
        output_dir = args.out or Path("generated")
        result = generate(
            args.oracle_root,
            args.petstore_root,
            args.expected_runs or 10,
            output_dir,
            args.allow_partial,
        )
    except ResultsError as error:
        print(f"error: {error}", file=sys.stderr)
        raise SystemExit(1) from error

    readiness = result["petstore"]["publication_ready"]
    print(f"wrote {output_dir / 'results.json'}")
    print(f"Oracle runs: {len(result['oracle']['runs'])}")
    print(f"Petstore publication ready: {'yes' if readiness else 'no'}")


if __name__ == "__main__":
    main()
