"""v14 entry points and the original routes they front (accounts service).

Each v14 route delegates to the original handler, so these tests pin that the new address
reaches the same service call and returns the same body, and that the original address is
still registered. `httpx` is not installed, so requests are driven through the ASGI app
directly (without lifespan, so no worker starts); the services are replaced with recorders.
"""

import asyncio
import json
import os

# `main` calls `load_dotenv` at import, which writes the developer's `.env` into `os.environ`
# and would change what every later test sees. Import it under a snapshot and restore after.
_ENV_BEFORE = dict(os.environ)
os.environ.setdefault("MONGODB_URI", "mongodb://127.0.0.1:1/?serverSelectionTimeoutMS=200")

import pytest  # noqa: E402

import main  # noqa: E402

os.environ.clear()
os.environ.update(_ENV_BEFORE)


class FakeAccounts:
    def __init__(self):
        self.calls = []

    def control_close(self, account_ref, reason=None):
        self.calls.append(("control_close", account_ref, reason))
        return {"accountId": account_ref, "status": "CLOSED"}

    def list_accounts(self, filters):
        self.calls.append(("list_accounts", filters))
        return [{"accountId": "ACC-1", "type": "CURRENT"}]

    def get_recent_activity(self, account_ref=None, customer_ref=None, limit=20):
        self.calls.append(("get_recent_activity", account_ref, customer_ref, limit))
        return [{"txnId": "TXN-1"}]


class FakeCustomers:
    def __init__(self):
        self.calls = []

    def list_customers(self, filters):
        self.calls.append(("list_customers", filters))
        return [{"customerId": "CUST-1"}]

    def get_customer_kyc(self, customer_ref):
        self.calls.append(("get_customer_kyc", customer_ref))
        if customer_ref == "CUST-MISSING":
            return None
        return {"customerId": customer_ref, "kyc": {"status": "VERIFIED"}}


@pytest.fixture
def services(monkeypatch):
    accounts, customers = FakeAccounts(), FakeCustomers()
    monkeypatch.setattr(main, "accounts_service", accounts)
    monkeypatch.setattr(main, "customers_service", customers)
    return accounts, customers


def call(method, path, body=None, query=""):
    payload = json.dumps(body).encode() if body is not None else b""
    sent = []

    async def receive():
        return {"type": "http.request", "body": payload, "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http", "http_version": "1.1", "method": method, "path": path,
        "raw_path": path.encode(), "query_string": query.encode(), "scheme": "http",
        "root_path": "", "headers": [(b"content-type", b"application/json")],
        "server": ("test", 80), "client": ("test", 1),
    }
    asyncio.run(main.app(scope, receive, send))
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    text = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return status, json.loads(text or b"null")


ROUTES = [
    # original addresses stay
    ("POST", "/CurrentAccount/Control"),
    ("POST", "/CurrentAccount/Request"),
    ("POST", "/CurrentAccount/CurrentAccountTransaction/Request"),
    ("GET", "/CurrentAccount/{currentaccountid}/CurrentAccountBalanceRecord/Retrieve"),
    ("POST", "/PartyReferenceDataDirectory/Request"),
    ("GET", "/PartyReferenceDataDirectory/{partyreferencedatadirectoryid}/CustomerKYCRecord/Retrieve"),
    # v14 addresses
    ("POST", "/CurrentAccount/{currentaccountid}/Control"),
    ("POST", "/PartyReferenceDataDirectory/{partyreferencedatadirectoryid}/Request"),
    ("GET", "/PartyReferenceDataDirectory/{partyreferencedatadirectoryid}/Reference/{referenceid}/Retrieve"),
    ("GET", "/CustomerPosition/{customerpositionid}/Retrieve"),
    ("GET", "/PositionKeeping/{positionkeepingid}/Retrieve"),
]


@pytest.mark.parametrize("route", ROUTES)
def test_route_is_registered(route):
    assert route in {(m, r.path) for r in main.app.routes for m in getattr(r, "methods", ())}


def test_control_by_id_matches_the_original_close(services):
    accounts, _ = services
    status, via_id = call("POST", "/CurrentAccount/ACC-1/Control",
                          {"controlAction": "Close", "controlReason": "customer request"})
    status_old, via_body = call("POST", "/CurrentAccount/Control", {
        "accountId": "ACC-1", "controlAction": "Close", "controlReason": "customer request"})
    assert status == status_old == 200
    assert via_id == via_body
    assert accounts.calls[0] == accounts.calls[1] == ("control_close", "ACC-1", "customer request")


def test_control_by_id_refuses_an_unknown_action_and_an_account_id_in_the_body(services):
    status, _ = call("POST", "/CurrentAccount/ACC-1/Control", {"controlAction": "Freeze"})
    assert status == 422
    status, _ = call("POST", "/CurrentAccount/ACC-1/Control",
                     {"controlAction": "Close", "accountId": "ACC-2"})
    assert status == 422


def test_directory_request_by_id_matches_the_original(services):
    _, customers = services
    status, via_id = call("POST", "/PartyReferenceDataDirectory/DIR-1/Request", {})
    status_old, via_old = call("POST", "/PartyReferenceDataDirectory/Request", {})
    assert status == status_old == 200
    assert via_id == via_old == {"customers": [{"customerId": "CUST-1"}]}
    assert customers.calls[0] == customers.calls[1]


def test_kyc_reference_matches_the_original_kyc_route(services):
    status, via_ref = call("GET", "/PartyReferenceDataDirectory/CUST-1/Reference/kyc/Retrieve")
    status_old, via_old = call("GET", "/PartyReferenceDataDirectory/CUST-1/CustomerKYCRecord/Retrieve")
    assert status == status_old == 200
    assert via_ref == via_old == {"customerId": "CUST-1", "kyc": {"status": "VERIFIED"}}


def test_an_unknown_reference_is_404_and_an_unknown_customer_is_404(services):
    status, _ = call("GET", "/PartyReferenceDataDirectory/CUST-1/Reference/passport/Retrieve")
    assert status == 404
    status, _ = call("GET", "/PartyReferenceDataDirectory/CUST-MISSING/Reference/kyc/Retrieve")
    assert status == 404


def test_customer_position_lists_the_customers_accounts_like_current_account_request(services):
    accounts, _ = services
    status, via_position = call("GET", "/CustomerPosition/CUST-1/Retrieve", query="status=ACTIVE")
    status_old, via_request = call("POST", "/CurrentAccount/Request",
                                   {"customerId": "CUST-1", "status": "ACTIVE"})
    assert status == status_old == 200
    assert via_position == via_request
    assert accounts.calls[0] == accounts.calls[1] == (
        "list_accounts", {"customerId": "CUST-1", "status": "ACTIVE"})


def test_customer_position_validates_its_filters(services):
    status, _ = call("GET", "/CustomerPosition/CUST-1/Retrieve", query="type=NOPE")
    assert status == 422


def test_position_keeping_by_account_matches_the_original_activity_route(services):
    accounts, _ = services
    status, via_get = call("GET", "/PositionKeeping/ACC-1/Retrieve", query="limit=5")
    status_old, via_post = call("POST", "/CurrentAccount/CurrentAccountTransaction/Request",
                                {"accountId": "ACC-1", "limit": 5})
    assert status == status_old == 200
    assert via_get == via_post == {"transactions": [{"txnId": "TXN-1"}], "accountId": "ACC-1"}
    assert accounts.calls[0] == accounts.calls[1] == ("get_recent_activity", "ACC-1", None, 5)


def test_position_keeping_by_customer_fans_out_across_accounts(services):
    accounts, _ = services
    status, body = call("GET", "/PositionKeeping/CUST-1/Retrieve")
    assert status == 200
    assert body["customerId"] == "CUST-1"
    assert accounts.calls == [("get_recent_activity", None, "CUST-1", 20)]


def test_position_keeping_refuses_an_unprefixed_id_and_a_bad_limit(services):
    status, _ = call("GET", "/PositionKeeping/whatever/Retrieve")
    assert status == 400
    status, _ = call("GET", "/PositionKeeping/ACC-1/Retrieve", query="limit=0")
    assert status == 422
