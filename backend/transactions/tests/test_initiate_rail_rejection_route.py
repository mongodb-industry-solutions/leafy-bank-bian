"""A rail refusal answers Initiate with the stored REJECTED payment, not a 400.

The payment is already REJECTED in the database when the rail NACK is raised; the caller needs
that payment to open and read the reason. Any other business error is still a 400.
"""

from contexts.payment_order_initiation.domain import reject_reasons
from tests.test_v14_entry_points import (  # noqa: F401 - fixtures are used by name
    _payment,
    call,
    service,
)


def _rejecting(fake, payment_id):
    def initiate_payment(**kw):
        exc = reject_reasons.PaymentRejected(
            "Rail rejected the payment message — RJCT: Invalid file format",
            reason_code="FF01", initiator=reject_reasons.NETWORK_OR_INTERMEDIARY,
        )
        exc.payment_id = payment_id
        raise exc

    fake.initiate_payment = initiate_payment


def test_a_rail_refusal_returns_the_rejected_payment(service):  # noqa: F811
    fake = service("REJECTED")
    _rejecting(fake, "PAY-REJ")

    status, body = call("POST", "/PaymentOrderInitiation/Initiate", _payment())

    assert status == 200
    assert body["paymentId"] == "PAY-REJ"
    assert body["status"] == "REJECTED"
    assert body["stepUpRequired"] is False
    assert body["payment"]["paymentId"] == "PAY-REJ"


def test_a_rail_refusal_without_a_stored_payment_is_still_a_400(service):  # noqa: F811
    fake = service("REJECTED")
    _rejecting(fake, "PAY-MISSING")

    status, body = call("POST", "/PaymentOrderInitiation/Initiate", _payment())

    assert status == 400
    assert "Rail rejected" in body["detail"]


def test_any_other_business_error_is_still_a_400(service):  # noqa: F811
    fake = service("REJECTED")

    def initiate_payment(**kw):
        raise ValueError("Amount exceeds the limit")

    fake.initiate_payment = initiate_payment

    status, body = call("POST", "/PaymentOrderInitiation/Initiate", _payment())

    assert status == 400
    assert body["detail"] == "Amount exceeds the limit"
