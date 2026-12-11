"""Phase 6.1: an RDFI can return a held incoming ACH entry before it posts. Only three edges
are new; the rest of the transition table is pinned to what it was before."""

from contexts.payment_order_initiation.domain.lifecycle import TRANSITIONS

_BEFORE = {
    "DRAFT": ['CANCELLED', 'FAILED', 'INITIATED', 'RECEIVED', 'REJECTED'],
    "INITIATED": ['CANCELLED', 'FAILED', 'PENDING_APPROVAL', 'PENDING_FUNDS', 'REJECTED', 'VALIDATED'],
    "VALIDATED": ['CANCELLED', 'ENRICHED', 'FAILED', 'REJECTED'],
    "ENRICHED": ['CANCELLED', 'FAILED', 'FINAL_VALIDATED', 'REJECTED'],
    "FINAL_VALIDATED": ['ACCEPTED', 'CANCELLED', 'CUTOFF_EXCEPTION', 'FAILED', 'REJECTED', 'ROUTED'],
    "ROUTED": ['AUTHORISED', 'CANCELLED', 'FAILED', 'MANUAL_FRAUD_REVIEW', 'PENDING_SCREENING', 'REJECTED'],
    "AUTHORISED": ['APPROVED', 'CANCELLED', 'FAILED', 'REJECTED'],
    "APPROVED": ['CANCELLED', 'FAILED', 'REJECTED', 'SUBMITTED'],
    "SUBMITTED": ['FAILED', 'IN_PROGRESS', 'REFUNDED', 'REJECTED', 'RETURNED', 'REVERSED'],
    "IN_PROGRESS": ['FAILED', 'POSTED', 'REFUNDED', 'REJECTED', 'RETURNED', 'REVERSED', 'SETTLED'],
    "POSTED": ['FAILED', 'REFUNDED', 'REJECTED', 'RETURNED', 'REVERSED', 'SETTLED'],
    "SETTLED": ['FAILED', 'RECONCILED', 'REFUNDED', 'RETURNED', 'REVERSED'],
    "RECONCILED": ['FAILED', 'REFUNDED', 'RETURNED', 'REVERSED'],
    "MANUAL_FRAUD_REVIEW": ['AUTHORISED', 'CANCELLED', 'FAILED', 'REJECTED'],
    "RECEIVED": ['CANCELLED', 'FAILED', 'REJECTED', 'RETURNED', 'VALIDATED'],
    "ACCEPTED": ['FAILED', 'IN_PROGRESS', 'REFUNDED', 'RETURNED', 'REVERSED'],
    "PENDING_APPROVAL": ['CANCELLED', 'FAILED', 'PENDING_FUNDS', 'REJECTED', 'VALIDATED'],
    "PENDING_FUNDS": ['CANCELLED', 'FAILED', 'REJECTED', 'VALIDATED'],
    "PENDING_SCREENING": ['AUTHORISED', 'CANCELLED', 'CUTOFF_EXCEPTION', 'FAILED',
                          'MANUAL_FRAUD_REVIEW', 'REJECTED', 'ROUTED'],
    "CUTOFF_EXCEPTION": ['CANCELLED', 'FAILED', 'REJECTED', 'ROUTED'],
    "REFUNDED": [], "RETURNED": [], "FAILED": [], "REJECTED": [], "REVERSED": [], "CANCELLED": [],
}
_NEW_EDGES = {"VALIDATED", "ENRICHED", "FINAL_VALIDATED"}


def test_a_held_inbound_entry_can_be_returned_from_validated_enriched_and_final_validated():
    for state in _NEW_EDGES:
        assert "RETURNED" in TRANSITIONS[state]


def test_every_other_transition_is_unchanged():
    expected = {state: frozenset(successors) for state, successors in _BEFORE.items()}
    for state in _NEW_EDGES:
        expected[state] = expected[state] | {"RETURNED"}
    assert TRANSITIONS == expected
