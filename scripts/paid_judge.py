#!/usr/bin/env python3
"""Submit one bounded, text-only OpenRouter completion under experiment_spend.py."""
from decimal import Decimal, InvalidOperation
import http.client
import json
import os
from pathlib import Path
import sys

from researcher_files import write_json

ROUTE_CONFIG = Path(__file__).resolve().parents[1] / "config" / "openrouter-judge.json"
DISABLED_PLUGINS = ("web", "file-parser", "response-healing", "context-compression", "armor", "fusion")


def prepare(config, maximum, route):
    fields = {"model", "messages", "max_completion_tokens", "output"}
    if not isinstance(config, dict) or set(config) != fields or config["model"] != route["model"]:
        raise ValueError("Expected the configured text judge model and fields (see docs/PAID-JUDGE.md)")
    messages = config["messages"]
    if not isinstance(messages, list) or not messages:
        raise ValueError("messages must be a non-empty list")
    for message in messages:
        if (not isinstance(message, dict) or set(message) != {"role", "content"}
                or message["role"] not in ("system", "user", "assistant")
                or not isinstance(message["content"], str)):
            raise ValueError("Only plain text chat messages are supported")
    tokens = config["max_completion_tokens"]
    if type(tokens) is not int or not 1 <= tokens <= route["max_output_tokens"]:
        raise ValueError(f"max_completion_tokens must be between 1 and {route['max_output_tokens']}")
    output = config["output"]
    if not isinstance(output, str) or Path(output).name != output or output in ("", ".", ".."):
        raise ValueError("output must name a fresh file beside the config")

    # Counting the entire native context also covers hidden message framing.
    rates = route["max_usd_per_million"]
    upper = (route["context_tokens"] * Decimal(rates["prompt"])
             + tokens * Decimal(rates["completion"])) / 1_000_000
    if not maximum.is_finite() or maximum < upper:
        raise ValueError(f"The reservation must cover up to ${upper} for this request")
    return {"model": route["model"], "messages": messages, "max_tokens": tokens, "temperature": 0,
            "stream": False, "provider": {"only": [route["provider"]], "allow_fallbacks": False,
                                         "require_parameters": True, "max_price": {**rates, "request": "0"}},
            "plugins": [{"id": plugin, "enabled": False} for plugin in DISABLED_PLUGINS]}


def public_endpoints(model):
    connection = http.client.HTTPSConnection("openrouter.ai", timeout=15)
    try:
        connection.request("GET", f"/api/v1/models/{model}/endpoints")
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError("Cannot verify the public OpenRouter model endpoint")
        return json.loads(response.read())["data"]
    finally:
        connection.close()


def verify_route(data, config):
    endpoints = [item for item in data["endpoints"] if item.get("tag") == config["provider"]]
    if data.get("id") != config["model"] or len(endpoints) != 1:
        raise ValueError("The configured public provider route is unavailable or ambiguous")
    route, = endpoints
    if (route.get("context_length") != config["context_tokens"]
            or route.get("max_completion_tokens") != config["max_output_tokens"]
            or "max_tokens" not in route.get("supported_parameters", [])):
        raise ValueError("The public endpoint's token limits changed")
    # Text-only service has input/output tokens, optional discounted reads, and no fixed charge.
    prices = {k: Decimal(str(v)) for k, v in route["pricing"].items()}
    rates = config["max_usd_per_million"]
    if (any(not v.is_finite() or v < 0 for v in prices.values())
            or prices["prompt"] * 1_000_000 > Decimal(rates["prompt"])
            or prices["completion"] * 1_000_000 > Decimal(rates["completion"])
            or prices.get("input_cache_read", 0) > prices["prompt"]
            or any(price for kind, price in prices.items() if kind not in
                   {"prompt", "completion", "input_cache_read", "web_search", "discount"})):
        raise ValueError("The public endpoint has an unsupported fee or rate")


def submit(payload, credential):
    # A single connection to a fixed host. Redirects and retries could duplicate a charge.
    conn = http.client.HTTPSConnection("openrouter.ai", timeout=120)
    try:
        conn.request("POST", "/api/v1/chat/completions", json.dumps(payload).encode(),
                     {"Authorization": "Bearer " + credential, "Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError(f"OpenRouter returned HTTP {response.status}. Check billing before settling.")
        return response.read().decode("utf-8")
    finally:
        conn.close()


def run(config_path):
    receipt = Path(os.environ["RESEARCHER_EXPENSE_RECEIPT"])
    if receipt.exists() or receipt.is_symlink():
        raise ValueError("A fresh expense receipt path is required")
    submitted = False
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
        maximum = Decimal(os.environ["RESEARCHER_EXPENSE_MAX_USD"])
        route = json.loads(ROUTE_CONFIG.read_text(encoding="utf-8"))
        payload = prepare(config, maximum, route)
        if os.environ.get("RESEARCHER_OPENROUTER_TEXT_ONLY_ACCOUNT") != "1":
            raise ValueError("The deployment must verify its OpenRouter billing settings (docs/PAID-JUDGE.md)")
        key = os.environ.get("OPENROUTER_API_KEY")
        if not key or not key.isascii() or not key.isprintable() or key.strip() != key:
            raise ValueError("The approved personal OpenRouter API key is unavailable")
        output = config_path.parent / config["output"]
        if output.resolve() == receipt.resolve():
            raise ValueError("The result and expense receipt need different paths")
        if output.exists() or output.is_symlink():
            raise FileExistsError("A fresh judge output filename is required")
        verify_route(public_endpoints(route["model"]), route)
        with output.open("x", encoding="utf-8") as record:
            submitted = True
            raw = submit(payload, key)
            if key in raw:
                raise ValueError("Provider response contains a credential and cannot be saved")
            record.write(raw)
        response = json.loads(raw, parse_float=Decimal)
        usage = response.get("usage") or {}
        if usage.get("is_byok") is True:
            raise ValueError("OpenRouter used an external billing key. Reconcile both bills.")
        cost = usage.get("cost")
        if type(cost) not in (int, Decimal) or not Decimal(cost).is_finite() or cost < 0:
            raise ValueError("OpenRouter did not return a settled numeric usage.cost")
        write_json(receipt, {"actual_usd": format(Decimal(cost), "f")})
        # Record the actual charge even if the provider delivered unusable research output.
        if (response.get("model") not in (route["model"], route["snapshot"])
                or str(response.get("provider", "")).lower() != route["provider"]):
            raise ValueError("Unexpected provider or model in the saved result")
        if Decimal(cost) > maximum:
            raise ValueError("OpenRouter charged more than the reservation. Check the account settings.")
        choice, = response.get("choices", [])
        message = choice.get("message") or {}
        billed_tools = (usage.get("cost_details") or {}).get("server_tool_cost")
        if (billed_tools or any((usage.get("server_tool_use") or {}).values())
                or usage.get("deferred_tools_details") or message.get("tool_calls") or message.get("annotations")):
            raise ValueError("The response reports tools or additional charges. Check the account settings.")
        if choice.get("finish_reason") != "stop" or not isinstance(message.get("content"), str):
            raise ValueError("The judge did not return a complete text response")
    finally:
        if not submitted:
            # An input or local configuration error cannot create a provider bill.
            write_json(receipt, {"actual_usd": "0"})


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("Usage: paid_judge.py JUDGE_CONFIG.json (via experiment_spend.py)")
    try:
        run(Path(sys.argv[1]))
    except (KeyError, ValueError, TypeError, RuntimeError, OSError, InvalidOperation,
            http.client.HTTPException) as error:
        sys.exit(f"Paid judge: {error}")
