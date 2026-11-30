"""Exercise the amendment journal without a provider, publication, or compute."""

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from methods_amendment import PENDING, REQUEST, apply, current_amendment, history_for


class AmendmentTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.run = Path(temporary.name)
        self.request = {"id": "new-judge", "experiment": "exp-001",
                        "direction": "Use the original criterion with a revised judge.",
                        "lockbox": "Freeze the judge before opening a new disjoint confirmation set."}
        self.state = "---\nmode: autonomous\nstatus: complete\ncurrent_step: 11\n---\n\nOriginal work.\n"
        self.write("state.md", self.state)
        self.write("run-outcome.json", json.dumps({"status": "complete", "outcome": "no-results"}))
        self.write("success-criteria.md", "The original threshold.\n")
        self.write("experiments/exp-001/plan.md", "Original judge.\n")
        self.write("experiments/exp-001/results.md", "## Verdict: INCONCLUSIVE\n")
        self.write("experiments/exp-001/retained-preparation.jsonl", "Original data.\n")
        self.write("experiments/exp-002/results.md", "An unchanged control.\n")
        self.write("audit/results-audit.md", "Original audit.\n")
        self.write("reviews/plan/old.json", "{}")
        self.write(".email-held", "Original delivery receipt.\n")
        self.write("run-config.json", '{"settings":{"RESEARCHER_COMPUTE_BUDGET_USD":"50"}}')

    def write(self, name, content):
        path = self.run / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)

    def test_interrupted_archive_recovers_without_replacing_history_or_other_work(self):
        rename = Path.rename

        def interrupt(path, destination):
            if path.name == "run-outcome.json":
                raise OSError("simulated interruption")
            return rename(path, destination)

        with patch.object(Path, "rename", interrupt), self.assertRaisesRegex(OSError, "simulated interruption"):
            apply(self.run, self.request, activate=False)
        history = history_for(self.run, self.request)
        self.assertTrue((history / "audit/results-audit.md").is_file())
        self.assertTrue((self.run / PENDING).is_file())
        self.assertEqual((self.run / "state.md").read_text(), self.state)
        with self.assertRaisesRegex(ValueError, "resume the interrupted amendment"):
            apply(self.run, self.request | {"id": "another-amendment"}, activate=False)

        apply(self.run, self.request, activate=False)
        self.assertEqual((self.run / "state.md").read_text(), self.state)
        self.assertTrue((self.run / REQUEST).is_file())
        self.write("run-config.json", '{"settings":{"RESEARCHER_COMPUTE_BUDGET_USD":"100"}}')
        apply(self.run, self.request, activate=True)

        self.assertEqual(current_amendment(self.run), self.request)
        self.assertFalse((self.run / PENDING).exists())
        self.assertIn("current_step: 5", (self.run / "state.md").read_text())
        self.assertIn("Original data.", (history / "experiments/exp-001/retained-preparation.jsonl").read_text())
        self.assertEqual((self.run / "experiments/exp-002/results.md").read_text(), "An unchanged control.\n")
        self.assertIn('"50"', (history / "run-config.json").read_text())
        self.assertIn('"100"', (self.run / "run-config.json").read_text())
        self.assertTrue((history / ".email-held").is_file())
        self.assertTrue((history / "reviews/plan/old.json").is_file())

        self.write("experiments/exp-001/plan.md", "Amended judge.\n")
        apply(self.run, self.request, activate=False)
        self.assertEqual((self.run / "experiments/exp-001/plan.md").read_text(), "Amended judge.\n")
        with self.assertRaisesRegex(ValueError, "already names another request"):
            apply(self.run, self.request | {"direction": "Changed scope."}, activate=False)
        state = (self.run / "state.md").read_text()
        self.write("state.md", state.replace("status: methods_amended", "status: complete"))
        with self.assertRaisesRegex(ValueError, "already finished"):
            apply(self.run, self.request, activate=False)

    def test_ineligible_run_keeps_its_records(self):
        self.write("run-outcome.json", '{"outcome":"complete","status":"complete"}')
        with self.assertRaisesRegex(ValueError, "finished autonomous no-results"):
            apply(self.run, self.request, activate=False)
        self.assertEqual((self.run / "state.md").read_text(), self.state)
        self.assertFalse((self.run / "superseded").exists())
