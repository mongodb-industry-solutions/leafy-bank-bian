// Content for the guide's "Why MongoDB?" tab. Every snippet is lifted from the backend
// (the file is named in `source`), trimmed for reading. Re-check them when the code moves.

export const FEATURES = [
  {
    id: "model",
    short: "Document model",
    title: "One document model for every rail",
    stage: "All stages",
    why: "Our canonical model carries wires and internal transfers within a single payment document. Only the envelope for the payment's own rail is filled, so a new rail adds a typed branch, not a table or a migration.",
    source: "transactions/contexts/payment_order_initiation",
    language: "json",
    code: `{
  "paymentId": "PAY-68b88a7f",
  "rail": "WIRE",
  "direction": "OUTBOUND",
  "debtor":   { "accountId": "ACC-acc10004" },
  "creditor": { "name": "Northwind Traders Ltd", "bic": "BARCGB22" },
  "chargeBearer": "DEBT",
  "wireDetails": { "network": "SWIFT", "priority": "NORMAL" },
  "lifecycle": { "currentState": "SETTLED", "settlementStatus": "SETTLED" },
  "refs": { "fundsReservationId": "RSV-68b88a7f" }
}`,
    tryIt: "Abridged for reading. The Payments page shows the real document at each stage.",
  },
  {
    id: "acid",
    short: "ACID transactions",
    title: "Multi-document ACID transactions with a guarded update",
    stage: "Stages 3 and 5",
    why: "Reserving funds and moving money must succeed or fail as one unit, and two payments must never spend the same balance. The balance check lives in the filter of the update itself, so there is no read-then-write gap.",
    source: "transactions/contexts/payment_order_initiation/application/funds_reservation.py",
    language: "python",
    code: `def callback(session):
    # Marker first: a replay matches nothing here and cannot decrement twice.
    marked = payments.update_one(
        {"paymentId": payment_id, "refs.fundsReservationId": None},
        {"$set": {"refs.fundsReservationId": reservation_id}},
        session=session,
    )
    if marked.matched_count == 0:
        return {"reservationId": reservation_id}

    held = accounts.find_one_and_update(
        {"accountId": debtor, "balance.available": {"$gte": amount}},   # the guard
        {"$inc": {"balance.available": -amount, "balance.hold": amount}},
        session=session,
    )
    if held is None:
        raise InsufficientFunds   # rolls the whole transaction back

with client.start_session() as session:
    session.with_transaction(callback)`,
    tryIt: "Run the Balance never goes negative scenario. Three wires race for one account and exactly two win.",
  },
  {
    id: "streams",
    short: "Change streams",
    title: "Change streams with resume tokens",
    stage: "Stages 6 to 8",
    why: "The ledger reacts to settled payments without polling and without a connector. A stored resume token means a restart replays nothing and misses nothing. The Reconciliation Agent wakes the same way, from a stream on exceptions.",
    source: "ledger/workers/ingest_worker.py, payment_agent/reconciliation_worker.py",
    language: "python",
    code: `while True:
    resume_token = load_resume_token()
    kwargs = {"resume_after": resume_token} if resume_token else {}
    try:
        # Ledger: every new transaction becomes a ledgerEvent
        with transactions.watch([{"$match": {"operationType": "insert"}}], **kwargs) as stream:
            for change in stream:
                process_transaction(change["fullDocument"])
                save_resume_token(change["_id"])
    except OperationFailure as exc:
        if exc.has_error_label("NonResumableChangeStreamError") and resume_token:
            clear_resume_token()      # token aged out of the oplog: reopen fresh
            continue
        raise

# Agent: wake only for new, open, live reconciliation exceptions
MATCH = [{"$match": {
    "operationType": "insert",
    "fullDocument.category": {"$in": WATCHED_CATEGORIES},
    "fullDocument.status": "OPEN",
}}]`,
    tryIt: "Open Live Core Banking, send a wire, and watch the ledger event, sub-ledger entries and journal appear without any call to the ledger.",
  },
  {
    id: "validation",
    short: "Schema validation",
    title: "Schema validation that enforces the accounting rules",
    stage: "Stage 6",
    why: "Debits must equal credits. A validator on the collection rejects any write that breaks that rule, even one that skips the service layer entirely.",
    source: "ledger/data/ensure_indexes.py",
    language: "javascript",
    code: `// journalEntries: sum of DEBIT lines must equal sum of CREDIT lines
db.runCommand({
  collMod: "journalEntries",
  validator: { $expr: { $eq: [
    { $sum: { $map: {
        input: { $filter: { input: "$entries", as: "e",
                            cond: { $eq: ["$$e.side", "DEBIT"] } } },
        as: "e", in: "$$e.amount" } } },
    { $sum: { $map: {
        input: { $filter: { input: "$entries", as: "e",
                            cond: { $eq: ["$$e.side", "CREDIT"] } } },
        as: "e", in: "$$e.amount" } } }
  ] } }
})

// ledgerEvents: one debit leg and one credit leg of equal amount
{ $expr: { $eq: ["$debitLeg.amount", "$creditLeg.amount"] } }`,
    tryIt: "In the Payments page, open the General ledger stage. Every journal's debit total equals its credit total.",
  },
  {
    id: "indexes",
    short: "Indexes",
    title: "Unique and partial indexes",
    stage: "Stages 1 to 9",
    why: "Idempotency becomes a database guarantee: a duplicate insert raises a key error and is skipped. Partial indexes keep hot queries fast on a shared collection, because they index only the documents the query needs.",
    source: "transactions/data/ensure_indexes.py",
    language: "javascript",
    code: `// A repeated request never creates a second payment
db.payments.createIndex(
  { "idempotency.idempotencyKey": 1 },
  { name: "idx_idempotency_key_unique", unique: true,
    partialFilterExpression: { "idempotency.idempotencyKey": { $type: "string" } } }
)

// A reversal can only be posted once
db.payments.createIndex(
  { reversalOf: 1 },
  { name: "idx_reversal_of_unique", unique: true,
    partialFilterExpression: { reversalOf: { $type: "string" } } }
)

// The settlement poller reads only payments that have a settlement status
db.payments.createIndex(
  { "lifecycle.settlementStatus": 1, "lifecycle.currentState": 1, "clearing.submittedAt": 1 },
  { name: "idx_payments_settlement_lifecycle",
    partialFilterExpression: { "lifecycle.settlementStatus": { $exists: true } } }
)`,
    tip: "Filter a partial index on a type, not a sparse index, when a field can be present but null. A sparse index would still index the nulls.",
  },
  {
    id: "vector",
    short: "Atlas Vector Search",
    title: "Atlas Vector Search for case memory",
    stage: "Stage 8",
    why: "The Reconciliation Agent looks for closed cases that resemble the break in front of it. Embeddings live on the exception document, so there is no separate vector database. The search is pre-filtered to the same category and closed cases, then reranked.",
    source: "payment_agent/case_memory.py",
    language: "javascript",
    code: `// Vector Search index on the exceptions collection
{ fields: [
  { type: "vector", path: "caseMemory.embedding", numDimensions: 1024, similarity: "cosine" },
  { type: "filter", path: "category" },
  { type: "filter", path: "status" }
] }

// Similar closed cases, best first
db.exceptions.aggregate([
  { $vectorSearch: {
      index: "exceptions_case_memory_vector",
      path: "caseMemory.embedding",
      queryVector: queryVector,
      numCandidates: 100, limit: 10,
      filter: { category: "RECONCILIATION_DISCREPANCY",
                status: { $in: ["RESOLVED", "CLOSED"] } } } },
  { $project: { exceptionId: 1, "resolution.action": 1, "resolution.note": 1,
                vectorScore: { $meta: "vectorSearchScore" } } }
])`,
    tryIt: "Optional. It needs Atlas, a Voyage API key and the setup step above. The agent works without it.",
    note: "Candidate limits and the closed statuses shown are illustrative. The code reads them from configuration.",
  },
];
