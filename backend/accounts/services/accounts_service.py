import logging
import time
from datetime import datetime, timezone
from typing import Optional

from bson import ObjectId

from database.connection import MongoDBConnection
from shared.refs import derive_ref

logger = logging.getLogger(__name__)

# `transactions` is shared with the ThreatSight 360 demo (~21k docs stamped sourceSystem
# "threatsight360"). Scope every read of it to Leafy Bank's own writers. Stated as a
# positive $in rather than {$ne: "threatsight360"} because equality is selective and
# index-usable while $ne is neither. Both values are live: "leafy-bank-legacy-migration"
# on the seeded demo rows, "leafy-bank-payments-service" on rows the payments service
# writes at runtime — filtering on only the latter hides all seed data.
LEAFY_BANK_SOURCE_SYSTEMS = ["leafy-bank-legacy-migration", "leafy-bank-payments-service"]

# The account types a customer can hold. `accounts` also stores bank-internal accounts —
# NOSTRO / VOSTRO / GL_ACCOUNT — which are real rows (the spec's `required` list omits
# `customerId`) but are not payment counterparties. Stated positively for the same reason
# as LEAFY_BANK_SOURCE_SYSTEMS above: equality is selective and index-usable, $nin is not.
#
# ⚠️ `workers/eod_topup_worker.py:35` carries the same pair as a literal, deliberately: it
# is the balance-corrupting path (defect 2026-06-29) and must not depend on an import from
# `services/`. Change both together.
CUSTOMER_FACING_ACCOUNT_TYPES = ("CURRENT", "SAVINGS")

# get_recent_activity's customer fan-out needs the customer's accountIds before it can
# query transactions — two sequential round trips. Measured against this demo's Atlas
# cluster, one round trip costs ~267ms while server-side executionTimeMillis is 0, so
# the request is pure latency and dropping a round trip halves it (~565ms → ~285ms).
#
# Only account *ownership* is cached, never balances — balances mutate on every payment,
# but the set of accounts a customer owns changes only in create_account (and, in
# principle, control_close), both of which invalidate the entry synchronously. The TTL is
# therefore only a backstop for the multi-process case: with >1 uvicorn worker or Kanopy
# replica, an account created in one process is invisible to another's cache until it
# expires. Worst case is a newly-opened account's transactions missing from the activity
# list for up to the TTL — never a wrong balance or a stale transaction.
OWNED_ACCOUNTS_CACHE_TTL_SECONDS = 30


class AccountsService:
    """Account lifecycle for the BIAN CurrentAccountFulfillmentArrangement service domain.

    Backed by `accounts` on `leafy_bank_bian` (v4 shape: nested balance/interest/signatories/
    statement/gl). Customer references are string refs (`CUST-...`); account references are
    string refs (`ACC-...`). No ObjectIds in the wire contract.
    """

    DEFAULT_INITIAL_BALANCE_LIMIT = 1_000_000.0

    # v6: gl.accountCode is a numeric FK to glAccounts.accountCode.
    # Customer Deposits — Current → 2100; Customer Deposits — Savings → 2200.
    GL_CODE_BY_TYPE = {
        "CURRENT": "2100",
        "SAVINGS": "2200",
    }

    # v7: accountBank holds the holding institution's display name.
    ACCOUNT_BANK = "Leafy Bank"

    def __init__(self, connection: MongoDBConnection, db_name: str):
        db = connection.get_database(db_name)
        self.accounts = db["accounts"]
        self.customers = db["customers"]
        self.transactions = db["transactions"]
        self.payments = db["payments"]
        # customerId -> (expires_at_monotonic, [accountId]). See
        # OWNED_ACCOUNTS_CACHE_TTL_SECONDS for why only ownership is cacheable.
        self._owned_accounts_cache: dict[str, tuple[float, list[str]]] = {}

    def _owned_account_ids(self, customer_ref: str) -> list[str]:
        """Return the customer's accountIds, served from the TTL cache when warm.

        Deliberately unfiltered by status: a CLOSED account's historical transactions
        still belong in the activity list. If a status filter is ever added here,
        control_close's invalidation stops being a no-op and starts being required.
        """
        now = time.monotonic()
        cached = self._owned_accounts_cache.get(customer_ref)
        if cached and cached[0] > now:
            return cached[1]

        owned = self.accounts.find(
            {"customerSnapshot.customerId": customer_ref}, {"accountId": 1, "_id": 0}
        )
        account_ids = [a["accountId"] for a in owned]
        self._owned_accounts_cache[customer_ref] = (
            now + OWNED_ACCOUNTS_CACHE_TTL_SECONDS,
            account_ids,
        )
        return account_ids

    def _invalidate_owned_accounts(self, customer_ref: Optional[str]) -> None:
        """Drop a customer's cached ownership set after an account is opened or closed."""
        if customer_ref:
            self._owned_accounts_cache.pop(customer_ref, None)

    def get_account(self, account_ref: str) -> Optional[dict]:
        return self.accounts.find_one({"accountId": account_ref})

    def get_account_by_number(self, account_number: str) -> Optional[dict]:
        return self.accounts.find_one({"accountNumber": account_number})

    def list_accounts(self, filters: dict) -> list[dict]:
        """Directory query over `accounts`. Customer-facing types only, by default.

        `accounts` also holds bank-internal accounts — the NOSTRO clearing accounts a wire
        settles through (stage 7). They are legitimate rows (the spec's `required` list omits
        `customerId`), but they are not payment counterparties, so an unfiltered directory
        query must not return them: callers reading this route render account pickers.

        An explicit `type` filter still reaches them, which is how the settlement UI reads a
        clearing position. Asking for `NOSTRO` gets `NOSTRO`; asking for nothing gets
        customer accounts.

        Server-side, not client-side: `useBeneficiaryAccounts` already filters to
        CURRENT/SAVINGS in the frontend, but this collection is shared across demos and a
        client-side filter is not a contract (defect 2026-08-31, the 37 MB unprojected
        `list_customers`).
        """
        query = {}
        if (customer_ref := filters.get("customerId")):
            query["customerSnapshot.customerId"] = customer_ref
        if (status := filters.get("status")):
            query["status"] = status
        query["type"] = filters.get("type") or {"$in": list(CUSTOMER_FACING_ACCOUNT_TYPES)}
        return list(self.accounts.find(query))

    def get_balance(self, account_ref: str) -> Optional[dict]:
        doc = self.accounts.find_one(
            {"accountId": account_ref}, {"accountId": 1, "balance": 1, "currency": 1}
        )
        return doc

    def get_recent_activity(
        self,
        account_ref: Optional[str] = None,
        customer_ref: Optional[str] = None,
        limit: int = 20,
    ) -> list[dict]:
        """Fetch recent transactions scoped either to one account or to all of a customer's accounts.

        Exactly one of `account_ref` / `customer_ref` must be supplied (handler enforces this
        via Pydantic). Fan-out path resolves the customer's owned accountIds first, then queries
        the transactions collection with `$in`. Sort + limit applied across the merged set.

        v4_21 shape: accountId is nested under payer.accountId / payee.accountId (no top-level
        accountId field), so ownership is matched via $or on both sides.
        """
        if bool(account_ref) == bool(customer_ref):
            raise ValueError(
                "Exactly one of account_ref or customer_ref must be provided."
            )

        if account_ref:
            owned_ids = [account_ref]
            query = {
                "sourceSystem": {"$in": LEAFY_BANK_SOURCE_SYSTEMS},
                "$or": [{"payer.accountId": account_ref}, {"payee.accountId": account_ref}],
            }
        else:
            owned_ids = self._owned_account_ids(customer_ref)
            if not owned_ids:
                return []
            query = {
                "sourceSystem": {"$in": LEAFY_BANK_SOURCE_SYSTEMS},
                "$or": [
                    {"payer.accountId": {"$in": owned_ids}},
                    {"payee.accountId": {"$in": owned_ids}},
                ],
            }

        # bookingDate is a date-only string, so same-day transactions tie; break the
        # tie on _id (monotonic ObjectId) so the newest always sorts first and a
        # freshly-settled transaction can't fall behind older same-day rows.
        cursor = (
            self.transactions.find(query)
            .sort([("bookingDate", -1), ("_id", -1)])
            .limit(limit)
        )

        # The stored doc is written from the sender's perspective (payer=sender,
        # payee=recipient). The SAME doc is returned to both parties, so re-frame it
        # relative to the viewer at read time (no DB write): if the viewer owns the payee
        # side, this is money IN and the counterparty is the payer; otherwise it's money
        # OUT and the counterparty is the payee.
        #
        # ⚠️ `viewerDirection` (INCOMING/OUTGOING) is a DIFFERENT axis from the stored
        # `transactions.direction` (INBOUND/OUTBOUND, D-IN2). This one is per-reader — the
        # two parties to one transfer get opposite values from the same document. The
        # stored one is the bank's view of the payment and is the same for everyone. The
        # vocabularies are kept distinct on purpose so the two can never be confused.
        owned = set(owned_ids)
        results = []
        for txn in cursor:
            is_incoming = (txn.get("payee") or {}).get("accountId") in owned
            txn["viewerDirection"] = "INCOMING" if is_incoming else "OUTGOING"
            txn["counterparty"] = txn.get("payer") if is_incoming else txn.get("payee")
            results.append(txn)
        self._fill_missing_counterparty_names(results)
        return results

    def _fill_missing_counterparty_names(self, txns: list[dict]) -> None:
        """An external wire's stored payee is the bank's clearing account, which has no
        customer and so no name. The real beneficiary name lives on the payment's creditor
        snapshot; resolve it at read time so old and new rows both show who was paid."""
        nameless: dict[str, list[dict]] = {}
        for t in txns:
            # Outgoing only: for an incoming row the counterparty is the payer, and the
            # payment's creditor would be our own customer.
            if (
                t.get("paymentId")
                and t.get("viewerDirection") == "OUTGOING"
                and not (t.get("counterparty") or {}).get("name")
            ):
                nameless.setdefault(t["paymentId"], []).append(t)
                # A customer payee always has a name, so a nameless outgoing payee is the
                # clearing account of an external wire, whether or not its bank resolves.
                t["counterparty"] = {**(t.get("counterparty") or {}), "isExternal": True}
        if not nameless:
            return
        for pay in self.payments.find(
            {"paymentId": {"$in": list(nameless)}},
            {"paymentId": 1, "creditor.name": 1, "creditor.bankName": 1},
        ):
            creditor = pay.get("creditor") or {}
            if not creditor.get("name"):
                continue
            # A reversal reuses the original paymentId, so one payment can match several rows.
            for txn in nameless[pay["paymentId"]]:
                txn["counterparty"] = {
                    **(txn.get("counterparty") or {}),
                    "name": creditor["name"],
                    "bankName": creditor.get("bankName"),
                }

    def create_account(
        self,
        customer_ref: str,
        product_ref: Optional[str],
        account_number: str,
        currency: str,
        account_type: str,
        initial_deposit: float,
    ) -> dict:
        if initial_deposit < 0:
            raise ValueError("InitialDepositAmount must be >= 0.")
        if initial_deposit > self.DEFAULT_INITIAL_BALANCE_LIMIT:
            raise ValueError(
                f"InitialDepositAmount exceeds the limit of {self.DEFAULT_INITIAL_BALANCE_LIMIT}."
            )
        if account_type not in ("CURRENT", "SAVINGS", "FIXED_DEPOSIT", "NOSTRO", "VOSTRO", "GL_ACCOUNT"):
            raise ValueError(f"Unsupported CurrentAccountType: {account_type}.")

        customer = self.customers.find_one({"customerId": customer_ref})
        if not customer:
            raise ValueError(f"Customer {customer_ref} not found.")

        if self.accounts.find_one({"accountNumber": account_number}):
            raise ValueError("An account with this number already exists.")

        oid = ObjectId()
        account_id = derive_ref("ACC", oid)
        now = datetime.now(timezone.utc)
        today = now.date().isoformat()

        ca_code = "CUR" if account_type == "CURRENT" else "SAV"
        product_id = product_ref or f"PROD-STD-{ca_code}-{currency}"
        # v6: top-level customerId removed; customerSnapshot.customerId is the FK.
        # v6 schema only defines DEPOSIT GL codes (2100/2200). Other account types
        # fall back to None — they shouldn't reach this branch in current scope.
        gl_account_code = self.GL_CODE_BY_TYPE.get(account_type)

        doc = {
            "_id": oid,
            "accountId": account_id,
            "accountNumber": account_number,
            "accountBank": self.ACCOUNT_BANK,
            "type": account_type,
            "status": "ACTIVE",
            "customerSnapshot": {"customerId": customer_ref},
            "productId": product_id,
            "branchId": "BRANCH-DEFAULT-001",
            "currency": currency,
            "openedAt": today,
            "closedAt": None,
            "maturesAt": None,
            "linkedCardIds": [],
            "linkedMandateIds": [],
            "balance": {
                "current": initial_deposit,
                "available": initial_deposit,
                "ledger": initial_deposit,
                "hold": 0,
                "overdraftLimit": 0,
                "updatedAt": now,
            },
            "interest": {
                "rate": 0.005 if account_type == "CURRENT" else 0.020,
                "accrualMethod": "ACT_365",
                "accrued": 0,
                "lastAccrualAt": None,
                "nextPaymentAt": None,
                "paymentAccountId": None,
            },
            "signatories": [
                {
                    "customerId": customer_ref,
                    "type": "PRIMARY",
                    "signingRule": "SOLE",
                    "addedAt": today,
                }
            ],
            "restrictions": [],
            "statement": {
                "frequency": "MONTHLY",
                "deliveryChannel": "EMAIL",
                "lastGeneratedAt": None,
                "nextScheduledAt": None,
            },
            "gl": {
                "accountCode": gl_account_code,
                "costCenter": "CC-RETAIL-DEFAULT",
                "profitCenter": "PC-RETAIL-DEFAULT",
            },
            "createdAt": now,
            "updatedAt": now,
            "createdBy": "SERVICE-ACCOUNTS",
            "version": 1,
            "sourceSystem": "leafy-bank-accounts-service",
        }
        self.accounts.insert_one(doc)
        self._invalidate_owned_accounts(customer_ref)
        return doc

    def control_close(self, account_ref: str, reason: Optional[str] = None) -> dict:
        account = self.accounts.find_one({"accountId": account_ref})
        if not account:
            raise ValueError(f"Account {account_ref} not found.")
        if account["status"] == "CLOSED":
            raise ValueError("Account is already CLOSED.")
        if (account.get("balance") or {}).get("current", 0) != 0:
            raise ValueError("Account cannot be CLOSED while it carries a non-zero balance.")

        now = datetime.now(timezone.utc)
        update = {
            "$set": {
                "status": "CLOSED",
                "closedAt": now,
                "balance.updatedAt": now,
                "updatedAt": now,
            }
        }
        if reason:
            update["$push"] = {
                "restrictions": {
                    "type": "CLOSURE_REASON",
                    "description": reason,
                    "appliedAt": now,
                }
            }
        closed = self.accounts.find_one_and_update(
            {"accountId": account_ref}, update, return_document=True
        )
        # A no-op today (_owned_account_ids ignores status, so the set is unchanged by a
        # close) — kept so adding a status filter there can't silently go stale.
        self._invalidate_owned_accounts(
            (account.get("customerSnapshot") or {}).get("customerId")
        )
        return closed
