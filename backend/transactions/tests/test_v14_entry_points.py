"""v14 entry points and the original routes they front.

Each v14 route delegates to the original handler, so these tests pin two things: the new
address reaches the right service call with the right arguments, and the original address is
still registered. `httpx` is not installed, so requests are driven through the ASGI app
directly; `payments_service` is replaced with a recorder so no database is needed.

Importing `main` builds the app but starts no worker and opens no connection (workers are
switched off below; `MongoClient` connects lazily).
"""

import asyncio
import json
import os

# `main` calls `load_dotenv` at import, which writes the developer's `.env` into `os.environ`
# and would change what every later test sees. Import it under a snapshot and restore after.
_ENV_BEFORE = dict(os.environ)
os.environ.setdefault("MONGODB_URI", "mongodb://127.0.0.1:1/?serverSelectionTimeoutMS=200")
os.environ["ENABLE_SETTLEMENT_COMPLETION"] = "false"
os.environ["ENABLE_STATEMENT_SIM"] = "false"
os.environ["ENABLE_INBOUND_SIM"] = "false"

import pytest  # noqa: E402

import main  # noqa: E402

os.environ.clear()
os.environ.update(_ENV_BEFORE)


class _Payments:
    def __init__(self, status):
        self._status = status

    def find_one(self, query, projection=None):
        if query.get("paymentId") == "PAY-MISSING":
            return None
        return {"paymentId": query["paymentId"], "status": self._status, "customerId": "CUST-1"}


class FakeService:
    """Records every call; returns a minimal payment document."""

    def __init__(self, status="PENDING_APPROVAL"):
        self.calls = []
        self.payments = _Payments(status)

    def _doc(self, payment_id="PAY-1", status="OK"):
        return {"paymentId": payment_id, "status": status}

    def with_history(self, doc):
        return doc

    def approve_payment(self, payment_id, **kw):
        self.calls.append(("approve_payment", payment_id, kw))
        return self._doc(payment_id)

    def resolve_review(self, payment_id, **kw):
        self.calls.append(("resolve_review", payment_id, kw))
        return self._doc(payment_id)

    def resolve_screening(self, payment_id, **kw):
        self.calls.append(("resolve_screening", payment_id, kw))
        return self._doc(payment_id)

    def recheck_funds(self, payment_id):
        self.calls.append(("recheck_funds", payment_id, {}))
        return self._doc(payment_id), 0

    def decide_cutoff(self, payment_id, **kw):
        self.calls.append(("decide_cutoff", payment_id, kw))
        return self._doc(payment_id)

    def hold_next_value_date(self, payment_id, **kw):
        self.calls.append(("hold_next_value_date", payment_id, kw))
        return self._doc(payment_id)

    def confirm_to_originator(self, payment_id):
        self.calls.append(("confirm_to_originator", payment_id, {}))
        return {"paymentId": payment_id, "confirmed": True}

    def resume_payment(self, payment_id, **kw):
        self.calls.append(("resume_payment", payment_id, kw))
        return self._doc(payment_id)

    def initiate_payment(self, **kw):
        self.calls.append(("initiate_payment", kw["customer_ref"], {}))
        return self._doc("PAY-NEW")

    def simulate_inbound(self, scenario, **kw):
        self.calls.append(("simulate_inbound", scenario, kw))
        return self._doc("PAY-IN")

    def generate_statement(self, **kw):
        self.calls.append(("generate_statement", None, kw))
        return None

    def issue_corrected_statement(self, exception_id):
        self.calls.append(("issue_corrected_statement", exception_id, {}))
        return {
            "paymentMessageId": "MSG-1", "entries": [],
            "statement": {"accountCode": "1111", "sequence": 2, "correction": True},
        }


@pytest.fixture
def service(monkeypatch):
    def install(status="PENDING_APPROVAL"):
        fake = FakeService(status)
        monkeypatch.setattr(main, "payments_service", fake)
        return fake

    monkeypatch.setattr(
        main.party_auth, "resolve_identity",
        lambda authorization, customer_id: {"customer_ref": customer_id})
    return install


def call(method, path, body=None):
    payload = json.dumps(body).encode() if body is not None else b""
    sent = []

    async def receive():
        return {"type": "http.request", "body": payload, "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http", "http_version": "1.1", "method": method, "path": path,
        "raw_path": path.encode(), "query_string": b"", "scheme": "http", "root_path": "",
        "headers": [(b"content-type", b"application/json")],
        "server": ("test", 80), "client": ("test", 1),
    }
    asyncio.run(main.app(scope, receive, send))
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    text = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return status, json.loads(text or b"null")


# --- every address is registered --------------------------------------------------

ORIGINAL_ROUTES = [
    ("POST", "/PaymentOrderInitiation/BulkInitiate"),
    ("POST", "/PaymentOrderProcedure/Resume"),
    ("POST", "/PaymentOrderProcedure/Approve"),
    ("POST", "/PaymentOrderProcedure/FundsRecheck"),
    ("POST", "/PaymentOrderProcedure/CutoffDecision"),
    ("POST", "/PaymentOrderProcedure/HoldNextValueDate"),
    ("POST", "/TransactionAuthorization/Resolve"),
    ("POST", "/TransactionAuthorization/Screening/Resolve"),
    ("POST", "/PaymentConfirmation/Execute"),
    ("POST", "/FinancialGateway/{financialgatewayid}/Inbound/Simulate"),
    ("POST", "/FinancialGateway/{financialgatewayid}/Statement/Generate"),
    ("POST", "/FinancialGateway/{financialgatewayid}/Statement/Correction"),
]
V14_ROUTES = [
    ("POST", "/PaymentOrderInitiation/{paymentorderinitiationid}/Update"),
    ("POST", "/PaymentOrderInitiation/{paymentorderinitiationid}/OrderInitiation/{orderinitiationid}/Exchange"),
    ("POST", "/TransactionAuthorization/{transactionauthorizationid}/Grant"),
    ("POST", "/TransactionAuthorization/{transactionauthorizationid}/Exchange"),
    ("POST", "/PaymentRail/{paymentrailid}/Control"),
    ("POST", "/PaymentConfirmation/{paymentconfirmationid}/Execute"),
]


def _registered():
    return {(m, r.path) for r in main.app.routes for m in getattr(r, "methods", ())}


@pytest.mark.parametrize("route", ORIGINAL_ROUTES + V14_ROUTES)
def test_route_is_registered(route):
    assert route in _registered()


# --- Initiate: single payment unchanged, `items` is the batch ----------------------

def test_initiate_rejects_an_invalid_single_payment_with_422_naming_the_missing_fields():
    status, body = call("POST", "/PaymentOrderInitiation/Initiate", {"customerId": "CUST-1"})
    assert status == 422
    assert {"type", "rail", "debtor", "creditor"} <= {e["loc"][-1] for e in body["detail"]}
    assert all("items" not in e["loc"] for e in body["detail"])


def test_initiate_rejects_an_empty_batch_with_422():
    status, body = call("POST", "/PaymentOrderInitiation/Initiate", {"items": []})
    assert status == 422
    assert body["detail"][0]["loc"][-1] == "items"


def _payment(customer="CUST-1"):
    return {
        "customerId": customer, "type": "CREDIT_TRANSFER", "rail": "INTERNAL",
        "debtor": {"accountId": "ACC-1"}, "creditor": {"accountId": "ACC-2"},
        "instructedAmount": 10, "instructedCurrency": "USD",
    }


def test_initiate_single_payment_still_initiates_once(service):
    fake = service()
    status, body = call("POST", "/PaymentOrderInitiation/Initiate", _payment())
    assert status == 200
    assert body["paymentId"] == "PAY-NEW"
    assert [c[0] for c in fake.calls] == ["initiate_payment"]


def test_initiate_with_items_runs_the_batch_and_matches_bulk_initiate(service):
    fake = service()
    batch = {"items": [_payment("CUST-1"), _payment("CUST-2")]}
    status, via_initiate = call("POST", "/PaymentOrderInitiation/Initiate", batch)
    status_old, via_bulk = call("POST", "/PaymentOrderInitiation/BulkInitiate", batch)
    assert status == status_old == 200
    assert via_initiate == via_bulk
    assert (via_initiate["requested"], via_initiate["settled"], via_initiate["failed"]) == (2, 2, 0)
    assert [c[1] for c in fake.calls] == ["CUST-1", "CUST-2", "CUST-1", "CUST-2"]


# --- TransactionAuthorization/{id}/Grant -------------------------------------------

def test_grant_at_pending_approval_calls_approve_with_the_approver(service):
    fake = service("PENDING_APPROVAL")
    status, _ = call("POST", "/TransactionAuthorization/PAY-1/Grant",
                     {"decision": "APPROVED", "approverId": "CUST-9"})
    assert status == 200
    assert fake.calls == [
        ("approve_payment", "PAY-1", {"approver_id": "CUST-9", "decision": "APPROVED"})]


def test_grant_at_pending_approval_requires_an_approver(service):
    fake = service("PENDING_APPROVAL")
    status, _ = call("POST", "/TransactionAuthorization/PAY-1/Grant", {"decision": "APPROVED"})
    assert status == 400
    assert fake.calls == []


def test_grant_at_manual_fraud_review_calls_resolve_review(service):
    fake = service("MANUAL_FRAUD_REVIEW")
    status, _ = call("POST", "/TransactionAuthorization/PAY-1/Grant", {"decision": "REJECTED"})
    assert status == 200
    assert fake.calls == [("resolve_review", "PAY-1", {"decision": "REJECTED"})]


def test_grant_refuses_an_approver_outside_pending_approval(service):
    fake = service("MANUAL_FRAUD_REVIEW")
    status, _ = call("POST", "/TransactionAuthorization/PAY-1/Grant",
                     {"decision": "APPROVED", "approverId": "CUST-9"})
    assert status == 400
    assert fake.calls == []


def test_grant_on_an_unknown_payment_is_404(service):
    service()
    status, _ = call("POST", "/TransactionAuthorization/PAY-MISSING/Grant", {"decision": "APPROVED"})
    assert status == 404


def test_the_original_resolve_and_approve_routes_still_reach_the_same_calls(service):
    fake = service()
    call("POST", "/TransactionAuthorization/Resolve", {"paymentId": "PAY-1", "decision": "APPROVED"})
    call("POST", "/PaymentOrderProcedure/Approve",
         {"paymentId": "PAY-1", "approverId": "CUST-9", "decision": "APPROVED"})
    assert [c[0] for c in fake.calls] == ["resolve_review", "approve_payment"]


# --- other v14 addresses -------------------------------------------------------------

def test_screening_exchange(service):
    fake = service()
    status, _ = call("POST", "/TransactionAuthorization/PAY-1/Exchange",
                     {"analystId": "A-1", "outcome": "CLEAR"})
    assert status == 200
    assert fake.calls == [("resolve_screening", "PAY-1", {"analyst_id": "A-1", "outcome": "CLEAR"})]


def test_funds_recheck_exchange_ignores_the_order_id(service):
    fake = service()
    status, body = call(
        "POST", "/PaymentOrderInitiation/PAY-1/OrderInitiation/ORD-1/Exchange")
    assert status == 200
    assert body["stillShortBy"] == 0
    assert fake.calls == [("recheck_funds", "PAY-1", {})]


def test_resume_via_update_matches_the_original_resume_route(service):
    fake = service()
    status, via_update = call("POST", "/PaymentOrderInitiation/PAY-1/Update")
    status_old, via_resume = call("POST", "/PaymentOrderProcedure/Resume", {"paymentId": "PAY-1"})
    assert status == status_old == 200
    assert via_update == via_resume
    assert fake.calls[0] == fake.calls[1]
    assert fake.calls[0][:2] == ("resume_payment", "PAY-1")


def test_cutoff_decision_via_control(service):
    fake = service()
    status, _ = call("POST", "/PaymentRail/PAY-1/Control", {
        "controlAction": "CutoffDecision", "decision": "EXPEDITE", "decidedBy": "OPS-1"})
    assert status == 200
    assert fake.calls == [
        ("decide_cutoff", "PAY-1", {"decision": "EXPEDITE", "decided_by": "OPS-1"})]


def test_hold_next_value_date_via_control(service):
    fake = service()
    status, _ = call("POST", "/PaymentRail/PAY-1/Control", {
        "controlAction": "HoldNextValueDate", "decidedBy": "OPS-1", "reason": "cutoff"})
    assert status == 200
    assert fake.calls == [
        ("hold_next_value_date", "PAY-1", {"decided_by": "OPS-1", "reason": "cutoff"})]


def test_control_rejects_a_missing_action_field(service):
    service()
    status, _ = call("POST", "/PaymentRail/PAY-1/Control",
                     {"controlAction": "CutoffDecision", "decidedBy": "OPS-1"})
    assert status == 422


def test_payment_confirmation_execute_by_id(service):
    fake = service()
    status, body = call("POST", "/PaymentConfirmation/PAY-1/Execute")
    assert status == 200
    assert body["paymentId"] == "PAY-1"
    assert fake.calls == [("confirm_to_originator", "PAY-1", {})]


# --- FinancialGateway: the one-click simulations ride on Inbound/Initiate ------------

def test_inbound_initiate_requires_exactly_one_of_message_and_simulation(service):
    service()
    status, _ = call("POST", "/FinancialGateway/GW-WIRE-01/Inbound/Initiate", {})
    assert status == 422
    status, _ = call("POST", "/FinancialGateway/GW-WIRE-01/Inbound/Initiate",
                     {"message": {}, "simulation": {"kind": "STATEMENT"}})
    assert status == 422


def test_inbound_simulation_matches_the_original_simulate_route(service):
    fake = service()
    sim = {"scenario": "SANCTIONS", "wireType": "INTERNATIONAL", "amount": 250.0}
    status, via_initiate = call("POST", "/FinancialGateway/GW-WIRE-01/Inbound/Initiate",
                                {"simulation": {"kind": "INBOUND_WIRE", **sim}})
    status_old, via_simulate = call(
        "POST", "/FinancialGateway/GW-WIRE-01/Inbound/Simulate", sim)
    assert status == status_old == 200
    assert via_initiate == via_simulate
    assert fake.calls[0] == fake.calls[1]
    assert fake.calls[0][1] == "SANCTIONS"


def test_statement_generate_simulation_matches_the_original_route(service):
    fake = service()
    status, via_initiate = call("POST", "/FinancialGateway/GW-WIRE-01/Inbound/Initiate", {
        "simulation": {"kind": "STATEMENT", "accountCode": "1121", "includeOrphan": False}})
    status_old, via_generate = call("POST", "/FinancialGateway/GW-WIRE-01/Statement/Generate",
                                    {"accountCode": "1121", "includeOrphan": False})
    assert status == status_old == 200
    assert via_initiate == via_generate == {"generated": False, "accountCode": "1121"}
    assert fake.calls[0] == fake.calls[1]


def test_statement_correction_simulation_matches_the_original_route(service):
    fake = service()
    status, via_initiate = call("POST", "/FinancialGateway/GW-WIRE-01/Inbound/Initiate", {
        "simulation": {"kind": "STATEMENT_CORRECTION", "exceptionId": "EXC-1"}})
    status_old, via_correction = call(
        "POST", "/FinancialGateway/GW-WIRE-01/Statement/Correction", {"exceptionId": "EXC-1"})
    assert status == status_old == 200
    assert via_initiate == via_correction
    assert fake.calls[0] == fake.calls[1] == ("issue_corrected_statement", "EXC-1", {})


def test_a_real_camt053_message_is_refused_until_it_is_supported(service):
    service()
    status, _ = call("POST", "/FinancialGateway/GW-WIRE-01/Inbound/Initiate",
                     {"messageType": "camt.053", "message": {"x": 1}})
    assert status == 400
