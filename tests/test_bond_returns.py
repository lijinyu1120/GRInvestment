"""Synthetic, offline cash/interest accounting checks; no investor fixtures."""

from copy import deepcopy
from datetime import date
from decimal import Decimal
import json
import unittest

from ai_chatbot_lambda import bond_returns as returns


def holding(isin="XS3298830434", purchase="2026-05-15", through="2026-12-06", face=100000, cost=None, avg=100):
    terms = returns.BOND_TERMS[isin]
    opening = returns.accrued_per100(terms, purchase)
    if cost is None:
        cost = float((Decimal(str(face)) * (Decimal(str(avg)) + opening) / 100).quantize(Decimal("0.01")))
    payments = [{"id": f"{isin}:{day.isoformat()}", "scheduledDate": day.isoformat(),
                 "receivedDate": day.isoformat(), "amountPer100": float(Decimal(terms["couponRate"]) / 2),
                 "status": "received", "retained": True}
                for day in returns.coupon_schedule(terms) if purchase < day.isoformat() <= through]
    return {"isin": isin, "nominalPrincipal": face, "actualTradeAmount": cost, "avgCost": avg,
            "purchaseDate": purchase, "incomeAccounting": {
                "version": 1, "distributionPolicy": "retain_until_exit",
                "purchaseAccruedInterestPer100": float(opening), "openingInterestSource": "contractual_30_360",
                "paymentsConfirmedThrough": through, "confirmationSource": "operator_confirmed_schedule",
                "couponPayments": payments,
            }}


class BondReturnsTests(unittest.TestCase):
    def test_server_owned_terms_and_schedules_remain_instrument_specific(self):
        old, new = (returns.BOND_TERMS[isin] for isin in ("XS3298830434", "XS3099012406"))
        self.assertEqual(returns.coupon_schedule(old), [date(2026, 9, 9), date(2027, 3, 9), date(2027, 9, 9),
                                                       date(2028, 3, 9), date(2028, 9, 9), date(2029, 3, 9)])
        self.assertEqual(returns.coupon_schedule(new)[0], date(2025, 12, 26))
        self.assertEqual(returns.coupon_schedule(new)[-1], date(2028, 6, 26))
        self.assertEqual(returns.accrued_per100(old, "2026-05-15"), Decimal("11.8") * 66 / 360)
        self.assertEqual(returns.accrued_per100(new, "2026-11-09"), Decimal("4.389"))
        self.assertEqual(returns.accrued_per100(old, "2026-09-09"), 0)
        self.assertEqual(returns.accrued_per100(old, "2029-03-10"), 0)

    def test_30_360_bond_basis_uses_period_start_and_no_undocumented_february_end_adjustment(self):
        terms = returns.BOND_TERMS["XS3298830434"]
        self.assertEqual(returns.accrued_per100(terms, "2026-05-31"), Decimal("11.8") * 82 / 360)
        self.assertEqual(returns._days_30_360(date(2026, 1, 30), date(2026, 1, 31)), 0)
        self.assertEqual(returns._days_30_360(date(2026, 2, 28), date(2026, 3, 9)), 11)

    def test_purchase_day_does_not_charge_purchased_interest_twice(self):
        bond = holding(through="2026-05-15")
        result = returns.calculate_bond_returns(bond, 100, "2026-05-15", as_of="2026-05-15")
        self.assertEqual(result["status"], "available")
        self.assertGreater(result["purchaseAccruedInterestAmount"], 0)
        self.assertEqual(result["currentValue"], bond["actualTradeAmount"])
        self.assertEqual(result["cumulativeInterest"], 0)
        self.assertEqual(result["totalGainLoss"], 0)
        self.assertEqual(result["priceGainLoss"], 0)
        self.assertEqual(result["costAdjustment"], 0)

    def test_coupon_payment_resets_ai_without_losing_retained_cash(self):
        bond = holding()
        before = returns.calculate_bond_returns(bond, 100, as_of="2026-09-08")
        paid = returns.calculate_bond_returns(bond, 100, as_of="2026-09-09")
        self.assertEqual(before["retainedCouponCash"], 0)
        self.assertEqual(paid["retainedCouponCash"], 5900)
        self.assertEqual(paid["currentAccruedInterestAmount"], 0)
        self.assertEqual(paid["cumulativeInterest"], 3736.67)
        self.assertAlmostEqual(paid["totalGainLoss"] - before["totalGainLoss"], 32.78, places=2)

    def test_new_bond_uses_its_coupon_rate_and_each_investors_purchase_date(self):
        bond = holding("XS3099012406", "2026-11-09", face=99020, cost=100000, avg=96.55)
        result = returns.calculate_bond_returns(bond, "91.75", "2026-12-04 06:00:00", as_of="2026-12-06")
        self.assertEqual(result["status"], "available")
        self.assertEqual(result["retainedCouponCash"], 0)
        self.assertEqual(result["currentAccruedInterestPer100"], 5.28)
        self.assertEqual(result["purchaseAccruedInterestPer100"], 4.389)
        self.assertEqual(result["cumulativeInterest"], 882.27)
        self.assertEqual(result["priceGainLoss"], -4752.96)
        self.assertAlmostEqual(result["cumulativeInterest"] + result["priceGainLoss"] + result["costAdjustment"],
                               result["totalGainLoss"], places=2)
        self.assertIn("market_price_date_differs_from_asof", result["reasons"])

    def test_each_coupon_cash_is_rounded_to_cents_before_aggregation(self):
        bond = holding("XS3099012406", "2025-06-26", through="2026-12-26", face=1)
        result = returns.calculate_bond_returns(bond, 100, as_of="2026-12-26")
        self.assertEqual(result["retainedCouponCash"], 0.18)  # 3 × round(0.0594), not round(0.1782).
        self.assertEqual(result["currentValue"], 1.18)
        self.assertEqual(result["totalGainLoss"], 0.18)

    def test_no_market_price_does_not_hide_independently_calculable_interest(self):
        result = returns.calculate_bond_returns(holding(), as_of="2026-12-06")
        self.assertEqual(result["status"], "available")
        self.assertIsNotNone(result["cumulativeInterest"])
        self.assertEqual(result["retainedCouponCash"], 5900)
        for key in ("currentValue", "priceGainLoss", "totalGainLoss", "totalGainLossPercent"):
            self.assertIsNone(result[key])
        self.assertIn("market_price_unavailable", result["reasons"])

    def test_missing_accounting_never_silently_uses_the_old_formula(self):
        bond = holding()
        del bond["incomeAccounting"]
        result = returns.calculate_bond_returns(bond, 100, as_of="2026-12-06")
        self.assertEqual(result["status"], "unconfigured")
        self.assertIsNone(result["currentValue"])
        self.assertIsNone(result["totalGainLoss"])
        self.assertIsNone(result["retainedCouponCash"])

    def test_scheduled_pending_unconfirmed_or_future_cash_never_becomes_received_cash(self):
        for variant in ("missing", "scheduled", "pending", "future_receipt", "unconfirmed"):
            with self.subTest(variant=variant):
                bond = holding()
                payment = bond["incomeAccounting"]["couponPayments"][0]
                if variant == "missing":
                    bond["incomeAccounting"]["couponPayments"] = []
                elif variant in ("scheduled", "pending"):
                    payment["status"] = variant
                elif variant == "future_receipt":
                    payment["receivedDate"] = "2026-12-07"
                else:
                    bond["incomeAccounting"]["paymentsConfirmedThrough"] = "2026-09-08"
                result = returns.calculate_bond_returns(bond, 100, as_of="2026-12-06")
                self.assertEqual(result["status"], "pending_coupon_confirmation")
                self.assertEqual(result["retainedCouponCash"], 0)
                self.assertEqual(result["pendingCouponDates"], ["2026-09-09"])
                self.assertIsNone(result["cumulativeInterest"])
                self.assertIsNone(result["currentValue"])
                self.assertIsNone(result["totalGainLoss"])

    def test_future_coupon_not_yet_due_is_not_added_even_if_later_confirmed_in_ledger(self):
        bond = holding(through="2027-03-09")
        result = returns.calculate_bond_returns(bond, 100, as_of="2026-12-06")
        self.assertEqual(result["status"], "available")
        self.assertEqual(result["retainedCouponCash"], 5900)
        self.assertEqual(result["pendingCouponDates"], [])

    def test_malformed_duplicate_cross_instrument_and_unretained_payments_fail_closed(self):
        for variant in ("duplicate", "other_isin", "wrong_amount", "unretained", "before_purchase", "wrong_opening"):
            with self.subTest(variant=variant):
                bond = holding()
                accounting = bond["incomeAccounting"]
                payment = accounting["couponPayments"][0]
                if variant == "duplicate":
                    accounting["couponPayments"].append(deepcopy(payment))
                elif variant == "other_isin":
                    payment["id"] = "XS3099012406:2026-09-09"
                elif variant == "wrong_amount":
                    payment["amountPer100"] = 5.94
                elif variant == "unretained":
                    payment["retained"] = False
                elif variant == "wrong_opening":
                    accounting["purchaseAccruedInterestPer100"] = 0
                else:
                    bond["purchaseDate"] = "2026-09-09"
                    accounting["purchaseAccruedInterestPer100"] = 0
                result = returns.calculate_bond_returns(bond, 100, as_of="2026-12-06")
                self.assertEqual(result["status"], "invalid")
                self.assertIsNone(result["totalGainLoss"])
                self.assertIsNone(result["retainedCouponCash"])
                self.assertIsNone(result["currentAccruedInterestPer100"])
                self.assertIsNone(result["purchaseAccruedInterestAmount"])

    def test_explicit_unknown_conflicting_identity_and_bad_dates_fail_closed(self):
        for updates in ({"isin": "UNKNOWN"}, {"isin": None}, {"isin": ""}, {"issuer": "Other issuer"},
                        {"couponRate": 99}, {"nominalPrincipal": float("nan")}, {"purchaseDate": "2026-02-30"}):
            with self.subTest(fields=list(updates)):
                self.assertEqual(returns.calculate_bond_returns({**holding(), **updates}, 100, as_of="2026-12-06")["status"], "invalid")
        legacy = holding()
        del legacy["isin"]
        self.assertEqual(returns.calculate_bond_returns(legacy, 100, as_of="2026-12-06")["status"], "available")

    def test_maturity_stops_interest_and_requires_confirmed_redemption_instead_of_assuming_par(self):
        bond = holding(through="2029-03-09")
        result = returns.calculate_bond_returns(bond, 100, as_of="2029-03-10")
        self.assertEqual(result["status"], "redemption_confirmation_required")
        self.assertEqual(result["currentAccruedInterestAmount"], 0)
        self.assertIsNotNone(result["cumulativeInterest"])
        self.assertIsNone(result["currentValue"])
        self.assertIsNone(result["totalGainLoss"])
        self.assertEqual(result["priceGainLoss"], 0)

    def test_confirmed_early_redemption_clears_bond_value_and_retains_actual_cash(self):
        bond = holding(through="2027-01-09")
        bond["incomeAccounting"]["redemption"] = {"date": "2027-01-09", "receivedDate": "2027-01-09",
                                                     "principalPer100": 101, "interestPer100": 3.933333333333333,
                                                     "status": "received"}
        redeemed = returns.calculate_bond_returns(bond, 5, as_of="2027-01-09")
        later = returns.calculate_bond_returns(bond, 200, as_of="2027-02-09")
        self.assertEqual(redeemed["status"], "available")
        self.assertEqual(redeemed["currentAccruedInterestAmount"], 0)
        self.assertEqual(redeemed["currentValue"], 110833.33)
        self.assertEqual(redeemed["priceGainLoss"], 1000)
        self.assertEqual(later["currentValue"], redeemed["currentValue"])
        self.assertEqual(later["cumulativeInterest"], redeemed["cumulativeInterest"])

    def test_optional_call_date_alone_never_stops_accrual(self):
        bond = holding()
        bond["callDate"] = "2026-10-09"
        result = returns.calculate_bond_returns(bond, 100, as_of="2026-12-06")
        self.assertEqual(result["status"], "available")
        self.assertGreater(result["currentAccruedInterestAmount"], 0)

    def test_redemption_interest_cannot_duplicate_a_same_day_coupon(self):
        bond = holding()
        bond["incomeAccounting"]["redemption"] = {"date": "2026-09-09", "receivedDate": "2026-09-09",
                                                     "principalPer100": 100, "interestPer100": 5.9, "status": "received"}
        result = returns.calculate_bond_returns(bond, 100, as_of="2026-12-06")
        self.assertEqual(result["status"], "invalid")
        self.assertIsNone(result["currentValue"])

    def test_future_redemption_receipt_is_not_cash_and_future_option_is_not_effective(self):
        bond = holding()
        bond["incomeAccounting"]["redemption"] = {"date": "2026-12-06", "receivedDate": "2026-12-07",
                                                     "principalPer100": 100, "interestPer100": 2, "status": "received"}
        result = returns.calculate_bond_returns(bond, 100, as_of="2026-12-06")
        self.assertEqual(result["status"], "redemption_confirmation_required")
        self.assertIsNone(result["currentValue"])
        self.assertIsNone(result["cumulativeInterest"])
        bond["incomeAccounting"]["redemption"]["date"] = "2026-12-07"
        result = returns.calculate_bond_returns(bond, 100, as_of="2026-12-06")
        self.assertEqual(result["status"], "available")
        self.assertGreater(result["currentAccruedInterestAmount"], 0)

    def test_received_coupon_after_actual_full_redemption_is_invalid_but_future_plan_is_not_cash(self):
        bond = holding(through="2027-03-09")
        bond["incomeAccounting"]["redemption"] = {"date": "2027-01-09", "receivedDate": "2027-01-09",
                                                     "principalPer100": 100, "interestPer100": 3.9, "status": "received"}
        invalid = returns.calculate_bond_returns(bond, 100, as_of="2027-03-09")
        self.assertEqual(invalid["status"], "invalid")
        bond["incomeAccounting"]["couponPayments"][-1]["status"] = "scheduled"
        planned = returns.calculate_bond_returns(bond, 100, as_of="2027-03-09")
        self.assertEqual(planned["status"], "available")
        self.assertEqual(planned["retainedCouponCash"], 5900)

    def test_zero_quote_is_valid_future_quote_is_not_used_and_result_is_json_safe(self):
        zero = returns.calculate_bond_returns(holding(), 0, as_of="2026-12-06")
        self.assertIsNotNone(zero["totalGainLoss"])
        future = returns.calculate_bond_returns(holding(), 100, "2026-12-07", as_of="2026-12-06")
        self.assertIsNone(future["currentValue"])
        self.assertIsNotNone(future["cumulativeInterest"])
        json.dumps(future, allow_nan=False)

    def test_dates_are_strict_and_timezone_timestamps_use_the_utc_calendar_day(self):
        for value in ("20261206", "2026-12-06bad", "2026-12-06Tbad", "2026-02-30", "2026-12-06 "):
            with self.subTest(value=value):
                self.assertEqual(returns.calculate_bond_returns(holding(), 100, as_of=value)["status"], "invalid")
        result = returns.calculate_bond_returns(holding(), 100, as_of="2026-12-05T23:30:00-02:00")
        self.assertEqual(result["asOf"], "2026-12-06")
        self.assertEqual(result["status"], "available")


if __name__ == "__main__":
    unittest.main()
