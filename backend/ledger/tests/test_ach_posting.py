"""ACH phase 4.10: the ledger's posting rules and settlement worker need no change for ACH.

The principal, settlement and reversal legs are driven by the clearing account's own
`gl.accountCode`, so `ACC-CLEARING-ACH` (GL 1132) flows through the same decomposition as a wire.
"""

from shared.posting_rules import (
    SIDE_CREDIT, SIDE_DEBIT, decompose_principal_payment, decompose_reversal, decompose_settlement,
)
from workers.settlement_worker import build_settlement_event


class _CoA:
    _CONTROLS = {"2111": "2110", "1132": "1130", "1121": "1120"}

    def require_active_posting_account(self, code):
        if code not in self._CONTROLS:
            raise ValueError(f"{code!r} not in the stub CoA")

    def control_account_for(self, code):
        return self._CONTROLS[code]


_COA = _CoA()
_CUSTOMER = {"accountId": "ACC-cust", "gl": {"accountCode": "2111"}}
_CLEARING = {"accountId": "ACC-CLEARING-ACH", "type": "NOSTRO", "gl": {"accountCode": "1132"}}
_PAYMENT = {"paymentId": "PAY-ach0001", "amount": 250.0, "currency": "USD", "rail": "ACH",
            "paymentType": "CREDIT_TRANSFER",
            "clearing": {"settlementAccountCode": "1121", "settledAt": "2026-12-10T15:30:00.000Z"}}
_TXN = {"paymentId": "PAY-ach0001", "txnId": "TXN-ach0001", "amount": 250.0, "currency": "USD"}


def _by_side(legs):
    return ({l.side: l for l in legs}[SIDE_DEBIT], {l.side: l for l in legs}[SIDE_CREDIT])


def _net(code, *leg_sets):
    total = 0
    for legs in leg_sets:
        for leg in legs:
            if leg.gl_account_code == code:
                total += leg.amount_minor if leg.side == SIDE_DEBIT else -leg.amount_minor
    return total


def test_origination_posts_customer_deposit_against_ach_clearing():
    legs = decompose_principal_payment(amount=250.0, currency="USD", debtor_account=_CUSTOMER,
                                       creditor_account=_CLEARING, coa=_COA)
    debit, credit = _by_side(legs)
    assert (debit.gl_account_code, credit.gl_account_code) == ("2111", "1132")
    assert debit.amount_minor == credit.amount_minor == 25000


def test_settlement_releases_ach_clearing_to_the_central_bank_account():
    legs = decompose_settlement(amount=250.0, currency="USD", clearing_account=_CLEARING,
                                settlement_account_code="1121", coa=_COA)
    debit, credit = _by_side(legs)
    assert (debit.gl_account_code, credit.gl_account_code) == ("1132", "1121")


def test_clearing_nets_to_zero_after_origination_and_settlement():
    principal = decompose_principal_payment(amount=250.0, currency="USD", debtor_account=_CUSTOMER,
                                            creditor_account=_CLEARING, coa=_COA)
    settlement = decompose_settlement(amount=250.0, currency="USD", clearing_account=_CLEARING,
                                      settlement_account_code="1121", coa=_COA)
    assert _net("1132", principal, settlement) == 0


def test_an_approved_reversal_also_nets_clearing_to_zero():
    principal = decompose_principal_payment(amount=250.0, currency="USD", debtor_account=_CUSTOMER,
                                            creditor_account=_CLEARING, coa=_COA)
    reversal = decompose_reversal(amount=250.0, currency="USD", debtor_account=_CUSTOMER,
                                  creditor_account=_CLEARING, coa=_COA)
    assert _net("1132", principal, reversal) == 0 and _net("2111", principal, reversal) == 0


def test_the_settlement_event_is_keyed_per_payment_and_balanced():
    event = build_settlement_event(_PAYMENT, _TXN, _CLEARING, _COA)
    assert event["idempotencyKey"] == "PAY-ach0001-SETTLEMENT"
    assert event["debitLeg"]["glAccountCode"] == "1132"
    assert event["creditLeg"]["glAccountCode"] == "1121"
    assert event["debitLeg"]["amount"] == event["creditLeg"]["amount"] == 25000
