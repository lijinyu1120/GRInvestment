"""Pure, account-local bond accounting; scheduled payments are never cash."""

from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re

try:
    from web_research import public_bond_metadata
except ModuleNotFoundError:
    from ai_chatbot_lambda.web_research import public_bond_metadata


ACCOUNTING_VERSION = 1
BOND_TERMS = {
    "XS3298830434": {
        "isin": "XS3298830434", "couponRate": "11.8", "interestStartDate": "2026-03-09",
        "firstCouponDate": "2026-09-09", "maturityDate": "2029-03-09",
        "couponMonths": (3, 9), "couponDay": 9, "dayCount": "30/360",
    },
    "XS3099012406": {
        "isin": "XS3099012406", "couponRate": "11.88", "interestStartDate": "2025-06-26",
        "firstCouponDate": "2025-12-26", "maturityDate": "2028-06-26",
        "couponMonths": (6, 12), "couponDay": 26, "dayCount": "30/360",
    },
}
_CENT = Decimal("0.01")


def _date(value):
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).date() if value.tzinfo else value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str) or not re.match(r"^\d{4}-\d{2}-\d{2}(?:$|T)", value):
        raise ValueError("Invalid accounting date")
    # Stored investment dates are calendar dates or ISO timestamps. Dates never
    # pass through the browser's local timezone.
    if len(value) == 10:
        return date.fromisoformat(value)
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed.astimezone(timezone.utc).date() if parsed.tzinfo else parsed.date()


def _decimal(value):
    if isinstance(value, bool) or value is None:
        raise ValueError("Invalid accounting number")
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError("Invalid accounting number") from None
    if not number.is_finite():
        raise ValueError("Invalid accounting number")
    return number


def _money(value):
    return value.quantize(_CENT, rounding=ROUND_HALF_UP)


def _number(value):
    return float(value) if value is not None else None


def coupon_schedule(terms):
    """Contractual (unadjusted) coupon dates, including the maturity coupon."""
    start, first, maturity = map(_date, (terms["interestStartDate"], terms["firstCouponDate"], terms["maturityDate"]))
    return [day for year in range(start.year, maturity.year + 1)
            for month in terms["couponMonths"]
            for day in (date(year, month, terms["couponDay"]),) if first <= day <= maturity]


def _days_30_360(start, end):
    # 30/360 Bond Basis, without an undocumented February-end convention.
    first_day, last_day = min(start.day, 30), end.day
    if first_day == 30 and last_day == 31:
        last_day = 30
    return 360 * (end.year - start.year) + 30 * (end.month - start.month) + last_day - first_day


def accrued_per100(terms, on_date):
    """Accrued coupon per $100, reset on coupon dates and capped at maturity."""
    day, start, maturity = _date(on_date), _date(terms["interestStartDate"]), _date(terms["maturityDate"])
    if day <= start or day >= maturity:
        return Decimal(0)
    previous = max([start] + [payment for payment in coupon_schedule(terms) if payment <= day])
    return _decimal(terms["couponRate"]) * Decimal(_days_30_360(previous, day)) / Decimal(360)


def calculate_bond_returns(holding, current_price=None, market_timestamp=None, as_of=None):
    """Return cent-rounded accounting fields; no I/O or personal data is emitted."""
    result = {
        "status": "invalid", "reasons": [], "asOf": None, "purchaseDate": None,
        "currentAccruedInterestPer100": None, "purchaseAccruedInterestPer100": None,
        "currentAccruedInterestAmount": None, "purchaseAccruedInterestAmount": None,
        "retainedCouponCash": None, "cumulativeInterest": None, "priceGainLoss": None,
        "costAdjustment": None, "currentValue": None, "totalGainLoss": None,
        "totalGainLossPercent": None, "paymentsConfirmedThrough": None, "pendingCouponDates": [],
    }
    try:
        day = _date(as_of) if as_of is not None else datetime.now(timezone.utc).date()
        result["asOf"] = day.isoformat()
        if not isinstance(holding, dict):
            raise ValueError("Invalid holding")
        face, cost, avg_cost = (_decimal(holding.get(key)) for key in ("nominalPrincipal", "actualTradeAmount", "avgCost"))
        purchase = _date(holding.get("purchaseDate"))
        result["purchaseDate"] = purchase.isoformat()
        metadata = public_bond_metadata(holding)
        terms = BOND_TERMS.get(metadata.get("isin"))
        if terms is None or face <= 0 or cost < 0 or avg_cost < 0:
            raise ValueError("Invalid holding or instrument")
        maturity, issue = _date(terms["maturityDate"]), _date(terms["interestStartDate"])
        if not issue <= purchase < maturity or day < purchase:
            raise ValueError("Invalid investment period")
        accounting = holding.get("incomeAccounting")
        if accounting is None:
            result.update(status="unconfigured", reasons=["income_accounting_not_configured"])
            return result
        if (not isinstance(accounting, dict) or type(accounting.get("version")) is not int
                or accounting["version"] != ACCOUNTING_VERSION
                or accounting.get("distributionPolicy") != "retain_until_exit"
                or accounting.get("openingInterestSource") != "contractual_30_360"
                or accounting.get("confirmationSource") != "operator_confirmed_schedule"):
            raise ValueError("Invalid accounting configuration")
        confirmed = _date(accounting.get("paymentsConfirmedThrough"))
        result["paymentsConfirmedThrough"] = confirmed.isoformat()
        opening_ai = accrued_per100(terms, purchase)
        if abs(_decimal(accounting.get("purchaseAccruedInterestPer100")) - opening_ai) > Decimal("0.00000001"):
            raise ValueError("Inconsistent opening interest")
        purchase_ai = face * opening_ai / 100
        result["purchaseAccruedInterestPer100"] = _number(opening_ai)
        result["purchaseAccruedInterestAmount"] = _number(_money(purchase_ai))

        redemption = accounting.get("redemption")
        redemption_day = None
        if redemption is not None:
            if not isinstance(redemption, dict) or redemption.get("status") != "received":
                raise ValueError("Invalid redemption")
            redemption_day = _date(redemption.get("date"))
            received = _date(redemption.get("receivedDate"))
            principal, redemption_interest = (_decimal(redemption.get(key)) for key in ("principalPer100", "interestPer100"))
            if not purchase < redemption_day <= maturity or received < redemption_day or principal < 0 or redemption_interest < 0:
                raise ValueError("Invalid redemption")
        effective_redemption = redemption_day if redemption_day and redemption_day <= day else None
        stop = min(day, maturity, effective_redemption or maturity)
        current_ai_per100 = Decimal(0) if effective_redemption else accrued_per100(terms, stop)
        current_ai = face * current_ai_per100 / 100
        result["currentAccruedInterestPer100"] = _number(current_ai_per100)
        result["currentAccruedInterestAmount"] = _number(_money(current_ai))

        payments = accounting.get("couponPayments")
        if not isinstance(payments, list):
            raise ValueError("Invalid coupon ledger")
        schedule = set(coupon_schedule(terms))
        seen, received_dates = set(), set()
        cash = Decimal(0)
        coupon_per100 = _decimal(terms["couponRate"]) / 2
        for payment in payments:
            if not isinstance(payment, dict):
                raise ValueError("Invalid coupon payment")
            scheduled = _date(payment.get("scheduledDate"))
            expected_id = terms["isin"] + ":" + scheduled.isoformat()
            if (payment.get("id") != expected_id or expected_id in seen or scheduled not in schedule
                    or scheduled <= purchase or _decimal(payment.get("amountPer100")) != coupon_per100
                    or payment.get("retained") is not True or payment.get("status") not in ("received", "scheduled", "pending")):
                raise ValueError("Invalid coupon payment")
            seen.add(expected_id)
            if payment["status"] != "received":
                continue
            received_day = _date(payment.get("receivedDate"))
            if received_day < scheduled:
                raise ValueError("Invalid coupon receipt date")
            if effective_redemption and scheduled > effective_redemption:
                raise ValueError("Coupon after redemption")
            if received_day <= min(day, confirmed) and scheduled <= stop:
                if effective_redemption and scheduled == effective_redemption and redemption_interest > 0:
                    raise ValueError("Duplicate redemption interest")
                received_dates.add(scheduled)
                cash += _money(face * coupon_per100 / 100)
        result["retainedCouponCash"] = _number(cash)
        expected = {payment for payment in schedule if purchase < payment <= stop}
        if effective_redemption and redemption_interest > 0:
            expected.discard(effective_redemption)
        pending = sorted(expected - received_dates)
        result["pendingCouponDates"] = [payment.isoformat() for payment in pending]

        price = None if current_price is None else _decimal(current_price)
        if price is not None and price < 0:
            raise ValueError("Invalid market price")
        if market_timestamp is not None:
            quote_day = _date(market_timestamp.replace(" ", "T") if isinstance(market_timestamp, str) else market_timestamp)
            if quote_day > day:
                price = None
                result["reasons"].append("future_market_price_ignored")
            elif quote_day < day:
                result["reasons"].append("market_price_date_differs_from_asof")
        clean_value = face * price / 100 if price is not None else None
        clean_cost = face * avg_cost / 100
        if clean_value is not None:
            result["priceGainLoss"] = _number(_money(clean_value - clean_cost))
        result["costAdjustment"] = _number(_money(clean_cost + purchase_ai - cost))
        redemption_cash = Decimal(0)
        redemption_interest_cash = Decimal(0)
        redemption_received = (effective_redemption and received <= min(day, confirmed))
        if redemption_received:
            redemption_cash = _money(face * principal / 100)
            redemption_interest_cash = _money(face * redemption_interest / 100)
            clean_value = redemption_cash
            result["priceGainLoss"] = _number(_money(clean_value - clean_cost))
            result["reasons"].append("redeemed_cash_replaces_bond_market_value")

        if not pending and (not effective_redemption or redemption_received):
            interest = cash + current_ai + redemption_interest_cash - purchase_ai
            result["cumulativeInterest"] = _number(_money(interest))
        if day >= maturity or effective_redemption:
            if not redemption_received:
                result.update(status="redemption_confirmation_required")
                result["reasons"].append("redemption_cash_not_confirmed")
                return result
        if pending:
            result.update(status="pending_coupon_confirmation")
            result["reasons"].append("coupon_cash_not_confirmed")
            return result
        result["status"] = "available"
        if clean_value is None:
            result["reasons"].append("market_price_unavailable")
            return result
        value = clean_value + current_ai + cash + redemption_interest_cash
        rounded_value = _money(value)
        total = _money(rounded_value - cost)
        result["currentValue"] = _number(rounded_value)
        result["totalGainLoss"] = _number(total)
        result["totalGainLossPercent"] = _number(_money(total / cost * 100)) if cost > 0 else None
        # Reconcile only the displayed cent rounding; do not invent a fee.
        result["costAdjustment"] = _number(total - _decimal(result["cumulativeInterest"]) - _decimal(result["priceGainLoss"]))
        return result
    except (ValueError, TypeError, KeyError, InvalidOperation, OverflowError):
        result.update(status="invalid", reasons=["invalid_income_accounting"])
        for key in ("currentAccruedInterestPer100", "purchaseAccruedInterestPer100",
                    "currentAccruedInterestAmount", "purchaseAccruedInterestAmount", "retainedCouponCash",
                    "cumulativeInterest", "priceGainLoss", "costAdjustment", "currentValue", "totalGainLoss", "totalGainLossPercent"):
            result[key] = None
        return result
