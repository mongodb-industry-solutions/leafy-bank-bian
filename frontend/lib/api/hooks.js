"use client";

import { useUser } from "@/lib/context/UserContext";
import { useCallback, useEffect, useRef, useState } from "react";
import { coreApi, pipelineApi, workflowApi, agentApi } from "./client";

/**
 * One idempotency key per payment *intent*, for `coreApi(..., { idempotencyKey })`.
 *
 * `key()` returns the same key until the server gives a definitive answer, so a double-click
 * or a retry after a dropped connection replays the first payment instead of creating a
 * second. `settle(error)` drops the key on success or on any HTTP error (`"<status>: ..."`),
 * so an edited resubmit after a rejection is a new payment, not a replay of the rejected one.
 * A network error keeps the key: the first request may have landed.
 */
export function useSubmitKey() {
  const ref = useRef(null);
  const key = useCallback(() => {
    if (!ref.current) ref.current = crypto.randomUUID();
    return ref.current;
  }, []);
  const settle = useCallback((error) => {
    if (!error || /^\d{3}:/.test(error)) ref.current = null;
  }, []);
  return { key, settle };
}

// BIAN backend field names differ from what composed hooks expect.
// These helpers normalize the wire shape once so composed hooks need no changes.

const ACCOUNT_TYPE_MAP = {
  CURRENT: "Checking",
  SAVINGS: "Savings",
  FIXED_DEPOSIT: "FixedDeposit",
};

function normalizeAccount(a) {
  return {
    ...a,
    AccountBalance: a.balance?.current ?? 0,
    AccountType: ACCOUNT_TYPE_MAP[a.type] ?? a.type,
    AccountNumber: a.accountNumber,
    AccountBank: a.accountBank,
    AccountDescription: a.description ?? "",
  };
}

function normalizeTransaction(t) {
  return {
    ...t,
    BookgDt: t.bookingDate,
    Amt: { value: t.amount },
    // Direction and counterparty are framed relative to the viewer by the backend
    // (viewerDirection/counterparty). Fall back to the stored sender-oriented field for
    // any doc that predates that framing — which is why two vocabularies appear here:
    // `viewerDirection` is per-reader ("OUTGOING"), while the stored
    // `transactions.direction` is the bank's view ("OUTBOUND", D-IN2). Documents written
    // before that rename still carry "OUTGOING", so both spellings mean money out.
    CdtDbtInd: ["OUTGOING", "OUTBOUND"].includes(t.viewerDirection || t.direction)
      ? "DBIT"
      : "CRDT",
    Cdtr: { Nm: (t.counterparty || t.payee)?.name },
    AddtlNtryInf: t.description,
    // BIAN txnCode is "PMNT-MCRD-POSD": family is the SECOND segment (MCRD=card),
    // subfamily the third (POSD=point-of-sale). The card view filters on Fmly === "MCRD".
    BkTxCd: {
      Fmly: t.txnCode?.split("-")[1] ?? "PMNT",
      SubFmly: t.txnCode?.split("-")[2],
    },
  };
}

// All identifiers a transaction may use to reference its owning account.
// Internal txns key on accountId; external ones on payer/payee.accountNo. Both
// shapes (and BIAN payer/payee.accountId) are collected so a selected account
// can be matched regardless of source.
function txnAccountKeys(t) {
  return [
    t.accountId,
    t.payer?.accountId,
    t.payee?.accountId,
    t.payer?.accountNo,
    t.payee?.accountNo,
    t.payer?.accountNumber,
    t.payee?.accountNumber,
  ].filter(Boolean);
}

/**
 * Fetch internal Leafy Bank accounts for the logged-in user.
 * Calls BIAN CurrentAccount/Request.
 */
export function useAccounts() {
  const { selectedUser, dataRefreshKey } = useUser();
  const [accounts, setAccounts] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);

  useEffect(() => {
    if (!selectedUser?.id) {
      setLoading(false);
      return;
    }
    setLoading(true);

    const customerId = `CUST-${selectedUser.id.slice(-8)}`;
    coreApi("CurrentAccount/Request", {
      method: "POST",
      body: { customerId },
    }).then(({ data, error: err }) => {
      if (data?.accounts) setAccounts(data.accounts.map(normalizeAccount));
      if (err) setError(err);
      setLoading(false);
    });
  }, [selectedUser?.id, dataRefreshKey]);

  return { accounts, loading, error };
}

/**
 * Fetch every CURRENT/SAVINGS account bank-wide (any customer), each tagged
 * with its owner's legal name, so a beneficiary picker can be a plain
 * dropdown instead of a type-and-lookup field. GL/NOSTRO/VOSTRO accounts are
 * excluded — those are internal ledger accounts, not payment counterparties.
 * Calls BIAN CurrentAccount/Request + PartyReferenceDataDirectory/Request.
 */
export function useBeneficiaryAccounts() {
  const [beneficiaryAccounts, setBeneficiaryAccounts] = useState([]);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    setLoading(true);
    Promise.all([
      coreApi("CurrentAccount/Request", { method: "POST", body: {} }),
      coreApi("PartyReferenceDataDirectory/Request", { method: "POST", body: {} }),
    ]).then(([accountsRes, customersRes]) => {
      const legalNameByCustomerId = new Map(
        (customersRes.data?.customers ?? []).map((c) => [c.customerId, c.identification?.legalName]),
      );
      const options = (accountsRes.data?.accounts ?? [])
        .filter((a) => a.type === "CURRENT" || a.type === "SAVINGS")
        .map((a) => ({
          id: a.accountId,
          label: `${a.type} - ${a.accountNumber}`,
          ownerName: legalNameByCustomerId.get(a.customerSnapshot?.customerId) ?? null,
          currency: a.currency,
        }));
      setBeneficiaryAccounts(options);
      setLoading(false);
    });
  }, []);

  return { beneficiaryAccounts, loading };
}

/**
 * Fetch all transactions for the logged-in user.
 * Calls BIAN CurrentAccount/CurrentAccountTransaction/Request.
 */
export function useTransactions() {
  const { selectedUser, dataRefreshKey } = useUser();
  const [transactions, setTransactions] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);

  useEffect(() => {
    if (!selectedUser?.id) {
      setLoading(false);
      return;
    }
    setLoading(true);

    const customerId = `CUST-${selectedUser.id.slice(-8)}`;
    coreApi("CurrentAccount/CurrentAccountTransaction/Request", {
      method: "POST",
      body: { customerId, limit: 50 },
    }).then(({ data, error: err }) => {
      if (data?.transactions) setTransactions(data.transactions.map(normalizeTransaction));
      if (err) setError(err);
      setLoading(false);
    });
  }, [selectedUser?.id, dataRefreshKey]);

  return { transactions, loading, error };
}

/**
 * Fetch credit risk rating for the logged-in user via BIAN KYC record.
 * Calls BIAN PartyReferenceDataDirectory/{id}/CustomerKYCRecord/Retrieve.
 */
export function useCreditScore() {
  const { selectedUser } = useUser();
  const [creditScore, setCreditScore] = useState(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    if (!selectedUser?.id) {
      setLoading(false);
      return;
    }
    setLoading(true);

    const customerId = `CUST-${selectedUser.id.slice(-8)}`;
    coreApi(`PartyReferenceDataDirectory/${customerId}/CustomerKYCRecord/Retrieve`, {
      method: "GET",
    }).then(({ data }) => {
      if (data?.kyc?.riskRating) setCreditScore(data.kyc.riskRating);
      setLoading(false);
    });
  }, [selectedUser?.id]);

  return { creditScore, loading };
}

/**
 * Fetch ALL cached external data (accounts, products, transactions) for the
 * user in one round trip via the backend caching layer.
 *
 * The dashboard uses fetch-once-then-read-cache: on consent approval the
 * consent listener calls fetch-and-cache; this hook then reads the durable
 * cache, so the dashboard survives one-time-consent consumption and the
 * sweeper-driven expiry model. Called ONCE per user, not per-consent.
 *
 * The cache returns raw BIAN source docs grouped by institution:
 *   institutions[] -> { institution, consent_id, accounts[], products[], transactions[] }
 * Accounts/products are already PascalCase (AccountBalance, ProductName, ...).
 * Transactions are BIAN-shaped, so they run through normalizeTransaction here.
 * Every row is tagged with _sourceInstitution and _consentId for per-bank badges.
 *
 * A partial payload (e.g. accounts + transactions but no products, when a
 * consent lacks LOANS_READ) is normal — it never clears the consent.
 */
export function useCachedExternalData() {
  const { selectedUser, authorizedConsents, authorizedConsentIds, consentRefreshKey } = useUser();
  const [externalAccounts, setExternalAccounts] = useState([]);
  const [externalProducts, setExternalProducts] = useState([]);
  const [externalTransactions, setExternalTransactions] = useState([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);

  useEffect(() => {
    if (
      !selectedUser?.name ||
      !selectedUser?.bearerToken ||
      authorizedConsents.length === 0
    ) {
      setExternalAccounts([]);
      setExternalProducts([]);
      setExternalTransactions([]);
      return;
    }
    setLoading(true);
    let cancelled = false;

    coreApi(
      `openfinance/secure/customers/${selectedUser.bankUsername}/cached-data`,
      {
        bearerToken: selectedUser.bearerToken,
        // Scope to THIS browser session's consents so cross-session/duplicate
        // cached data from other sessions never appears on the dashboard.
        params: { consent_ids: authorizedConsentIds.join(",") },
      },
    ).then(({ data, error: err }) => {
      if (cancelled) return;
      if (err || !data?.institutions) {
        if (err) setError(err);
        setExternalAccounts([]);
        setExternalProducts([]);
        setExternalTransactions([]);
        setLoading(false);
        return;
      }

      const accounts = [];
      const products = [];
      const transactions = [];
      for (const inst of data.institutions) {
        const tag = {
          _sourceInstitution: inst.institution || "External",
          _consentId: inst.consent_id,
        };
        for (const a of inst.accounts || []) accounts.push({ ...a, ...tag });
        for (const p of inst.products || []) products.push({ ...p, ...tag });
        for (const t of inst.transactions || [])
          transactions.push({ ...normalizeTransaction(t), ...tag });
      }

      setExternalAccounts(accounts);
      setExternalProducts(products);
      setExternalTransactions(transactions);
      setError(null);
      setLoading(false);
    });

    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    selectedUser?.name,
    selectedUser?.bearerToken,
    authorizedConsents,
    consentRefreshKey,
  ]);

  return { externalAccounts, externalProducts, externalTransactions, loading, error };
}

/**
 * Server-computed global position: folds internal Leafy Bank balances with the
 * cached external data into { total_balance, total_debt, net_worth, by_institution }.
 * Requires an authorized consent and that fetch-and-cache has run.
 * Returns null when there is no consent — callers fall back to internal-only math.
 */
export function useGlobalPosition() {
  const { selectedUser, authorizedConsents, authorizedConsentIds, consentRefreshKey } = useUser();
  const [position, setPosition] = useState(null);
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    if (
      !selectedUser?.name ||
      !selectedUser?.bearerToken ||
      authorizedConsents.length === 0
    ) {
      setPosition(null);
      return;
    }
    setLoading(true);
    let cancelled = false;

    coreApi(
      `openfinance/secure/customers/${selectedUser.bankUsername}/global-position`,
      {
        bearerToken: selectedUser.bearerToken,
        // Match the cached-data view: only this session's banks, so totals
        // never double-count duplicates from other sessions.
        params: { consent_ids: authorizedConsentIds.join(",") },
      },
    ).then(({ data, error }) => {
      if (cancelled) return;
      setPosition(error ? null : data);
      setLoading(false);
    });

    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    selectedUser?.name,
    selectedUser?.bearerToken,
    authorizedConsents,
    consentRefreshKey,
  ]);

  return { position, loading };
}

// ────────────────────────────────────────────────────────────
// Composed Hooks — one per page, returns page-ready data
// These call raw hooks internally. Pages import ONE composed hook.
// See .claude/memory/coding-patterns.md for the full pattern.
// ────────────────────────────────────────────────────────────

import { formatDate, txCategory } from "./format";

/**
 * Composed hook for the Home page.
 * Aggregates accounts, credit score, and external products into dashboard-ready data.
 */
export function useHomeData() {
  const { accounts, loading: accountsLoading } = useAccounts();
  const { creditScore } = useCreditScore();
  const { externalAccounts, externalProducts } = useCachedExternalData();
  const { position } = useGlobalPosition();

  // Internal-only totals — used as the no-consent fallback and before the
  // server-side global position has loaded.
  const internalBalance = accounts
    .filter((a) => a.AccountBalance > 0)
    .reduce((sum, a) => sum + a.AccountBalance, 0);

  const internalDebt = accounts
    .filter((a) => a.AccountBalance < 0)
    .reduce((sum, a) => sum + Math.abs(a.AccountBalance), 0);

  const externalDebt = externalProducts.reduce(
    (sum, p) => sum + (p.ProductBalance || 0),
    0,
  );

  // Prefer the server-computed global position (folds internal + cached external);
  // fall back to client-side internal + external math when it is unavailable.
  const totalBalance = position?.total_balance ?? internalBalance;
  const totalDebt = position?.total_debt ?? internalDebt + externalDebt;

  // Internal Leafy Bank accounts + external accounts pulled via consent.
  // External docs are already PascalCase (AccountType/Number/Bank/Balance) and
  // carry _sourceInstitution as their bank tag, so they need no remapping —
  // just fall back to the tag for the badge when AccountBank is absent.
  const isCheckingOrSavings = (a) =>
    a.AccountType === "Checking" || a.AccountType === "Savings";

  const externalBankAccounts = externalAccounts
    .filter(isCheckingOrSavings)
    .map((a) => ({ ...a, AccountBank: a.AccountBank || a._sourceInstitution }));

  const bankAccounts = [
    ...accounts.filter(isCheckingOrSavings),
    ...externalBankAccounts,
  ];

  // Internal credit cards + external cards pulled via consent. External card
  // docs use AccountType "CreditCard" (or Acct.Tp "CARD"); they're PascalCase
  // like the accounts above, so tag the bank from _sourceInstitution when absent.
  const isCreditCard = (a) =>
    (a.AccountType || "").toUpperCase() === "CREDITCARD" ||
    (a.Acct?.Tp || "") === "CARD";

  const externalCreditCards = externalAccounts
    .filter(isCreditCard)
    .map((a) => ({ ...a, AccountBank: a.AccountBank || a._sourceInstitution }));

  const creditCards = [
    ...accounts.filter((a) => a.AccountType === "CreditCard"),
    ...externalCreditCards,
  ];

  const loans = externalProducts.map((p) => ({
    name: p.ProductName || p.ProductType || "Loan",
    balance: p.ProductBalance || 0,
    institution: p._sourceInstitution || p.ProductBank || "",
  }));

  return {
    totalBalance,
    totalDebt,
    bankAccounts,
    creditCards,
    creditScore,
    loans,
    loading: accountsLoading,
  };
}

/**
 * Composed hook for the Accounts page.
 * Merges internal + external accounts for OverlapCards,
 * and merges internal + external transactions for the table.
 */
export function useAccountsPageData() {
  const { accounts, loading: accountsLoading } = useAccounts();
  const { transactions, loading: txLoading } = useTransactions();
  const {
    externalAccounts,
    externalTransactions,
    loading: extTxLoading,
  } = useCachedExternalData();

  const bankAccounts = accounts
    .filter((a) => a.AccountType === "Checking" || a.AccountType === "Savings")
    .map((a) => ({
      id: a.accountId,
      title: `${a.AccountType} Account`,
      number: a.AccountNumber,
      amount: a.AccountBalance,
      bank: a.AccountBank,
    }));

  const extCards = externalAccounts.map((a) => ({
    id: a.accountId || null,
    title: `${a.AccountType || "External"} (${a._sourceInstitution || "External"})`,
    number: a.AccountNumber || a.account_number || "",
    amount: a.AccountBalance || a.account_balance || 0,
    bank: a.AccountBank || a._sourceInstitution || "",
  }));

  const allAccounts = [...bankAccounts, ...extCards];

  const internalTxns = transactions.map((t) => ({
    category: txCategory(t),
    establishment: t.Cdtr?.Nm || t.AddtlNtryInf || "\u2014",
    date: formatDate(t.BookgDt),
    amount: t.Amt?.value || 0,
    type: t.CdtDbtInd === "CRDT" ? "Credit" : "Debit",
    paymentId: t.paymentId,
    transactionStatus: t.transactionStatus || t.status,
    _isExternal: false,
    _accountKeys: txnAccountKeys(t),
    _rawDate: t.BookgDt || "",
    _rawDocument: t,
  }));

  const externalTxns = externalTransactions.map((t) => ({
    category: txCategory(t),
    establishment: t.Cdtr?.Nm || t.AddtlNtryInf || "\u2014",
    date: formatDate(t.BookgDt),
    amount: t.Amt?.value || 0,
    type: t.CdtDbtInd === "CRDT" ? "Credit" : "Debit",
    transactionStatus: t.transactionStatus || t.status,
    _isExternal: true,
    _sourceInstitution: t._sourceInstitution,
    _accountKeys: txnAccountKeys(t),
    _rawDate: t.BookgDt || "",
    _rawDocument: t,
  }));

  // Sorted but uncapped: consumers cap after any per-account filtering, so a
  // sparse account's transactions aren't lost to a global top-N truncation.
  const recentTxns = [...internalTxns, ...externalTxns]
    .sort((a, b) => new Date(b._rawDate) - new Date(a._rawDate));

  return {
    allAccounts,
    recentTxns,
    accountsLoading,
    // Gate on internal transactions only: open-finance (external) is a separate,
    // slower network call, and recentTxns already merges external rows in reactively
    // once useCachedExternalData resolves. Waiting on extTxLoading here means the
    // whole table sits blank until the slower of the two calls finishes, even though
    // Leafy Bank's own transactions are usually ready first.
    txLoading,
  };
}

/**
 * Composed hook for the Credit Cards page.
 * Merges internal + external credit cards for OverlapCards,
 * and merges internal + external card transactions for the table.
 */
export function useCreditCardsPageData() {
  const { accounts, loading: accountsLoading } = useAccounts();
  const { transactions, loading: txLoading } = useTransactions();
  const {
    externalAccounts,
    externalTransactions,
    loading: extTxLoading,
  } = useCachedExternalData();

  const internalCards = accounts
    .filter((a) => a.AccountType === "CreditCard")
    .map((a) => ({
      title: a.AccountDescription || "Credit Card",
      number: a.AccountNumber,
      amount: Math.abs(a.AccountBalance),
      bank: a.AccountBank,
    }));

  const externalCards = externalAccounts
    .filter(
      (a) =>
        (a.AccountType || "").toUpperCase() === "CREDITCARD" ||
        (a.Acct?.Tp || "") === "CARD",
    )
    .map((a) => ({
      title: `Credit Card (${a._sourceInstitution || "External"})`,
      number: a.AccountNumber || a.Acct?.Id || "",
      amount: Math.abs(a.AccountBalance || a.account_balance || 0),
      bank: a.AccountBank || a._sourceInstitution || "",
    }));

  const creditCards = [...internalCards, ...externalCards];

  // Account numbers of the actual external credit cards. A transaction only
  // counts as a card transaction if it belongs to one of these accounts —
  // the MCRD (merchant-card) family alone also matches card purchases made
  // on a checking account, which are not credit-card transactions.
  const externalCardNumbers = new Set(
    externalCards.map((c) => c.number).filter(Boolean),
  );

  const internalCardTxns = transactions
    .filter((t) => t.Acct?.Tp === "CARD")
    .map((t) => ({
      category: txCategory(t),
      establishment: t.Cdtr?.Nm || t.AddtlNtryInf || "\u2014",
      date: formatDate(t.BookgDt),
      amount: t.Amt?.value || 0,
      _isExternal: false,
      _rawDate: t.BookgDt || "",
      _rawDocument: t,
    }));

  // External card transactions: those posted to an actual credit-card account
  // (matched by payer account number), not merely any MCRD-family transaction.
  const externalCardTxns = externalTransactions
    .filter((t) => externalCardNumbers.has(t.payer?.accountNo))
    .map((t) => ({
      category: txCategory(t),
      establishment: t.Cdtr?.Nm || t.AddtlNtryInf || "\u2014",
      date: formatDate(t.BookgDt),
      amount: t.Amt?.value || 0,
      _isExternal: true,
      _sourceInstitution: t._sourceInstitution,
      _rawDate: t.BookgDt || "",
      _rawDocument: t,
    }));

  const cardTxns = [...internalCardTxns, ...externalCardTxns]
    .sort((a, b) => new Date(b._rawDate) - new Date(a._rawDate))
    .slice(0, 50);

  return {
    creditCards,
    cardTxns,
    accountsLoading,
    txLoading: txLoading || extTxLoading,
  };
}

/**
 * Composed hook for the Loans page.
 * Transforms external products into OverlapCards format and normalized table rows.
 */
export function useLoansPageData() {
  const { hasActiveConsent } = useUser();
  const { externalProducts, loading } = useCachedExternalData();

  const loanCards = externalProducts.map((p) => ({
    title: p.ProductName || p.ProductType || "Loan",
    number: p.ProductId || p._id || "",
    amount: p.ProductBalance || 0,
    originalAmount: p.ProductAmount || 0,
    bank: p._sourceInstitution || p.ProductBank || "",
  }));

  const loanTableRows = externalProducts.map((p) => ({
    type: p.LoanSubType || p.ProductType || "Loan",
    institution: p._sourceInstitution || p.ProductBank || "\u2014",
    contract: p.ProductId || "\u2014",
    outstanding: p.ProductBalance || 0,
    originalAmount: p.ProductAmount || 0,
  }));

  return { loanCards, loanTableRows, loading, hasActiveConsent };
}

/**
 * Live trace of one payment through the GL pipeline.
 * Polls /pipeline/trace/{paymentId} every `intervalMs` while `enabled` and the
 * pipeline is incomplete (journal not yet posted). Stops once the journal entry
 * lands, on a 404, or when disabled.
 */
export function usePipelineTrace(paymentId, enabled, intervalMs = 2000, resumeKey = 0) {
  const [trace, setTrace] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);

  useEffect(() => {
    if (!enabled || !paymentId) {
      setTrace(null);
      setError(null);
      return;
    }

    let cancelled = false;
    let timer = null;

    const poll = async () => {
      const { data, error: err } = await pipelineApi(`trace/${paymentId}`);
      if (cancelled) return;

      if (err) {
        setError(err);
        setLoading(false);
        return; // stop polling on error (incl. 404)
      }

      setTrace(data);
      setLoading(false);

      // Keep polling until the principal journal has posted AND every ledger event so far
      // is POSTED. Stopping at the first journal hid later events (the stage-7 settlement
      // event, the stage-9 reversal) which post on subsequent GL batches — the accounting
      // panel would go stale until a manual refresh. A brand-new event can still appear
      // after all current ones are POSTED; the deep-dive's batch-tick re-arm catches that.
      const events = data?.allLedgerEvents || [];
      const allPosted = events.length > 0 && events.every((e) => e?.postingStatus === "POSTED");
      if (!data?.journalEntry || !allPosted) {
        timer = setTimeout(poll, intervalMs);
      }
    };

    setLoading(true);
    setError(null);
    poll();

    return () => {
      cancelled = true;
      if (timer) clearTimeout(timer);
    };
  }, [paymentId, enabled, intervalMs, resumeKey]);

  return { trace, loading, error };
}

/**
 * Polls /pipeline/health on a light cadence and returns the latest
 * `lastBatchAt`. Batch-derived views (the journal column, the GL dashboard
 * totals) use the returned value as a refetch key, so they update when the GL
 * batch *actually* posts — reacting to real completion instead of a guessed
 * timer. Returns the ISO string (its change is the "batch ran" signal) or null
 * before the first batch. Interval defaults to 30s; the batch cadence is 10 min.
 */
export function useBatchTick(enabled = true, intervalMs = 30000) {
  const [lastBatchAt, setLastBatchAt] = useState(null);

  useEffect(() => {
    if (!enabled) return;
    let cancelled = false;
    let timer = null;

    const poll = async () => {
      const { data } = await pipelineApi("health");
      if (cancelled) return;
      if (data?.lastBatchAt) setLastBatchAt(data.lastBatchAt);
      timer = setTimeout(poll, intervalMs);
    };

    poll();
    return () => {
      cancelled = true;
      if (timer) clearTimeout(timer);
    };
  }, [enabled, intervalMs]);

  return lastBatchAt;
}

/**
 * GL dashboard snapshot — one call feeds all dashboard blocks (KPI tiles,
 * journal-status donut, reconciliation roll-up, control accounts).
 * Monthly granularity. Pass a periodCode for a single month, or omit it to
 * roll up the last `months` months (default 3, including the current month).
 * Amounts are minor units (int) — divide by 100 for display.
 *
 * @param {string|null} periodCode - "YYYY-MM" for a single month, or null for the rolling window
 * @param {boolean} enabled - gate the fetch (e.g. only when the page is shown)
 * @param {number} [months=3] - window size when periodCode is null
 * @param {*} [refreshKey] - change this to force a refetch (e.g. useBatchTick())
 * @returns {{dashboard: object|null, loading: boolean, error: string|null}}
 */
export function useGlDashboard(periodCode, enabled, months = 3, refreshKey) {
  const [dashboard, setDashboard] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);

  useEffect(() => {
    if (!enabled) return;
    let cancelled = false;

    setLoading(true);
    setError(null);
    // Only send months for the rolling-window case; a fixed periodCode ignores it.
    const params = periodCode ? { periodCode } : { months };
    pipelineApi("gl-dashboard", params).then(({ data, error: err }) => {
      if (cancelled) return;
      if (err) {
        setError(err);
      } else {
        setDashboard(data);
      }
      setLoading(false);
    });

    return () => {
      cancelled = true;
    };
  }, [periodCode, enabled, months, refreshKey]);

  return { dashboard, loading, error };
}

/**
 * Back-office payments list. One fetch per filter/refresh change — no polling.
 *
 * Deliberately not a poller: the list is a working surface an analyst reads and filters,
 * and a 2s refresh under a cursor is hostile. The page's single poll (per
 * GlPipelineView's one-owner rule) belongs to the selected payment's trace, which is the
 * only thing that actually changes while you watch it.
 *
 * `filters` is destructured into the dependency list rather than passed whole, so a caller
 * re-creating the object literal each render does not refetch forever.
 */
export function usePaymentsList({ status, rail, direction, corridor, customerId, from, to, limit = 25, skip = 0 } = {}, refreshKey = 0) {
  const [data, setData] = useState({ items: [], total: 0 });
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    workflowApi("payments", { status, rail, direction, corridor, customerId, from, to, limit, skip }).then(
      ({ data: d, error: err }) => {
        if (cancelled) return;
        if (err) setError(err);
        else {
          setData({ items: d?.items ?? [], total: d?.total ?? 0 });
          setError(null);
        }
        setLoading(false);
      }
    );
    return () => {
      cancelled = true;
    };
  }, [status, rail, direction, corridor, customerId, from, to, limit, skip, refreshKey]);

  return { ...data, loading, error };
}

/**
 * The "Generate Incoming Wire" trigger: one call simulates an external pacs.008 and runs it
 * through the inbound lifecycle. `simulate(fields)` resolves to the new `paymentId`, or null
 * with `error` set. Backend refusals (422: no account in the beneficiary currency, a BIC that
 * contradicts the wire type) are unwrapped to their `detail` sentence — the modal shows them
 * verbatim, so they must not read as a leaked HTTP response.
 *
 * `fields` are the modal's camelCase inputs (`scenario`, `wireType`, `amount`,
 * `originatorCurrency`, `beneficiaryCurrency`, `originatingBankBic`); blanks are dropped so
 * the backend's defaults apply.
 */
export function useSimulateInboundWire() {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);

  const simulate = async (fields = {}) => {
    setBusy(true);
    setError(null);
    const body = Object.fromEntries(
      Object.entries(fields).filter(([, v]) => v !== "" && v !== null && v !== undefined)
    );
    const { data, error: err } = await coreApi(
      "FinancialGateway/GW-WIRE-01/Inbound/Simulate",
      { method: "POST", body }
    );
    setBusy(false);
    if (err || !data?.paymentId) {
      setError(simulateErrorText(err) || "No payment came back.");
      return null;
    }
    return data.paymentId;
  };

  return { simulate, busy, error, clearError: () => setError(null) };
}

/** `422: {"detail": "..."}` -> the detail sentence; FastAPI validation arrays -> their `msg`s. */
function simulateErrorText(err) {
  if (!err) return null;
  const json = err.slice(err.indexOf("{"));
  try {
    const detail = JSON.parse(json).detail;
    if (typeof detail === "string") return detail;
    if (Array.isArray(detail)) return detail.map((d) => d.msg).join("; ");
  } catch {
    // Not JSON (a network error message): show it as it is.
  }
  return err;
}

/** Payments that ended in a terminal state — the Operations lens. */
export function useWorkflowExceptions({ limit = 25, skip = 0 } = {}, refreshKey = 0) {
  const [data, setData] = useState({ items: [], total: 0 });
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    workflowApi("exceptions", { limit, skip }).then(({ data: d, error: err }) => {
      if (cancelled) return;
      if (err) setError(err);
      else {
        setData({ items: d?.items ?? [], total: d?.total ?? 0 });
        setError(null);
      }
      setLoading(false);
    });
    return () => {
      cancelled = true;
    };
  }, [limit, skip, refreshKey]);

  return { ...data, loading, error };
}

/**
 * Plan A4 — the other half of a LINK_STATEMENT_ENTRY twin. A RECONCILIATION_MISSING pairs
 * with an open ORPHANED_SETTLEMENT line and vice versa, so the picker lists the open
 * exceptions of the opposite category. No scoring: ranking candidates is the agent's job
 * (Part C). The ledger re-checks nostro and currency when the link is posted.
 */
const LINK_TWIN = {
  RECONCILIATION_MISSING: "ORPHANED_SETTLEMENT",
  ORPHANED_SETTLEMENT: "RECONCILIATION_MISSING",
};

export function useLinkCandidates(category, refreshKey = 0) {
  const twin = LINK_TWIN[category];
  const [items, setItems] = useState([]);

  useEffect(() => {
    if (!twin) {
      setItems([]);
      return undefined;
    }
    let cancelled = false;
    workflowApi("exceptions", { category: twin, limit: 100 }).then(({ data }) => {
      if (!cancelled) setItems((data?.items ?? []).map((row) => row.exception).filter(Boolean));
    });
    return () => {
      cancelled = true;
    };
  }, [twin, refreshKey]);

  return items;
}

// Agent investigation polling: 3s × 40 ≈ 2 min, long enough for one LLM investigation.
const AGENT_POLL_INTERVAL_MS = 3000;
const AGENT_POLL_MAX_TRIES = 40;

/**
 * One exception's AI investigation — the `exceptions.agent{}` subdoc the Reconciliation
 * Agent recorded (rootCause, evidence, confidence, recommendedResolution). Polled
 * by the inline ExceptionsPanel so the operator sees the agent's findings alongside the
 * discrepancy, and by the Activity list's exception subline. A 404/empty is the state
 * where no investigation has run yet (agent unconfigured or not yet triggered).
 */
export function useReconciliationAgent(exceptionId, refreshKey = 0) {
  const [agent, setAgent] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);

  useEffect(() => {
    let cancelled = false;
    let timer = null;
    if (!exceptionId) {
      setAgent(null);
      setError(null);
      setLoading(false);
      return () => {
        cancelled = true;
      };
    }
    // The agent writes `agent{}` seconds after the exception opens, so poll until it lands
    // (or AGENT_POLL_MAX_TRIES runs out — agent disabled/unconfigured). `loading` stays true
    // while waiting so the panel can show "Investigating…".
    let tries = 0;
    setLoading(true);
    const load = () => {
      agentApi(`reconciliation/${exceptionId}`).then(({ data: d, error: err }) => {
        if (cancelled) return;
        const found = !err && d?.agent;
        if (found) {
          setAgent(d.agent);
          setError(null);
          setLoading(false);
          return;
        }
        tries += 1;
        if (tries >= AGENT_POLL_MAX_TRIES) {
          if (err) setError(err);
          setLoading(false);
          return;
        }
        timer = setTimeout(load, AGENT_POLL_INTERVAL_MS);
      });
    };
    load();
    return () => {
      cancelled = true;
      if (timer) clearTimeout(timer);
    };
  }, [exceptionId, refreshKey]);

  return { agent, loading, error };
}

/**
 * One payment's stage-1..4 record: lifecycle.events[], checks[], envelopes.
 *
 * The stages-5..8 half of the trace comes from usePipelineTrace against the ledger. The
 * UI composes them; neither service reads the other's collections (doc 16 B2).
 *
 * A 404 is not an error here — it is the empty state before a payment is selected or
 * after one is deleted, and rendering a red banner for it would be wrong.
 */
export function usePaymentWorkflow(paymentId, refreshKey = 0, pollMs = 3000) {
  const [payment, setPayment] = useState(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  // Which payment is on screen, so a refresh of the same one keeps it instead of blanking.
  const loadedIdRef = useRef(null);

  useEffect(() => {
    if (!paymentId) {
      loadedIdRef.current = null;
      setPayment(null);
      setError(null);
      return;
    }
    let cancelled = false;
    let timer = null;

    // Keep polling while ANY axis is still in flight: the money lifecycle hasn't reached a
    // terminal state (RECONCILED or a hard reject/cancel/reverse/refund), OR posting is still
    // PENDING, OR settlement is still PENDING. A payment at SETTLED with postingStatus PENDING
    // (book transfer, GL batch pending) is NOT done — and a deferred wire at settlementStatus
    // PENDING must keep polling or the SETTLED flip at ~30s is invisible (the bug that made
    // stage 7 read "stuck"). Self-terminates once every axis is settled, like usePipelineTrace.
    const TERMINAL_STATES = [
      "RECONCILED", "REJECTED", "FAILED", "RETURNED", "CANCELLED", "REVERSED", "REFUNDED",
    ];
    const isDone = (p) => {
      const lc = p?.lifecycle || {};
      return (
        TERMINAL_STATES.includes(lc.currentState) &&
        lc.postingStatus !== "PENDING" &&
        lc.settlementStatus !== "PENDING"
      );
    };

    const poll = async () => {
      const { data, error: err } = await workflowApi(`payments/${encodeURIComponent(paymentId)}`);
      if (cancelled) return;
      if (err) {
        const notFound = err.startsWith("404");
        // A transient failure keeps the payment already on screen; only a 404 (deleted or
        // never existed) clears it. Wiping the view on a blip lost the whole lifecycle.
        if (notFound) {
          setPayment(null);
          loadedIdRef.current = null;
        }
        setError(notFound ? null : err);
        setLoading(false);
        return; // stop polling on error (incl. 404)
      }
      setPayment(data);
      setError(null);
      setLoading(false);
      if (pollMs > 0 && !isDone(data)) {
        timer = setTimeout(poll, pollMs);
      }
    };

    // Only a first load of this payment shows "Loading…"; a refresh (refreshKey bump) keeps
    // the current view in place so the page does not jump.
    if (loadedIdRef.current !== paymentId) {
      loadedIdRef.current = paymentId;
      setPayment(null);
      setLoading(true);
    }
    poll();

    return () => {
      cancelled = true;
      if (timer) clearTimeout(timer);
    };
  }, [paymentId, refreshKey, pollMs]);

  return { payment, loading, error };
}


/**
 * Customers and their accounts, for the bank-assisted initiation wizard.
 *
 * Bank-assisted initiation needs the whole directory, not the logged-in user's own
 * accounts: the employee picks who they are acting for first. Reuses the two BIAN
 * directory calls useBeneficiaryAccounts already makes, but keeps the customer→accounts
 * grouping the wizard's step 1 needs rather than flattening to a picker list.
 *
 * GL/NOSTRO/VOSTRO accounts are excluded — internal ledger accounts are not payment
 * counterparties. Same filter as useBeneficiaryAccounts.
 */
export function useBankAssistedParties() {
  const [customers, setCustomers] = useState([]);
  const [allAccounts, setAllAccounts] = useState([]);
  const [accountsByCustomer, setAccountsByCustomer] = useState(new Map());
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    Promise.all([
      coreApi("CurrentAccount/Request", { method: "POST", body: {} }),
      coreApi("PartyReferenceDataDirectory/Request", { method: "POST", body: {} }),
    ]).then(([accountsRes, customersRes]) => {
      if (cancelled) return;
      const custs = customersRes.data?.customers ?? [];
      const nameById = new Map(custs.map((c) => [c.customerId, c.identification?.legalName]));

      const accts = (accountsRes.data?.accounts ?? [])
        .filter((a) => a.type === "CURRENT" || a.type === "SAVINGS")
        .map((a) => ({
          ...a,
          customerId: a.customerSnapshot?.customerId ?? null,
          ownerName: nameById.get(a.customerSnapshot?.customerId) ?? null,
        }));

      const grouped = new Map();
      for (const a of accts) {
        if (!a.customerId) continue;
        if (!grouped.has(a.customerId)) grouped.set(a.customerId, []);
        grouped.get(a.customerId).push(a);
      }

      // Only customers we can actually debit are offerable.
      setCustomers(custs.filter((c) => grouped.has(c.customerId)));
      setAllAccounts(accts);
      setAccountsByCustomer(grouped);
      setLoading(false);
    });
    return () => {
      cancelled = true;
    };
  }, []);

  return { customers, allAccounts, accountsByCustomer, loading };
}

/**
 * Payments Operations dashboard: one round trip for every widget. Polls every `pollMs`
 * while the tab is visible and keeps the previous data on screen during a refetch, so the
 * page never flashes a skeleton under the reader's cursor.
 */
export function useDashboard(window = "24h", pollMs = 30000) {
  const [data, setData] = useState(null);
  const [error, setError] = useState(null);
  const [loading, setLoading] = useState(true);
  const [updatedAt, setUpdatedAt] = useState(null);
  const [tick, setTick] = useState(0);

  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    workflowApi("dashboard", { window }).then(({ data: d, error: err }) => {
      if (cancelled) return;
      if (err) setError(err);
      else {
        setData(d);
        setError(null);
        setUpdatedAt(new Date());
      }
      setLoading(false);
    });
    return () => {
      cancelled = true;
    };
  }, [window, tick]);

  useEffect(() => {
    if (!pollMs) return undefined;
    const id = setInterval(() => {
      if (document.visibilityState === "visible") setTick((t) => t + 1);
    }, pollMs);
    return () => clearInterval(id);
  }, [pollMs]);

  const refresh = useCallback(() => setTick((t) => t + 1), []);
  return { data, error, loading, updatedAt, refresh };
}
