"""核验安全修复证明工具的规则：复用、挪用、闭合、重开与交付报告。"""
import json
from pathlib import Path
import tempfile
import unittest

from records_view import load_sources
import assurance_check as check

RECORDS = Path(__file__).with_name("records")


def prepared(directory=RECORDS):
    return check.prepare(load_sources(Path(directory)))


def rewritten(directory, **replacements):
    base = {path.stem: json.loads(path.read_text(encoding="utf-8"))
            for path in RECORDS.glob("*.json")}
    base.update(replacements)
    for name, rows in base.items():
        (Path(directory) / f"{name}.json").write_text(
            json.dumps(rows), encoding="utf-8")


class RuleTests(unittest.TestCase):
    def setUp(self):
        cases, closures, changeset, runs, releases = prepared()
        self.case = cases[0]
        self.closures = closures
        self.changeset = changeset
        self.runs = runs
        self.releases = releases
        self.run1 = next(r for r in runs if r["id"] == "run-1")

    def test_current_revision_per_branch(self):
        self.assertEqual(self.changeset.current("stable-a")["revision"], "a4")
        self.assertEqual(self.changeset.current("stable-b")["revision"], "b3")

    def test_cache_reused_when_policy_kept_and_dependency_matches(self):
        state, _ = check.applicability(
            self.run1, "single_confirmation", self.changeset, "stable-a", "a4")
        self.assertEqual(state, "cached")

    def test_cache_rejected_when_policy_not_preserved(self):
        state, reason = check.applicability(
            self.run1, "parallel_consistency", self.changeset, "stable-a", "a4")
        self.assertEqual(state, "rejected")
        self.assertIn("未保留", reason)

    def test_proof_not_moved_to_branch_with_changed_dependency(self):
        state, _ = check.applicability(
            self.run1, "single_confirmation", self.changeset, "stable-b", "b3")
        self.assertEqual(state, "rejected")

    def test_irrelevant_pass_does_not_close_gap(self):
        cell = check.claim_status("single_confirmation", "partner",
                                  self.changeset, "stable-b", "b3", self.runs)
        self.assertEqual(cell["status"], "missing")
        matrix = check.matrix_for(self.case, self.changeset, self.runs, "stable-b")
        self.assertEqual([p["run"] for p in matrix["irrelevant_passes"]], ["run-2"])

    def test_matrix_answers_what_was_rechecked(self):
        matrix = check.matrix_for(self.case, self.changeset, self.runs, "stable-a")
        self.assertEqual(matrix["rechecked"], [
            {"claim": "single_confirmation", "profile": "site",
             "via": "verified_cached"}])
        missing = {(c["claim"], c["profile"]) for c in matrix["cells"]
                   if c["status"] == "missing"}
        self.assertEqual(missing, {
            ("single_confirmation", "partner"),
            ("parallel_consistency", "site"),
            ("parallel_consistency", "partner")})

    def test_matrix_flags_guarantee_absent_from_artifact(self):
        matrix = check.matrix_for(self.case, self.changeset, self.runs, "stable-b")
        self.assertEqual(matrix["unclaimed_by_patch"], ["parallel_consistency"])
        self.assertEqual(matrix["rechecked"], [])

    def test_closure_partial_when_environment_unproven(self):
        view = check.closure_views(
            [self.case], self.closures, self.changeset, self.runs)[0]
        self.assertEqual(view["status"], "partial")
        covered = {(p["claim"], p["profile"]) for p in view["scope"] if p["covered"]}
        self.assertEqual(covered, {("single_confirmation", "site")})

    def test_reopen_keeps_original_proof(self):
        view = check.closure_views(
            [self.case], self.closures, self.changeset, self.runs)[0]
        decision = check.reopen_view(view, profile="partner")
        self.assertEqual(decision["reopened"],
                         [{"claim": "single_confirmation", "profile": "partner"}])
        self.assertEqual(decision["retained_proof"], ["run-1"])
        self.assertEqual([(p["claim"], p["profile"]) for p in decision["still_closed"]],
                         [("single_confirmation", "site")])
        self.assertEqual(view["status"], "partial")

    def test_reopen_rejects_empty_scope(self):
        view = check.closure_views(
            [self.case], self.closures, self.changeset, self.runs)[0]
        with self.assertRaises(ValueError):
            check.reopen_view(view, profile="nowhere")

    def test_release_report_lists_missing_guarantee_and_environment(self):
        report = check.release_report(
            [self.case], self.releases[0], self.changeset, self.runs)
        detail = report["reports"][0]
        self.assertEqual(report["release"], "b3")
        self.assertEqual(detail["verdict"], "blocked")
        self.assertEqual(detail["artifact"]["patch"], "patch-b")
        self.assertEqual(detail["guarantees_absent_from_artifact"],
                         ["parallel_consistency"])
        self.assertEqual(detail["guarantees_unverified"], ["single_confirmation"])
        self.assertEqual(detail["environments_missing"], ["partner", "site"])
        self.assertEqual([p["run"] for p in detail["irrelevant_passes"]], ["run-2"])

    def test_closure_rejects_unknown_proof(self):
        closures = [dict(self.closures[0], accepted=["run-1", "run-x"])]
        with self.assertRaises(ValueError):
            check.closure_views([self.case], closures, self.changeset, self.runs)


class EdgeTests(unittest.TestCase):
    def test_failed_run_marks_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            runs = json.loads((RECORDS / "runs.json").read_text(encoding="utf-8"))
            runs.append({"id": "run-9", "revision": "a4", "profile": "site",
                         "checked": ["parallel_consistency"], "result": "fail"})
            rewritten(directory, runs=runs)
            cases, _, changeset, runs, _ = prepared(directory)
            cell = check.claim_status("parallel_consistency", "site",
                                      changeset, "stable-a", "a4", runs)
            self.assertEqual(cell["status"], "failed")
            self.assertEqual(cell["failures"][0]["run"], "run-9")

    def test_direct_proof_on_current_revision(self):
        with tempfile.TemporaryDirectory() as directory:
            runs = json.loads((RECORDS / "runs.json").read_text(encoding="utf-8"))
            runs.append({"id": "run-9", "revision": "a4", "profile": "partner",
                         "checked": ["parallel_consistency"], "result": "pass"})
            rewritten(directory, runs=runs)
            cases, _, changeset, runs, _ = prepared(directory)
            cell = check.claim_status("parallel_consistency", "partner",
                                      changeset, "stable-a", "a4", runs)
            self.assertEqual(cell["status"], "verified_direct")

    def test_dependency_change_breaks_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            changes = json.loads(
                (RECORDS / "changes.json").read_text(encoding="utf-8"))
            for row in changes:
                if row["id"] == "patch-a4":
                    row["dependency"] = "d9"
            rewritten(directory, changes=changes)
            cases, _, changeset, runs, _ = prepared(directory)
            cell = check.claim_status("single_confirmation", "site",
                                      changeset, "stable-a", "a4", runs)
            self.assertEqual(cell["status"], "missing")
            self.assertIn("依赖", cell["rejections"][0]["reason"])

    def test_unregistered_revision_is_not_proof(self):
        with tempfile.TemporaryDirectory() as directory:
            runs = json.loads((RECORDS / "runs.json").read_text(encoding="utf-8"))
            runs.append({"id": "run-9", "revision": "z9", "profile": "site",
                         "checked": ["single_confirmation"], "result": "pass"})
            rewritten(directory, runs=runs)
            cases, _, changeset, runs, _ = prepared(directory)
            cell = check.claim_status("single_confirmation", "site",
                                      changeset, "stable-a", "a4", runs)
            self.assertEqual(cell["status"], "verified_cached")
            self.assertEqual(cell["rejections"][0]["run"], "run-9")


if __name__ == "__main__":
    unittest.main()
