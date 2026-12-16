"use client";

import React, { useState, useEffect } from "react";
import { H2, H3, Body } from "@leafygreen-ui/typography";
import Button from "@leafygreen-ui/button";
import Icon from "@leafygreen-ui/icon";
import Banner from "@leafygreen-ui/banner";
import styles from "./SendMoneyModal.module.css";
import { useUser } from "@/lib/context/UserContext";
import { useAccounts, useBeneficiaryAccounts, useSubmitKey } from "@/lib/api/hooks";
import { coreApi } from "@/lib/api/client";

// Drives the payment's `rail`. Note the rail does NOT drive ledger postingMode —
// ingest_worker.py hardcodes BATCH and only copies `rail` through.
//
// Venmo and PayPal are UI labels only: in this demo they settle on Leafy Bank's own
// ledger, which is exactly what rail INTERNAL means, and neither is in the spec's rail
// enum. The label stays, the wire value changes (doc 13 §2 B3).
// This modal's beneficiary picker lists only accounts held at this bank, and the backend
// rejects WIRE/ACH to a held creditor (api_models.py, on-us rule). So only methods that
// map to INTERNAL are offered here. Re-add ACH/WIRE once external beneficiaries exist
// (creditor with accountNo/name/bic instead of accountId).
const PAYMENT_METHODS = [
  { id: "debit", label: "Debit Card" },
  { id: "venmo", label: "Venmo" },
  { id: "paypal", label: "PayPal" },
];
const RAIL_BY_PAYMENT_METHOD = {
  debit: "INTERNAL",
  venmo: "INTERNAL",
  paypal: "INTERNAL",
};

// The per-payment cap is decided server-side by the debtor customer's segment
// (`entitlement_policy.py`), so this screen can no longer state a number: it used to read
// "Transaction limit 500", which was `PAYMENT_LIMIT_USD` — a bound that has moved and was
// never this customer's entitlement anyway. Showing the real figure needs an endpoint that
// returns the caller's entitlement; until then, say what is true.
const TRANSACTION_LIMIT_LABEL = "Subject to your account's payment entitlement";

// Front-office demo cap. Customer personas (Grace, Frida) are held to this in the UI so a
// demo payment never trips step-up, dual approval, or a funds hold that this screen cannot
// resolve. Back-office personas and the GL monitor are unaffected — they only meet the
// backend's PAYMENT_LIMIT_USD and segment entitlements.
const FRONT_OFFICE_LIMIT_USD = 500;

const TRANSFER_METHODS = [
  { id: "internal", label: "Internal Transfer" },
];
const RAIL_BY_TRANSFER_METHOD = {
  internal: "INTERNAL",
};

// view: null = picker, "digital-payment" = digital payment form, "transfer" = transfer form
export default function SendMoneyModal({
  isOpen,
  onClose,
  initialView = null,
}) {
  const { selectedUser, refreshData } = useUser();
  const { accounts } = useAccounts();
  const { beneficiaryAccounts } = useBeneficiaryAccounts();
  const [view, setView] = useState(initialView);

  const [paymentAmount, setPaymentAmount] = useState("");
  const [paymentMethod, setPaymentMethod] = useState("");
  const [paymentOriginator, setPaymentOriginator] = useState("");
  const [paymentBeneficiary, setPaymentBeneficiary] = useState("");

  // R8 — "Requested execution date: Today" is shown but locked: a future-dated payment is
  // warehoused at ROUTED and nothing releases it yet (orchestrate.py), so it would never
  // reach the GL. UTC date, matching the backend's `now.date()` comparison.
  const today = new Date().toISOString().slice(0, 10);

  const [transferAmount, setTransferAmount] = useState("");
  const [transferMethod, setTransferMethod] = useState("internal");
  const [transferOriginator, setTransferOriginator] = useState("");
  const [transferBeneficiary, setTransferBeneficiary] = useState("");

  const [submitting, setSubmitting] = useState(false);
  const submitKey = useSubmitKey();
  const [error, setError] = useState(null);

  useEffect(() => {
    if (isOpen) {
      setView(initialView ?? null);
    } else {
      setPaymentAmount(""); setPaymentMethod(""); setPaymentOriginator(""); setPaymentBeneficiary("");
      setTransferAmount(""); setTransferMethod("internal"); setTransferOriginator(""); setTransferBeneficiary("");
      setSubmitting(false); setError(null);
    }
  }, [isOpen, initialView]);

  if (!isOpen) return null;

  const isCustomer = selectedUser?.section !== "backoffice";
  const activeAmount = Number(view === "transfer" ? transferAmount : paymentAmount);
  const overLimit = isCustomer && activeAmount > FRONT_OFFICE_LIMIT_USD;
  const limitLabel = isCustomer
    ? `Limit $${FRONT_OFFICE_LIMIT_USD} per payment · executes today`
    : TRANSACTION_LIMIT_LABEL;
  const limitBanner = overLimit && (
    <Banner variant="warning" style={{ margin: "0 24px 12px" }}>
      Payments from this account are limited to ${FRONT_OFFICE_LIMIT_USD}. Enter an amount of
      ${FRONT_OFFICE_LIMIT_USD} or less to continue.
    </Banner>
  );

  // Originator is always one of the logged-in customer's own accounts.
  // Beneficiary can be ANY bank account — prefetched bank-wide with owner
  // names attached, see useBeneficiaryAccounts.
  const customerId = selectedUser?.id ? `CUST-${selectedUser.id.slice(-8)}` : null;
  const accountOptions = accounts.map((a) => ({
    id: a.accountId,
    label: `${a.AccountType} - ${a.AccountNumber}`,
    currency: a.currency,
  }));

  const handleClose = () => {
    onClose();
  };

  const handleSubmit = async () => {
    const isTransfer = view === "transfer";
    const amount = Number(isTransfer ? transferAmount : paymentAmount);
    const originator = isTransfer ? transferOriginator : paymentOriginator;
    const beneficiary = isTransfer ? transferBeneficiary : paymentBeneficiary;
    const rail = (isTransfer ? RAIL_BY_TRANSFER_METHOD[transferMethod] : RAIL_BY_PAYMENT_METHOD[paymentMethod]) || "INTERNAL";

    if (!customerId) { setError("No customer selected."); return; }
    if (!amount || amount <= 0) { setError("Enter a valid amount."); return; }
    if (overLimit) return;
    if (!originator || !beneficiary) { setError("Select an originator and beneficiary account."); return; }
    if (originator === beneficiary) {
      setError("Originator and beneficiary must differ.");
      return;
    }

    const currency =
      accountOptions.find((a) => a.id === originator)?.currency || "USD";

    setSubmitting(true);
    setError(null);
    const { data, error: err } = await coreApi("PaymentOrderInitiation/Initiate", {
      method: "POST",
      body: {
        customerId,
        // An intrabank transfer IS a credit transfer — "intrabank" describes the rail,
        // not the ISO 20022 payment type. The old INTRABANK_TRANSFER is not in the
        // spec's type enum (doc 13 §2 B2).
        type: "CREDIT_TRANSFER",
        rail,
        requestedExecutionDate: today,
        debtor: { accountId: originator },
        creditor: { accountId: beneficiary },
        instructedAmount: amount,
        instructedCurrency: currency,
        channel: "WEB",
        // No `authentication` object: the assertion is no longer this screen's to make.
        // `UserContext` authenticates the persona against BIAN PartyAuthentication and
        // `client.js` attaches the resulting token, so stage 2 grades a signature the
        // bank issued instead of a claim this component invented.
      },
      idempotencyKey: submitKey.key(),
    });
    submitKey.settle(err);
    setSubmitting(false);

    if (err) {
      // coreApi returns "<status>: <body>"; surface the backend detail.
      setError(err.replace(/^\d+:\s*/, ""));
      return;
    }
    // 2026-09-09: stage 2 holds (not rejects) an over-threshold payment for a second factor.
    // This screen has no step-up channel, so report it honestly rather than closing as if
    // the money moved. (The back-office Create Payment wizard resumes it.)
    if (data?.stepUpRequired) {
      setError("This payment needs an additional authentication step (step-up) before it can be sent. It was not initiated.");
      return;
    }
    refreshData();
    onClose();
  };

  const renderBeneficiaryField = (idPrefix, beneficiary, setBeneficiary, originator) => (
    <div className={styles.formGroup}>
      <label className={styles.formLabel} htmlFor={`${idPrefix}-beneficiary`}>Beneficiary account</label>
      <select
        id={`${idPrefix}-beneficiary`}
        className={styles.formSelect}
        value={beneficiary}
        onChange={(e) => setBeneficiary(e.target.value)}
      >
        <option value="">Select beneficiary account</option>
        {beneficiaryAccounts
          .filter((a) => a.id !== originator)
          .map((a) => (
            <option key={a.id} value={a.id}>
              {a.ownerName ? `${a.ownerName} — ${a.label}` : a.label}
            </option>
          ))}
      </select>
    </div>
  );

  const title = view === "digital-payment"
    ? "Digital Payment"
    : view === "transfer"
    ? "Transfer Money"
    : "Send Money";

  return (
    <div className={styles.modalBackdrop} onClick={handleClose}>
      <div
        className={styles.modalDialog}
        role="dialog"
        aria-modal="true"
        onClick={(e) => e.stopPropagation()}
      >
        <div className={styles.modalHeader}>
          <div className={styles.modalHeaderLeft}>
            {view !== null && initialView === null && (
              <button
                className={styles.backButton}
                onClick={() => setView(null)}
                aria-label="Back to options"
              >
                <Icon glyph="ArrowLeft" size="small" />
              </button>
            )}
            <H2>{title}</H2>
          </div>
          <button
            className={styles.modalCloseButton}
            onClick={handleClose}
            aria-label="Close modal"
          >
            <Icon glyph="X" />
          </button>
        </div>

        {view === null && (
          <div className={styles.pickerGrid}>
            <button className={styles.typeCard} onClick={() => setView("digital-payment")}>
              <div className={styles.typeIcon}>
                <Icon glyph="CreditCard" size="xlarge" />
              </div>
              <span className={styles.typeLabel}>Digital Payment</span>
              <span className={styles.typeDesc}>Pay a bill or merchant via card or wire</span>
            </button>
            <button className={styles.typeCard} onClick={() => setView("transfer")}>
              <div className={styles.typeIcon}>
                <Icon glyph="ArrowRight" size="xlarge" />
              </div>
              <span className={styles.typeLabel}>Transfer</span>
              <span className={styles.typeDesc}>Move money between accounts</span>
            </button>
          </div>
        )}

        {view === "digital-payment" && (
          <>
            <Body className={styles.modalSubtext}>{limitLabel}</Body>
            {limitBanner}
            <div className={styles.modalBody}>
              <div className={styles.formGroup}>
                <label className={styles.formLabel} htmlFor="payment-amount">Transaction amount</label>
                <input
                  id="payment-amount"
                  className={styles.formInput}
                  type="number"
                  value={paymentAmount}
                  onChange={(e) => setPaymentAmount(e.target.value)}
                  placeholder="Enter amount"
                />
              </div>
              <div className={styles.formGroup}>
                <label className={styles.formLabel} htmlFor="payment-execution-date">Requested execution date</label>
                <input
                  id="payment-execution-date"
                  className={styles.formInput}
                  type="date"
                  value={today}
                  disabled
                  readOnly
                />
              </div>
              <div className={styles.formGroup}>
                <label className={styles.formLabel} htmlFor="payment-method">Payment method</label>
                <select
                  id="payment-method"
                  className={styles.formSelect}
                  value={paymentMethod}
                  onChange={(e) => setPaymentMethod(e.target.value)}
                >
                  <option value="">Select a payment method</option>
                  {PAYMENT_METHODS.map((pm) => (
                    <option key={pm.id} value={pm.id}>{pm.label}</option>
                  ))}
                </select>
              </div>
              <div className={styles.formGroup}>
                <label className={styles.formLabel} htmlFor="payment-originator">Originator account</label>
                <select
                  id="payment-originator"
                  className={styles.formSelect}
                  value={paymentOriginator}
                  onChange={(e) => setPaymentOriginator(e.target.value)}
                >
                  <option value="">Select originator account</option>
                  {accountOptions.map((a) => (
                    <option key={a.id} value={a.id}>{a.label}</option>
                  ))}
                </select>
              </div>
              {renderBeneficiaryField("payment", paymentBeneficiary, setPaymentBeneficiary, paymentOriginator)}
            </div>
            <div className={styles.modalActions}>
              {error && <Body style={{ color: "#DB3030" }}>{error}</Body>}
              <Button variant="default" onClick={handleClose} disabled={submitting}>Cancel</Button>
              <Button variant="primary" onClick={handleSubmit} disabled={submitting || overLimit}>
                {submitting ? "Sending…" : "Submit"}
              </Button>
            </div>
          </>
        )}

        {view === "transfer" && (
          <>
            <Body className={styles.modalSubtext}>{limitLabel}</Body>
            {limitBanner}
            <div className={styles.modalBody}>
              <div className={styles.formGroup}>
                <label className={styles.formLabel} htmlFor="transfer-amount">Transaction amount</label>
                <input
                  id="transfer-amount"
                  className={styles.formInput}
                  type="number"
                  value={transferAmount}
                  onChange={(e) => setTransferAmount(e.target.value)}
                  placeholder="Enter amount"
                />
              </div>
              <div className={styles.formGroup}>
                <label className={styles.formLabel} htmlFor="transfer-execution-date">Requested execution date</label>
                <input
                  id="transfer-execution-date"
                  className={styles.formInput}
                  type="date"
                  value={today}
                  disabled
                  readOnly
                />
              </div>
              <div className={styles.formGroup}>
                <label className={styles.formLabel} htmlFor="transfer-method">Transfer method</label>
                <select
                  id="transfer-method"
                  className={styles.formSelect}
                  value={transferMethod}
                  onChange={(e) => setTransferMethod(e.target.value)}
                >
                  {TRANSFER_METHODS.map((tm) => (
                    <option key={tm.id} value={tm.id}>{tm.label}</option>
                  ))}
                </select>
              </div>
              <div className={styles.formGroup}>
                <label className={styles.formLabel} htmlFor="transfer-originator">Originator account</label>
                <select
                  id="transfer-originator"
                  className={styles.formSelect}
                  value={transferOriginator}
                  onChange={(e) => setTransferOriginator(e.target.value)}
                >
                  <option value="">Select originator account</option>
                  {accountOptions.map((a) => (
                    <option key={a.id} value={a.id}>{a.label}</option>
                  ))}
                </select>
              </div>
              {renderBeneficiaryField("transfer", transferBeneficiary, setTransferBeneficiary, transferOriginator)}
            </div>
            <div className={styles.modalActions}>
              {error && <Body style={{ color: "#DB3030" }}>{error}</Body>}
              <Button variant="default" onClick={handleClose} disabled={submitting}>Cancel</Button>
              <Button variant="primary" onClick={handleSubmit} disabled={submitting || overLimit}>
                {submitting ? "Sending…" : "Submit"}
              </Button>
            </div>
          </>
        )}
      </div>
    </div>
  );
}
