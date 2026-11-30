"""Authorize, execute and account for paid experiment work in one research run.

Usage: experiment_spend.py RUN status | run REQUEST.json | settle ID ACTUAL_USD
       experiment_spend.py RUN opening PRIOR_USD
See docs/AUTONOMOUS.md, Experiment spending.
"""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from researcher_files import RUN_CONFIG_FILE, write_json

BUDGET = "RESEARCHER_COMPUTE_BUDGET_USD"
LEDGER = "experiment-spend.json"


def money(value):
    """A non-negative dollar amount, exact to a trillionth of a dollar."""
    if not isinstance(value, str) or not re.fullmatch(r"(0|[1-9][0-9]{0,11})(\.[0-9]{1,12})?", value):
        raise ValueError(f"invalid USD amount {value!r}; use a decimal string")
    return Decimal(value)


def cap(config):
    value = config["settings"].get(BUDGET)
    return money("0" if value is None else value)


def number(amount):
    return format(amount.normalize(), "f")


def now():
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def locked(run):
    with (run / ".experiment-spend.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def totals(ledger, limit):
    reserved = Decimal(0)
    charged = money(ledger["opening_usd"]) if ledger["opening_usd"] is not None else None
    billed = Decimal(0)
    for row in ledger["operations"].values():
        if row["actual_usd"] is None:
            reserved += money(row["max_usd"])
        else:
            billed += money(row["actual_usd"])
    if charged is not None:
        charged += billed
    return {"limit_usd": number(limit), "charged_usd": number(charged) if charged is not None else None,
            "reserved_usd": number(reserved),
            "remaining_usd": number(limit - charged - reserved) if charged is not None else None,
            "opening_balance_required": charged is None}


def status(run):
    with locked(run):
        return totals(read(run / LEDGER), cap(read(run / RUN_CONFIG_FILE)))


def configure(run, previous, config, resumed):
    """Called under the same lock as purchases when the runner saves a launch."""
    path = run / LEDGER
    if path.is_file() or (previous and previous.get("spend_ledger")):
        ledger = read(path)
    else:
        # Old paid and custom-profile runs may have incurred costs before this journal existed.
        prior_unknown = resumed and (not previous or cap(previous) > 0 or
                                     previous["resolved"].get("compute_profile_preset") == "custom")
        ledger = {"opening_usd": None if prior_unknown else "0", "operations": {}}
        write_json(path, ledger)
    limit = cap(config)
    balances = totals(ledger, limit)
    if (previous and limit < cap(previous) and balances["remaining_usd"] is not None
            and Decimal(balances["remaining_usd"]) < 0):
        raise ValueError("new spending limit is below charges and outstanding reservations")
    config["spend_ledger"] = LEDGER
    write_json(run / RUN_CONFIG_FILE, config)


def receipt_path(run, operation):
    return run / "expense-receipts" / (operation + ".json")


def open_balance(run, amount):
    with locked(run):
        ledger = read(run / LEDGER)
        value = number(money(amount))
        if ledger["opening_usd"] not in (None, value):
            raise ValueError("this run already has a different opening balance")
        ledger["opening_usd"] = value
        write_json(run / LEDGER, ledger)


def settle(run, operation, amount):
    actual = money(amount)
    with locked(run):
        ledger = read(run / LEDGER)
        item = ledger["operations"][operation]
        if item["actual_usd"] is None:
            item.update(actual_usd=number(actual), settled_at=now())
            write_json(run / LEDGER, ledger)
        elif money(item["actual_usd"]) != actual:
            raise ValueError(f"{operation} was already settled for {item['actual_usd']} USD")
        if actual > money(item["max_usd"]):
            raise ValueError(f"{operation} exceeded its reserved maximum; actual charge of {actual} USD recorded")
    print(f"Settled {operation} at {actual} USD", file=sys.stderr)


def execute(run, request_path):
    request_path = request_path.resolve(strict=True)
    request_path.relative_to(run)
    request = read(request_path)
    op, service, argv = request["id"], request["service"], request["argv"]
    if not isinstance(op, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", op):
        raise ValueError("expense id must be a short filename-safe identifier")
    if not isinstance(service, str) or not service.strip():
        raise ValueError("name the service this operation buys")
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv) or not argv[0]:
        raise ValueError("argv must be a nonempty list of command arguments")
    maximum = money(request["max_usd"])
    if maximum == 0:
        raise ValueError("a paid operation needs a positive maximum charge")
    receipt = receipt_path(run, op)
    with locked(run):
        ledger = read(run / LEDGER)
        if op in ledger["operations"]:
            raise ValueError(f"{op} is already recorded; reconcile its bill with settle, without redispatch")
        balances = totals(ledger, cap(read(run / RUN_CONFIG_FILE)))
        if balances["opening_balance_required"]:
            raise ValueError("record this historical run's prior charges with opening before buying more")
        if maximum > Decimal(balances["remaining_usd"]):
            raise ValueError(f"{op} needs {maximum} USD; only {balances['remaining_usd']} USD is available")
        receipt.parent.mkdir(exist_ok=True)
        if receipt.parent.is_symlink() or receipt.exists() or receipt.is_symlink():
            raise ValueError("expected a fresh provider receipt path inside this run")
        ledger["operations"][op] = {"service": service, "max_usd": number(maximum), "actual_usd": None,
                                    "reserved_at": now(), "request": request}
        write_json(run / LEDGER, ledger)
    print(f"Reserved {maximum} USD for {op} ({service})", file=sys.stderr, flush=True)
    env = dict(os.environ, RESEARCHER_EXPENSE_MAX_USD=number(maximum), RESEARCHER_EXPENSE_RECEIPT=str(receipt))
    try:
        proc = subprocess.run(argv, cwd=run, env=env, check=False)
    except (FileNotFoundError, PermissionError):
        settle(run, op, "0")
        raise
    if receipt.is_file():
        settle(run, op, read(receipt)["actual_usd"])
    else:
        print(f"No bill yet for {op}; {maximum} USD remains reserved until settlement", file=sys.stderr)
    return proc.returncode if proc.returncode >= 0 else 128 - proc.returncode


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("status")
    actions.add_parser("run").add_argument("request", type=Path)
    actions.add_parser("opening").add_argument("prior_usd")
    finish = actions.add_parser("settle")
    finish.add_argument("id")
    finish.add_argument("actual_usd")
    args = parser.parse_args()
    try:
        run = args.run.resolve(strict=True)
        if args.action == "run":
            return execute(run, args.request)
        if args.action == "settle":
            settle(run, args.id, args.actual_usd)
        elif args.action == "opening":
            open_balance(run, args.prior_usd)
        else:
            print(json.dumps(status(run)))
        return 0
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"Experiment spending: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
