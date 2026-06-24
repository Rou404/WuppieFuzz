from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path


MODULE_PATH = Path(__file__).parents[1] / "scripts" / "generate_results.py"
SPEC = importlib.util.spec_from_file_location("generate_results", MODULE_PATH)
generate_results = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(generate_results)


def cluster(key: str, ids: list[str], members: list[str] | None = None) -> dict:
    members = members or [key]
    return {
        "key": key,
        "members": members,
        "member_count": len(members),
        "oracle_crash_ids": ids,
        "oracle_crash_id_counts": {bug_id: 1 for bug_id in ids},
    }


def report(clusters: list[dict]) -> dict:
    return {
        "summary": {
            "total_files": sum(item["member_count"] for item in clusters),
            "reproduced": sum(item["member_count"] for item in clusters),
            "unique_clusters": len(clusters),
            "non_reproducible": 0,
            "skipped": 0,
        },
        "clusters": clusters,
    }


def minimized_report(
    mode: str,
    records: list[dict],
    keys: list[str] | None = None,
) -> dict:
    keys = keys or [f"key-{index}" for index in range(len(records))]
    clusters = []
    for index, record in enumerate(records):
        clusters.append(
            {
                "key": keys[index],
                "members": [f"member-{index}"],
                "member_count": 1,
                "minimization": {
                    "mode": mode,
                    "files": {f"member-{index}": record},
                },
            }
        )
    return report(clusters)


class OracleMetricsTests(unittest.TestCase):
    def test_pure_merge_and_split_metrics(self) -> None:
        clusters = [
            cluster("one", ["BUG-001"]),
            cluster("merge", ["BUG-002", "BUG-003"], ["a", "b"]),
            cluster("split-a", ["BUG-004"]),
            cluster("split-b", ["BUG-004"]),
        ]
        metrics = generate_results.oracle_metrics(
            report(clusters), Path("oracle.json")
        )
        self.assertEqual(metrics["false_merge_clusters"], 1)
        self.assertEqual(metrics["false_split_bug_ids"], 1)
        self.assertEqual(metrics["bug_ids_observed"], 4)

    def test_representative_coverage_bounds_can_be_unambiguous(self) -> None:
        bounds = generate_results.representative_coverage_bounds(
            [{"BUG-001"}, {"BUG-002", "BUG-003"}, {"BUG-004", "BUG-005"}]
        )
        self.assertEqual(bounds, (3, 3))

    def test_representative_coverage_ambiguity_is_detected(self) -> None:
        bounds = generate_results.representative_coverage_bounds(
            [{"BUG-001", "BUG-002"}, {"BUG-002", "BUG-003"}]
        )
        self.assertEqual(bounds, (1, 2))


class PetstoreMetricsTests(unittest.TestCase):
    def test_key_statistics(self) -> None:
        metrics = generate_results.key_statistics(
            [{"a", "b", "c"}, {"b", "c", "d"}, {"c", "d"}]
        )
        self.assertEqual(metrics["intersection"], 1)
        self.assertEqual(metrics["union"], 4)
        self.assertEqual(metrics["recurrence"], {"1": 1, "2": 2, "3": 1})

    def test_minimization_aggregation_includes_failures(self) -> None:
        records = [
            {
                "status": "minimized",
                "original_request_count": 3,
                "minimized_request_count": 1,
                "removed_request_count": 2,
                "candidate_replays": 2,
            },
            {
                "status": "failed",
                "original_request_count": 2,
                "minimized_request_count": 2,
                "removed_request_count": 0,
                "candidate_replays": 0,
            },
        ]
        value = minimized_report("representative", records)
        metrics = generate_results.aggregate_minimization(
            [(Path("report.json"), value)], "representative"
        )
        self.assertEqual(metrics["attempted"], 2)
        self.assertEqual(metrics["failed"], 1)
        self.assertEqual(metrics["removed_requests"], 2)
        self.assertAlmostEqual(metrics["request_reduction"], 0.4)

    def test_paired_reports_must_have_identical_clusters(self) -> None:
        record = {
            "status": "unchanged",
            "original_request_count": 1,
            "minimized_request_count": 1,
            "removed_request_count": 0,
            "candidate_replays": 0,
        }
        representative = minimized_report(
            "representative", [record], ["key-a"]
        )
        all_files = minimized_report("all", [record], ["key-b"])
        with self.assertRaises(generate_results.ResultsError):
            generate_results.assert_paired_reports(
                (Path("rep.json"), representative),
                (Path("all.json"), all_files),
            )


class GeneratorReadinessTests(unittest.TestCase):
    def write_report(self, path: Path, value: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")

    def oracle_report(self) -> dict:
        clusters = [
            cluster(bug_id, [bug_id])
            for bug_id in sorted(generate_results.ELIGIBLE_ORACLE_IDS)
        ]
        return report(clusters)

    def test_strict_mode_rejects_missing_petstore_mode(self) -> None:
        record = {
            "status": "unchanged",
            "original_request_count": 1,
            "minimized_request_count": 1,
            "removed_request_count": 0,
            "candidate_replays": 0,
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            oracle = root / "oracle"
            petstore = root / "petstore"
            self.write_report(
                oracle / "run-001" / "crash_dedup" / "clusters.json",
                self.oracle_report(),
            )
            self.write_report(
                petstore / "run-001" / "crash_dedup-representative"
                / "clusters.json",
                minimized_report("representative", [record]),
            )
            with self.assertRaises(generate_results.ResultsError):
                generate_results.generate(
                    oracle, petstore, 1, root / "out", allow_partial=False
                )

    def test_partial_mode_writes_no_petstore_latex(self) -> None:
        record = {
            "status": "unchanged",
            "original_request_count": 1,
            "minimized_request_count": 1,
            "removed_request_count": 0,
            "candidate_replays": 0,
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            oracle = root / "oracle"
            petstore = root / "petstore"
            self.write_report(
                oracle / "run-001" / "crash_dedup" / "clusters.json",
                self.oracle_report(),
            )
            self.write_report(
                petstore / "run-001" / "crash_dedup-representative"
                / "clusters.json",
                minimized_report("representative", [record]),
            )
            output = root / "out"
            result = generate_results.generate(
                oracle, petstore, 1, output, allow_partial=True
            )
            self.assertFalse(result["petstore"]["publication_ready"])
            self.assertTrue((output / "results.json").is_file())
            self.assertFalse((output / "petstore_per_run_table.tex").exists())

    def test_complete_modes_emit_petstore_latex(self) -> None:
        record = {
            "status": "minimized",
            "original_request_count": 2,
            "minimized_request_count": 1,
            "removed_request_count": 1,
            "candidate_replays": 1,
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            oracle = root / "oracle"
            petstore = root / "petstore"
            self.write_report(
                oracle / "run-001" / "crash_dedup" / "clusters.json",
                self.oracle_report(),
            )
            self.write_report(
                petstore / "run-001" / "crash_dedup-representative"
                / "clusters.json",
                minimized_report("representative", [record]),
            )
            self.write_report(
                petstore / "run-001" / "crash_dedup-all" / "clusters.json",
                minimized_report("all", [record]),
            )
            output = root / "out"
            result = generate_results.generate(
                oracle, petstore, 1, output, allow_partial=False
            )
            self.assertTrue(result["petstore"]["publication_ready"])
            self.assertTrue((output / "petstore_macros.tex").is_file())
            self.assertIn(
                r"\begin{tabular}",
                (output / "petstore_per_run_table.tex").read_text(),
            )
            self.assertIn(
                "Request reduction",
                (output / "petstore_minimization_table.tex").read_text(),
            )

    def test_missing_timing_is_recorded_as_none(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            self.assertIsNone(
                generate_results.read_seconds(Path(directory), "all")
            )


class BenchmarkGeneratorTests(unittest.TestCase):
    def write_json(self, path: Path, value: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")

    def test_benchmark_layout_is_generated(self) -> None:
        record = {
            "status": "minimized",
            "original_request_count": 2,
            "minimized_request_count": 1,
            "removed_request_count": 1,
            "candidate_replays": 1,
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "benchmark"
            run = root / "run-001"
            root.mkdir()
            (root / "benchmark_config.txt").write_text(
                "runs=1\ntarget_kind=fastapi\n", encoding="utf-8"
            )
            for mode in generate_results.BENCHMARK_MODES:
                value = minimized_report("representative", [record])
                if mode != "representative":
                    value["clusters"][0].pop("minimization")
                report_path = run / f"crash_dedup-{mode}" / "clusters.json"
                self.write_json(report_path, value)
                self.write_json(
                    run / f"results-{mode}.json",
                    {
                        "metrics": {
                            "total_files": 1,
                            "reproduced": 1,
                            "dedup_clusters": 1,
                            "dedup_reduction": 0.0,
                            "non_reproducible": 0,
                            "false_merge_clusters": 0,
                            "false_split_bug_ids": 0,
                            "oracle_bug_ids_observed": 1,
                            "oracle_labeled_clusters": 1,
                            "oracle_labeled_crashes": 1,
                            "oracle_unlabeled_crashes": 0,
                            "weighted_cluster_purity": 1.0,
                        }
                    },
                )
            output = Path(directory) / "out"
            result = generate_results.generate_benchmark(root, output)
            self.assertEqual(result["benchmark"]["runs_found"], 1)
            self.assertEqual(
                result["benchmark"]["methods"]["representative"][
                    "minimization"
                ]["removed_requests"],
                1,
            )
            self.assertTrue((output / "results.json").is_file())
            self.assertTrue((output / "benchmark_per_run_table.tex").is_file())
            self.assertTrue((output / "benchmark_method_table.tex").is_file())
            self.assertTrue(
                (output / "benchmark_representative_table.tex").is_file()
            )
            self.assertTrue((output / "benchmark_macros.tex").is_file())
            per_run_table = (
                output / "benchmark_per_run_table.tex"
            ).read_text(encoding="utf-8")
            self.assertIn("Forward+rep. min.", per_run_table)
            self.assertNotIn(" & Representative & ", per_run_table)

    def test_configured_run_count_is_enforced(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "benchmark_config.txt").write_text(
                "runs=2\n", encoding="utf-8"
            )
            with self.assertRaises(generate_results.ResultsError):
                generate_results.generate_benchmark(root, root / "out")

    def test_empty_benchmark_root_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaises(generate_results.ResultsError):
                generate_results.generate_benchmark(root, root / "out")

    def test_unlabeled_evaluation_allows_null_purity(self) -> None:
        value = report([cluster("key", [])])
        path = Path("results-forward.json")
        metrics = {
            "total_files": 1,
            "reproduced": 1,
            "dedup_clusters": 1,
            "dedup_reduction": 0.0,
            "non_reproducible": 0,
            "false_merge_clusters": 0,
            "false_split_bug_ids": 0,
            "oracle_bug_ids_observed": 0,
            "oracle_labeled_clusters": 0,
            "oracle_labeled_crashes": 0,
            "oracle_unlabeled_crashes": 1,
            "weighted_cluster_purity": None,
        }
        result = generate_results.evaluation_metrics(
            path,
            {"metrics": metrics},
            Path("crash_dedup-forward/clusters.json"),
            value,
        )
        self.assertIsNone(result["weighted_cluster_purity"])


class BenchmarkTableTests(unittest.TestCase):
    def metrics(self, labeled: bool = True) -> dict:
        return {
            "total_files": 10,
            "reproduced": 8,
            "non_reproducible": 2,
            "dedup_clusters": 2,
            "dedup_reduction": 0.75,
            "oracle_bug_ids_observed": 2 if labeled else 0,
            "oracle_labeled_crashes": 8 if labeled else 0,
            "oracle_unlabeled_crashes": 0 if labeled else 8,
            "false_merge_clusters": 1 if labeled else 0,
            "false_split_bug_ids": 1 if labeled else 0,
            "weighted_cluster_purity": 0.875 if labeled else None,
        }

    def sample_run(
        self, labeled: bool = True, seconds: float | None = 2.0
    ) -> dict:
        return {
            "run": "run-001",
            "methods": {
                "representative": {
                    "metrics": self.metrics(labeled),
                    "seconds": seconds,
                    "minimization": {
                        "attempted": 2,
                        "minimized": 1,
                        "unchanged": 0,
                        "failed": 1,
                        "original_requests": 5,
                        "final_requests": 3,
                        "removed_requests": 2,
                        "request_reduction": 0.4,
                        "candidate_replays": 4,
                    },
                }
            },
        }

    def test_fastapi_table_has_oracle_columns(self) -> None:
        table = generate_results.fastapi_representative_table(
            [self.sample_run()]
        )
        self.assertIn("Non-repro.", table)
        self.assertIn("IDs", table)
        self.assertNotIn("Fail.", table)
        self.assertNotIn("Req. rm./orig.", table)
        self.assertIn("75.00\\%", table)

    def test_swagger_table_omits_oracle_columns(self) -> None:
        table = generate_results.swagger_representative_table(
            [self.sample_run(labeled=False)]
        )
        self.assertNotIn("Fail.", table)
        self.assertNotIn("IDs", table)
        self.assertNotIn("purity", table.lower())
        self.assertNotIn("Req. rm./orig.", table)
        self.assertIn("75.00\\%", table)

    def test_swagger_replay_order_table_and_stats(self) -> None:
        run = self.sample_run(labeled=False)
        run["methods"]["forward"] = {
            "metrics": {**self.metrics(labeled=False), "reproduced": 10},
            "seconds": 2.0,
        }
        run["methods"]["reverse"] = {
            "metrics": {**self.metrics(labeled=False), "reproduced": 12},
            "seconds": 2.0,
        }
        stats = generate_results.swagger_replay_order_stats([run])
        self.assertEqual(stats["reverse_wins"], 1)
        self.assertEqual(stats["forward_wins"], 0)
        self.assertEqual(stats["ties"], 0)
        table = generate_results.swagger_replay_order_table([run])
        self.assertIn("Forward & Reverse", table)
        self.assertIn("+2", table)

    def test_replay_rate(self) -> None:
        metrics = {"total_files": 10, "reproduced": 0}
        self.assertEqual(generate_results.replay_rate(metrics), 0.0)
        self.assertIsNone(
            generate_results.replay_rate(
                {"total_files": 0, "reproduced": 0}
            )
        )

    def test_method_table_formats_missing_timing_as_na(self) -> None:
        aggregates = {}
        for mode in generate_results.BENCHMARK_MODES:
            aggregates[mode] = {
                **self.metrics(),
                "wall_clock_seconds": None,
            }
        table = generate_results.benchmark_method_table(aggregates)
        self.assertIn("80.00\\%", table)
        self.assertIn("Time (s)", table)
        self.assertIn("n/a", table)
        self.assertNotIn("Files/s", table)
        self.assertNotIn("Representative", table)

    def test_aggregate_macros_format_quality_and_minimization(self) -> None:
        aggregates = {
            "representative": {
                **self.metrics(),
                "minimization": self.sample_run()["methods"][
                    "representative"
                ]["minimization"],
                "wall_clock_seconds": 2.0,
            },
            "forward": {
                **self.metrics(),
                "wall_clock_seconds": 2.0,
            },
            "reverse": {
                **self.metrics(),
                "wall_clock_seconds": 2.0,
            },
        }
        macros = generate_results.benchmark_macros(
            "fastapi_corpus_12x20m",
            [self.sample_run()],
            aggregates,
            {
                "intersection": 1,
                "union": 2,
            },
            {"BUG-001", "BUG-002"},
        )
        self.assertEqual(macros["FastapiCorpusRepresentativeAttempted"], 2)
        self.assertEqual(
            macros["FastapiCorpusRepresentativeReduction"], "40.00\\%"
        )


if __name__ == "__main__":
    unittest.main()
