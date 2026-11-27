"""安全修复证明核验工具的行为测试（全部使用合成资料）。"""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest

import assurance_review as ar
from assurance_review import (
    ReviewLedger,
    build_release_report,
    build_review,
    cache_assessment,
)
from records_view import load_sources

RECORDS = Path(__file__).with_name("records")


def write_dataset(directory, *, assurance=None, changes=None, runs=None):
    """在临时目录写出三份来源；缺省给一套最小但完整的 G1 资料。"""
    directory = Path(directory)
    assurance = assurance if assurance is not None else [
        {"id": "case-1", "case": "G1",
         "claims": ["single_confirmation", "parallel_consistency"],
         "applicable_profiles": ["site", "partner"]},
        {"id": "close-1", "branch": "stable-x",
         "claims": ["single_confirmation"], "accepted": ["run-old"]},
    ]
    changes = changes if changes is not None else [
        {"id": "patch-old", "branch": "stable-x", "revision": "r1",
         "claims": ["single_confirmation"], "dependency": "d1"},
        {"id": "patch-head", "branch": "stable-x", "revision": "r2",
         "claims": ["single_confirmation", "parallel_consistency"],
         "dependency": "d1", "changes": ["reconcile"],
         "preserves": ["single_confirmation"]},
    ]
    runs = runs if runs is not None else [
        {"id": "run-old", "revision": "r1", "profile": "site",
         "checked": ["single_confirmation"], "result": "pass"},
    ]
    for name, rows in (("assurance", assurance), ("changes", changes), ("runs", runs)):
        (directory / f"{name}.json").write_text(
            json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    return directory


class ShippedFixtureTests(unittest.TestCase):
    """针对仓库内 synthetic records 的既定结论。"""

    @classmethod
    def setUpClass(cls):
        cls.report = build_review(directory=RECORDS)
        cls.sources = load_sources(RECORDS)

    def test_report_is_json_serializable(self):
        json.dumps(self.report, ensure_ascii=False)

    def test_heads_and_both_claim_protection(self):
        a = self.report["branches"]["stable-a"]
        b = self.report["branches"]["stable-b"]
        self.assertEqual(a["current_revision"], "a4")
        self.assertEqual(b["current_revision"], "b3")
        self.assertTrue(a["protects_both_at_head"])
        self.assertFalse(b["protects_both_at_head"])

    def test_valid_cache_for_single_confirmation_site_on_a4(self):
        a = self.report["branches"]["stable-a"]
        cell = a["assertions"]["assertions-a"]["claims"][
            "single_confirmation"]["profiles"]["site"]
        self.assertEqual(cell["status"], ar.STATUS_CACHED)
        self.assertTrue(cell["assured"])
        self.assertFalse(cell["rechecked_at_revision"])
        self.assertIn("run-1", cell["cached_run_ids"])
        assessment = cell["cache_assessments"][0]
        self.assertTrue(assessment["dependency"]["matches"])
        self.assertTrue(assessment["policy"]["matches"])
        self.assertEqual(assessment["reasons"], ["cache_reusable"])

    def test_parallel_claim_never_checked_and_partner_env_missing_on_a(self):
        a = self.report["branches"]["stable-a"]
        cells = a["assertions"]["assertions-a"]["claims"]
        self.assertEqual(
            cells["parallel_consistency"]["profiles"]["site"]["status"],
            ar.STATUS_GUARANTEE_MISSING)
        self.assertEqual(
            cells["single_confirmation"]["profiles"]["partner"]["status"],
            ar.STATUS_ENV_MISSING)
        self.assertEqual(a["missing_claims"], ["parallel_consistency"])
        self.assertEqual(a["missing_profiles"], ["partner"])
        self.assertFalse(a["complete"])

    def test_unrelated_ordered_happy_pass_cannot_prove_claim_on_b(self):
        b = self.report["branches"]["stable-b"]
        single_partner = b["assertions"]["assertions-a"]["claims"][
            "single_confirmation"]["profiles"]["partner"]
        self.assertEqual(single_partner["status"], ar.STATUS_GUARANTEE_MISSING)
        self.assertIn("run-2", single_partner["unrelated_pass_run_ids"])
        self.assertIn("ordered_happy",
                      single_partner["checked_behaviors_at_revision"])
        self.assertFalse(single_partner["assured"])
        # 两个保证在 partner 都没有被真正检查。
        self.assertEqual(
            set(b["missing_claims"]),
            {"single_confirmation", "parallel_consistency"})

    def test_site_environment_missing_for_b3(self):
        b = self.report["branches"]["stable-b"]
        site = b["assertions"]["assertions-a"]["claims"][
            "single_confirmation"]["profiles"]["site"]
        self.assertEqual(site["status"], ar.STATUS_ENV_MISSING)
        self.assertEqual(b["missing_profiles"], ["site"])

    def test_backport_proof_rejected_on_dependency_mismatch(self):
        release = self.report["releases"][0]
        cell = release["cells"]["single_confirmation"]["site"]
        self.assertEqual(cell["status"], ar.STATUS_ENV_MISSING)
        self.assertIn("run-1", cell["rejected_foreign_run_ids"])
        reasons = cell["foreign_evidence_assessments"][0]["reasons"]
        self.assertIn("dependency_mismatch", reasons)
        finding_codes = {f.get("code") for f in self.report["findings"]}
        self.assertIn("foreign_proof_rejected", finding_codes)

    def test_intended_b3_release_blocked_with_explicit_omissions(self):
        release = self.report["releases"][0]
        self.assertEqual(release["release"], "b3")
        self.assertFalse(release["shippable"])
        self.assertEqual(release["missing_profiles"], ["site"])
        self.assertEqual(
            set(release["missing_claims"]),
            {"single_confirmation", "parallel_consistency"})
        agg = release["regression_reports"][0]
        self.assertFalse(agg["complete"])
        self.assertIn("site", agg["missing_environments"])
        partner_env = next(e for e in release["environment_reports"]
                           if e["profile"] == "partner")
        self.assertIn("single_confirmation", partner_env["missing_claims"])
        self.assertIn("parallel_consistency", partner_env["missing_claims"])
        site_env = next(e for e in release["environment_reports"]
                        if e["profile"] == "site")
        self.assertTrue(site_env["omitted_environment"])
        self.assertIn("single_confirmation",
                      site_env["claims_blocked_by_missing_environment"])
        # 报告必须用中文说明遗漏了哪项保证或哪个环境。
        self.assertIn("ordered_happy", partner_env["statement_zh"])
        self.assertIn("site", release["statement_zh"])

    def test_closure_original_proof_preserved_and_partial_scope(self):
        closure = self.report["closures"][0]
        self.assertEqual(closure["closure_id"], "close-a")
        # 原始关闭记录与来源逐字段一致，未被改写。
        self.assertEqual(closure["original_record"],
                         self.sources["assurance"][1])
        self.assertTrue(closure["proof_still_valid"])
        self.assertTrue(closure["upheld"])
        self.assertFalse(closure["covers_all_applicable_profiles"])
        self.assertFalse(closure["needs_reopen"])
        self.assertEqual(
            [(x["claim"], x["profile"]) for x in closure["upheld_scope"]],
            [("single_confirmation", "site")])
        uncovered = {(x["claim"], x["profile"])
                     for x in closure["uncovered_applicable_scope"]}
        self.assertIn(("single_confirmation", "partner"), uncovered)


class CacheRuleTests(unittest.TestCase):
    def _cell(self, directory, claim="single_confirmation", profile="site"):
        sources = load_sources(directory)
        model = ar.ReviewModel(sources)
        return ar.evaluate_cell(
            model, claim=claim, profile=profile,
            branch="stable-x", revision="r2")

    def test_direct_run_on_head_is_rechecked(self):
        with tempfile.TemporaryDirectory() as d:
            write_dataset(d, runs=[
                {"id": "run-head", "revision": "r2", "profile": "site",
                 "checked": ["single_confirmation"], "result": "pass"}])
            cell = self._cell(d)
            self.assertEqual(cell["status"], ar.STATUS_VERIFIED)
            self.assertTrue(cell["rechecked_at_revision"])

    def test_dependency_change_breaks_cache(self):
        with tempfile.TemporaryDirectory() as d:
            changes = [
                {"id": "p1", "branch": "stable-x", "revision": "r1",
                 "claims": ["single_confirmation"], "dependency": "d1"},
                {"id": "p2", "branch": "stable-x", "revision": "r2",
                 "claims": ["single_confirmation"], "dependency": "d9",
                 "changes": ["reconcile"], "preserves": ["single_confirmation"]},
            ]
            write_dataset(d, changes=changes)
            cell = self._cell(d)
            self.assertEqual(cell["status"], ar.STATUS_STALE)
            reasons = cell["cache_assessments"][0]["reasons"]
            self.assertIn("dependency_mismatch", reasons)

    def test_policy_change_without_preservation_breaks_cache(self):
        with tempfile.TemporaryDirectory() as d:
            changes = [
                {"id": "p1", "branch": "stable-x", "revision": "r1",
                 "claims": ["single_confirmation"], "dependency": "d1"},
                {"id": "p2", "branch": "stable-x", "revision": "r2",
                 "claims": ["single_confirmation"], "dependency": "d1",
                 "changes": ["policy_engine"]},
            ]
            write_dataset(d, changes=changes)
            cell = self._cell(d)
            self.assertEqual(cell["status"], ar.STATUS_STALE)
            self.assertIn("policy_not_preserved_after_change",
                          cell["cache_assessments"][0]["reasons"])

    def test_unrelated_pass_is_not_evidence(self):
        with tempfile.TemporaryDirectory() as d:
            write_dataset(d, runs=[
                {"id": "run-happy", "revision": "r2", "profile": "site",
                 "checked": ["ordered_happy"], "result": "pass"}])
            cell = self._cell(d)
            self.assertEqual(cell["status"], ar.STATUS_GUARANTEE_MISSING)
            self.assertIn("run-happy", cell["unrelated_pass_run_ids"])

    def test_missing_environment_when_no_lineage_run(self):
        with tempfile.TemporaryDirectory() as d:
            write_dataset(d, runs=[])
            cell = self._cell(d, profile="partner")
            self.assertEqual(cell["status"], ar.STATUS_ENV_MISSING)

    def test_other_branch_run_does_not_cover_environment(self):
        with tempfile.TemporaryDirectory() as d:
            write_dataset(d, runs=[
                {"id": "run-other", "revision": "zz9", "profile": "partner",
                 "checked": ["single_confirmation"], "result": "pass"}])
            cell = self._cell(d, profile="partner")
            self.assertEqual(cell["status"], ar.STATUS_ENV_MISSING)


class LedgerWorkflowTests(unittest.TestCase):
    def test_accept_independent_material_closes_gap(self):
        material = [[
            {"id": "run-3", "revision": "a4", "profile": "site",
             "checked": ["single_confirmation", "parallel_consistency"],
             "result": "pass"},
            {"id": "run-4", "revision": "a4", "profile": "partner",
             "checked": ["single_confirmation", "parallel_consistency"],
             "result": "pass"},
        ]]
        report = build_review(directory=RECORDS, materials=material)
        self.assertTrue(report["branches"]["stable-a"]["complete"])

    def test_reopen_and_close_events_preserve_original_closure(self):
        ledger = ReviewLedger()
        reopen_event = ledger.reopen(
            branch="stable-a", claim="single_confirmation",
            profiles=["partner"], closure_id="close-a",
            reason="partner 缺证据", at="2026-11-27T09:00:00Z")
        self.assertEqual(reopen_event["claims"], ["single_confirmation"])
        close_event = ledger.close(
            branch="stable-a", claims=["parallel_consistency"],
            profiles=["site", "partner"], accepted_runs=["run-9"],
            at="2026-11-27T12:00:00Z")
        self.assertEqual(close_event["claims"], ["parallel_consistency"])

        report = build_review(directory=RECORDS, ledger=ledger)
        partner = report["branches"]["stable-a"]["assertions"][
            "assertions-a"]["claims"]["single_confirmation"]["profiles"]["partner"]
        self.assertEqual(partner["review_state"], "reopened")
        self.assertTrue(partner["review_hold"])
        # 原始 close-a 记录仍在，且没有被台账改写。
        closure = report["closures"][0]
        self.assertEqual(closure["original_record"]["id"], "close-a")
        self.assertIn("scope_reopened",
                      [e["type"] for e in report["ledger"]["events"]])

    def test_ledger_persists_and_reloads(self):
        with tempfile.TemporaryDirectory() as d:
            state = Path(d) / "state.json"
            ledger = ReviewLedger.load(state)
            ledger.reopen(branch="stable-a", claim="single_confirmation",
                          profile="partner")
            self.assertTrue(state.exists())
            reloaded = ReviewLedger.load(state)
            self.assertEqual(len(reloaded.events), 1)
            self.assertEqual(reloaded.events[0]["type"], "scope_reopened")

    def test_accept_material_from_file(self):
        with tempfile.TemporaryDirectory() as d:
            material_path = Path(d) / "independent.json"
            material_path.write_text(json.dumps([
                {"id": "run-x", "revision": "a4", "profile": "site",
                 "checked": ["single_confirmation", "parallel_consistency"],
                 "result": "pass"},
            ]))
            ledger = ReviewLedger()
            event = ledger.accept_material(material_path)
            self.assertEqual(event["records"][0]["id"], "run-x")
            report = build_review(directory=RECORDS, ledger=ledger)
            site_parallel = report["branches"]["stable-a"]["assertions"][
                "assertions-a"]["claims"]["parallel_consistency"]["profiles"]["site"]
            self.assertEqual(site_parallel["status"], ar.STATUS_VERIFIED)


class CliTests(unittest.TestCase):
    def run_cli(self, argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = ar._cli(["--records", str(RECORDS), *argv])
        return code, json.loads(buf.getvalue())

    def test_report_command_outputs_full_review(self):
        code, payload = self.run_cli(["report"])
        self.assertEqual(code, 0)
        self.assertEqual(payload["schema"], ar.SCHEMA)
        self.assertIn("stable-a", payload["branches"])

    def test_release_command(self):
        code, payload = self.run_cli(["release", "b3"])
        self.assertEqual(code, 0)
        self.assertFalse(payload["shippable"])
        self.assertIn("site", payload["missing_profiles"])

    def test_strict_flags_open_findings(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = ar._cli(["--records", str(RECORDS), "--strict"])
        self.assertEqual(code, 1)

    def test_records_view_legacy_entry_still_works(self):
        import records_view
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = records_view.main(["--records", str(RECORDS)])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual({row["source"] for row in payload},
                         {"assurance", "changes", "runs"})

    def test_records_view_review_flag(self):
        import records_view
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = records_view.main(
                ["--records", str(RECORDS), "--release", "b3", "--review"])
        self.assertEqual(code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["summary"]["blocked_releases"], ["b3"])


if __name__ == "__main__":
    unittest.main()
