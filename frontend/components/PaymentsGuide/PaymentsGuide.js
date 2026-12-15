"use client";

import { useState } from "react";
import Link from "next/link";
import Card from "@leafygreen-ui/card";
import Badge from "@leafygreen-ui/badge";
import { Tabs, Tab } from "@leafygreen-ui/tabs";
import { SegmentedControl, SegmentedControlOption } from "@leafygreen-ui/segmented-control";
import { H1, H2, Subtitle, Body, Overline } from "@leafygreen-ui/typography";
import BehindTheScenesTab from "./BehindTheScenesTab";
import styles from "./PaymentsGuide.module.css";

const PILLARS = [
  {
    title: "One payment, one identity",
    body: "A single canonical payment document keeps the same paymentId from initiation to reconciliation. Wire and internal-transfer details sit in a typed branch of that document, and an append-only event history records every state change.",
  },
  {
    title: "Aligned to BIAN and ISO 20022",
    body: "Stages are aligned to BIAN v14 service domains: Payment Order Initiation, Payment Orchestration, Payment Rail, Financial Gateway and Payment Settlement. Wires leave as ISO 20022 messages.",
  },
  {
    title: "Real flow, simulated rails",
    body: "No live payment network is connected. The correspondent's settlement response and statement are simulated, and you can choose matched, unmatched or exception outcomes to see how the bank reacts.",
  },
];

const PHASES = [
  { name: "Customer", note: "Starts and authorizes the payment", from: 0, to: 2 },
  { name: "Payments Operations", note: "Validates, routes and sends it", from: 2, to: 5 },
  { name: "Finance Operator", note: "Books the money and records settlement once it is confirmed externally", from: 5, to: 7 },
  { name: "Payments Analyst", note: "Proves the records agree and fixes breaks", from: 7, to: 9 },
];

const STAGES = [
  {
    title: { out: "Payment Initiation", in: "Payment Received" },
    out: "A customer, or a branch operator on their behalf, asks to send money. The bank records who pays and who gets paid, frozen as they were at that moment. A unique key means a repeated request never creates a second payment.",
    in: "A payment message arrives from another bank. The bank stores it exactly as received and opens a payment record for it.",
    stored: ["payments", "paymentEvents"],
  },
  {
    title: { out: "Authentication and Authorization", in: "Message Authentication and Beneficiary Resolution" },
    out: "The bank checks who is asking and whether they're allowed to send this amount. Larger payments can trigger an extra verification step.",
    in: "The bank checks the message is genuine and finds the real account of the person being paid. The match result is saved next to what the message claimed.",
    stored: ["payments"],
  },
  {
    title: { out: "Validation and Enrichment", in: "Validation and Enrichment" },
    out: "The bank checks the details are complete and valid, then fills in what's missing, such as fees, exchange rate and the beneficiary's bank. It also reserves the funds, so the same money can't be spent twice.",
    in: "The bank checks the message is complete, screens the sender against sanctions lists, and adds exchange-rate details. Nothing is reserved, because no customer account is being debited.",
    stored: { out: ["payments", "accounts"], in: ["payments"] },
  },
  {
    title: { out: "Orchestration and Approval", in: "Acceptance Decision and Compliance" },
    out: "Fraud and sanctions screening clear the payment. The bank then picks the network and the correspondent bank, and records that choice permanently. The Cut-off Agent watches the clock here.",
    in: "After compliance checks, the bank decides to accept or reject the payment. There's no route to choose. It's a yes or no.",
    stored: { out: ["routingSnapshots", "payments"], in: ["payments", "paymentEvents"] },
    agent: { out: true, in: false },
  },
  {
    title: { out: "Payment Execution", in: "Execution (Status Response)" },
    out: "The bank turns the payment into an ISO 20022 pacs.008 message, sends it, and receives a pacs.002 status back. The customer is debited and the payee credited in one all-or-nothing transaction.",
    in: "The bank sends a pacs.002 back to the sending bank to say the payment was accepted or rejected. There's no outbound message to build or submit.",
    stored: { out: ["paymentExecutions", "canonicalJsonStorage", "transactions"], in: ["canonicalJsonStorage"] },
  },
  {
    title: { out: "Accounting and Posting", in: "Accounting and Posting" },
    out: "After execution, the ledger automatically posts the balanced debit and credit entries, with no one calling it.",
    in: "The same process runs in mirror image. Only the direction of the debit and credit changes.",
    stored: ["ledgerEvents", "subLedgerEntries", "journalEntries"],
    same: true,
  },
  {
    title: { out: "Clearing and Settlement", in: "Clearing and Settlement" },
    out: "Settlement happens outside Leafy Bank, in the clearing and settlement system or at the correspondent, and the funds leave the bank's settlement account. Once external settlement is confirmed, the ledger posts a second, separate event.",
    in: "Settlement happens outside Leafy Bank, and the funds arrive in the bank's settlement account. Leafy Bank receives the settlement; it does not send it. Once external settlement is confirmed, the ledger posts a second, separate event that releases the clearing balance.",
    stored: { out: ["settlementPositions", "ledgerEvents"], in: ["ledgerEvents"] },
  },
  {
    title: { out: "Reconciliation", in: "Reconciliation" },
    out: "The bank proves three records agree: the payment, its ledger entries, and the correspondent's own statement (camt.053). A mismatch opens an exception and wakes the Reconciliation Agent.",
    in: "The same three-way check runs for incoming payments.",
    stored: ["reconciliationItems", "canonicalJsonStorage"],
    same: true,
    agent: { out: true, in: true },
  },
  {
    title: { out: "Exceptions and Returns", in: "Exceptions and Returns" },
    out: "When something doesn't match, an analyst, helped by the agent, investigates and resolves it. The agent proposes one action, and a human approves anything that moves money.",
    in: "If a payment can't be applied, the bank can repair the details or send the money back to the sender with a pacs.004 return.",
    stored: ["exceptions"],
  },
];

const WALKTHROUGH = [
  {
    title: "Send a wire",
    href: "/payments-workflow",
    cta: "Open Payments",
    body: "Sign in as Harry, click New payment, pick a preset (for example GB · Barclays), and submit. One call runs stages 1 to 5 and debits the customer in a single ACID transaction.",
    say: "One document carries the payment through initiation, authentication, validation, routing and rail execution.",
  },
  {
    title: "Follow the lifecycle",
    href: "/payments-workflow",
    cta: "Open Payments",
    body: "Click View lifecycle, then step through the nine stages. Switch the lens between Business, Technical and Both to see the MongoDB writes behind each stage.",
    say: "The money move is one multi-document transaction. The routing snapshot is insert-only, so the audit trail can't be rewritten.",
  },
  {
    title: "Watch the books post",
    href: "/gl-pipeline-monitor",
    cta: "Open Live Core Banking",
    body: "Once external settlement is confirmed, open the Ledger event, Sub-ledger and General ledger stages. Each is written by a change stream, with no connector.",
    say: "Debits equal credits because a validator on the journals collection rejects anything else.",
  },
  {
    title: "Run an agent scenario",
    href: "/showcase",
    cta: "Open Scenarios",
    body: "Pick Charge claimed, sender pays for the reconciliation agent, then Approver out of office for the cut-off agent. Each follows five acts: Normal wire, The problem, Investigate, You decide, Result.",
    say: "The agent proposes, code checks the proposal against policy, and a human approves anything that moves money.",
  },
  {
    title: "Check the operations view",
    href: "/payments-dashboard",
    cta: "Open Operations",
    body: "Review the KPIs, exception trend, time in stage and Agent impact panel.",
    say: "Every widget comes from aggregations over the same collections the lifecycle writes to.",
  },
];

const SCENARIOS = [
  { key: "R1", title: "Charge claimed, sender pays", agent: "Reconciliation", outcome: "Adjustment booked after approval", point: "Policy allows one action for a fee under DEBT" },
  { key: "R4", title: "Amount discrepancy", agent: "Reconciliation", outcome: "Escalated to Chase, then reconciled", point: "The agent refuses to guess at an unexplained gap" },
  { key: "TL", title: "Delayed statement", agent: "Reconciliation", outcome: "Reconciled when the statement arrives", point: "RECHECK runs without approval because no money moves" },
  { key: "C1", title: "Approver out of office", agent: "Cut-off", outcome: "Submitted to Fedwire before cut-off", point: "Clock-aware escalation and separation of duties" },
  { key: "C3", title: "Short of funds", agent: "Cut-off", outcome: "Held for the next value date", point: "The customer hears early and an operator approves the hold" },
  { key: "W1", title: "Balance never goes negative", agent: "None", outcome: "Two of three wires succeed", point: "A guarded update stops the race with no lock" },
];

const MONGODB = [
  ["ACID transactions", "Funds hold and money move commit or roll back as one unit."],
  ["Change streams", "The ledger and the Reconciliation Agent react to data changes without a connector."],
  ["Schema validation", "A $expr validator rejects any journal where debits differ from credits."],
  ["Unique indexes", "Idempotency keys make every post exactly once."],
  ["Document model", "One payments document serves every rail."],
  ["Aggregation pipelines", "The operations dashboard loads in one round trip."],
];

export default function PaymentsGuide() {
  const [tab, setTab] = useState(0);
  const [direction, setDirection] = useState("out");

  return (
    <div className={styles.page}>
      <section className={styles.hero}>
        <Overline className={styles.eyebrow}>Demo guide</Overline>
        <H1 className={styles.title}>Leafy Bank Payments Workflow</H1>
        <Body className={styles.subtitle}>
          One payment, nine stages, one MongoDB Atlas cluster.
        </Body>
        <div className={styles.badges}>
          <Badge variant="darkgray">MongoDB-Powered</Badge>
          <Badge variant="green">9 Stages</Badge>
          <Badge variant="blue">Agent-Assisted Exceptions</Badge>
        </div>
      </section>

      <Tabs aria-label="Demo guide" selected={tab} setSelected={setTab} className={styles.tabs}>
        <Tab name="How it works">
          <section className={styles.section}>
            <div className={styles.sectionHead}>
              <Body className={`${styles.muted} ${styles.desc}`}>
                Leafy Bank extends a single payment-to-ledger walkthrough into the full payments
                lifecycle: how a payment is initiated, validated, routed, accounted for, settled
                outside the bank and reconciled, and what happens when something goes wrong. It covers
                domestic and cross-border wires, plus internal transfers.
              </Body>
            </div>
            <div className={styles.grid}>
              {PILLARS.map((p) => (
                <Card key={p.title} className={styles.tile}>
                  <Subtitle as="h3">{p.title}</Subtitle>
                  <Body className={`${styles.muted} ${styles.desc}`}>{p.body}</Body>
                </Card>
              ))}
            </div>
            <Body className={`${styles.muted} ${styles.desc}`}>
              Deterministic code owns validation and posting, and records settlement once it is confirmed externally. Two agents step in only where
              reasoning helps: the Cut-off Agent at stage 4 and the Reconciliation Agent at stage 8.
            </Body>
          </section>

          <section className={styles.section}>
            <div className={styles.sectionHead}>
              <H2>What happens at each stage</H2>
              <Body className={`${styles.muted} ${styles.desc}`}>
                Every wire passes through nine stages. Choose a direction to see how each stage reads.
              </Body>
            </div>
            <SegmentedControl
              aria-label="Payment direction"
              value={direction}
              onChange={setDirection}
              className={styles.direction}
            >
              <SegmentedControlOption value="out">Outgoing wire</SegmentedControlOption>
              <SegmentedControlOption value="in">Incoming wire</SegmentedControlOption>
            </SegmentedControl>

            {PHASES.map((phase) => (
              <div key={phase.name} className={styles.phase}>
                <div className={styles.phaseHead}>
                  <Overline className={styles.phaseName}>{phase.name}</Overline>
                  <Body className={`${styles.muted} ${styles.desc}`}>{phase.note}</Body>
                </div>
                <ol className={styles.timeline}>
                  {STAGES.slice(phase.from, phase.to).map((st, k) => {
                    const n = phase.from + k + 1;
                    return (
                      <li key={n} className={styles.stage}>
                        <span className={styles.num} aria-hidden="true">{n}</span>
                        <div className={styles.stageBody}>
                          <div className={styles.stageHead}>
                            <Subtitle as="h4">{st.title[direction]}</Subtitle>
                            {st.agent?.[direction] && <Badge variant="purple">Agent</Badge>}
                            {direction === "in" && st.same && (
                              <Badge variant="lightgray">Same as outgoing</Badge>
                            )}
                          </div>
                          <Body className={styles.desc}>{st[direction]}</Body>
                          <div className={styles.chips}>
                            <span className={styles.chipLabel}>Saved in</span>
                            {(Array.isArray(st.stored) ? st.stored : st.stored[direction]).map((c) => <code key={c} className={styles.chip}>{c}</code>)}
                          </div>
                        </div>
                      </li>
                    );
                  })}
                </ol>
              </div>
            ))}
          </section>
        </Tab>

        <Tab name="Walkthrough">
      <section className={styles.section}>
        <H2>Five-step walkthrough</H2>
        <Body className={`${styles.muted} ${styles.desc}`}>About 15 minutes. Each step links to the page where you run it.</Body>
        <ol className={styles.timeline}>
          {WALKTHROUGH.map((s, i) => (
            <li key={s.title} className={styles.stage}>
              <span className={styles.num} aria-hidden="true">{i + 1}</span>
              <div className={styles.stageBody}>
                <Subtitle as="h4">{s.title}</Subtitle>
                <Body className={styles.desc}>{s.body}</Body>
                <blockquote className={styles.say}>{s.say}</blockquote>
                <Link href={s.href} className={styles.link}>{s.cta} →</Link>
              </div>
            </li>
          ))}
        </ol>
      </section>

      <section className={styles.section}>
        <H2>Agent and integrity scenarios</H2>
        <div className={styles.tableWrap}>
          <table className={styles.table}>
            <caption className={styles.srOnly}>Agent and integrity scenarios</caption>
            <thead>
              <tr><th scope="col">Scenario</th><th scope="col">Agent</th><th scope="col">Outcome</th><th scope="col">What to point out</th></tr>
            </thead>
            <tbody>
              {SCENARIOS.map((s) => (
                <tr key={s.key}>
                  <td><Link href={`/showcase?scenario=${s.key}`} className={styles.link}>{s.title}</Link></td>
                  <td>{s.agent}</td>
                  <td>{s.outcome}</td>
                  <td>{s.point}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>

      <section className={styles.section}>
        <H2>MongoDB capabilities on show</H2>
        <div className={styles.grid}>
          {MONGODB.map(([name, body]) => (
            <Card key={name} className={styles.tile}>
              <Subtitle as="h3">{name}</Subtitle>
              <Body className={`${styles.muted} ${styles.desc}`}>{body}</Body>
            </Card>
          ))}
        </div>
      </section>
        </Tab>
        <Tab name="Why MongoDB?">
          <BehindTheScenesTab />
        </Tab>
      </Tabs>
    </div>
  );
}
