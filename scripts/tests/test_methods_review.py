"""Exercise review and approval via the real CLI. Only the paid Codex call is replaced."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "methods_review.py"

# Capture inputs and return a structured last message as a real non-interactive
# provider would. The repository test suite cannot use the live model.
PROVIDER = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
# The Codex features this CLI release has (FEATURES, comma-separated), listed as
# `codex features list` lists them. Like Codex, it refuses to disable any other.
features = os.environ.get("FEATURES", "multi_agent,multi_agent_v2,shell_tool,unified_exec,apps,plugins,hooks,goals,view_image").split(",")
if args[:2] == ["features", "list"]:
    print("\\n".join(f"{name:<37}stable             true" for name in features))
    sys.exit(0)
for flag, name in zip(args, args[1:]):
    if flag == "--disable" and name not in features:
        sys.exit(f"Error: Unknown feature flag: {name}")
prompt = sys.stdin.read()
output = Path(args[args.index("--output-last-message") + 1])
schema = json.loads(Path(args[args.index("--output-schema") + 1]).read_text())
call = {"args": args, "prompt": prompt, "schema": schema}
with open(os.environ["CALLS"], "a") as stream:
    stream.write(json.dumps(call) + "\\n")
if "FAIL_PROVIDER" in os.environ:
    sys.exit(1)
if "BAD_RESPONSE" in os.environ:
    output.write_text("{}")
else:
    # Re-check every finding the schema requires, as a real reviewer must, and
    # raise NEW_COUNT new findings (one by default): blocking unless the stated decision is approve.
    decision = os.environ.get("DECISION", "approve")
    rechecks = {finding: {"status": os.environ.get("RECHECK", "resolved"), "blocking": True, "text": "Re-checked."}
                for finding in schema["properties"]["rechecks"]["required"]}
    blocking = os.environ.get("BLOCKING", "false" if decision == "approve" else "true") == "true"
    # The finding's sources: SOURCES (comma-separated), else every reviewed input.
    allowed = schema["properties"]["new_findings"]["items"]["properties"]["sources"]["items"]["enum"]
    sources = [n for n in os.environ["SOURCES"].split(",") if n] if "SOURCES" in os.environ else allowed
    new = [{"blocking": blocking, "title": "Split" if i == 0 else f"Split {i + 1}", "text": "One fixed split",
            "reopens": os.environ.get("REOPENS", ""), "sources": sources}
           for i in range(int(os.environ.get("NEW_COUNT", "1")))]
    if "comparisons" in schema["properties"]["new_findings"]["items"]["properties"]:
        for finding in new:
            finding["comparisons"] = os.environ.get("COMPARISONS", "*").split(",")
    output.write_text(json.dumps({"decision": decision, "summary": "Scope justified",
                                  "rechecks": rechecks, "new_findings": new}))
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 20, "output_tokens": 5}}))
"""


class ReviewTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.run = Path(temporary.name) / "study"
        self.run.mkdir()
        self.mode("autonomous")
        self.write("method-spec.md", "Estimate a difference in held-out accuracy.")
        self.write("success-criteria.md", "Effects beyond 2 percentage points count.")
        self.write("methods-order.json", '["exp-f01", "exp-f02"]')
        self.write("experiments/exp-f01/plan.md", "Paired checkpoints with an identical split.")
        self.write("experiments/exp-f02/plan.md", "Repeat on a new split.")
        self.calls = Path(temporary.name) / "calls.jsonl"
        self.binary = Path(temporary.name) / "codex"
        self.binary.write_text(PROVIDER)
        self.binary.chmod(0o700)
        # The tests set their own round cap rather than inherit the deployment default.
        self.env = dict(os.environ, RESEARCHER_CODEX_BIN=str(self.binary), CALLS=str(self.calls),
                        RESEARCHER_MAX_REVIEW_ROUNDS="3")

    def mode(self, mode):
        self.write("state.md", f"---\nmode: {mode}\nrun_id: demo\ntopic: calibration\n---\n")

    def write(self, name, content):
        path = self.run / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)

    def execute(self, action, *args, code=0):
        proc = subprocess.run([sys.executable, SCRIPT, action, self.run, *args],
                              env=self.env, capture_output=True, text=True)
        self.assertEqual(proc.returncode, code, (proc.stdout, proc.stderr))
        return proc

    def invoke(self, action, *args, code=0):
        return self.execute(action, *args, code=code).stdout.strip()

    def refusal(self, action, *args):
        """The error an action that must fail prints."""
        return self.execute(action, *args, code=1).stderr

    def records(self):
        return [json.loads(line) for line in self.calls.read_text().splitlines()] if self.calls.exists() else []

    def ledger(self, phase):
        return json.loads((self.run / "reviews" / phase / "ledger.json").read_text())

    def draft(self, text):
        self.write("briefing.md", text)
        self.write("review-figures.json", '{"figures":[],"reason":"Text-only briefing."}')

    def test_reviews_switch_off_only_the_features_the_reviewer_cli_has(self):
        # Codex 0.145.0 has no view_image feature, and refuses to disable a feature it lacks.
        self.env["FEATURES"] = "multi_agent,multi_agent_v2,shell_tool,unified_exec,apps,plugins,hooks,goals"
        self.invoke("plan")
        self.assertTrue(self.records())
        for call in self.records():
            args = call["args"]
            disabled = [name for flag, name in zip(args, args[1:]) if flag == "--disable"]
            self.assertEqual(disabled, ["multi_agent", "multi_agent_v2", "shell_tool", "unified_exec", "apps", "plugins",
                                        "hooks", "goals"])

    def test_no_review_runs_when_the_cli_does_not_list_its_shell_feature(self):
        self.env["FEATURES"] = "multi_agent,unified_exec,apps"
        self.invoke("plan", code=1)
        self.assertEqual(self.records(), [])

    def test_a_scoped_objection_leaves_an_unchanged_approved_comparison_eligible(self):
        self.write("methods-dependencies.json", '{"exp-f01":[],"exp-f02":["exp-f01"]}')
        self.invoke("plan")
        self.invoke("approve-auto")
        self.invoke("verify-experiment", "exp-f02", code=1)
        self.revise_plan("A revised measurement in the downstream comparison.")
        self.env.update(DECISION="revise", COMPARISONS="exp-f02", SOURCES="experiments/exp-f02/plan.md")
        revision = self.invoke("plan")
        self.invoke("approve-auto", code=3)
        self.assertEqual(self.ledger("approval")["findings"][-1]["comparisons"], ["exp-f02"])
        receipt = json.loads((self.run / "reviews" / "approval" / f"{revision}.json").read_text())
        self.assertEqual(receipt["reviews"][0]["findings"][-1]["comparisons"], ["exp-f02"])
        self.invoke("verify-experiment", "exp-f01")
        self.invoke("verify-experiment", "exp-f02", code=1)
        self.assertEqual(self.invoke("eligible-experiments"), "exp-f01")
        self.invoke("verify-experiment", "exp-f01", "--start")
        dispatch = json.loads((self.run / "experiments/exp-f01/started").read_text())
        self.assertEqual(dispatch["comparison"], "exp-f01")
        self.assertEqual(dispatch["reviewed_revision"], revision)
        self.assertIn("method-spec.md", dispatch["inputs"])
        self.assertNotIn("experiments/exp-f02/plan.md", dispatch["inputs"])
        self.invoke("verify-experiment", "exp-f01", "--start", code=1)
        self.write("experiments/exp-f01/results.md", "## Verdict: PASS")
        self.invoke("eligible-experiments", code=1)
        self.env["DECISION"] = "approve"
        self.invoke("evidence")
        self.assertIn("Verified prospective dispatch for exp-f01", self.records()[-1]["prompt"])

    def test_unscoped_or_study_wide_objections_prevent_partial_execution(self):
        self.write("methods-dependencies.json", '{"exp-f01":[],"exp-f02":[]}')
        self.invoke("plan")
        self.invoke("approve-auto")
        self.revise_plan("Changed downstream measurement.")
        self.env.update(DECISION="revise", SOURCES="experiments/exp-f02/plan.md")
        self.invoke("plan")
        self.invoke("approve-auto", code=3)
        self.invoke("verify-experiment", "exp-f01", code=1)
        ledger = self.ledger("approval")
        del ledger["findings"][-1]["comparisons"]
        self.write("reviews/approval/ledger.json", json.dumps(ledger))
        self.invoke("verify-experiment", "exp-f01", code=1)

    def test_partial_execution_preserves_an_interactive_approval(self):
        self.mode("interactive")
        self.write("methods-dependencies.json", '{"exp-f01":[],"exp-f02":[]}')
        approved = self.invoke("plan")
        self.invoke("approve-human", approved)
        self.env.update(DECISION="revise", COMPARISONS="exp-f02", SOURCES="experiments/exp-f02/plan.md")
        self.revise_plan("Changed downstream measurement.")
        self.invoke("verify-experiment", "exp-f01", "--start")
        dispatch = json.loads((self.run / "experiments/exp-f01/started").read_text())
        self.assertEqual(dispatch["approval_file"], f"{approved}.json")
        self.invoke("verify-experiment", "exp-f02", code=1)
        self.write("methods-stop.md", "Titus stopped the study.")
        self.invoke("verify-experiment", "exp-f01", code=1)

    def test_dispatch_receipt_keeps_the_prerequisite_evidence_it_relied_on(self):
        self.write("methods-dependencies.json", '{"exp-f01":[],"exp-f02":["exp-f01"]}')
        self.invoke("plan")
        self.invoke("approve-auto")
        self.invoke("verify-experiment", "exp-f01", "--start")
        self.write("experiments/exp-f01/results.md", "## Verdict: PASS\n")
        self.invoke("verify-experiment", "exp-f02", "--start", code=1)
        self.write("experiments/exp-f01/preflight.md", "| method-fidelity | PASS | fixture |\n")
        self.invoke("verify-experiment", "exp-f02", "--start")
        self.write("experiments/exp-f02/results.md", "## Verdict: PASS\n")
        self.invoke("evidence")
        self.assertIn("Verified prospective dispatch for exp-f02", self.records()[-1]["prompt"])
        self.write("experiments/exp-f01/results.md", "## Verdict: FAIL\n")
        self.invoke("evidence")
        self.assertIn("Scoped dispatch for exp-f02 could not be verified", self.records()[-1]["prompt"])

    def test_later_evidence_objection_blocks_dependents_despite_exact_approval(self):
        self.write("methods-order.json", '["exp-f01","exp-f02","exp-f03"]')
        self.write("methods-dependencies.json", '{"exp-f01":[],"exp-f02":["exp-f01"],"exp-f03":[]}')
        self.write("experiments/exp-f03/plan.md", "An independent comparison.")
        self.env.update(DECISION="revise", COMPARISONS="exp-f02")
        self.invoke("plan")
        self.env["DECISION"] = "approve"
        self.invoke("approve-auto")
        self.invoke("verify-experiment", "exp-f01", "--start")
        self.write("experiments/exp-f01/results.md", "## Verdict: PASS\n")
        self.write("experiments/exp-f01/preflight.md", "| method-fidelity | PASS | fixture |\n")
        self.invoke("verify-experiment", "exp-f02")
        self.env.update(DECISION="revise", COMPARISONS="exp-f01", SOURCES="experiments/exp-f01/results.md")
        self.invoke("evidence", code=3)
        self.invoke("verify-experiment", "exp-f02", "--start", code=1)
        self.assertFalse((self.run / "experiments/exp-f02/started").exists())
        self.invoke("verify-experiment", "exp-f03", "--start")

    def test_a_refusal_names_the_open_blocking_findings_on_a_prerequisite(self):
        self.write("methods-dependencies.json", '{"exp-f01":[],"exp-f02":["exp-f01"]}')
        self.invoke("plan")
        self.invoke("approve-auto")
        self.invoke("verify-experiment", "exp-f01", "--start")
        self.write("experiments/exp-f01/results.md", "## Verdict: PASS\n")
        self.write("experiments/exp-f01/preflight.md", "| method-fidelity | PASS | fixture |\n")
        self.env.update(DECISION="revise", NEW_COUNT="2", COMPARISONS="exp-f01",
                        SOURCES="experiments/exp-f01/results.md")
        self.invoke("evidence", code=3)
        reason = ("open blocking evidence findings evidence-1, evidence-2 concern exp-f01, which exp-f02 depends on; "
                  "answer them with `methods_review.py respond`, and they stop blocking once a later evidence round "
                  "resolves them")
        self.assertIn(f"comparison exp-f02 is not eligible for dispatch: {reason}\n",
                      self.refusal("verify-experiment", "exp-f02", "--start"))
        self.assertIn(f"no eligible unfinished comparison:\n  exp-f01: finished\n  exp-f02: {reason}\n",
                      self.refusal("eligible-experiments"))

    def test_a_refusal_names_what_a_prerequisite_lacks(self):
        self.write("methods-dependencies.json", '{"exp-f01":[],"exp-f02":["exp-f01"]}')
        self.invoke("plan")
        self.invoke("approve-auto")
        need = "(a prerequisite needs a results.md with verdict PASS and a preflight.md with no failed check)"
        steps = (
            (None, None, "prerequisite exp-f01 has no results.md"),
            ("PASS", None, "prerequisite exp-f01 has no preflight.md"),
            ("PASS", "Checks to follow.", "prerequisite exp-f01 has a preflight.md with no readable check row"),
            ("FAIL", "| method-fidelity | PASS | fixture |", "prerequisite exp-f01 has verdict FAIL, not PASS"),
            ("PASS", "| method-fidelity | FAIL | fixture |",
             "prerequisite exp-f01 has verdict INCONCLUSIVE, not PASS (stated PASS, but pre-flight failed: method-fidelity)"),
        )
        for verdict, preflight, reason in steps:
            with self.subTest(reason=reason):
                if verdict:
                    self.write("experiments/exp-f01/results.md", f"## Verdict: {verdict}\n")
                if preflight:
                    self.write("experiments/exp-f01/preflight.md", preflight + "\n")
                self.assertIn(f"comparison exp-f02 is not eligible for dispatch: {reason} {need}\n",
                              self.refusal("verify-experiment", "exp-f02"))
        self.assertIn(f"no eligible unfinished comparison:\n  exp-f01: finished\n  exp-f02: {steps[-1][2]} {need}\n",
                      self.refusal("eligible-experiments"))

    def test_a_study_wide_refusal_names_its_reason_for_every_comparison(self):
        self.write("methods-dependencies.json", '{"exp-f01":[],"exp-f02":[]}')
        self.invoke("plan")
        unapproved = ("the current methods revision has no automatic approval; "
                      "run `methods_review.py approve-auto RUN` (WORKFLOW.md Step 8)")
        self.assertIn(f"comparison exp-f01 is not eligible for dispatch: {unapproved}\n",
                      self.refusal("verify-experiment", "exp-f01"))
        self.assertIn(f"no eligible unfinished comparison:\n  exp-f01, exp-f02: {unapproved}\n",
                      self.refusal("eligible-experiments"))
        self.env["DECISION"] = "stop"
        self.revise_plan("Repeat on a new split with a second seed.")
        self.assertIn("comparison exp-f01 is not eligible for dispatch: the last plan review round decided stop "
                      "(assumption-challenger, mentor-review, pre-mortem); no comparison starts until a later plan "
                      "round decides otherwise\n", self.refusal("verify-experiment", "exp-f01"))

    def test_an_interactive_refusal_asks_for_titus_approval(self):
        self.mode("interactive")
        self.write("methods-dependencies.json", '{"exp-f01":[],"exp-f02":[]}')
        revision = self.invoke("plan")
        self.assertIn(f"comparison exp-f01 is not eligible for dispatch: Titus has not approved the current methods "
                      f"revision {revision}; it needs his explicit approval (WORKFLOW.md Step 7)\n",
                      self.refusal("verify-experiment", "exp-f01"))

    def test_a_scoped_refusal_names_the_changed_plan_and_its_findings(self):
        self.env["RESEARCHER_MAX_REVIEW_ROUNDS"] = "4"
        self.write("methods-dependencies.json", '{"exp-f01":[],"exp-f02":[]}')
        self.invoke("plan")
        self.invoke("approve-auto")
        self.env.update(DECISION="revise", COMPARISONS="exp-f02", SOURCES="experiments/exp-f02/plan.md")
        self.revise_plan("Changed downstream measurement.")
        self.invoke("approve-auto", code=3)
        self.assertIn("comparison exp-f02 is not eligible for dispatch: the automatic approval of the current methods "
                      "revision asks for revision, and the earlier approval does not admit exp-f02: open blocking plan "
                      "and approval findings plan-4, plan-5, plan-6, approval-2 concern exp-f02; answer them with "
                      "`methods_review.py respond`, and they stop blocking once a later plan or approval round resolves "
                      "them; the plan of exp-f02 changed since the earlier approved revision\n",
                      self.refusal("verify-experiment", "exp-f02"))
        self.write("method-spec.md", "Estimate a difference in held-out loss.")
        self.assertIn("comparison exp-f01 is not eligible for dispatch: the current methods revision has no automatic "
                      "approval, and the last plan review round did not review it; run `methods_review.py plan RUN`\n",
                      self.refusal("verify-experiment", "exp-f01"))
        self.env["SOURCES"] = "method-spec.md"
        self.invoke("plan")
        self.invoke("approve-auto", code=3)
        self.assertIn("comparison exp-f01 is not eligible for dispatch: the automatic approval of the current methods "
                      "revision asks for revision, and inputs other than comparison plans changed since the earlier "
                      "approved revision (method-spec.md); answer its blocking findings and revise the plan for another "
                      "review round (WORKFLOW.md Steps 6 to 8)\n",
                      self.refusal("verify-experiment", "exp-f01"))

    def test_legacy_dispatch_honors_a_recorded_study_stop(self):
        self.invoke("plan")
        self.invoke("approve-auto")
        self.write("methods-stop.md", "Titus stopped the study.")
        self.invoke("verify", code=1)
        self.invoke("verify-experiment", "exp-f01", "--start", code=1)
        self.assertFalse((self.run / "experiments/exp-f01/started").exists())

    def test_scoped_dispatch_respects_an_earlier_human_handoff(self):
        self.write("methods-dependencies.json", '{"exp-f01":[],"exp-f02":[]}')
        approved = self.invoke("plan")
        self.mode("interactive")
        self.invoke("approve-human", approved)
        self.env.update(DECISION="revise", COMPARISONS="exp-f02", SOURCES="experiments/exp-f02/plan.md")
        self.revise_plan("Changed downstream measurement.")
        self.invoke("verify-experiment", "exp-f01", "--start")
        self.write("experiments/exp-f01/results.md", "## Verdict: PASS\n")
        self.env["DECISION"] = "approve"
        self.invoke("evidence")
        self.assertIn("Verified prospective dispatch for exp-f01", self.records()[-1]["prompt"])

    def test_check_methods_brief_before_asking_for_approval(self):
        brief = ("Should the new wording change the score? See [the methods](method-spec.md).\n"
                 "## exp-f01\nSubject sees: Choose the larger number, 17 or 71.\n"
                 "Counted: Fraction choosing 71.\n"
                 "## exp-f02\nSubject sees: Choose the larger number, 19 or 91.\n"
                 "Counted: Fraction choosing 91 on the held-out split.\n")
        invalid = [
            (brief.replace("Subject sees: Choose the larger number, 19 or 91.", "Subject sees:"), "exp-f02"),
            (brief.split("## exp-f02")[0], "exp-f02"),
            (brief + "\n" + (self.run / "experiments/exp-f01/plan.md").read_text(), "exp-f01/plan.md"),
            (brief + "\n" + (self.run / "method-spec.md").read_text(), "method-spec.md"),
            (brief + "Full text of the protocol. " * 1000, "words"),
        ]
        self.write("methods-brief.md", brief)
        self.invoke("check-brief")
        for draft, message in invalid:
            with self.subTest(message=message):
                self.write("methods-brief.md", draft)
                proc = subprocess.run([sys.executable, SCRIPT, "check-brief", self.run],
                                      env=self.env, capture_output=True, text=True)
                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertIn(message, proc.stderr)
        self.assertFalse(self.records())

    def test_check_methods_brief_for_studies_without_subjects(self):
        examples = (
            ("document", 'Document row: clause="delivery within 30 days", code="deadline".',
             "Agreement between two independent document coders."),
            ("observation", "Observation: arrival=09:00, service_started=09:04.",
             "Median waiting time in minutes."),
            ("simulation", "Simulation input: arrival_rate=2/min, service_rate=3/min, seed=17.",
             "Mean queue length over the simulated hour."),
        )
        for kind, example, measurement in examples:
            for example_label, measurement_label in (
                    ("Example", "Measured"), ("Example", "Counted"), ("Subject sees", "Measured")):
                with self.subTest(kind=kind, labels=(example_label, measurement_label)):
                    blocks = [f"## {experiment}\n{example_label}: {example}\n"
                              f"{measurement_label}: {measurement}\n"
                              for experiment in ("exp-f01", "exp-f02")]
                    brief = ("Which comparison changes the decision? See [the methods](method-spec.md).\n"
                             + "".join(blocks))
                    self.write("methods-brief.md", brief)
                    self.invoke("check-brief")
                    for block in blocks:
                        for line in (f"{example_label}: {example}", f"{measurement_label}: {measurement}"):
                            empty = block.replace(line, line.split(":", 1)[0] + ":")
                            self.write("methods-brief.md", brief.replace(block, empty))
                            self.invoke("check-brief", code=1)
        self.assertFalse(self.records())

    def test_independent_plan_reviews_and_bound_auto_approval(self):
        self.invoke("verify", code=1)
        self.invoke("approve-auto", code=1)
        rev = self.invoke("plan")
        # Persisted autonomous plan identifiers must survive a handoff to a human.
        self.assertEqual(rev, "d52f66df9cd42df3f0c9b70a16498126e6b8a1afa71bed345fe1c49fb1c15f5d")
        self.assertEqual(rev, self.invoke("plan"))
        calls = self.records()
        self.assertEqual(len(calls), 3)
        self.assertEqual(len({c["prompt"] for c in calls}), 3)
        for call in calls:
            self.assertIn("Paired checkpoints", call["prompt"])
            self.assertNotIn("Scope justified", call["prompt"])
            args = call["args"]
            self.assertIn("--ephemeral", args)
            self.assertEqual(args[args.index("--sandbox") + 1], "read-only")
            self.assertEqual(args[args.index("--model") + 1], "gpt-6.2-sol")
            self.assertIn('model_reasoning_effort="xhigh"', args)
            self.assertIn("shell_tool", args)
            self.assertIn("multi_agent_v2", args)
        self.assertEqual(self.invoke("approve-auto"), rev)
        self.assertIn("Scope justified", self.records()[3]["prompt"])
        self.assertEqual(self.invoke("verify"), rev)
        self.invoke("approve-human", rev, code=1)
        self.assertEqual(len(self.records()), 4)
        stored = json.loads((self.run / "reviews/approval" / f"{rev}.json").read_text())
        self.assertEqual(stored["reviews"][0]["usage"][0]["input_tokens"], 20)
        self.assertGreaterEqual(stored["reviews"][0]["elapsed_seconds"], 0)

        self.write("methods-order.json", '["exp-f02", "exp-f01"]')
        self.invoke("verify", code=1)
        self.write("methods-order.json", '["exp-f01", "exp-f02"]')
        self.write("experiments/exp-f02/plan.md", "Different comparison")
        self.invoke("verify", code=1)
        frozen = json.loads((self.run / "reviews/plan" / f"{rev}.json").read_text())["methods"]
        self.assertEqual(frozen["experiments/exp-f02/plan.md"], "Repeat on a new split.")
        self.assertEqual(frozen["success-criteria.md"], (self.run / "success-criteria.md").read_text())
        self.assertNotIn("study", frozen)
        self.write("methods-order.json", '["exp-f01"]')
        self.invoke("plan", code=1)
        self.write("methods-order.json", '["exp-f01","exp-f01","exp-f02"]')
        self.invoke("plan", code=1)

    def test_interactive_approver_must_identify_exact_revision(self):
        self.mode("interactive")
        self.env["DECISION"] = "revise"
        rev = self.invoke("plan")
        self.invoke("approve-auto", code=1)
        self.invoke("approve-human", "older", code=1)
        self.invoke("approve-human", rev)
        self.invoke("verify")
        self.write("prior/success-criteria.md", "New inherited anchor")
        self.invoke("verify", code=1)
        self.assertEqual(len(self.records()), 3)

    def test_human_can_approve_unchanged_autonomous_panel(self):
        rev = self.invoke("plan")
        self.invoke("approve-auto")
        auto_path = self.run / "reviews/approval" / f"{rev}.json"
        original = auto_path.read_bytes()

        self.mode("interactive")
        self.invoke("verify", code=1)
        self.invoke("approve-auto", code=1)
        self.assertEqual(self.invoke("approve-human", rev), rev)
        self.assertEqual(self.invoke("verify"), rev)
        self.assertEqual(auto_path.read_bytes(), original)
        self.assertEqual(len(self.records()), 4)
        self.write("experiments/exp-f01/results.md", "## Verdict: PASS")
        self.invoke("evidence")
        self.assertIn("Explicit approval of this revision.", self.records()[-1]["prompt"])

        self.mode("autonomous")
        self.assertEqual(self.invoke("verify"), rev)
        self.assertEqual(auto_path.read_bytes(), original)

    def test_human_handoff_requires_the_identical_reviewed_methods(self):
        rev = self.invoke("plan")
        self.mode("interactive")
        self.write("success-criteria.md", "Use a different effect threshold.")
        self.invoke("approve-human", rev, code=1)
        self.invoke("verify", code=1)

        self.write("success-criteria.md", "Effects beyond 2 percentage points count.")
        self.assertEqual(self.invoke("approve-human", rev), rev)
        self.write("state.md", (self.run / "state.md").read_text().replace("topic: calibration", "topic: another study"))
        self.invoke("verify", code=1)
        self.mode("autonomous")
        self.invoke("verify", code=1)
        self.assertEqual(len(self.records()), 3)

    def test_rejected_or_incomplete_approval_never_allows_execution(self):
        self.env["FAIL_PROVIDER"] = "1"
        self.invoke("plan", code=1)
        self.invoke("approve-auto", code=1)
        del self.env["FAIL_PROVIDER"]
        self.env["BAD_RESPONSE"] = "1"
        self.invoke("plan", code=1)
        del self.env["BAD_RESPONSE"]
        self.invoke("plan")
        self.env["DECISION"] = "stop"
        self.invoke("approve-auto", code=4)
        self.invoke("verify", code=4)

    def test_evidence_and_report_revisions(self):
        self.write("experiments/exp-f01/results.md", "Measured 2 pp on one pilot.")
        self.write("experiments/exp-f01/run.log", "seed 0, n = 20")
        self.env["DECISION"] = "revise"
        self.invoke("evidence", code=3)
        self.assertIn("revise", self.invoke("verify-evidence"))
        self.write("experiments/exp-f01/run.log", "seed 0, n = 10")
        self.invoke("verify-evidence", code=1)
        self.write("briefing.md", "Not enough evidence for a conclusion.")
        self.invoke("presentation", code=1)
        self.write("review-figures.json", '{"figures":[],"reason":""}')
        self.invoke("presentation", code=1)
        self.write("review-figures.json", '{"figures":["paper/figures/primary.png"],"reason":""}')
        self.write("paper/figures/primary.png", "figure bytes")
        self.invoke("presentation", code=3)
        self.invoke("verify-presentation", code=3)
        self.write("briefing.md", "One development seed. The primary trial did not run.")
        self.env["DECISION"] = "approve"
        self.invoke("presentation")
        self.invoke("verify-presentation")
        args = self.records()[-1]["args"]
        self.assertTrue((self.run / "paper/figures/primary.png").samefile(args[args.index("--image") + 1]))
        self.write("paper/figures/primary.png", "changed")
        self.invoke("verify-presentation", code=1)
        self.write("review-figures.json", '{"figures":["../external.png"],"reason":""}')
        self.invoke("presentation", code=1)

    def test_historical_observations_can_be_audited_without_prospective_approval(self):
        (self.run / "methods-order.json").unlink()
        self.write("experiments/exp-f01/results.md", "Pilot measured 18/20.")
        self.invoke("evidence")
        self.assertIn("Prospective agreement cannot be verified", self.records()[0]["prompt"])
        self.assertIn("Missing from this run", self.records()[0]["prompt"])
        self.invoke("verify-evidence")
        self.invoke("verify", code=1)
        self.write("briefing.md", "Historical pilot only.")
        self.write("review-figures.json", '{"figures":[],"reason":"This note records a method change."}')
        self.invoke("presentation")
        self.assertIn("reviews/evidence/", self.records()[-1]["prompt"])

    def test_partial_diagnostic_can_be_read_without_experiments_or_paper(self):
        (self.run / "methods-order.json").unlink()
        self.write("next-steps.md", "Stopped at study design.")
        self.invoke("presentation")
        self.invoke("verify-presentation")
        self.invoke("verify", code=1)
    def test_evidence_preserves_approval_timing_and_allows_retrospective_review(self):
        self.write("experiments/exp-f01/results.md", "Pilot observed before an amendment.")
        revision = self.invoke("plan")
        self.invoke("approve-auto")
        approval = json.loads((self.run / "reviews/approval" / f"{revision}.json").read_text())
        self.assertEqual(approval["results_already_present"], ["exp-f01"])
        self.write("experiments/exp-f02/results.md", "Confirmation after approval.")
        self.invoke("verify")
        self.invoke("evidence")
        self.assertIn("results_already_present", self.records()[-1]["prompt"])
        self.write("methods-order.json", '["exp-f02"]')
        self.invoke("verify", code=1)
        self.invoke("evidence")
        self.assertIn("Prospective agreement cannot be verified", self.records()[-1]["prompt"])

    def test_later_rounds_see_earlier_findings_and_the_hub_responses(self):
        self.draft("Muon leaks least.")
        self.env["DECISION"] = "revise"
        self.invoke("presentation", code=3)
        finding = self.ledger("presentation")["findings"][0]
        check = finding["events"][-1]
        self.assertEqual((finding["id"], check["status"], check["blocking"]), ("presentation-1", "open", True))
        self.invoke("respond", "presentation", "presentation-1", "fixed", "Headline now gives the pooled gap")
        self.draft("Muon leaks 12.5 points less at zero safe examples.")
        self.env["DECISION"] = "approve"
        self.invoke("presentation")
        second = self.records()[-1]
        self.assertEqual(second["schema"]["properties"]["rechecks"]["required"], ["presentation-1"])
        self.assertIn("Headline now gives the pooled gap", second["prompt"])
        self.assertIn("Round 2 of at most 3", second["prompt"])
        self.assertIn('"changed": ["briefing.md"]', second["prompt"])
        finding = self.ledger("presentation")["findings"][0]
        self.assertEqual(finding["events"][-1]["status"], "resolved")
        self.assertEqual([event["by"] for event in finding["events"]], ["reviewer", "hub", "reviewer"])

    def test_only_blocking_findings_withhold_a_draft(self):
        self.env["RESEARCHER_MAX_REVIEW_ROUNDS"] = "5"
        self.draft("Draft one.")
        self.env.update(DECISION="revise", BLOCKING="false")
        revision = self.invoke("presentation")
        receipt = json.loads((self.run / "reviews/presentation" / f"{revision}.json").read_text())["reviews"][0]
        self.assertEqual((receipt["decision"], receipt["stated_decision"]), ("approve", "revise"))
        self.assertFalse(receipt["findings"][0]["blocking"])
        self.draft("Draft two.")
        self.env.update(DECISION="approve", RECHECK="open", BLOCKING="true")
        self.invoke("presentation", code=3)
        self.draft("Draft three.")
        self.env.update(RECHECK="open", BLOCKING="false")
        self.invoke("presentation", code=3)

    def test_round_cap_ends_each_loop_until_a_new_cycle(self):
        self.env.update(RESEARCHER_MAX_REVIEW_ROUNDS="2", DECISION="revise", RECHECK="open")
        self.draft("Draft one.")
        self.invoke("presentation", code=3)
        self.draft("Draft two.")
        # The last round of the cycle still asks for revision: its exit is the stage's exit at the cap.
        last = self.invoke("presentation", code=5)
        self.assertIn("This is the last round", self.records()[-1]["prompt"])
        self.assertEqual(self.invoke("presentation", code=5), last)
        self.assertEqual(self.invoke("verify-presentation", code=5), last)
        self.draft("Draft three.")
        self.assertEqual(self.invoke("presentation", code=5), last)
        self.assertEqual(len(self.records()), 2)
        self.invoke("presentation", "--new-cycle", "Titus asked for one more pass (mail 12)", code=3)
        rounds = self.ledger("presentation")["rounds"]
        self.assertEqual([(r["round"], r["cycle"]) for r in rounds], [(1, 1), (2, 1), (3, 2)])
        self.assertEqual(rounds[2]["cycle_reason"], "Titus asked for one more pass (mail 12)")
        self.invoke("presentation", "--new-cycle", "again", code=1)
        self.invoke("evidence", "--new-cycle", "no cap here", code=2)

    def test_receipts_recorded_after_the_capped_reading_leave_the_draft_it_read(self):
        self.env.update(RESEARCHER_MAX_REVIEW_ROUNDS="1", DECISION="revise")
        self.write("experiments/exp-f01/results.md", "Measured 2 pp on one pilot.")
        self.draft("One pilot measured 2 pp.")
        last = self.invoke("presentation", code=5)
        # The runner's release-time evidence round adds its receipt to the presentation packet.
        self.invoke("evidence", code=3)
        calls = len(self.records())
        self.assertEqual(self.invoke("presentation", code=5), last)
        self.assertEqual(self.invoke("verify-presentation", code=5), last)
        self.assertEqual(len(self.records()), calls)
        report = json.loads(self.invoke("cap-findings"))
        self.assertEqual(report["ids"], ["presentation-1", "evidence-1"])
        self.assertIn("- **evidence-1** (Split)", report["markdown"])
        self.assertIn("reviews/evidence/", report["markdown"])
        self.assertIn("presentation-1 (Split); and, from the evidence review recorded after its last round, "
                      "evidence-1 (Split)", report["notes"][0])
        # A change to the draft itself is not the draft the reader read.
        self.write("briefing.md", "One pilot measured 2 pp, edited after the last reading.")
        self.invoke("verify-presentation", code=1)
        self.assertEqual(self.invoke("presentation", code=5), last)
        self.assertEqual(json.loads(self.invoke("cap-findings"))["ids"], [])

    def test_an_approved_capped_reading_carries_the_findings_of_a_later_evidence_round(self):
        self.env.update(RESEARCHER_MAX_REVIEW_ROUNDS="1", DECISION="approve")
        self.write("experiments/exp-f01/results.md", "Measured 2 pp on one pilot.")
        self.draft("One pilot measured 2 pp.")
        last = self.invoke("presentation")
        self.env["DECISION"] = "revise"
        self.invoke("evidence", code=3)
        self.assertEqual(self.invoke("presentation"), last)
        self.assertEqual(self.invoke("verify-presentation"), last)
        report = json.loads(self.invoke("cap-findings"))
        self.assertEqual(report["ids"], ["evidence-1"])
        self.assertIn("The final reader approved this draft", report["markdown"])

    def test_plan_cap_exit_approves_the_last_reviewed_revision_once_restored(self):
        self.env.update(RESEARCHER_MAX_REVIEW_ROUNDS="1", DECISION="revise")
        reviewed = self.invoke("plan")
        self.invoke("plan")
        self.write("experiments/exp-f02/plan.md", "Repeat on a new split with a second seed.")
        self.assertEqual(self.invoke("plan", code=5), reviewed)
        self.invoke("approve-auto", code=1)
        methods = json.loads((self.run / "reviews/plan" / f"{reviewed}.json").read_text())["methods"]
        for name, text in methods.items():
            self.write(name, text)
        self.env["DECISION"] = "approve"
        self.assertEqual(self.invoke("approve-auto"), reviewed)
        self.assertIn("Review ledger of the plan stage", self.records()[-1]["prompt"])
        self.assertEqual(self.invoke("verify"), reviewed)

    def test_final_reader_sees_the_evidence_ledger(self):
        self.write("experiments/exp-f01/results.md", "Measured 2 pp on one pilot.")
        self.env["DECISION"] = "revise"
        self.invoke("evidence", code=3)
        self.draft("One pilot measured 2 pp.")
        self.env["DECISION"] = "approve"
        self.invoke("presentation")
        prompt = self.records()[-1]["prompt"]
        self.assertIn("Review ledger of the evidence stage", prompt)
        self.assertIn('"evidence-1"', prompt)
        self.assertNotIn("Review ledger of the presentation stage", prompt)

    def test_hub_responses_name_a_recorded_open_finding(self):
        self.draft("Draft one.")
        self.env["DECISION"] = "revise"
        self.invoke("presentation", code=3)
        self.invoke("respond", "presentation", "presentation-9", "fixed", "Moved", code=1)
        self.invoke("respond", "presentation", "presentation-1", "fixed", " ", code=1)
        self.invoke("respond", "presentation", "presentation-1", "ignored", "Moved", code=2)
        self.invoke("respond", "plan", "presentation-1", "fixed", "Moved", code=1)
        self.invoke("respond", "presentation", "presentation-1", "limit", "Stated under Limits in briefing.md")
        self.draft("Draft two, with limits.")
        self.env["DECISION"] = "approve"
        self.invoke("presentation")
        self.invoke("respond", "presentation", "presentation-1", "declined", "Settled", code=1)
        events = self.ledger("presentation")["findings"][0]["events"]
        self.assertEqual(events[1]["response"], "limit")
        self.assertEqual(events[1]["after_round"], 1)

    def test_a_settled_finding_reopens_only_as_a_linked_new_finding(self):
        self.env["RESEARCHER_MAX_REVIEW_ROUNDS"] = "5"
        self.draft("Draft one.")
        self.env["DECISION"] = "revise"
        self.invoke("presentation", code=3)
        self.draft("Draft two.")
        self.env["DECISION"] = "approve"
        self.invoke("presentation")
        self.draft("Draft three.")
        self.env.update(DECISION="revise", REOPENS="presentation-1")
        self.invoke("presentation", code=3)
        schema = self.records()[-1]["schema"]["properties"]["new_findings"]["items"]["properties"]["reopens"]
        self.assertEqual(schema["enum"], ["", "presentation-1"])
        reopened = self.ledger("presentation")["findings"][-1]
        self.assertEqual((reopened["id"], reopened["reopens"]), ("presentation-3", "presentation-1"))

    def test_each_plan_critic_rechecks_its_own_findings_and_sees_the_others(self):
        self.env["DECISION"] = "revise"
        self.invoke("plan")
        owners = {f["id"]: f["role"] for f in self.ledger("plan")["findings"]}
        self.assertEqual(owners, {"plan-1": "assumption-challenger", "plan-2": "mentor-review", "plan-3": "pre-mortem"})
        self.write("experiments/exp-f02/plan.md", "Repeat on a new split with a second seed.")
        self.invoke("plan")
        later = self.records()[3:]
        self.assertEqual(sorted(c["schema"]["properties"]["rechecks"]["required"][0] for c in later),
                         ["plan-1", "plan-2", "plan-3"])
        for call in later:
            for finding in owners:
                self.assertIn(f'"{finding}"', call["prompt"])

    def revise_plan(self, text):
        self.write("experiments/exp-f02/plan.md", text)
        return self.invoke("plan")

    def test_approver_revision_below_the_cap_starts_a_new_plan_cycle(self):
        self.env["DECISION"] = "revise"
        self.invoke("plan")
        self.env["RECHECK"] = "resolved"
        self.revise_plan("Repeat on a new split with a second seed.")
        settled = [f["id"] for f in self.ledger("plan")["findings"]
                   if f["events"][-1]["status"] == "resolved"]
        self.assertEqual(settled, ["plan-1", "plan-2", "plan-3"])
        self.invoke("approve-auto", code=3)
        schema = self.records()[-1]["schema"]["properties"]["new_findings"]["items"]["properties"]
        self.assertEqual(schema["reopens"]["enum"], ["", "plan-1", "plan-2", "plan-3"])
        self.assertIn("Round 1 of at most 3", self.records()[-1]["prompt"])
        self.assertEqual(self.ledger("plan")["pending_cycle"],
                         "the automatic approver requested a revision (approval round 1)")
        self.invoke("approve-auto", code=3)
        self.invoke("respond", "approval", "approval-1", "fixed", "exp-f02 now names its second seed")
        self.env["DECISION"] = "approve"
        self.revise_plan("Repeat on a new split with a second and third seed.")
        rounds = self.ledger("plan")["rounds"]
        self.assertEqual([(r["round"], r["cycle"]) for r in rounds], [(1, 1), (2, 1), (3, 2)])
        self.assertEqual(rounds[2]["cycle_reason"], "the automatic approver requested a revision (approval round 1)")
        self.assertNotIn("pending_cycle", self.ledger("plan"))
        revision = self.invoke("approve-auto")
        self.assertEqual(self.invoke("verify"), revision)

    def test_approver_revision_at_the_cap_admits_the_reviewed_revision(self):
        self.env.update(RESEARCHER_MAX_REVIEW_ROUNDS="2", DECISION="revise", RECHECK="open")
        self.invoke("plan")
        self.invoke("approve-auto", code=3)
        self.invoke("respond", "approval", "approval-1", "limit", "Stated in exp-f02")
        reviewed = self.revise_plan("Repeat on a new split with a second seed.")
        self.assertEqual(self.invoke("approve-auto", code=5), reviewed)
        self.assertIn("This is the last approval round", self.records()[-1]["prompt"])
        calls = len(self.records())
        self.assertEqual(self.invoke("approve-auto", code=5), reviewed)
        self.assertEqual(self.invoke("verify"), reviewed)
        self.assertNotIn("pending_cycle", self.ledger("plan"))
        report = json.loads(self.invoke("cap-findings"))
        self.assertEqual(report["ids"][:2], ["approval-1", "approval-2"])
        self.assertIn("plan-1", report["ids"])
        self.assertIn("Methods approval at its round cap", report["markdown"])
        self.assertIn("approval-2 (Split)", report["notes"][0])
        # The evidence critic is told why execution went ahead.
        self.write("experiments/exp-f01/results.md", "Measured 2 pp on one pilot.")
        self.invoke("evidence", code=3)
        self.assertIn("still asked for revision in its last round", self.records()[-1]["prompt"])
        # No further approval round: an edited plan must go back to the reviewed one.
        self.write("experiments/exp-f02/plan.md", "Something else.")
        self.invoke("verify", code=1)
        self.assertEqual(len(self.records()), calls + 1)
        # The approver's open findings are still listed for the report after the edit.
        self.assertEqual(json.loads(self.invoke("cap-findings"))["ids"][:2], ["approval-1", "approval-2"])

    def test_cap_findings_preserve_human_authority_after_an_automatic_cap(self):
        self.env.update(RESEARCHER_MAX_REVIEW_ROUNDS="1", DECISION="revise")
        rev = self.invoke("plan")
        self.assertEqual(self.invoke("approve-auto", code=5), rev)
        self.mode("interactive")
        self.invoke("verify", code=1)
        self.assertEqual(self.invoke("approve-human", rev), rev)
        self.assertEqual(self.invoke("verify"), rev)

        report = json.loads(self.invoke("cap-findings"))
        self.assertIn("Titus explicitly approved", report["markdown"])
        self.assertIn("Titus explicitly approved", report["notes"][0])
        self.assertNotIn("experiments ran", report["markdown"])
        self.assertIn("approval-1", report["ids"])
        self.assertIn("plan-1", report["ids"])

        handoff = self.run / "reviews/approval" / f"{rev}.human.json"
        saved = handoff.read_text()
        self.mode("autonomous")
        self.assertEqual(self.invoke("verify"), rev)
        report = json.loads(self.invoke("cap-findings"))
        self.assertIn("The cap permits autonomous execution", report["markdown"])
        self.assertNotIn("Titus explicitly approved", report["markdown"])
        self.mode("interactive")
        handoff.write_text(saved.replace('"human"', '"auto"'))
        self.invoke("verify", code=1)
        report = json.loads(self.invoke("cap-findings"))
        self.assertIn("Human approval could not be verified", report["markdown"])
        self.assertNotIn("Titus explicitly approved", report["markdown"])
        self.assertNotIn("experiments ran", report["markdown"])
        self.assertIn("approval-1", report["ids"])

    def test_scoped_cap_admits_the_reviewed_plan_with_its_dependencies_and_limitations(self):
        self.write("methods-dependencies.json", '{"exp-f01":[],"exp-f02":["exp-f01"]}')
        self.env.update(RESEARCHER_MAX_REVIEW_ROUNDS="3", DECISION="revise", RECHECK="open")
        self.invoke("plan")
        for i in (1, 2):
            self.invoke("approve-auto", code=3)
            self.invoke("verify-experiment", "exp-f01", code=1)
            self.revise_plan(f"Refine the second comparison after round {i}.")
        revision = self.invoke("approve-auto", code=5)
        self.assertEqual(self.invoke("verify"), revision)
        self.assertEqual(self.invoke("eligible-experiments"), "exp-f01")
        self.assertIn("approval-3", json.loads(self.invoke("cap-findings"))["ids"])
        self.invoke("verify-experiment", "exp-f02", "--start", code=1)
        self.invoke("verify-experiment", "exp-f01", "--start")
        self.write("experiments/exp-f01/results.md", "## Verdict: PASS\n")
        self.invoke("verify-experiment", "exp-f02", code=1)
        self.write("experiments/exp-f01/preflight.md", "| method-fidelity | PASS | fixture |\n")
        self.env.update(DECISION="approve")
        self.invoke("evidence")
        self.assertIn("Verified prospective dispatch for exp-f01", self.records()[-1]["prompt"])
        self.assertIn("still asked for revision in its last round", self.records()[-1]["prompt"])
        self.invoke("verify-experiment", "exp-f02")
        self.write("experiments/exp-f02/plan.md", "This change has never been reviewed.")
        self.invoke("verify-experiment", "exp-f02", "--start", code=1)

        # Further methods review cannot invalidate the receipt that admitted an earlier launch.
        self.env.update(RESEARCHER_MAX_REVIEW_ROUNDS="4", RECHECK="resolved")
        self.invoke("plan")
        self.invoke("approve-auto")
        self.invoke("evidence")
        self.assertIn("Verified prospective dispatch for exp-f01", self.records()[-1]["prompt"])

    def test_a_stop_at_the_cap_still_stops(self):
        self.env.update(RESEARCHER_MAX_REVIEW_ROUNDS="1", DECISION="stop")
        self.invoke("plan")
        self.invoke("approve-auto", code=4)
        self.invoke("verify", code=4)
        self.assertEqual(json.loads(self.invoke("cap-findings"))["ids"], [])

    def test_a_reviewer_blocks_on_at_most_three_new_findings_a_round(self):
        self.env.update(DECISION="revise", NEW_COUNT="5")
        self.invoke("plan")
        findings = [f for f in self.ledger("plan")["findings"] if f["role"] == "pre-mortem"]
        events = [f["events"][-1] for f in findings]
        self.assertEqual([e["blocking"] for e in events], [True, True, True, False, False])
        self.assertTrue(all(e["stated_blocking"] for e in events[3:]))
        self.assertIn("at most that many new findings", events[3]["demoted"])
        self.assertIn("At most 3 of your new findings in this round can block", self.records()[0]["prompt"])
        receipt = json.loads(next((self.run / "reviews" / "plan").glob("[0-9a-f]*.json")).read_text())
        self.assertEqual({r["decision"] for r in receipt["reviews"]}, {"revise"})

    def test_a_plan_longer_than_the_science_budget_is_not_reviewed(self):
        self.write("experiments/exp-f02/plan.md", "word " * 601)
        proc = subprocess.run([sys.executable, SCRIPT, "plan", self.run], env=self.env, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn("experiments/exp-f02/plan.md has 601", proc.stderr)
        self.assertEqual(self.records(), [])
        self.write("experiments/exp-f02/plan.md", "word " * 600)
        self.write("tool-check.md", "The grader API echoes the model alias.")
        self.invoke("plan")
        self.assertEqual(len(self.records()), 3)
        self.assertIn("The grader API echoes the model alias.", self.records()[0]["prompt"])

    def test_a_later_round_blocks_only_on_changed_material(self):
        self.draft("Draft one.")
        self.env["DECISION"] = "revise"
        self.invoke("presentation", code=3)
        self.invoke("respond", "presentation", "presentation-1", "fixed", "Reworded")
        # Round 2: a new blocking finding on review-figures.json, which round 1 reviewed unchanged.
        self.write("briefing.md", "Draft two.")
        self.env.update(RECHECK="resolved", SOURCES="review-figures.json")
        self.invoke("presentation")
        prompt = self.records()[-1]["prompt"]
        self.assertIn('"changed": ["briefing.md"]', prompt)
        self.assertIn('"unchanged": [', prompt)
        certified = self.ledger("presentation")["findings"][1]
        event = certified["events"][-1]
        self.assertEqual((certified["id"], event["blocking"], event["stated_blocking"]), ("presentation-2", False, True))
        self.assertIn("certified range", event["demoted"])
        self.assertEqual(certified["sources"], ["review-figures.json"])
        # Round 3: one on the changed briefing blocks; a re-check cannot make the certified one blocking.
        self.write("briefing.md", "Draft three.")
        self.env.update(RECHECK="open", SOURCES="briefing.md")
        self.invoke("presentation", code=5)
        findings = {f["id"]: f["events"][-1] for f in self.ledger("presentation")["findings"]}
        self.assertFalse(findings["presentation-2"]["blocking"])
        self.assertTrue(findings["presentation-3"]["blocking"])
        # A finding that reopens a settled one blocks whatever its sources.
        self.env.update(RESEARCHER_MAX_REVIEW_ROUNDS="5", SOURCES="", REOPENS="presentation-1")
        self.write("briefing.md", "Draft four.")
        self.invoke("presentation", code=3)
        self.assertTrue(self.ledger("presentation")["findings"][-1]["events"][-1]["blocking"])

    def test_sources_must_name_reviewed_inputs(self):
        self.draft("Draft one.")
        self.env.update(DECISION="revise", SOURCES="no-such-file.md")
        self.invoke("presentation", code=1)

    def declined_run(self, rounds, cap=3):
        """A run that an older rule stopped after `rounds` approval rounds asking for revision."""
        self.env.update(RESEARCHER_MAX_REVIEW_ROUNDS=str(cap), DECISION="revise")
        self.invoke("plan")
        for n in range(rounds):
            if n:
                self.revise_plan(f"Repeat on a new split, revision {n}.")
            revision = self.invoke("approve-auto", code=5 if n + 1 >= cap else 3)
        self.write("methods-stop.md", "Stopped at the one-revision limit.")
        self.write("audit/results-audit.md", "NO-EXPERIMENTS")
        self.write("paper/paper.tex", "Protocol only.")
        self.write("next-steps.md", "Apply the repairs.")
        self.draft("Declined before execution.")
        self.invoke("presentation", code=3)
        self.write("success-criteria.md", "Edited by the report step.")
        return revision

    def test_reopen_supersedes_a_stop_from_the_old_revision_limit(self):
        revision = self.declined_run(2)
        calls = len(self.records())
        result = json.loads(self.invoke("reopen-declined"))
        self.assertTrue(result["reopened"])
        self.assertEqual((result["revision"], result["approval_rounds"], result["at_cap"]), (revision, 2, False))
        self.assertEqual(result["restored"], ["success-criteria.md"])
        history = self.run / result["moved_to"]
        for name in ("methods-stop.md", "briefing.md", "next-steps.md", "review-figures.json", "paper/paper.tex",
                     "audit/results-audit.md"):
            self.assertTrue((history / name).is_file(), name)
            self.assertFalse((self.run / name).exists(), name)
        self.assertIn("one-revision limit", (history / "README.md").read_text())
        self.assertEqual((self.run / "success-criteria.md").read_text(), "Effects beyond 2 percentage points count.")
        self.assertIn("approval round 2", self.ledger("plan")["pending_cycle"])
        self.assertIn("superseded", self.ledger("presentation")["pending_cycle"])
        # Step 8 takes the approver's last decision again: a revision below the cap.
        self.assertEqual(self.invoke("approve-auto", code=3), revision)
        self.assertEqual(len(self.records()), calls)
        self.assertFalse(json.loads(self.invoke("reopen-declined"))["reopened"])

    def test_reopen_at_the_cap_proceeds_with_the_reviewed_revision(self):
        revision = self.declined_run(2, cap=2)
        result = json.loads(self.invoke("reopen-declined"))
        self.assertTrue(result["reopened"] and result["at_cap"])
        self.assertNotIn("pending_cycle", self.ledger("plan"))
        self.assertEqual(self.invoke("approve-auto", code=5), revision)
        self.assertEqual(self.invoke("verify"), revision)

    def finished_capped_amendment(self):
        self.amend_inconclusive_study()
        self.write("experiments/exp-f01/plan.md", "Freeze the amended procedure first.")
        self.write("fresh-lockbox-plan.md", "Check against the exposed cases before scoring.")
        self.env.update(RESEARCHER_MAX_REVIEW_ROUNDS="1", DECISION="revise")
        revision = self.invoke("plan")
        self.invoke("approve-auto", code=5)
        state = self.run / "state.md"
        state.write_text(state.read_text().replace("status: methods_amended", "status: complete")
                         .replace("current_step: 5", "current_step: 11"))
        self.write("methods-stop.md", "Stopped at the amendment approval cap.")
        old_reason = (f"The automatic approver still asked to revise at its round cap (1 rounds); "
                      f"open blocking findings: approval-1 (open-review-findings.md). "
                      f"The cap did not authorize the amended prerequisite on revision {revision}.")
        self.write("run-outcome.json", json.dumps({"status": "complete", "outcome": "no-results", "reasons": [old_reason]}))
        self.draft("Previous report.")
        self.env["DECISION"] = "approve"
        self.invoke("presentation")
        self.write(".email-sent", "First delivery.")
        self.write("email-draft.html", "Original message.")
        self.write("experiment-spend.json", '{"opening_usd":"1.50","operations":{}}')
        self.write(".publish_branch", "existing-branch")
        return revision

    def test_reopen_finished_capped_amendment_keeps_previous_publication_and_charges(self):
        revision = self.finished_capped_amendment()
        request = (self.run / "methods-amendment.json").read_bytes()
        state = self.run / "state.md"
        old_state = state.read_bytes()
        outcome = self.run / "run-outcome.json"
        outcome.write_text(json.dumps({**json.loads(outcome.read_text()), "publish_state": "pushed"}))
        self.assertIn("published branch", json.loads(self.invoke("reopen-declined"))["why"])
        self.write(".repo_url", "https://github.com/example/study/tree/existing-branch")
        # A filesystem error after the old report is archived must allow the same retry.
        blocked = self.run / "superseded" / f"approval-{revision}" / "README.md"
        blocked.mkdir(parents=True)
        self.invoke("reopen-declined", code=1)
        self.assertFalse((self.run / "run-outcome.json").exists())
        self.assertEqual(state.read_bytes(), old_state)
        self.assertTrue((self.run / "methods-stop.md").is_file())
        blocked.rmdir()
        result = json.loads(self.invoke("reopen-declined"))
        self.assertTrue(result["reopened"] and result["at_cap"])
        self.assertEqual(result["revision"], revision)
        history = self.run / result["moved_to"]
        self.assertEqual((history / "state.md").read_bytes(), old_state)
        for name in ("briefing.md", "run-outcome.json", ".email-sent", "email-draft.html", "methods-stop.md"):
            self.assertTrue((history / name).is_file(), name)
            self.assertFalse((self.run / name).exists(), name)
        self.assertIn("current_step: 7", state.read_text())
        self.assertIn("status: methods_reopened", state.read_text())
        self.assertEqual((self.run / "methods-amendment.json").read_bytes(), request)
        self.assertEqual(json.loads((self.run / "experiment-spend.json").read_text())["opening_usd"], "1.50")
        self.assertEqual((self.run / ".publish_branch").read_text(), "existing-branch")
        # If the process stopped after writing state but before the last rename,
        # a retry finishes the transaction and keeps the original snapshots.
        (history / "methods-stop.md").rename(self.run / "methods-stop.md")
        retry = json.loads(self.invoke("reopen-declined"))
        self.assertEqual((retry["reopened"], retry["moved_to"]), (True, result["moved_to"]))
        self.assertEqual((history / "state.md").read_bytes(), old_state)
        self.assertFalse(json.loads(self.invoke("reopen-declined"))["reopened"])

    def test_finished_cap_recovery_preserves_a_later_stop_or_separate_evidence_veto(self):
        revision = self.finished_capped_amendment()
        stop = self.run / "methods-stop.md"
        old_stop = stop.read_text()
        stop.write_text("The owner has now stopped this study.")
        self.assertIn("changed after the final reading", json.loads(self.invoke("reopen-declined"))["why"])
        self.invoke("presentation", "--new-cycle", "Review the owner stop")
        self.assertIn("does not attribute", json.loads(self.invoke("reopen-declined"))["why"])
        stop.write_text(old_stop)
        # Start a fresh reading cycle for the original draft after the operator stop test.
        self.write("briefing.md", "Updated explanation of the original cap stop.")
        self.invoke("presentation", "--new-cycle", "Update the explanation for the reader")
        state = self.run / "state.md"
        old_state = state.read_text()
        state.write_text(old_state.replace("mode: autonomous", "mode: interactive"))
        self.invoke("approve-human", revision)
        state.write_text(old_state)
        self.assertIn("human", json.loads(self.invoke("reopen-declined"))["why"])
        self.write("experiments/exp-f01/results.md", "## Verdict: INCONCLUSIVE\n")
        self.write("audit/results-audit.md", "The evidence cannot support this design.")
        self.env["DECISION"] = "stop"
        self.invoke("evidence", code=4)
        (self.run / "experiments/exp-f01/results.md").unlink()
        self.assertIn("evidence", json.loads(self.invoke("reopen-declined"))["why"])
        self.assertEqual(stop.read_text(), old_stop)

    def test_reopen_finished_study_refuses_revise_below_cap(self):
        self.declined_run(1, cap=3)
        state = self.run / "state.md"
        state.write_text(state.read_text().replace("mode: autonomous", "mode: autonomous\nstatus: complete"))
        self.write("run-outcome.json", '{"status":"complete","outcome":"no-results","counts":{"PLANNED":2}}')
        result = json.loads(self.invoke("reopen-declined"))
        self.assertFalse(result["reopened"])
        self.assertTrue((self.run / "methods-stop.md").is_file())

    def test_reopen_leaves_a_stop_made_after_a_later_plan_review(self):
        # The approver asks for a revision below the cap; the revised plan is reviewed
        # in its new cycle, and the hub then stops for want of a feasible comparison.
        self.env.update(RESEARCHER_MAX_REVIEW_ROUNDS="3", DECISION="revise")
        self.invoke("plan")
        self.invoke("approve-auto", code=3)
        self.revise_plan("Repeat on a new split with a second seed.")
        self.write("methods-stop.md", "No feasible comparison can answer the question.")
        result = json.loads(self.invoke("reopen-declined"))
        self.assertFalse(result["reopened"])
        self.assertIn("revised and reviewed again after approval round 1", result["why"])
        self.assertTrue((self.run / "methods-stop.md").is_file())
        self.assertEqual((self.run / "experiments/exp-f02/plan.md").read_text(),
                         "Repeat on a new split with a second seed.")
        self.assertFalse((self.run / "superseded").exists())

    def test_reopen_leaves_a_stated_stop_or_a_started_experiment(self):
        self.declined_run(1)
        self.write("literature/synthesis.md", "A review added after the approval.")
        self.assertIn("does not keep (literature/synthesis.md)", json.loads(self.invoke("reopen-declined"))["why"])
        (self.run / "literature/synthesis.md").unlink()
        self.mode("interactive")
        self.assertIn("not autonomous", json.loads(self.invoke("reopen-declined"))["why"])
        self.mode("autonomous")
        self.write("experiments/exp-f01/started", "")
        self.assertIn("already started", json.loads(self.invoke("reopen-declined"))["why"])
        (self.run / "experiments/exp-f01/started").unlink()
        approval = self.ledger("approval")
        approval["rounds"][-1]["decisions"]["auto"] = "stop"
        self.write("reviews/approval/ledger.json", json.dumps(approval))
        self.assertIn("not revise", json.loads(self.invoke("reopen-declined"))["why"])
        self.assertTrue((self.run / "methods-stop.md").is_file())

    def test_receipts_recorded_before_the_ledger_still_verify(self):
        self.mode("interactive")
        revision = self.invoke("plan")
        self.assertEqual(revision, "84fc56dd512d7a8851350cca492f29258598dc5d0e6fa69d16cb97f326a1aca7")
        path = self.run / "reviews/plan" / f"{revision}.json"
        receipt = json.loads(path.read_text())
        for report in receipt["reviews"]:
            report["findings"] = [finding["text"] for finding in report["findings"]]
        path.write_text(json.dumps(receipt))
        self.invoke("approve-human", revision)
        self.assertEqual(self.invoke("verify"), revision)

    def test_measurement_repair_requires_a_valid_prior_results_record(self):
        revision = self.invoke("plan")
        self.write("experiments/exp-f02/results.md", "## Verdict: PASS\n")
        self.invoke("approve-auto")
        self.write("experiments/exp-f01/results.md", "## Verdict: INCONCLUSIVE\n")
        self.write("audit/results-audit.md", "The retained measurements could not answer the question.\n")
        receipt_path = self.run / "reviews" / "approval" / f"{revision}.json"
        approved_receipt = receipt_path.read_text()
        receipt = json.loads(approved_receipt)
        key = "results_already_present"
        self.assertEqual(receipt[key], ["exp-f02"])
        del receipt[key]
        malformed = (
            {}, {key: None}, {key: {"exp-f01": False}}, {key: [4]},
            {key: ["exp-unreviewed"]}, {key: ["exp-f02", "exp-f02"]},
        )
        helper = SCRIPT.with_name("measurement_repair.py")
        for fields in malformed:
            with self.subTest(fields=fields):
                receipt_path.write_text(json.dumps(receipt | fields))
                self.invoke("verify")
                result = subprocess.run([sys.executable, helper, self.run, "--reserve", "exp-f01"],
                                        env=self.env, capture_output=True, text=True)
                self.assertEqual(result.returncode, 1, (result.stdout, result.stderr))
                self.assertIn("methods approval lacks a valid prior-results record", result.stderr)
                self.assertFalse((self.run / "audit" / "measurement-repair").exists())
        self.invoke("evidence")
        receipt_path.write_text(approved_receipt)
        result = subprocess.run([sys.executable, helper, self.run, "--reserve", "exp-f01"],
                                env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))

    def amend_inconclusive_study(self):
        self.write("state.md", "---\nmode: autonomous\nstatus: complete\ncurrent_step: 11\n---\n")
        self.write("run-outcome.json", '{"status":"complete","outcome":"no-results"}')
        self.write("experiments/exp-f01/results.md", "## Verdict: INCONCLUSIVE\n")
        request = self.run.parent / "request.json"
        request.write_text(json.dumps({"id": "amended-judge", "experiment": "exp-f01",
                                       "direction": "Revise the judge under the existing criterion.",
                                       "lockbox": "Freeze it before opening a fresh disjoint set."}))
        amend = [sys.executable, SCRIPT.with_name("methods_amendment.py"), self.run, request]
        for arguments in ([], ["--activate"]):
            result = subprocess.run(amend + arguments, env=self.env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_amended_approval_refuses_invalid_prior_result_ids(self):
        self.amend_inconclusive_study()
        self.write("experiments/exp-f01/plan.md", "Freeze the new judge before disclosure.")
        self.write("fresh-lockbox-plan.md", "Freeze a disjoint set before scoring.")
        revision = self.invoke("plan")
        self.invoke("approve-auto")
        self.assertEqual(self.invoke("verify"), revision)
        path = self.run / "reviews" / "approval" / f"{revision}.json"
        receipt = json.loads(path.read_text())
        for earlier in (["exp-unknown"], ["exp-f02", "exp-f02"]):
            with self.subTest(earlier=earlier):
                path.write_text(json.dumps(receipt | {"results_already_present": earlier}))
                self.invoke("verify", code=1)

    def test_amendment_requires_fresh_prospective_approval_and_lockbox_evidence(self):
        self.amend_inconclusive_study()
        self.invoke("plan", code=1)  # The unmodified prerequisite cannot be approved.
        self.write("experiments/exp-f01/plan.md", "Freeze the new judge before disclosure.")
        self.invoke("plan", code=1)  # The reviewed lockbox protocol is required.
        self.write("fresh-lockbox-plan.md", "Source an independent set and check it against both scored sets.")
        criteria = (self.run / "success-criteria.md").read_text()
        archived_criteria = self.run / "superseded/amendment-amended-judge/success-criteria.md"
        archived_criteria.unlink()
        self.invoke("plan", code=1)  # A missing baseline cannot authorize new work.
        archived_criteria.write_text(criteria)
        self.write("success-criteria.md", "A lower threshold.")
        self.invoke("plan", code=1)
        self.write("success-criteria.md", criteria)
        self.invoke("plan")
        target = self.run / "experiments/exp-f01"
        self.write("experiments/exp-f01/started", "")
        self.invoke("approve-auto", code=1)
        (target / "started").unlink()
        self.env.update(RESEARCHER_MAX_REVIEW_ROUNDS="1", DECISION="revise")
        self.invoke("approve-auto", code=5)
        self.assertIn("the experiments run on this revision", self.records()[-1]["prompt"])
        self.invoke("verify")
        self.invoke("verify-experiment", "exp-f01", "--start")
        self.invoke("verify-experiment", "exp-f02", code=1)
        report = json.loads(self.invoke("cap-findings"))
        self.assertIn("approval-1", report["ids"])
        self.assertIn("The cap permits autonomous execution", report["markdown"])
        for verdict in ("PASS", "FAIL", "MIXED", "PARTIAL"):
            with self.subTest(verdict=verdict):
                self.write("experiments/exp-f01/results.md", f"## Verdict: {verdict}\n")
                self.invoke("evidence", code=1)
        self.write("experiments/exp-f01/results.md", "## Verdict: PASS\n")
        self.write("experiments/exp-f01/preflight.md", "| method-fidelity | PASS | fixture |\n")
        self.invoke("verify-experiment", "exp-f02", code=1)
        self.write("experiments/exp-f01/lockbox-provenance.md", "Judge frozen before fresh confirmation disclosure.")
        self.invoke("verify-experiment", "exp-f02")
        self.env["DECISION"] = "approve"
        self.invoke("evidence")
