"""Unit tests for scripts/researcher_lib.py (stdlib unittest; no network)."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))

import researcher_lib as lib  # noqa: E402

# The body shared by tasks#1919 and #1920: one follow-up request filed twice.
DUP_BODY = """The experimental setup needs a more realistic model organism. Key issues: ...

The core Salad vs Soup comparison methodology was sound.

---
Parent: #1874 | Repo: https://github.com/tbuckworth/research-salad-vs-soup-does-token-interleaving | Run: 2026-04-03-salad-vs-soup"""


def issue(number, labels=(), body="", title=None):
    return {"number": number, "title": title or f"Issue {number}", "body": body,
            "labels": [{"name": name} for name in labels]}


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def make_run(root: Path, name: str, **fields) -> Path:
    run = root / name
    lines = ["---"] + [f"{k}: {v}" for k, v in fields.items()] + ["---", "", "body"]
    write(run / "state.md", "\n".join(lines) + "\n")
    return run


def results(verdict: str, component: str = "Component A") -> str:
    return f"# Experiment Results\n\n## Component Tested\n{component}\n\n## Verdict: {verdict}\n\n## Setup\n- x\n"


PREFLIGHT_OK = """| Check | Status | Evidence |
|-------|--------|----------|
| method-fidelity | PASS | test |
| training-sanity | N/A | none |
| metric-separation | PASS | AUROC 0.9 |
"""
PREFLIGHT_BAD = PREFLIGHT_OK.replace("| training-sanity | N/A | none |", "| training-sanity | FAIL | QuestionQuestion... |")


def run_lib(*args, stdin=""):
    return subprocess.run([sys.executable, str(SCRIPTS / "researcher_lib.py"), *args],
                          input=stdin, capture_output=True, text=True)


class FrontmatterTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "state.md"

    def tearDown(self):
        self.tmp.cleanup()

    def test_values_are_yaml_scalars(self):
        # A model may quote any value or add a comment; neither may leak into
        # run ids, branch names or status checks.
        write(self.state, '---\nrun_id: "2026-01-15-quoted"\nstatus: complete  # report compiled\n'
                          "mode: 'autonomous'\ntopic: \"say \\\"hi\\\" to C:\\\\tmp\"\ncurrent_step: \"3\"\n"
                          "status: failed\n---\n\nstatus: body line\n")
        fields = lib.read_frontmatter(self.state)
        self.assertEqual(fields["run_id"], "2026-01-15-quoted")
        self.assertEqual(fields["status"], "complete")
        self.assertEqual(fields["mode"], "autonomous")
        self.assertEqual(fields["topic"], 'say "hi" to C:\\tmp')
        self.assertEqual(fields["current_step"], "3")

    def test_state_field_cli(self):
        write(self.state, '---\nrun_id: "r1"\nissue_number: 7\n---\nowner: body\n')
        self.assertEqual(run_lib("state-field", str(self.state), "run_id").stdout, "r1\n")
        self.assertEqual(run_lib("state-field", str(self.state), "owner").stdout, "\n")
        missing = run_lib("state-field", str(self.state.parent / "nope.md"), "run_id")
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("nope.md", missing.stderr)

    def test_terminal_statuses_cli(self):
        self.assertEqual(run_lib("terminal-statuses").stdout.split(), list(lib.TERMINAL_STATUSES))

    def test_unreadable_file_raises(self):
        # A state.md that cannot be read is an error, not a run with no fields.
        self.state.mkdir()
        with self.assertRaises(OSError):
            lib.read_frontmatter(self.state)

    def test_run_without_frontmatter_is_reported(self):
        # Such a run is not counted when picking checks for duplicates; say so.
        root = Path(self.tmp.name)
        write(root / "2026-01-01-bare" / "state.md", "status: complete\n")
        make_run(root, "2026-01-02-ok", status="complete", issue_number="7")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            runs = lib.local_runs(root)
        self.assertEqual([run["_dir"] for run in runs],
                         [str(root / "2026-01-01-bare"), str(root / "2026-01-02-ok")])
        self.assertIn(f"WARN: {root / '2026-01-01-bare' / 'state.md'} has no frontmatter", stderr.getvalue())
        self.assertNotIn("2026-01-02-ok", stderr.getvalue())


class BackendLabelTest(unittest.TestCase):
    def test_labels_come_from_the_backend_list(self):
        for backend in lib.BACKENDS:
            self.assertIn(lib.status_label(backend, "researching"), lib.RESEARCHING_LABELS)
            self.assertIn(lib.status_label(backend, "processed"), lib.BUSY_LABELS)
        self.assertEqual(run_lib("status-label", "codex", "researching").stdout, "status:codex-researching\n")
        self.assertEqual(run_lib("backends").stdout.split(), list(lib.BACKENDS))
        self.assertNotEqual(run_lib("status-label", "gemini", "researching").returncode, 0)

    def test_research_ideas_label_cli(self):
        self.assertEqual(run_lib("research-ideas-label").stdout, f"{lib.RESEARCH_IDEAS_LABEL}\n")

    def test_repo_visibilities_cli(self):
        self.assertEqual(run_lib("repo-visibilities").stdout.splitlines(), list(lib.REPO_VISIBILITIES))

    def test_claimed(self):
        free = {"state": "OPEN", "labels": [{"name": "list:research-ideas"}]}
        processed = {"state": "OPEN", "labels": [{"name": "status:claude-processed"}]}
        researching = {"state": "OPEN", "labels": [{"name": "status:codex-researching"}]}
        closed = {"state": "CLOSED", "labels": []}
        self.assertEqual(lib.claimed_reason(free, explicit=False), "")
        self.assertIn("status:claude-processed", lib.claimed_reason(processed, explicit=False))
        # An explicit request may re-run a finished issue, never one in progress.
        self.assertEqual(lib.claimed_reason(processed, explicit=True), "")
        self.assertIn("status:codex-researching", lib.claimed_reason(researching, explicit=True))
        self.assertIn("closed", lib.claimed_reason(closed, explicit=True))
        self.assertEqual(run_lib("claimed", stdin=json.dumps(free)).stdout, "")
        self.assertIn("status:claude-processed", run_lib("claimed", stdin=json.dumps(processed)).stdout)
        self.assertEqual(run_lib("claimed", "--explicit", stdin=json.dumps(processed)).stdout, "")


class FollowupIssueTest(unittest.TestCase):
    FEEDBACK = "Use a bigger model organism.\n\n---\n\nThe old one was too small.\n"

    def build(self, feedback=FEEDBACK, **meta):
        args = dict(parent="1874", repo_url="https://github.com/o/research-x", run_id="2026-04-03-x")
        args.update(meta)
        return lib.followup_issue(feedback, **args)

    def test_round_trip_keeps_feedback_with_a_rule(self):
        built = self.build()
        self.assertEqual(built["title"], "[Follow-up] Use a bigger model organism.")
        meta = lib.followup_meta({"title": built["title"], "body": built["body"],
                                  "labels": [{"name": lib.FOLLOWUP_LABEL}]})
        self.assertEqual(meta, {"is_followup": True, "title": "Use a bigger model organism.",
                                "parent_issue": "1874", "prior_repo": "https://github.com/o/research-x",
                                "prior_run_id": "2026-04-03-x", "feedback": self.FEEDBACK.strip()})

    def test_key_is_recorded_and_matches_the_body(self):
        built = self.build()
        self.assertIn(f"<!-- followup-key: {built['key']} -->", built["body"])
        self.assertEqual(lib.followup_key(built["body"]), built["key"])
        self.assertEqual(lib.compute_followup_key(built["body"]), built["key"])

    def test_body_matches_issues_already_filed(self):
        # Issues filed before the body was built here must keep their key, or a
        # second filing of the same request is not recognised as a duplicate.
        built = self.build("The experimental setup needs a more realistic model organism. Key issues: ...\n\n"
                           "The core Salad vs Soup comparison methodology was sound.\n",
                           repo_url="https://github.com/tbuckworth/research-salad-vs-soup-does-token-interleaving",
                           run_id="2026-04-03-salad-vs-soup")
        self.assertEqual(built["key"], lib.followup_key(DUP_BODY))

    def test_no_metadata_no_footer(self):
        built = self.build("Just feedback.", parent="", repo_url="", run_id="")
        self.assertNotIn("Parent:", built["body"])
        meta = lib.followup_meta({"title": built["title"], "body": built["body"],
                                  "labels": [{"name": lib.FOLLOWUP_LABEL}]})
        self.assertEqual((meta["prior_repo"], meta["feedback"]), ("", "Just feedback."))

    def test_label_comes_from_the_lib(self):
        # create-followup-issue.sh files follow-ups, and lists them for duplicates, under this label.
        self.assertEqual(self.build()["label"], lib.FOLLOWUP_LABEL)

    def test_title_is_cut_at_70_characters(self):
        self.assertEqual(self.build("x" * 100)["title"], "[Follow-up] " + "x" * 70)

    def test_plain_issue_is_not_a_followup(self):
        meta = lib.followup_meta({"title": "Idea", "body": DUP_BODY, "labels": []})
        self.assertFalse(meta["is_followup"])

    def test_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            feedback = Path(tmp) / "feedback.txt"
            write(feedback, self.FEEDBACK)
            out = run_lib("followup-issue", "--feedback-file", str(feedback), "--parent", "1874",
                          "--repo-url", "https://github.com/o/research-x", "--run-id", "2026-04-03-x")
            built = json.loads(out.stdout)
            self.assertEqual(built, self.build())
            issue_json = json.dumps({"number": 5, "title": built["title"], "body": built["body"],
                                     "labels": [{"name": lib.FOLLOWUP_LABEL}]})
            meta = json.loads(run_lib("followup-meta", stdin=issue_json).stdout)
            self.assertEqual(meta["feedback"], self.FEEDBACK.strip())


class SlugifyTest(unittest.TestCase):
    def test_cut_never_leaves_a_hyphen(self):
        # A plain 17-character cut would leave "gradient-routing-".
        self.assertEqual(lib.slugify("Gradient routing persistence", 17, word_boundary=False), "gradient-routing")
        self.assertEqual(lib.slugify("  Does X (really) help?  ", 60, word_boundary=False), "does-x-really-help")

    def test_word_boundary_drops_the_partial_word(self):
        self.assertEqual(lib.slugify("Gradient routing persistence", 20, word_boundary=True), "gradient-routing")
        self.assertEqual(lib.slugify("Gradient routing persistence", 16, word_boundary=True), "gradient-routing")
        self.assertEqual(lib.slugify("Gradient routing persistence", 20, word_boundary=False), "gradient-routing-per")

    def test_cli(self):
        self.assertEqual(run_lib("slug", "--max-length", "40", "--word-boundary", "--", "-Leading dash").stdout,
                         "leading-dash\n")


class FollowupKeyTest(unittest.TestCase):
    def test_identical_requests_share_a_key(self):
        self.assertEqual(lib.followup_key(DUP_BODY), lib.followup_key(DUP_BODY + "\n\n"))
        self.assertEqual(lib.followup_key(DUP_BODY), lib.followup_key(DUP_BODY.replace("\n", "\r\n")))

    def test_different_requests_differ(self):
        self.assertNotEqual(lib.followup_key(DUP_BODY), lib.followup_key(DUP_BODY.replace("realistic", "bigger")))

    def test_recorded_marker_wins(self):
        body = DUP_BODY + "\n<!-- followup-key: 0123456789abcdef -->"  # gitleaks:allow (placeholder key, not a secret)
        self.assertEqual(lib.followup_key(body), "0123456789abcdef")
        # ...and the computed key ignores the marker, so the creator and the
        # picker agree.
        self.assertEqual(lib.compute_followup_key(body), lib.compute_followup_key(DUP_BODY))


class PickIssueTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def pick(self, issues, **kwargs):
        return lib.pick_issue(issues, lib.local_runs(self.out), **kwargs)

    def test_skips_claimed_and_processed_by_either_backend(self):
        issues = [issue(5, ["status:codex-researching"]), issue(4, ["status:claude-processed"]),
                  issue(3, ["status:codex-processed"]), issue(2)]
        self.assertEqual(self.pick(issues)["number"], 2)

    def test_skips_issue_with_a_local_run(self):
        make_run(self.out, "2026-03-24-x", issue_number=1898, status="complete")
        issues = [issue(1898), issue(1897)]
        self.assertEqual(self.pick(issues)["number"], 1897)
        self.assertEqual(self.pick(issues, allow_rerun=True)["number"], 1898)

    def test_nothing_to_pick(self):
        self.assertIsNone(self.pick([issue(1, ["status:claude-processed"])]))

    def test_duplicate_followup_of_processed_issue_is_skipped(self):
        issues = [issue(1920, ["type:follow-up", "status:claude-processed"], DUP_BODY),
                  issue(1919, ["type:follow-up"], DUP_BODY)]
        self.assertIsNone(self.pick(issues))

    def test_duplicate_followups_run_once_lowest_number_first(self):
        issues = [issue(1920, ["type:follow-up"], DUP_BODY), issue(1919, ["type:follow-up"], DUP_BODY)]
        picked = self.pick(issues)
        self.assertEqual(picked["number"], 1919)
        self.assertEqual(picked["followup_key"], lib.followup_key(DUP_BODY))

    def test_followup_already_run_locally_is_skipped(self):
        make_run(self.out, "2026-04-04-followup", issue_number=1920, status="failed",
                 followup_key=lib.followup_key(DUP_BODY))
        self.assertIsNone(self.pick([issue(1919, ["type:follow-up"], DUP_BODY)]))

    def test_explicit_allows_rerun_of_processed_issue(self):
        make_run(self.out, "old", issue_number=7, status="complete")
        picked = self.pick([issue(7, ["status:claude-processed"])], explicit=True)
        self.assertEqual(picked["number"], 7)

    def test_explicit_refuses_researching_or_in_progress(self):
        self.assertIsNone(self.pick([issue(7, ["status:codex-researching"])], explicit=True))
        make_run(self.out, "live", issue_number=8, status="experiments_planned")
        self.assertIsNone(self.pick([issue(8)], explicit=True))


class VerdictTest(unittest.TestCase):
    def test_real_world_verdict_lines(self):
        cases = {
            "## Verdict: PASS": "PASS",
            "## Verdict: PASS (with important caveats)": "PASS",
            "## Verdict: FAIL (Kill Criterion #2 Triggered)": "FAIL",
            "**Verdict: PASS — the judge-validity failure is resolved.**": "PASS",
            "## Verdict: PARTIAL PASS": "MIXED",
            "## Verdict: MIXED (Component 1: PASS, Component 4: FAIL)": "MIXED",
            "## Verdict\n\nFAIL\n": "FAIL",
            "## Verdict: INCONCLUSIVE": "INCONCLUSIVE",
            "## Verdict: <PASS | FAIL | INCONCLUSIVE>": "UNKNOWN",
            "### Verdict rationale\nWhy.\n\n## Verdict: FAIL": "FAIL",
            "## Verdict: FAIL-on-affordability (needs an 80GB GPU)": "INCONCLUSIVE",
            "## Verdict: FAIL (on affordability)": "INCONCLUSIVE",
            "## Verdict: PASS (affordable under the local profile)": "PASS",
            "no verdict here": "UNKNOWN",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(lib.parse_verdict(text), expected)


class OutcomeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.run = make_run(Path(self.tmp.name), "run", status="complete")

    def tearDown(self):
        self.tmp.cleanup()

    def add_exp(self, name, verdict, preflight=PREFLIGHT_OK):
        write(self.run / "experiments" / name / "results.md", results(verdict))
        if preflight is not None:
            write(self.run / "experiments" / name / "preflight.md", preflight)

    def outcome(self, **kwargs):
        args = dict(status="complete", timed_out=False, publish_state="pushed")
        args.update(kwargs)
        return lib.compute_outcome(self.run, **args)

    def test_complete_requires_results_and_push(self):
        self.add_exp("exp-001", "PASS")
        self.assertEqual(self.outcome()["outcome"], "complete")
        self.assertEqual(self.outcome(publish_state="skipped")["outcome"], "complete-local")
        failed = self.outcome(publish_state="failed", publish_error="disk nearly full")
        self.assertEqual(failed["outcome"], "unpublished")
        self.assertTrue(any("disk nearly full" in r for r in failed["reasons"]))

    def test_success_flag(self):
        self.add_exp("exp-001", "PASS")
        self.assertTrue(self.outcome()["success"])
        self.assertTrue(self.outcome(publish_state="skipped")["success"])
        self.assertFalse(self.outcome(publish_state="failed")["success"])
        self.assertFalse(self.outcome(status="failed")["success"])
        self.assertFalse(self.outcome(paused=True, publish_state="skipped")["success"])

    def test_findings_are_collected(self):
        self.add_exp("exp-001", "PASS")
        write(self.run / "next-steps.md", "**Outcome**: It holds.\n\n## Ranked Next Steps\n\n### 1. Scale up\n")
        write(self.run / "audit" / "results-audit.md", "## Overall disposition: HONEST-POSITIVE\n")
        facts = self.outcome()
        self.assertEqual((facts["findings"], facts["next_step_titles"], facts["audit"]),
                         ("It holds.", ["Scale up"], "HONEST-POSITIVE"))
        self.assertEqual(json.loads(json.dumps(facts)), facts)

    def test_negative_result_is_still_a_result(self):
        self.add_exp("exp-001", "FAIL")
        self.assertEqual(self.outcome()["outcome"], "complete")

    def test_timeout_after_report_stays_complete_but_says_so(self):
        # tasks#1874: a timeout must not turn a finished run into "failed".
        self.add_exp("exp-001", "PASS")
        facts = self.outcome(timed_out=True)
        self.assertEqual(facts["outcome"], "complete")
        self.assertTrue(any("audit was skipped" in r for r in facts["reasons"]))

    def test_unfinished_runs(self):
        self.add_exp("exp-001", "PASS")
        self.assertEqual(self.outcome(status="timed_out", timed_out=True)["outcome"], "partial")
        self.assertEqual(self.outcome(status="failed")["outcome"], "partial")
        self.assertEqual(self.outcome(status="audit_complete", paused=True, publish_state="skipped")["outcome"], "paused")

    def test_no_results(self):
        self.assertEqual(self.outcome()["outcome"], "no-results")
        self.assertEqual(self.outcome(status="failed")["outcome"], "failed")
        self.add_exp("exp-001", "INCONCLUSIVE")
        self.assertEqual(self.outcome()["outcome"], "no-results")

    def test_run_summary_only_attributes_observed_causes(self):
        # A timeout can skip straight from design to a report. A valid pilot
        # can also be inconclusive because its estimate is too imprecise.
        self.assertNotIn("after experiments", " ".join(self.outcome(timed_out=True)["reasons"]))
        self.add_exp("exp-001", "INCONCLUSIVE")
        self.assertNotIn("invalid measurement", " ".join(self.outcome()["reasons"]))

    def test_failed_preflight_makes_a_claimed_verdict_inconclusive(self):
        # tasks#1863: gibberish fine-tunes reported as a negative finding.
        self.add_exp("exp-001", "FAIL", PREFLIGHT_BAD)
        facts = self.outcome()
        self.assertEqual(facts["outcome"], "no-results")
        exp = facts["experiments"][0]
        self.assertEqual((exp["stated_verdict"], exp["verdict"]), ("FAIL", "INCONCLUSIVE"))
        self.assertIn("training-sanity", exp["note"])

    def test_missing_preflight_is_reported(self):
        self.add_exp("exp-001", "PASS", preflight=None)
        facts = self.outcome()
        self.assertEqual(facts["outcome"], "complete")
        self.assertTrue(any("no pre-flight record for exp-001" in r for r in facts["reasons"]))

    def test_unreadable_preflight_is_not_a_clean_preflight(self):
        self.add_exp("exp-001", "PASS", preflight="We checked everything carefully.\n")
        facts = self.outcome()
        self.assertEqual(facts["experiments"][0]["preflight"], "unreadable")
        self.assertTrue(any("no readable check table for exp-001" in r for r in facts["reasons"]))

    def test_preflight_that_cannot_be_read_raises(self):
        # Not "no readable table": the outcome fails loudly instead.
        self.add_exp("exp-001", "PASS", preflight=None)
        (self.run / "experiments" / "exp-001" / "preflight.md").mkdir()
        with self.assertRaises(OSError):
            lib.parse_preflight(self.run / "experiments" / "exp-001" / "preflight.md")

    def test_wrapper_notes_are_reported(self):
        self.add_exp("exp-001", "PASS")
        facts = self.outcome(notes=["experiments/exp-001/big.dat not published"])
        self.assertIn("experiments/exp-001/big.dat not published", facts["reasons"])

    def test_prior_experiments_are_ignored(self):
        write(self.run / "prior" / "experiments" / "exp-001" / "results.md", results("PASS"))
        self.assertEqual(self.outcome()["outcome"], "no-results")

    def test_theory_only_rethink_counts_as_a_result(self):
        write(self.run / "rethink-rationale.md", "why it cannot work")
        facts = self.outcome()
        self.assertEqual(facts["outcome"], "complete")
        self.assertTrue(any("theory-only" in r for r in facts["reasons"]))

    def test_experiment_without_results_is_missing(self):
        # A crashed experiment is counted and named in the reasons.
        self.add_exp("exp-001", "PASS")
        write(self.run / "experiments" / "exp-002" / "plan.md", "the plan")
        facts = self.outcome()
        self.assertEqual(facts["outcome"], "complete")
        self.assertEqual([(e["id"], e["verdict"]) for e in facts["experiments"]],
                         [("exp-001", "PASS"), ("exp-002", "MISSING")])
        self.assertEqual(facts["counts"], {"PASS": 1, "MISSING": 1})
        self.assertIn("exp-002 started but wrote no results.md", facts["reasons"])

    def test_missing_results_are_not_results(self):
        write(self.run / "experiments" / "exp-001" / "plan.md", "the plan")
        facts = self.outcome()
        self.assertEqual(facts["outcome"], "no-results")
        self.assertIn("exp-001 started but wrote no results.md", facts["reasons"])
        self.assertEqual(self.outcome(status="failed")["outcome"], "failed")
        # Nor is a rethink with a crashed disproof experiment theory-only.
        write(self.run / "rethink-rationale.md", "why it cannot work")
        facts = self.outcome()
        self.assertEqual(facts["outcome"], "no-results")
        self.assertFalse(any("theory-only" in r for r in facts["reasons"]))

    def test_prespecified_experiments_are_planned_until_execution(self):
        ids = ["exp-001", "exp-002", "exp-003"]
        write(self.run / "methods-order.json", json.dumps(ids))
        for name in ids:
            write(self.run / "experiments" / name / "plan.md", "approved plan")
        write(self.run / "experiments" / "exp-002" / "started", "")
        write(self.run / "experiments" / "exp-003" / "preflight.md", PREFLIGHT_BAD)
        facts = self.outcome()
        self.assertEqual(facts["counts"], {"PLANNED": 1, "MISSING": 2})
        self.assertNotIn("no pre-flight record for exp-001", " ".join(facts["reasons"]))
        self.assertFalse(facts["has_results"])

    def test_planned_experiments_can_be_stopped_before_the_first_launch(self):
        write(self.run / "methods-order.json", '["exp-001"]')
        write(self.run / "experiments" / "exp-001" / "plan.md", "the plan")
        write(self.run / "rethink-rationale.md", "a known effect explains the proposed contrast")
        self.assertTrue(self.outcome()["has_results"])

    def test_pause_reports_its_recorded_cause(self):
        make_run(Path(self.tmp.name), "run", last_pause_reason="methods require review")
        facts = self.outcome(paused=True, publish_state="skipped")
        self.assertIn("methods require review", " ".join(facts["reasons"]))
        self.assertNotIn("provider usage limit", " ".join(facts["reasons"]))

    def test_finished_run_without_a_paper_says_so(self):
        self.add_exp("exp-001", "PASS")
        self.assertIn("paper/paper.pdf was not built", self.outcome()["reasons"])
        # Written as Step 11 says: single-quoted, each ' doubled, \ and " as they are.
        make_run(Path(self.tmp.name), "run", status="complete", paper_compiled="false",
                 paper_compile_error="""'! LaTeX Error: File `natbib.sty'' not found: \\usepackage{natbib} "here"'""")
        self.assertIn("""paper/paper.pdf was not built: ! LaTeX Error: File `natbib.sty' not found: \\usepackage{natbib} "here\"""",
                      self.outcome()["reasons"])
        # A run that stopped early is not expected to have a paper.
        self.assertFalse(any("paper.pdf" in r for r in self.outcome(status="failed")["reasons"]))
        # The error comes from state.md, which must be readable (no fallback).
        (self.run / "state.md").unlink()
        with self.assertRaises(OSError):
            self.outcome()
        self.assertEqual(self.outcome(status="failed")["outcome"], "partial")
        write(self.run / "paper" / "paper.pdf", "%PDF")
        facts = self.outcome()
        self.assertTrue(facts["paper"])
        self.assertFalse(any("paper.pdf" in r for r in facts["reasons"]))

    def test_missing_next_steps_is_reported(self):
        self.add_exp("exp-001", "PASS")
        self.assertIn("next-steps.md is missing: the run proposes no next round", self.outcome()["reasons"])
        self.assertIn("next-steps.md is missing: the run proposes no next round",
                      self.outcome(status="failed")["reasons"])
        # A paused run writes it when it resumes.
        paused = self.outcome(status="audit_complete", paused=True, publish_state="skipped")
        self.assertFalse(any("next-steps.md" in r for r in paused["reasons"]))
        write(self.run / "next-steps.md", "**Outcome**: It holds.\n")
        self.assertFalse(any("next-steps.md" in r for r in self.outcome()["reasons"]))


class IssueCommentTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.run = Path(self.tmp.name) / "2026-10-12-topic"
        write(self.run / "experiments" / "exp-001" / "results.md", results("PASS", "Routing localises toxicity"))
        write(self.run / "experiments" / "exp-001" / "preflight.md", PREFLIGHT_OK)
        write(self.run / "experiments" / "exp-002" / "results.md", results("FAIL", "Persists through DPO"))
        write(self.run / "experiments" / "exp-002" / "preflight.md", PREFLIGHT_BAD)
        write(self.run / "paper" / "paper.pdf", "%PDF")
        write(self.run / "next-steps.md", "# Proposed Next Steps: x\n\n**Run ID**: r\n**Outcome**: Routing localises, persistence untested.\n\n"
                                          "## Ranked Next Steps\n\n### 1. Validate the metric at t=0\n- Do: x\n\n### 2. Capability-pressure RL\n- Do: y\n")
        write(self.run / "audit" / "results-audit.md", "## Overall disposition: HONEST-NEGATIVE\n## audit_exit_reason: true-null\n")

    def tearDown(self):
        self.tmp.cleanup()

    def comment(self, publish_state, repo_web):
        facts = lib.compute_outcome(self.run, status="complete", timed_out=False,
                                    publish_state=publish_state, publish_error="git push of main failed")
        return lib.issue_comment(facts, run_dir=self.run, run_id="2026-10-12-topic", repo_web=repo_web,
                                 branch="main", agent_label="Claude fable", host="desktop",
                                 is_followup=False, visibility="private")

    def test_published_comment_carries_findings_and_links(self):
        text = self.comment("pushed", "https://github.com/o/research-x")
        self.assertIn("outcome: complete", text.splitlines()[0])
        self.assertIn("https://github.com/o/research-x/tree/main (private)", text)
        self.assertIn("https://github.com/o/research-x/blob/main/paper/paper.pdf", text)
        self.assertIn("https://github.com/o/research-x/blob/main/next-steps.md", text)
        self.assertIn("Routing localises, persistence untested.", text)
        self.assertIn("| exp-001 | Routing localises toxicity | PASS |", text)
        self.assertIn("INCONCLUSIVE (stated FAIL, but pre-flight failed: training-sanity)", text)
        self.assertIn("Results audit: HONEST-NEGATIVE (true-null)", text)
        self.assertIn("1. Validate the metric at t=0", text)

    def test_comment_is_formatted_from_the_outcome_alone(self):
        facts = lib.compute_outcome(self.run, status="complete", timed_out=False, publish_state="pushed")
        (self.run / "next-steps.md").unlink()
        (self.run / "audit" / "results-audit.md").unlink()
        text = lib.issue_comment(facts, run_dir=self.run, run_id="2026-10-12-topic",
                                 repo_web="https://github.com/o/research-x", branch="main", agent_label="Claude fable",
                                 host="desktop", is_followup=False, visibility="private")
        self.assertIn("Routing localises, persistence untested.", text)
        self.assertIn("Results audit: HONEST-NEGATIVE (true-null)", text)
        self.assertIn("2. Capability-pressure RL", text)

    def test_comment_counts_missing_experiments(self):
        write(self.run / "experiments" / "exp-003" / "plan.md", "the plan")
        text = self.comment("pushed", "https://github.com/o/research-x")
        self.assertIn("experiments: 1 pass, 1 inconclusive, 1 missing", text)
        self.assertIn("| exp-003 | — | MISSING |", text)
        self.assertIn("- exp-003 started but wrote no results.md", text)

    def test_inconclusive_comment_preserves_pilot_findings(self):
        write(self.run / "experiments" / "exp-001" / "results.md", results("INCONCLUSIVE"))
        finding = "Accuracy fell on one development seed. Confirmation did not run."
        write(self.run / "next-steps.md", f"**Outcome**: {finding}\n")
        text = self.comment("pushed", "https://github.com/o/research-x")
        self.assertIn("outcome: no-results", text.splitlines()[0])
        self.assertIn("without a conclusive experiment verdict", text.splitlines()[1])
        self.assertIn(finding, text)

    def test_unpublished_comment_has_no_dead_link(self):
        text = self.comment("failed", "")
        self.assertIn("finished but NOT PUBLISHED", text)
        self.assertIn("not on GitHub; local only at `desktop:", text)
        self.assertIn("git push of main failed", text)
        self.assertNotIn("github.com", text)

    def test_cli_requires_branch_and_visibility(self):
        args = ["issue-comment", "--run-dir", str(self.run), "--status", "complete", "--publish-state", "pushed",
                "--run-id", "r", "--repo-web", "https://github.com/o/research-x"]
        ok = run_lib(*args, "--branch", "main", "--visibility", "internal")
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn("https://github.com/o/research-x/tree/main (internal)", ok.stdout)
        for missing in ("--branch", "--visibility"):
            given = ["--branch", "main", "--visibility", "private"]
            del given[given.index(missing):given.index(missing) + 2]
            result = run_lib(*args, *given)
            self.assertEqual(result.returncode, 2)
            self.assertIn(missing, result.stderr)
        self.assertEqual(run_lib(*args, "--branch", "main", "--visibility", "secret").returncode, 2)


class CliTest(unittest.TestCase):
    def test_pick_cli_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = subprocess.run([sys.executable, str(SCRIPTS / "researcher_lib.py"), "pick", "--output-dir", tmp],
                                 input=json.dumps([issue(3, ["status:claude-processed"]), issue(2)]),
                                 capture_output=True, text=True, check=True)
            self.assertEqual(json.loads(out.stdout)["number"], 2)

    def test_find_followup_cli(self):
        issues = [{"number": 1920, "url": "u1920", "body": DUP_BODY}, {"number": 1919, "url": "u1919", "body": DUP_BODY}]
        out = subprocess.run([sys.executable, str(SCRIPTS / "researcher_lib.py"), "find-followup",
                              "--key", lib.followup_key(DUP_BODY)],
                             input=json.dumps(issues), capture_output=True, text=True, check=True)
        self.assertEqual(out.stdout.strip(), "1919 u1919")



class RunConfigTest(unittest.TestCase):
    SAVED = {"RESEARCHER_BACKEND": "claude", "RESEARCHER_COMPUTE_PROFILE": "mats", "RESEARCHER_KB_DIR": None,
             "RESEARCHER_JOB_WAIT_CMD": None}

    def resume(self, given, **leave):
        leave.setdefault("change_allowed_by", None)
        leave.setdefault("backend_switch_allowed", False)
        return lib.resume_settings(self.SAVED, given, **leave)

    def test_settings_the_launch_does_not_give_come_from_the_run(self):
        restore, changes = self.resume({"RESEARCHER_BACKEND": "claude"})
        self.assertEqual(restore, {"RESEARCHER_COMPUTE_PROFILE": "mats", "RESEARCHER_KB_DIR": None,
                                   "RESEARCHER_JOB_WAIT_CMD": None})
        self.assertEqual(changes, [])

    def test_a_different_setting_needs_leave(self):
        with self.assertRaises(lib.SettingChangeRefused) as refused:
            self.resume({"RESEARCHER_COMPUTE_PROFILE": "local"})
        self.assertEqual(refused.exception.setting, "RESEARCHER_COMPUTE_PROFILE")
        # A setting the run saved as unset counts too.
        with self.assertRaises(lib.SettingChangeRefused):
            self.resume({"RESEARCHER_KB_DIR": "/elsewhere/wiki"})

    def test_the_owner_or_the_flag_may_change_settings(self):
        restore, changes = self.resume({"RESEARCHER_COMPUTE_PROFILE": "budget now $60"},
                                       change_allowed_by="the run's owner, agent-spare")
        self.assertNotIn("RESEARCHER_COMPUTE_PROFILE", restore)
        self.assertEqual(changes, [{"setting": "RESEARCHER_COMPUTE_PROFILE", "from": "mats", "to": "budget now $60",
                                    "accepted_by": "the run's owner, agent-spare"}])

    def test_the_backend_switch_flag_allows_only_the_backend(self):
        _, changes = self.resume({"RESEARCHER_BACKEND": "codex"}, backend_switch_allowed=True)
        self.assertEqual([c["accepted_by"] for c in changes], ["RESEARCHER_ALLOW_BACKEND_SWITCH"])
        with self.assertRaises(lib.SettingChangeRefused):
            self.resume({"RESEARCHER_BACKEND": "codex", "RESEARCHER_COMPUTE_PROFILE": "local"},
                        backend_switch_allowed=True)

    def test_funding_a_run_predating_the_budget_setting_requires_its_owner(self):
        budget = "RESEARCHER_COMPUTE_BUDGET_USD"
        with self.assertRaises(lib.SettingChangeRefused):
            self.resume({budget: "90"})
        _, changes = self.resume({budget: "90"}, change_allowed_by="the run owner")
        self.assertEqual(changes, [{"setting": budget, "from": None, "to": "90", "accepted_by": "the run owner"}])

    def test_an_older_run_has_only_its_backend_saved(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = make_run(Path(tmp), "older", agent_backend="codex", compute_profile='"Local GPU"')
            saved, older = lib.saved_settings(run)
            self.assertTrue(older)
            self.assertEqual(saved, {"RESEARCHER_BACKEND": "codex"})
            restore, changes = lib.resume_settings(saved, {"RESEARCHER_COMPUTE_PROFILE": "mats"},
                                                   change_allowed_by=None, backend_switch_allowed=False)
            self.assertEqual((restore, changes), ({"RESEARCHER_BACKEND": "codex"}, []))

    def test_run_config_keeps_every_launch_and_change(self):
        first = lib.run_config(None, settings={"RESEARCHER_BACKEND": "claude"}, resolved={"model": "m"},
                               launch={"timeout_seconds": 60}, changes=[])
        self.assertEqual(set(first["settings"]), set(lib.RUN_SETTINGS))
        self.assertIsNone(first["settings"]["RESEARCHER_KB_DIR"])
        change = {"setting": "RESEARCHER_BACKEND", "from": "claude", "to": "codex", "accepted_by": "x"}
        second = lib.run_config(first, settings={"RESEARCHER_BACKEND": "codex"}, resolved={"model": "n"},
                                launch={"timeout_seconds": 90}, changes=[change])
        self.assertEqual(second["settings"]["RESEARCHER_BACKEND"], "codex")
        self.assertEqual(second["resolved"], {"model": "n"})
        self.assertEqual([launch["timeout_seconds"] for launch in second["launches"]], [60, 90])
        self.assertEqual(second["changes"], [change])

    def test_old_unfunded_budget_accepts_explicit_zero_without_owner_override(self):
        budget = "RESEARCHER_COMPUTE_BUDGET_USD"
        self.assertEqual(lib.resume_settings({budget: None}, {budget: "0"}, change_allowed_by=None,
                                             backend_switch_allowed=False), ({}, []))
        with self.assertRaises(lib.SettingChangeRefused):
            lib.resume_settings({budget: None}, {budget: "1"}, change_allowed_by=None, backend_switch_allowed=False)

    def test_resume_settings_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = make_run(Path(tmp), "run", agent_backend="claude")
            write(run / "run-config.json", json.dumps(lib.run_config(
                None, settings=self.SAVED, resolved={}, launch={}, changes=[])))
            refused = run_lib("resume-settings", "--run-dir", str(run),
                              stdin=json.dumps({"RESEARCHER_COMPUTE_PROFILE": "local"}))
            self.assertEqual(refused.returncode, 2)
            self.assertIn("ERROR: the run's saved RESEARCHER_COMPUTE_PROFILE is 'mats', but this launch sets 'local'",
                          refused.stderr)
            allowed = run_lib("resume-settings", "--run-dir", str(run), "--change-allowed-by", "RESEARCHER_ALLOW_CONFIG_CHANGE",
                              stdin=json.dumps({"RESEARCHER_COMPUTE_PROFILE": "local"}))
            self.assertEqual(allowed.returncode, 0, allowed.stderr)
            out = json.loads(allowed.stdout)
            self.assertFalse(out["older_run"])
            self.assertEqual(out["restore"]["RESEARCHER_BACKEND"], "claude")
            self.assertEqual(out["changes"][0]["to"], "local")

    def test_the_claude_login_is_a_run_setting(self):
        saved = dict(self.SAVED, RESEARCHER_CLAUDE_LOGIN="gemini")
        restore, _ = lib.resume_settings(saved, {}, change_allowed_by=None, backend_switch_allowed=False)
        self.assertEqual(restore["RESEARCHER_CLAUDE_LOGIN"], "gemini")
        with self.assertRaises(lib.SettingChangeRefused) as refused:
            lib.resume_settings(saved, {"RESEARCHER_CLAUDE_LOGIN": "arrow"}, change_allowed_by=None,
                                backend_switch_allowed=False)
        self.assertEqual(refused.exception.setting, "RESEARCHER_CLAUDE_LOGIN")
        self.assertIn("RESEARCHER_CLAUDE_LOGIN", run_lib("run-settings").stdout.split())


class ClaudeLoginTest(unittest.TestCase):
    # What the mailroom's `agent-usage login gemini --json` prints for a login with a settings file and a model.
    FOUND = {"name": "gemini", "label": "Gemini", "config_dir": "/home/u/.claude-gemini", "settings": "/s/gemini.json",
             "model": "vendor/neon", "manual": True, "args": ["--settings", "/s/gemini.json", "--model", "vendor/neon"]}

    def login(self, found=None, model="fable", **given):
        return lib.claude_login(self.FOUND if found is None else found, name="gemini", model=model, given=given)

    def test_a_login_with_a_model_of_its_own_replaces_the_configured_one(self):
        self.assertEqual(self.login(), {
            "name": "gemini", "config_dir": "/home/u/.claude-gemini", "fixed_model": "vendor/neon",
            "args": ["--settings", "/s/gemini.json", "--model", "vendor/neon"], "model": "vendor/neon",
            "replaced": "fable"})

    def test_a_launch_that_sets_another_model_is_refused(self):
        for setting in ("RESEARCHER_MODEL", "RESEARCHER_CLAUDE_MODEL"):   # the settings use_claude_login passes
            with self.subTest(setting=setting), self.assertRaises(lib.LoginRefused) as refused:
                self.login(**{setting: "opus"})
            self.assertIn(f"runs only the model vendor/neon, but this launch sets {setting} to 'opus'",
                          str(refused.exception))
        # The login's own model, given by the launch, is allowed, and replaces nothing.
        login = self.login(model="vendor/neon", RESEARCHER_CLAUDE_MODEL="vendor/neon")
        self.assertEqual((login["model"], login["replaced"]), ("vendor/neon", ""))

    def test_a_login_that_runs_any_model_keeps_the_run_s(self):
        found = dict(self.FOUND, model=None, settings=None, args=[])
        login = self.login(found, model="opus", RESEARCHER_CLAUDE_MODEL="opus")
        self.assertEqual((login["model"], login["fixed_model"], login["replaced"], login["args"]), ("opus", "", "", []))

    def test_the_default_login_has_no_config_dir(self):
        self.assertEqual(self.login(dict(self.FOUND, config_dir=None))["config_dir"], "")

    def test_what_does_not_describe_the_login_is_refused(self):
        for found, why in ((["gemini"], "not a JSON object"), (dict(self.FOUND, name="arrow"), "describes the login 'arrow'"),
                           (dict(self.FOUND, config_dir="relative/dir"), "neither null nor an absolute path"),
                           (dict(self.FOUND, model=""), "neither null nor a model name"),
                           (dict(self.FOUND, args="--settings x"), "not a list of strings")):
            with self.subTest(why=why), self.assertRaises(lib.LoginRefused) as refused:
                self.login(found)
            self.assertIn(why, str(refused.exception))

    def test_another_login_s_variables_are_named_to_drop(self):
        environ = {name: "x" for name in (
            "ANTHROPIC_BASE_URL", "ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL",
            "ANTHROPIC_DEFAULT_OPUS_MODEL_SUPPORTED_CAPABILITIES", "ANTHROPIC_SMALL_FAST_MODEL",
            "CLAUDE_CODE_SUBAGENT_MODEL", "CLAUDE_CODE_API_KEY_HELPER_TTL_MS", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
            "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_SESSION_ID", "HOME", "PATH")}
        self.assertEqual(lib.login_env(environ), sorted(set(environ) - {"CLAUDE_CODE_SESSION_ID", "HOME", "PATH"}))

    def test_cli(self):
        def cli(*args, stdin=json.dumps(self.FOUND)):
            return subprocess.run([sys.executable, str(SCRIPTS / "researcher_lib.py"), "claude-login", "--name", "gemini",
                                   "--model", "fable", *args], input=stdin, capture_output=True, text=True,
                                  env={"PATH": os.environ.get("PATH", ""), "ANTHROPIC_MODEL": "elsewhere"})
        ok = cli("--given", "RESEARCHER_MODEL=vendor/neon")
        self.assertEqual(ok.returncode, 0, ok.stderr)
        out = json.loads(ok.stdout)
        self.assertEqual((out["model"], out["unset"]), ("vendor/neon", ["ANTHROPIC_MODEL"]))
        refused = cli("--given", "RESEARCHER_CLAUDE_MODEL=opus")
        self.assertEqual(refused.returncode, 2)
        self.assertIn("ERROR: the Claude login gemini (RESEARCHER_CLAUDE_LOGIN) runs only the model vendor/neon",
                      refused.stderr)
        garbled = cli(stdin="agent-usage: no such command")
        self.assertEqual(garbled.returncode, 2)
        self.assertIn("did not print JSON", garbled.stderr)


class ResultsEmailTest(unittest.TestCase):
    def test_decision_mail_sends_clickable_options_and_keeps_the_report_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            write(run / "email-draft.html", '<p>Review the <a href="https://example.org/report">report</a>.</p>')
            write(run / "email-subject.txt", "Choose the next comparison")
            choices = {"question": "Run the held-out test?", "default": "Wait for a reply",
                       "options": [{"label": "Run test"}, {"label": "Stop here"}]}
            write(run / "email-choices.json", json.dumps(choices))
            # The mail command is the network boundary. Capture its actual arguments and body locally.
            mail = run / "mail"
            write(mail, "#!/usr/bin/env python3\nimport json,sys\nfrom pathlib import Path\n"
                        "args = sys.argv[1:]\nbody = Path(args[args.index('--body-file')+1]).read_text()\n"
                        "Path(__file__).with_name('sent').write_text(json.dumps([args, body]))\n")
            mail.chmod(0o700)
            subprocess.run(["bash", str(SCRIPTS / "send-results-email.sh"), str(run)],
                           env={**os.environ, "RESEARCHER_AGENT_MAIL": str(mail),
                                "RESEARCHER_EMAIL_TO": "test@example.org"}, check=True, capture_output=True)
            args, body = json.loads((run / "sent").read_text())
            self.assertNotIn("--html", args)
            self.assertIn("https://example.org/report", body)
            self.assertEqual(json.loads(body.split("```choices\n")[1].split("\n```")[0]), choices)

    def test_plain_text_alternative(self):
        text = lib.html_to_text(
            "<html><head><style>p{color:red}</style></head><body><h1>Bottom&nbsp;line</h1>"
            "<p>Positive: the filter <b>halves</b> misalignment.</p><ul><li>5 seeds</li><li>matched loss</li></ul>"
            "<table><tr><th>Arm</th><th>EM %</th></tr><tr><td>filter</td><td>8.1</td></tr></table>"
            "<img src=\"cid:main\" alt=\"EM rate by arm\"></body></html>")
        self.assertEqual(text, "Bottom line\n\nPositive: the filter halves misalignment.\n\n- 5 seeds\n- matched loss"
                               "\n\nArm | EM %\nfilter | 8.1\n[EM rate by arm]\n")
        self.assertNotIn("color", text)

    def test_inline_images_are_checked(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp) / "run"
            write(run / "figures/main.png", "png")
            write(run / "figures/notes.txt", "x")
            write(Path(tmp) / "outside.png", "png")
            write(run / "email-draft.html", '<img src="cid:main"><img src="cid:dup"><img src="cid:txt">')
            self.assertEqual(lib.email_images(run), ([], []))                  # no listing: no images
            write(run / "email-images.txt", "# plots\nmain = figures/main.png\nmain=figures/main.png\n"
                                            "unplaced=figures/main.png\nesc=../outside.png\ntxt=figures/notes.txt\n"
                                            "bad name=figures/main.png\nmissing=figures/none.png\n")
            images, problems = lib.email_images(run)
            self.assertEqual(images, [f"main={(run / 'figures/main.png').resolve()}"])
            self.assertEqual([p.split(":")[0] for p in problems],
                             ["main", "unplaced", "esc", "txt", "'bad name=figures/main.png'", "missing"])
            # The CLI fails on any bad line, so the email is fixed rather than sent without it.
            bad = run_lib("email-images", "--run-dir", str(run))
            self.assertEqual(bad.returncode, 1)
            self.assertEqual(bad.stdout, "")
            self.assertIn("unplaced: email-draft.html does not place it", bad.stderr)
            write(run / "email-images.txt", "# plots\nmain = figures/main.png\n")
            good = run_lib("email-images", "--run-dir", str(run))
            self.assertEqual(good.returncode, 0, good.stderr)
            self.assertEqual(good.stdout.strip(), images[0])


class TimeBudgetTest(unittest.TestCase):
    """A run's deadline and each step's share of the time left (docs/WORKFLOW.md, Time Budget)."""

    T0 = datetime(2026, 12, 4, 16, 0, tzinfo=timezone.utc)

    def at(self, minutes):
        return self.T0 + timedelta(minutes=minutes)

    def test_the_shares_cover_every_step_and_the_whole_budget(self):
        self.assertEqual(sorted(lib.STEP_TIME_SHARES), list(range(1, lib.REPORT_STEP + 1)))
        self.assertEqual(sum(lib.STEP_TIME_SHARES.values()), 100)

    def test_the_report_keeps_its_share_of_the_whole_budget_before_the_deadline(self):
        deadline, report_start = lib.run_deadline(self.T0, timedelta(minutes=200))
        self.assertEqual(deadline, self.at(200))
        self.assertEqual(report_start, self.at(200 - 2 * lib.STEP_TIME_SHARES[lib.REPORT_STEP]))

    def test_a_step_before_the_report_shares_the_time_until_the_report_with_the_later_ones(self):
        deadline, report_start = lib.run_deadline(self.T0, timedelta(minutes=200))
        before_report = sum(share for step, share in lib.STEP_TIME_SHARES.items() if step < lib.REPORT_STEP)
        first = lib.step_share(1, self.T0, deadline, report_start)
        self.assertAlmostEqual(first.total_seconds() / 60, 164 * lib.STEP_TIME_SHARES[1] / before_report)
        # Steps 1 to 8 overran by 30 minutes: the experiments get less, in proportion.
        on_time = lib.step_share(9, self.at(40), deadline, report_start)
        late = lib.step_share(9, self.at(70), deadline, report_start)
        self.assertAlmostEqual(late / on_time, (164 - 70) / (164 - 40))

    def test_the_report_has_the_time_left_before_the_deadline(self):
        deadline, report_start = lib.run_deadline(self.T0, timedelta(minutes=200))
        self.assertEqual(lib.step_share(lib.REPORT_STEP, self.at(170), deadline, report_start), timedelta(minutes=30))

    def test_without_a_report_start_every_step_shares_the_time_until_the_deadline(self):
        share = lib.step_share(lib.REPORT_STEP - 1, self.at(100), self.at(200), None)
        later = lib.STEP_TIME_SHARES[lib.REPORT_STEP - 1] + lib.STEP_TIME_SHARES[lib.REPORT_STEP]
        self.assertAlmostEqual(share.total_seconds() / 60, 100 * lib.STEP_TIME_SHARES[lib.REPORT_STEP - 1] / later)

    def test_no_time_is_left_after_the_deadline(self):
        self.assertEqual(lib.step_share(9, self.at(300), self.at(200), self.at(160)), timedelta(0))

    def test_the_budget_text_gives_the_deadline_the_share_and_the_report_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = make_run(Path(tmp), "r", deadline='"2026-12-04T19:20:00Z"', report_start='"2026-12-04T18:44:00Z"')
            text = lib.time_budget(run, 9, self.at(40))
        self.assertIn("19:20 UTC, 160 minutes from now", text)
        share = round(124 * lib.STEP_TIME_SHARES[9] / (lib.STEP_TIME_SHARES[9] + lib.STEP_TIME_SHARES[10]))
        self.assertIn(f"Step 9's share is {share} minutes", text)
        self.assertIn("18:44 UTC", text)

    def test_an_interactive_run_with_only_a_deadline_shares_the_time_until_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = make_run(Path(tmp), "r", deadline='"2026-12-04T19:20:00Z"')
            text = lib.time_budget(run, 10, self.at(100))
        later = lib.STEP_TIME_SHARES[10] + lib.STEP_TIME_SHARES[lib.REPORT_STEP]
        self.assertIn(f"Step 10's share is {round(100 * lib.STEP_TIME_SHARES[10] / later)} minutes", text)
        self.assertNotIn("the runner stops", text)

    def test_a_run_without_a_deadline_has_no_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = make_run(Path(tmp), "r", status="clarified")
            self.assertIsNone(lib.time_budget(run, 2, self.T0))
            out = run_lib("time-budget", "--run-dir", str(run), "--step", "2")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("no deadline", out.stdout)

    def test_a_malformed_deadline_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = make_run(Path(tmp), "r", deadline='"in two hours"')
            out = run_lib("time-budget", "--run-dir", str(run), "--step", "2")
        self.assertEqual(out.returncode, 2)
        self.assertIn("deadline", out.stderr)

    def test_the_runner_reads_the_report_start_in_epoch_seconds_and_both_times_as_text(self):
        out = run_lib("run-deadline", "--start", str(int(self.T0.timestamp())), "--budget-seconds", "12000")
        self.assertEqual(out.returncode, 0, out.stderr)
        report_start, deadline_text, report_text = out.stdout.split()
        self.assertEqual(int(report_start), int(self.at(164).timestamp()))
        self.assertEqual((deadline_text, report_text), ("2026-12-04T19:20:00Z", "2026-12-04T18:44:00Z"))


if __name__ == "__main__":
    unittest.main()
