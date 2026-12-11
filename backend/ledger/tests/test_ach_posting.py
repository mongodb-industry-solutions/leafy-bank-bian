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


# --- ACH phase 5: a SETTLED entry that came back --------------------------------------------

def test_a_settled_return_reverses_against_the_settlement_account_not_clearing():
    from shared.posting_rules import decompose_settled_return
    principal = decompose_principal_payment(amount=250.0, currency="USD", debtor_account=_CUSTOMER,
                                            creditor_account=_CLEARING, coa=_COA)
    settlement = decompose_settlement(amount=250.0, currency="USD", clearing_account=_CLEARING,
                                      settlement_account_code="1121", coa=_COA)
    returned = decompose_settled_return(
        amount=250.0, currency="USD", debtor_account=_CUSTOMER, settlement_account_code="1121",
        clearing_account_id="ACC-CLEARING-ACH", coa=_COA)

    debit, credit = _by_side(returned)
    assert (debit.gl_account_code, credit.gl_account_code) == ("1121", "2111")
    assert debit.amount_minor == credit.amount_minor == 25000
    assert _net("1132", principal, settlement, returned) == 0       # clearing never leaves zero
    assert _net("1121", settlement, returned) == 0                  # the settlement account is restored
    assert _net("2111", principal, returned) == 0                   # the customer is whole again


def test_the_ingest_worker_picks_the_settlement_account_when_the_reversal_says_so():
    from workers.ingest_worker import build_ledger_event
    txn = {**_TXN, "reversalOf": "TXN-ach0001", "settlementReversed": True,
           "settlementAccountCode": "1121"}
    event = build_ledger_event(txn, _CUSTOMER, _CLEARING, _COA)
    assert event["idempotencyKey"] == "PAY-ach0001-REV"
    assert (event["debitLeg"]["glAccountCode"], event["creditLeg"]["glAccountCode"]) == ("1121", "2111")


def test_a_reversal_before_settlement_still_debits_clearing():
    from workers.ingest_worker import build_ledger_event
    event = build_ledger_event({**_TXN, "reversalOf": "TXN-ach0001"}, _CUSTOMER, _CLEARING, _COA)
    assert (event["debitLeg"]["glAccountCode"], event["creditLeg"]["glAccountCode"]) == ("1132", "2111")


# --- ACH phase 5: outgoing DEBITS ------------------------------------------------------------

def _debit_payment():
    return {**_PAYMENT, "direction": "OUTBOUND", "achDetails": {"direction": "DEBIT"}}


def test_a_debit_is_money_flowing_in_even_though_leafy_originates_it():
    from workers.settlement_worker import money_flows_in
    assert money_flows_in(_debit_payment()) is True
    assert money_flows_in(_PAYMENT) is False                       # a credit is not
    assert money_flows_in({"direction": "INBOUND", "rail": "WIRE"}) is True


def test_customer_credited_is_inbound_xor_an_ach_debit():
    from workers.settlement_worker import customer_credited, money_flows_in
    for direction, ach_direction, expected in [
            ("OUTBOUND", "CREDIT", False), ("OUTBOUND", "DEBIT", True),
            ("INBOUND", "CREDIT", True),
            ("INBOUND", "DEBIT", False)]:       # an incoming debit takes the customer's money out
        payment = {"rail": "ACH", "direction": direction, "achDetails": {"direction": ach_direction}}
        assert customer_credited(payment) is expected, payment
        assert money_flows_in(payment) is expected, payment


def test_an_incoming_ach_debit_settles_as_an_outgoing_payment_shape():
    from workers.settlement_worker import build_settlement_event
    payment = {**_PAYMENT, "direction": "INBOUND", "achDetails": {"direction": "DEBIT"}}
    event = build_settlement_event(payment, {**_TXN, "amount": 500.0}, _CLEARING, _COA)
    assert (event["debitLeg"]["glAccountCode"], event["creditLeg"]["glAccountCode"]) == ("1132", "1121")


def test_a_settled_debit_posts_the_inbound_mirror_and_clearing_nets_to_zero():
    customer_credit = decompose_principal_payment(           # Dr clearing / Cr customer, at settlement
        amount=500.0, currency="USD", debtor_account=_CLEARING, creditor_account=_CUSTOMER, coa=_COA)
    event = build_settlement_event(_debit_payment(), {**_TXN, "amount": 500.0}, _CLEARING, _COA)
    assert (event["debitLeg"]["glAccountCode"], event["creditLeg"]["glAccountCode"]) == ("1121", "1132")
    debit, credit = _by_side(customer_credit)
    assert (debit.gl_account_code, credit.gl_account_code) == ("1132", "2111")
    assert _net("1132", customer_credit, decompose_settlement_mirror(500.0)) == 0


def decompose_settlement_mirror(amount):
    from shared.posting_rules import decompose_inbound_settlement
    return decompose_inbound_settlement(amount=amount, currency="USD", clearing_account=_CLEARING,
                                        settlement_account_code="1121", coa=_COA)


def test_a_returned_settled_debit_reverses_against_the_settlement_account():
    from shared.posting_rules import decompose_settled_debit_return
    principal = decompose_principal_payment(amount=500.0, currency="USD", debtor_account=_CLEARING,
                                            creditor_account=_CUSTOMER, coa=_COA)
    settlement = decompose_settlement_mirror(500.0)
    returned = decompose_settled_debit_return(
        amount=500.0, currency="USD", customer_account=_CUSTOMER, settlement_account_code="1121",
        clearing_account_id="ACC-CLEARING-ACH", coa=_COA)
    debit, credit = _by_side(returned)
    assert (debit.gl_account_code, credit.gl_account_code) == ("2111", "1121")
    assert _net("1132", principal, settlement, returned) == 0
    assert _net("1121", settlement, returned) == 0
    assert _net("2111", principal, returned) == 0


def test_the_ingest_worker_posts_a_returned_debit_with_the_clearing_account_as_payer():
    from workers.ingest_worker import build_ledger_event
    txn = {**_TXN, "amount": 500.0, "reversalOf": "TXN-ach0001", "settlementReversed": True,
           "returnedDebit": True, "settlementAccountCode": "1121"}
    event = build_ledger_event(txn, _CLEARING, _CUSTOMER, _COA)       # payer = clearing, payee = customer
    assert (event["debitLeg"]["glAccountCode"], event["creditLeg"]["glAccountCode"]) == ("2111", "1121")


# --- ACH phase 6: entries Leafy receives as RDFI -----------------------------------------------
# No new rule: the four shapes below come from the existing derivations, driven by the same
# `transactions` documents 6.7 (posting) and 6.8 (reversal) write.

def _events(*, credit: bool, returned: bool):
    """The ledger events for one received entry of $500: principal, settlement and, if returned, `-REV`.
    A credit's `transactions` doc has payer clearing / payee customer; a debit's is the reverse."""
    from workers.ingest_worker import build_ledger_event
    payer, payee = (_CLEARING, _CUSTOMER) if credit else (_CUSTOMER, _CLEARING)
    txn = {**_TXN, "amount": 500.0, "direction": "INBOUND"}
    payment = {**_PAYMENT, "direction": "INBOUND",
               "achDetails": {"direction": "CREDIT" if credit else "DEBIT"}}
    events = [build_ledger_event(txn, payer, payee, _COA),
              build_settlement_event(payment, txn, _CLEARING, _COA)]
    if returned:
        # What `compensating_transaction_doc` writes for a posted inbound entry: it inherits
        # `direction INBOUND` and payer/payee; a credit carries `returnedDebit` (the customer was
        # credited), a debit does not.
        events.append(build_ledger_event(
            {**txn, "reversalOf": "TXN-ach0001", "settlementReversed": True,
             "settlementAccountCode": "1121", **({"returnedDebit": True} if credit else {})},
            payer, payee, _COA))
    return events


def _pair(event):
    return event["debitLeg"]["glAccountCode"], event["creditLeg"]["glAccountCode"]


def _net_events(code, events):
    return sum((e["debitLeg"]["amount"] if e["debitLeg"]["glAccountCode"] == code else 0)
               - (e["creditLeg"]["amount"] if e["creditLeg"]["glAccountCode"] == code else 0)
               for e in events)


def test_an_incoming_credit_posts_clearing_to_the_customer_then_the_central_bank_to_clearing():
    principal, settlement = _events(credit=True, returned=False)
    assert _pair(principal) == ("1132", "2111")
    assert _pair(settlement) == ("1121", "1132")
    assert _net_events("1132", [principal, settlement]) == 0


def test_an_incoming_debit_posts_the_customer_to_clearing_then_clearing_to_the_central_bank():
    principal, settlement = _events(credit=False, returned=False)
    assert _pair(principal) == ("2111", "1132")
    assert _pair(settlement) == ("1132", "1121")
    assert _net_events("1132", [principal, settlement]) == 0


def test_a_returned_posted_incoming_credit_takes_the_credit_back_and_nets_everything_to_zero():
    events = _events(credit=True, returned=True)
    assert _pair(events[2]) == ("2111", "1121") and events[2]["idempotencyKey"].endswith("-REV")
    for code in ("1121", "1132", "2111"):
        assert _net_events(code, events) == 0, code


def test_a_returned_posted_incoming_debit_credits_the_customer_back_and_nets_everything_to_zero():
    events = _events(credit=False, returned=True)
    assert _pair(events[2]) == ("1121", "2111") and events[2]["idempotencyKey"].endswith("-REV")
    for code in ("1121", "1132", "2111"):
        assert _net_events(code, events) == 0, code
