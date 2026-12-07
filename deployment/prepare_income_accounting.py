"""Prepare the six local income ledgers from the operator's 2026-12-06 confirmation.

Local files only. Does not invoke AWS, publish, or infer future receipts.
The operator confirmed scheduled payments through this date in the task.
"""

import argparse
from datetime import date, datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from ai_chatbot_lambda.bond_returns import BOND_TERMS, accrued_per100, coupon_schedule, calculate_bond_returns

CONFIRMED_THROUGH = "2026-12-06"
# These are public coupon rates/dates, not client amounts. All six positions'
# past coupon entitlement dates are covered by the operator's confirmation.
CONFIRMED_RECEIPTS = {
    "XS3298830434": {"2026-09-09": {"receivedDate": "2026-09-09", "amountPer100": 5.9}},
    "XS3099012406": {},
}


def accounting_for(holding):
    isin = holding.get("isin", "XS3298830434")
    terms = BOND_TERMS.get(isin)
    if terms is None:
        raise ValueError("Unsupported bond identity")
    purchase = date.fromisoformat(holding["purchaseDate"][:10])
    if not date.fromisoformat(terms["interestStartDate"]) <= purchase < date.fromisoformat(terms["maturityDate"]):
        raise ValueError("Purchase date is outside the bond's life")
    cutoff = date.fromisoformat(CONFIRMED_THROUGH)
    if purchase > cutoff:
        raise ValueError("Purchase is after the confirmed receipt window")
    payments = []
    for payment_date in coupon_schedule(terms):
        if not purchase < payment_date <= cutoff:
            continue
        scheduled = payment_date.isoformat()
        receipt = CONFIRMED_RECEIPTS[isin].get(scheduled)
        if receipt is None:
            raise ValueError("A past coupon requires an explicit receipt confirmation")
        payments.append({"id": f"{isin}:{scheduled}", "scheduledDate": scheduled,
                         "receivedDate": receipt["receivedDate"], "amountPer100": receipt["amountPer100"],
                         "status": "received", "retained": True})
    return {
        "version": 1,
        "distributionPolicy": "retain_until_exit",
        "purchaseAccruedInterestPer100": float(accrued_per100(terms, purchase)),
        "openingInterestSource": "contractual_30_360",
        "paymentsConfirmedThrough": CONFIRMED_THROUGH,
        "confirmationSource": "operator_confirmed_schedule",
        "couponPayments": payments,
    }


def migrate(root=ROOT, apply=False):
    root = Path(root)
    files = sorted((root / "goldrain-dev/portfolios").glob("*/portfolio.json"))
    if len(files) != 6:
        raise ValueError("Exactly six local portfolio records are required")
    changes = []
    for path in files:
        if (path.is_symlink() or path.parent.is_symlink()
                or not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", path.parent.name)):
            raise ValueError("Portfolio paths must be bare UUID directories without symlinks")
        original = path.read_bytes()
        record = json.loads(original)
        if record.get("userId") not in (path.parent.name, "us-east-1:" + path.parent.name):
            raise ValueError("Portfolio identity does not match its local directory")
        holding = record["holdings"]["BOND"]
        target = accounting_for(holding)
        existing = holding.get("incomeAccounting")
        if existing is not None:
            if existing != target:
                raise ValueError("Existing income ledger differs; review it without overwriting receipts")
        holding["incomeAccounting"] = target
        check = calculate_bond_returns(holding, current_price=holding["avgCost"], as_of=CONFIRMED_THROUGH)
        if check["status"] != "available":
            raise ValueError("A proposed income ledger failed the calculation checks")
        if existing is not None:
            continue
        record["updatedAt"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        output = (json.dumps(record, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()
        changes.append((path, original, output))
    if not apply:
        return {"localRecords": len(files), "plannedChanges": len(changes), "confirmedThrough": CONFIRMED_THROUGH, "applied": False}
    if not changes:
        return {"localRecords": len(files), "changed": 0, "confirmedThrough": CONFIRMED_THROUGH, "applied": True}
    backup = root / "build/income-accounting-backups" / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    backup.mkdir(parents=True, mode=0o700)
    for path, original, _ in changes:
        destination = backup / (path.parent.name + ".json")
        destination.write_bytes(original)
        destination.chmod(0o600)
    for path, original, _ in changes:
        if hashlib.sha256(path.read_bytes()).digest() != hashlib.sha256(original).digest():
            raise ValueError("A portfolio changed during preparation; no replacement was started")
    for path, _, output in changes:
        temporary = path.with_suffix(".income-tmp")
        with temporary.open("xb") as stream:
            os.chmod(temporary, 0o600)
            stream.write(output)
        os.replace(temporary, path)
    return {"localRecords": len(files), "changed": len(changes), "confirmedThrough": CONFIRMED_THROUGH,
            "applied": True, "backupDirectory": str(backup)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Back up and update exactly six local portfolio files.")
    args = parser.parse_args()
    try:
        print(json.dumps(migrate(apply=args.apply)))
    except Exception as error:
        print("Local income migration stopped: " + type(error).__name__, file=sys.stderr)
        raise SystemExit(1)
