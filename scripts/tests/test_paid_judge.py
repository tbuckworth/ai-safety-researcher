"""The only mock is the external provider boundary. No paid requests leave these tests."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import paid_judge


class PaidJudgeTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.config = self.base / "config.json"
        self.output = self.base / "answer.json"
        self.receipt = self.base / "receipt.json"
        self.inputs = {"model": "openai/gpt-4.1-mini", "max_completion_tokens": 128,
                       "messages": [{"role": "user", "content": "Label this example."}],
                       "output": "answer.json"}
        self.environment = patch.dict(os.environ, {
            "RESEARCHER_OPENROUTER_TEXT_ONLY_ACCOUNT": "1", "OPENROUTER_API_KEY": "fixture-only",
            "RESEARCHER_EXPENSE_RECEIPT": str(self.receipt), "RESEARCHER_EXPENSE_MAX_USD": "0.45",
        }, clear=True)
        self.route = {"id": "openai/gpt-4.1-mini", "endpoints": [
            {"tag": "openai", "context_length": 1047576, "max_completion_tokens": 32768,
             "supported_parameters": ["max_tokens", "temperature"],
             "pricing": {"prompt": "0.0000004", "completion": "0.0000016",
                         "input_cache_read": "0.0000001", "web_search": "0.01"}}]}
        endpoints = patch.object(paid_judge, "public_endpoints", return_value=self.route)
        self.public = endpoints.start()
        self.addCleanup(endpoints.stop)
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def invoke(self):
        self.config.write_text(json.dumps(self.inputs))
        return paid_judge.run(self.config)

    def test_unaffordable_request_never_reaches_provider(self):
        os.environ["RESEARCHER_EXPENSE_MAX_USD"] = "0.01"
        with patch.object(paid_judge, "submit") as provider:
            with self.assertRaises(ValueError):
                self.invoke()
        provider.assert_not_called()
        self.assertEqual(json.loads(self.receipt.read_text()), {"actual_usd": "0"})

    def test_forbid_unbounded_inputs_before_any_call(self):
        for extra in ({"tools": [{"type": "web_search"}]}, {"messages": []},
                      {"max_completion_tokens": True}, {"max_completion_tokens": 32769},
                      {"model": "openrouter/auto"},
                      {"messages": [{"role": "user", "content": [{"type": "image_url"}]}]}):
            with self.subTest(extra=extra), patch.object(paid_judge, "submit") as provider:
                self.receipt.unlink(missing_ok=True)
                with patch.dict(self.inputs, extra), self.assertRaises(ValueError):
                    self.invoke()
                provider.assert_not_called()
                self.assertEqual(json.loads(self.receipt.read_text()), {"actual_usd": "0"})

    def test_prior_result_survives(self):
        self.output.write_text("previous")
        with patch.object(paid_judge, "submit") as provider, self.assertRaises((ValueError, FileExistsError)):
            self.invoke()
        provider.assert_not_called()
        self.assertEqual(self.output.read_text(), "previous")


    def response(self):
        return {"provider": "OpenAI", "model": "openai/gpt-4.1-mini",
                "choices": [{"finish_reason": "stop", "message": {"content": "yes"}}],
                "usage": {"is_byok": False, "cost": 0.0000128}}

    def test_real_request_shape_and_settlement(self):
        with patch("http.client.HTTPSConnection") as connection:
            http = connection.return_value
            response = http.getresponse.return_value
            response.status = 200
            response.read.return_value = json.dumps(self.response()).encode()
            self.invoke()
        self.assertEqual(connection.call_args.args, ("openrouter.ai",))
        method, url, body, headers = http.request.call_args.args
        self.assertEqual((method, url), ("POST", "/api/v1/chat/completions"))
        payload = json.loads(body)
        self.assertEqual(payload["model"], "openai/gpt-4.1-mini")
        self.assertEqual(payload["max_tokens"], 128)
        self.assertEqual(payload["provider"], {"only": ["openai"], "allow_fallbacks": False,
                                              "require_parameters": True, "max_price": {
                                                  "prompt": "0.4", "completion": "1.6", "request": "0"}})
        self.assertIn({"id": "web", "enabled": False}, payload["plugins"])
        self.assertTrue(all(p["enabled"] is False for p in payload["plugins"]))
        self.assertNotIn("tools", payload)
        self.assertTrue(headers["Authorization"].startswith("Bearer "))
        http.request.assert_called_once()
        self.assertEqual(json.loads(self.output.read_text()), self.response())
        self.assertEqual(json.loads(self.receipt.read_text()), {"actual_usd": "0.0000128"})

    def test_connection_failure_or_redirect_never_retries_or_releases_the_reservation(self):
        with patch("http.client.HTTPSConnection") as connection:
            http = connection.return_value
            http.getresponse.return_value.status = 302
            with self.assertRaisesRegex(RuntimeError, "HTTP 302"):
                self.invoke()
            http.request.assert_called_once()
        self.assertFalse(self.receipt.exists())

    def test_unknown_usage_or_external_billing_stays_reserved(self):
        for usage in ({}, {"cost": -1}, {"cost": None}, {"cost": True},
                      {"cost": 0, "is_byok": True}):
            with self.subTest(usage=usage):
                data = self.response()
                data["usage"] = usage
                self.output.unlink(missing_ok=True)
                with patch.object(paid_judge, "submit", return_value=json.dumps(data)), self.assertRaises(ValueError):
                    self.invoke()
                self.assertFalse(self.receipt.exists())
                self.assertTrue(self.output.exists())

    def test_missing_account_verification_and_key_stop_before_dispatch(self):
        for key in ("RESEARCHER_OPENROUTER_TEXT_ONLY_ACCOUNT", "OPENROUTER_API_KEY"):
            self.receipt.unlink(missing_ok=True)
            with self.subTest(key=key), patch.dict(os.environ, {key: ""}), patch.object(paid_judge, "submit") as provider:
                with self.assertRaises(ValueError):
                    self.invoke()
                provider.assert_not_called()
                self.assertEqual(json.loads(self.receipt.read_text()), {"actual_usd": "0"})

    def test_overage_and_unusable_results_retain_the_reported_charge(self):
        for fault in ("overcharge", "truncated", "tools", "model"):
            data = self.response()
            if fault == "overcharge":
                data["usage"]["cost"] = 0.5
            elif fault == "truncated":
                data["choices"][0]["finish_reason"] = "length"
            elif fault == "tools":
                data["usage"]["cost_details"] = {"server_tool_cost": 0.01}
            else:
                data["model"] = "another-model"
            self.receipt.unlink(missing_ok=True)
            self.output.unlink(missing_ok=True)
            with self.subTest(fault=fault), patch.object(paid_judge, "submit", return_value=json.dumps(data)):
                with self.assertRaises(ValueError):
                    self.invoke()
                self.assertEqual(json.loads(self.receipt.read_text()), {"actual_usd": str(data["usage"]["cost"])
                                 if fault == "overcharge" else "0.0000128"})

    def test_exact_worst_case_includes_provider_message_overhead(self):
        # Even a short prompt could carry provider-added framing. We reserve for the full model context.
        for maximum, expected in (("0.4192351999", False), ("0.4192352", True)):
            self.receipt.unlink(missing_ok=True)
            with self.subTest(maximum=maximum), patch.dict(os.environ, {"RESEARCHER_EXPENSE_MAX_USD": maximum}):
                with patch.object(paid_judge, "submit", return_value=json.dumps(self.response())) as provider:
                    if expected:
                        self.invoke()
                    else:
                        with self.assertRaises(ValueError):
                            self.invoke()
                    self.assertEqual(provider.called, expected)

    def test_changed_public_fee_or_context_fails_before_charging(self):
        route = self.route["endpoints"][0]
        for changes in ({"context_length": 2_000_000}, {"pricing": dict(route["pricing"], request="1")},
                        {"pricing": dict(route["pricing"], extra_plugin="0.01")},
                        {"pricing": dict(route["pricing"], input_cache_read="0.03")}):
            self.receipt.unlink(missing_ok=True)
            with self.subTest(changes=changes), patch.dict(route, changes), patch.object(paid_judge, "submit") as provider:
                with self.assertRaises(ValueError):
                    self.invoke()
                provider.assert_not_called()
                self.assertEqual(json.loads(self.receipt.read_text()), {"actual_usd": "0"})
