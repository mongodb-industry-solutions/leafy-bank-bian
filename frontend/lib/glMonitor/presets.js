// Quick-preset transactions — ported from .docs/gl-monitor-static-ref/js/initiate.js
// and backend/ledger/static/gl_monitor.html. `mode` drives the posting path:
// All presets are INTERNAL: every creditor is a held account, and the backend rejects
// WIRE/ACH to a held creditor (api_models.py on-us rule). ACH is not offered in this
// phase. (VENMO/PAYPAL are gone — not in the spec's rail enum; both now map to
// INTERNAL, doc 13 §2 B3.)
export const PRESETS = [
  { mode: "REALTIME", label: "Grace → Monet $50",   customerId: "CUST-00528224", type: "CREDIT_TRANSFER",   rail: "INTERNAL", debtor: "ACC-e0583b3b", creditor: "ACC-e0583b3c", amount: 50,  remittance: "Ledger smoke test 1" },
  { mode: "REALTIME", label: "Monet → Grace $75",   customerId: "CUST-17352703", type: "CREDIT_TRANSFER",   rail: "INTERNAL", debtor: "ACC-e0583b3c", creditor: "ACC-e0583b3b", amount: 75,  remittance: "Ledger smoke test 4" },
  { mode: "REALTIME", label: "Frida → Grace $80",   customerId: "CUST-f88fb89e", type: "CREDIT_TRANSFER",   rail: "INTERNAL", debtor: "ACC-e0583b3a", creditor: "ACC-e0583b3f", amount: 80,  remittance: "Ledger smoke test 6" },
  { mode: "REALTIME", label: "Frida → Monet $110",  customerId: "CUST-f88fb89e", type: "CREDIT_TRANSFER",   rail: "INTERNAL", debtor: "ACC-e0583b3a", creditor: "ACC-e0583b3c", amount: 110, remittance: "Ledger smoke test 7" },
  { mode: "REALTIME", label: "Frida own-acct $250", customerId: "CUST-f88fb89e", type: "CREDIT_TRANSFER",   rail: "INTERNAL", debtor: "ACC-e0583b3a", creditor: "ACC-e0583b39", amount: 250, remittance: "" },
];

// External US beneficiaries for the WIRE presets. A wire must leave the bank: the backend
// rejects WIRE to a held account (api_models.py on-us rule), so these carry their own
// name/accountNo/BIC instead of an accountId. Bank rows mirror EXTERNAL_BANKS in
// InitiateWizard.js (real ABA routing numbers).
const CITI = { bic: "CITIUS33", bankName: "Citibank, N.A.", bankCountry: "US", clearingSystemCode: "USABA", clearingSystemMemberId: "021000089" };
const CHASE = { bic: "CHASUS33", bankName: "JPMorgan Chase Bank, N.A.", bankCountry: "US", clearingSystemCode: "USABA", clearingSystemMemberId: "121000248" };

export const WIRE_PRESETS = [
  { label: "Grace → Contoso $120",   customerId: "CUST-00528224", debtor: "ACC-e0583b3f", amount: 120, remittance: "Supplier payment",
    creditor: { ...CITI,  name: "Contoso Manufacturing Inc", accountNo: "4820193756", address: "440 Industrial Way, Detroit", accountType: "Current" } },
  { label: "Grace → Litware $90",    customerId: "CUST-00528224", debtor: "ACC-e0583b3b", amount: 90,  remittance: "Consulting services",
    creditor: { ...CHASE, name: "Litware Inc", accountNo: "7310548826", address: "1 Market Street, San Francisco", accountType: "Current" } },
  { label: "Frida → Proseware $150", customerId: "CUST-f88fb89e", debtor: "ACC-e0583b39", amount: 150, remittance: "Invoice settlement",
    creditor: { ...CHASE, name: "Proseware Ltd", accountNo: "5902716483", address: "200 Park Avenue, Chicago", accountType: "Current" } },
  { label: "Frida → Wide World $75", customerId: "CUST-f88fb89e", debtor: "ACC-205afd64", amount: 75,  remittance: "Quarterly rent",
    creditor: { ...CITI,  name: "Wide World Importers", accountNo: "2648390175", address: "350 Fifth Avenue, New York", accountType: "Current" } },
];

// Seeded customer accounts (accountId → owning customerId), used to synthesize a
// randomized bulk batch. Amounts are kept small so several debits from the same
// account within one batch stay within the seeded balances.
const BULK_ACCOUNTS = [
  { accountId: "ACC-e0583b3b", customerId: "CUST-00528224" }, // Grace savings
  { accountId: "ACC-e0583b3f", customerId: "CUST-00528224" }, // Grace checking
  { accountId: "ACC-e0583b3c", customerId: "CUST-17352703" }, // Monet checking
  { accountId: "ACC-8c8097a4", customerId: "CUST-17352703" }, // Monet savings
  { accountId: "ACC-e0583b3d", customerId: "CUST-17352703" }, // Monet savings 2
  { accountId: "ACC-e0583b3a", customerId: "CUST-f88fb89e" }, // Frida checking
  { accountId: "ACC-e0583b39", customerId: "CUST-f88fb89e" }, // Frida savings
  { accountId: "ACC-e0583b3e", customerId: "CUST-f88fb89e" }, // Frida savings 2
  { accountId: "ACC-205afd64", customerId: "CUST-f88fb89e" }, // Frida savings 3
];

const pick = (arr) => arr[Math.floor(Math.random() * arr.length)];

// Build a randomized batch of valid payment payloads for BulkInitiate. Each item
// picks a debtor and a distinct creditor on the INTERNAL rail (the only rail valid for a
// held creditor), and keeps amounts modest ($5–$50, under
// PAYMENT_LIMIT_USD). Every item is a CREDIT_TRANSFER: an own-account move is still a
// credit transfer, and "same customer" is carried by internalDetails.transferType, which
// the backend derives — it is not a payment `type` (doc 13 §2 B2).
export function generateBulkItems(n = 5) {
  const items = [];
  for (let i = 0; i < n; i++) {
    const debtor = pick(BULK_ACCOUNTS);
    let creditor = pick(BULK_ACCOUNTS);
    while (creditor.accountId === debtor.accountId) creditor = pick(BULK_ACCOUNTS);
    const amount = Math.round((5 + Math.random() * 45) * 100) / 100;
    items.push({
      customerId: debtor.customerId,
      type: "CREDIT_TRANSFER",
      rail: "INTERNAL",
      debtor: { accountId: debtor.accountId },
      creditor: { accountId: creditor.accountId },
      instructedAmount: amount,
      instructedCurrency: "USD",
      remittance: { unstructured: `Bulk batch #${i + 1}` },
    });
  }
  return items;
}
