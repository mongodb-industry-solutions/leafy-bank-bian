/**
 * Runtime proxy for the core backend API.
 *
 * Replaces the next.config.mjs rewrite which bakes the backend URL at build
 * time. This Route Handler reads the backend URLs at runtime so the deployed
 * container picks them up from the Helm chart env.
 *
 * The BIAN backend is split across services. We route by the first path
 * segment (the BIAN service-domain name):
 *   - CurrentAccount/*, PartyReferenceDataDirectory/*, PartyAuthentication/*
 *       → ACCOUNTS_BACKEND_URL     (accounts service)
 *   - PaymentOrderInitiation/*, workflow/*
 *       → TRANSACTIONS_BACKEND_URL (transactions service)
 *   - pipeline/*                     → LEDGER_BACKEND_URL      (ledger service)
 *   - everything else (openfinance/*, encryption-demo/*, …)
 *       → CONSENT_BACKEND_URL        (open-finance monolith — fallback)
 */

const CONSENT_BACKEND =
  process.env.CONSENT_BACKEND_URL || "http://localhost:8001";
const ACCOUNTS_BACKEND =
  process.env.ACCOUNTS_BACKEND_URL || "http://localhost:8001";
const TRANSACTIONS_BACKEND =
  process.env.TRANSACTIONS_BACKEND_URL || "http://localhost:8002";
const LEDGER_BACKEND =
  process.env.LEDGER_BACKEND_URL || "http://localhost:8080";
// AI agents (Enrichment + Reconciliation). A separate FastAPI service so the
// LangGraph/Bedrock/voyageai stack stays off the money-path transactions service.
const AGENTS_BACKEND =
  process.env.AGENTS_BACKEND_URL || "http://localhost:8004";

// First path segment (BIAN service domain) → backend base URL.
// Unmapped prefixes fall through to CONSENT_BACKEND.
const BACKEND_BY_PREFIX = {
  PartyReferenceDataDirectory: ACCOUNTS_BACKEND,
  // BIAN PartyAuthentication (SD 38917). On accounts because accounts owns `customers` —
  // authentication is Party-domain work, not payments. The transactions service verifies
  // the token it issues; it never mints one.
  PartyAuthentication: ACCOUNTS_BACKEND,
  CurrentAccount: ACCOUNTS_BACKEND,
  PaymentOrderInitiation: TRANSACTIONS_BACKEND,
  // BIAN PaymentOrderProcedure — same service domain as PaymentOrderInitiation. The step-up
  // RESUME lives here (`POST /PaymentOrderProcedure/Resume`, 2026-09-09): the wizard resumes
  // the same held payment rather than creating a second one.
  PaymentOrderProcedure: TRANSACTIONS_BACKEND,
  // BIAN TransactionAuthorization (SD 43343). The operator manual-review RESUME lives here
  // (`POST /TransactionAuthorization/Resolve`, FR-4.13): an operator approves or declines a
  // payment held at PENDING_REVIEW, on the transactions service that owns the saga.
  TransactionAuthorization: TRANSACTIONS_BACKEND,
  // BIAN PaymentSettlement (SD 40033, doc 21 B6). Settlement trigger lives on transactions
  // — it owns `payments` and the `settle.run` stage. Scoped to this prefix only (defect
  // 2026-07-06: blanket-applying a prefix convention broke every BIAN call).
  PaymentSettlement: TRANSACTIONS_BACKEND,
  // BIAN FinancialGateway (SD 30542) — the incoming-wire entry point lives on transactions
  // (`/FinancialGateway/{id}/Inbound/Initiate` + `/Simulate`). Without this row the proxy
  // falls through to CONSENT_BACKEND and every inbound call 404s behind `/api/v1` (the
  // 2026-07-06 lesson: a new backend prefix must be scoped into the map, never assumed).
  FinancialGateway: TRANSACTIONS_BACKEND,
  // v14 addresses for operations that used to live under non-BIAN names (see the transactions,
  // accounts and ledger services' "v14 entry points" sections). Same rule as above: each prefix
  // is scoped in here explicitly, never assumed.
  PaymentRail: TRANSACTIONS_BACKEND,
  PaymentConfirmation: TRANSACTIONS_BACKEND,
  CustomerPosition: ACCOUNTS_BACKEND,
  PositionKeeping: ACCOUNTS_BACKEND,
  AccountReconciliation: LEDGER_BACKEND,
  // GL pipeline monitor routes (read-only) live on the ledger service.
  pipeline: LEDGER_BACKEND,
  // Back-office payments workflow routes (read-only) live on the transactions service —
  // it owns `payments`. Deliberately NOT the ledger: /pipeline and /workflow are the two
  // halves of the trace, and neither service reads the other's collections.
  workflow: TRANSACTIONS_BACKEND,
  // AI agents (Enrichment propose + Reconciliation investigate/read). Routed by the
  // `agent` first segment to the payment_agent service. Mapped prefixes mount at root (no
  // `/api/v1`), same as the other BIAN services — see the apiPrefix rule at the proxy call.
  agent: AGENTS_BACKEND,
};

async function proxy(request, { params }) {
  const { path } = await params;
  const backend = BACKEND_BY_PREFIX[path[0]] || CONSENT_BACKEND;

  // The `agent` prefix exists only for proxy routing — the payment_agent service
  // mounts its routes at root (`/reconciliation/…`), so the segment is dropped
  // here. Scoped to this branch only: the BIAN services keep their first segment
  // (defect 2026-07-06 — a prefix convention must never blanket-apply).
  const segments = path[0] === "agent" ? path.slice(1) : path;

  // BIAN services (accounts/transactions/ledger) mount their routes at root.
  // Only the open-finance monolith fallback serves under /api/v1, so prepend
  // that prefix solely for unmapped (CONSENT_BACKEND) routes.
  const apiPrefix = BACKEND_BY_PREFIX[path[0]] ? "" : "/api/v1";
  let backendPath = `${apiPrefix}/${segments.join("/")}`;

  // Preserve trailing slash for FastAPI (avoids 307 redirects)
  if (request.nextUrl.pathname.endsWith("/")) {
    backendPath += "/";
  }

  const backendUrl = `${backend}${backendPath}${request.nextUrl.search}`;

  const headers = new Headers();
  headers.set("Content-Type", request.headers.get("Content-Type") || "application/json");

  // Forward Authorization header if present
  const auth = request.headers.get("Authorization");
  if (auth) {
    headers.set("Authorization", auth);
  }

  // Forward the caller's retry key. Without it, the backend's unique-index dedupe never sees
  // the key and a double-submit creates two payments.
  const idempotencyKey = request.headers.get("Idempotency-Key");
  if (idempotencyKey) {
    headers.set("Idempotency-Key", idempotencyKey);
  }

  const fetchOptions = {
    method: request.method,
    headers,
  };

  // Forward body for non-GET requests
  if (request.method !== "GET" && request.method !== "HEAD") {
    fetchOptions.body = await request.text();
  }

  const backendRes = await fetch(backendUrl, fetchOptions);

  return new Response(backendRes.body, {
    status: backendRes.status,
    headers: {
      "Content-Type": backendRes.headers.get("Content-Type") || "application/json",
    },
  });
}

export const GET = proxy;
export const POST = proxy;
export const PUT = proxy;
export const PATCH = proxy;
export const DELETE = proxy;
