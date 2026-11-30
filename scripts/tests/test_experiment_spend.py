"""Exercise the real spending command with a local metered-service stand-in."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPTS = Path(__file__).resolve().parents[1]
COMMAND = SCRIPTS / "experiment_spend.py"


class ExperimentSpendTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.run_dir = Path(self.tmp.name)
        self.allowed("100")
        # Only the provider is simulated: it records a would-be call and optionally issues a bill.
        self.service = self.run_dir / "service.py"
        self.service.write_text(
            'import json, os, pathlib, sys\n'
            'with open("calls", "a") as f: print(os.environ["RESEARCHER_EXPENSE_MAX_USD"], file=f)\n'
            'if sys.argv[1] != "unknown":\n'
            '    pathlib.Path(os.environ["RESEARCHER_EXPENSE_RECEIPT"]).write_text(json.dumps({"actual_usd": sys.argv[1]}))\n'
            'sys.exit(int(sys.argv[2]))\n'
        )

    def allowed(self, cap):
        kind = "resume" if (self.run_dir / "run-config.json").exists() else "new"
        payload = {"settings": {"RESEARCHER_COMPUTE_BUDGET_USD": cap},
                   "resolved": {"compute_profile_preset": "local"}, "launch": {}, "changes": []}
        result = subprocess.run([sys.executable, SCRIPTS / "researcher_lib.py", "run-config", "--run-dir",
                                 self.run_dir, "--write", kind], input=json.dumps(payload), text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def request(self, op, maximum, actual="unknown", code=0):
        path = self.run_dir / f"{op}.json"
        path.write_text(json.dumps({"id": op, "service": "test service", "max_usd": maximum,
                                    "argv": [sys.executable, str(self.service), actual, str(code)]}))
        return path

    def call(self, *args):
        return subprocess.run([sys.executable, COMMAND, self.run_dir, *args], capture_output=True, text=True)

    def status(self):
        result = self.call("status")
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_receipts_control_available_balance_and_repeated_dispatch(self):
        first = self.request("grading", "70", "3.123456789")
        self.assertEqual(self.call("run", first).returncode, 0)
        self.assertNotEqual(self.call("run", first).returncode, 0)
        self.assertEqual(self.status()["charged_usd"], "3.123456789")
        self.assertNotEqual(self.call("run", self.request("large", "97")).returncode, 0)
        crash = self.request("uncertain", "90", code=7)
        self.assertEqual(self.call("run", crash).returncode, 7)
        self.assertEqual(self.status()["reserved_usd"], "90")
        self.assertNotEqual(self.call("run", self.request("later", "7")).returncode, 0)
        self.assertEqual(self.call("settle", "uncertain", "2").returncode, 0)
        self.assertEqual(self.call("settle", "uncertain", "2").returncode, 0)
        self.assertNotEqual(self.call("settle", "uncertain", "0").returncode, 0)
        self.assertEqual(self.status()["remaining_usd"], "94.876543211")
        self.assertEqual((self.run_dir / "calls").read_text().splitlines(), ["70", "90"])

    def test_concurrent_authorizations_cannot_both_dispatch(self):
        procs = [subprocess.Popen([sys.executable, COMMAND, self.run_dir, "run", self.request(op, "60")],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) for op in ("first", "second")]
        for proc in procs:
            proc.communicate(timeout=15)
        self.assertEqual(sum(p.returncode == 0 for p in procs), 1)
        self.assertEqual(self.status()["reserved_usd"], "60")
        self.assertEqual(len((self.run_dir / "calls").read_text().splitlines()), 1)

    def test_invalid_costs_and_exhausted_or_legacy_free_run(self):
        for amount in ("0", "-2", "Infinity", "nan", "1e10"):
            with self.subTest(amount=amount):
                self.assertNotEqual(self.call("run", self.request("bad", amount)).returncode, 0)
        for free in ("0", None):
            self.allowed(free)
            self.assertNotEqual(self.call("run", self.request("paid", "0.01")).returncode, 0)
        self.assertFalse((self.run_dir / "calls").exists())

    def test_unexpected_provider_overcharge_is_visible_and_held_against_total(self):
        result = self.call("run", self.request("over", "10", "101"))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("exceeded", result.stderr)
        self.assertEqual(self.status()["charged_usd"], "101")
        self.assertNotEqual(self.call("run", self.request("further", "0.01")).returncode, 0)

    def test_resume_preserves_exposure_and_rerunning_a_configured_request_is_refused(self):
        self.assertEqual(self.call("run", self.request("compute", "80")).returncode, 0)
        self.allowed("130")
        self.assertEqual(self.status()["remaining_usd"], "50")
        old = json.loads((self.run_dir / "run-config.json").read_text())
        result = subprocess.run([sys.executable, SCRIPTS / "researcher_lib.py", "run-config", "--run-dir",
                                 self.run_dir, "--write", "resume"], input=json.dumps({
                                     "settings": {"RESEARCHER_COMPUTE_BUDGET_USD": "70"},
                                     "resolved": {}, "launch": {}, "changes": []}), text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(json.loads((self.run_dir / "run-config.json").read_text()), old)
        self.assertNotEqual(self.call("run", self.request("compute", "5")).returncode, 0)
        self.assertEqual(len((self.run_dir / "calls").read_text().splitlines()), 1)

    def test_preledger_paid_run_requires_opening_spend_and_cannot_reset_it(self):
        config_path = self.run_dir / "run-config.json"
        old = json.loads(config_path.read_text())
        del old["spend_ledger"]
        config_path.write_text(json.dumps(old))
        (self.run_dir / "experiment-spend.json").unlink()
        self.allowed("100")
        self.assertTrue(self.status()["opening_balance_required"])
        request = self.request("api", "20", "1")
        self.assertNotEqual(self.call("run", request).returncode, 0)
        self.assertEqual(self.call("opening", "85").returncode, 0)
        self.assertNotEqual(self.call("opening", "0").returncode, 0)
        self.assertNotEqual(self.call("run", request).returncode, 0)
        self.assertFalse((self.run_dir / "calls").exists())
        self.assertEqual(self.status()["remaining_usd"], "15")

    def test_unposted_receipt_and_missing_ledger_fail_closed(self):
        result = self.call("run", self.request("invalid-receipt", "25", "nonsense"))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.status()["reserved_usd"], "25")
        (self.run_dir / "experiment-spend.json").unlink()
        result = self.call("run", self.request("lost", "10"))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len((self.run_dir / "calls").read_text().splitlines()), 1)

    def test_run_outcome_carries_actual_and_outstanding_experiment_spend(self):
        sys.path.insert(0, str(SCRIPTS))
        import researcher_lib
        (self.run_dir / "state.md").write_text("---\nstatus: complete\n---\n")
        self.assertEqual(self.call("run", self.request("judge", "10", "0.05")).returncode, 0)
        self.assertEqual(self.call("run", self.request("job", "20")).returncode, 0)
        facts = researcher_lib.compute_outcome(self.run_dir, status="complete", timed_out=False, publish_state="skipped")
        self.assertEqual(facts["experiment_spend"], self.status())
