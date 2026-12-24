# Leafy Bank (Core Banking) - Test Definitions

## Info
| Field | Value |
|-------|-------|
| **App** | `leaf-bank-bian` |
| **Industry** | fsi |
| **Source repo** | `leaf-bank-bian` (Leafy Bank - Core Banking, frontend Next.js) |
| **Local URL** | http://localhost:3000 |
| **Staging Frontend** | `leafy-bank-bian-ui-web-app` (from Drone release `leafy-bank-bian-ui` — verify Kanopy service name) |
| **TC ID prefix** | `FS-LBB` |

## Stack Notes

Next.js 15 / React 19 frontend (LeafyGreen) fronting three FastAPI microservices
(`accounts` :8001, `transactions` :8002, `ledger` :8003) over a single MongoDB
Atlas database. BIAN v14-aligned: the demo's story is a two-phase money flow —
one MongoDB ACID transaction for execution, then a change-stream pipeline for the
general ledger.

The frontend talks to the backends only through `/api/backend/...` proxy routes
(`coreApi`), never directly to MongoDB. `coreApi` always resolves to
`{ data, error }` (never rejects), so the dashboard reveals even when the
backends are down.

**Scope (per request):** the ROOT page and the front-office (retail) login only.
`/accounts`, `/credit-cards`, `/loans`, `/portfolio`, `/bank-login` and the
backoffice GL pipeline monitor (`/gl-pipeline-monitor`) are out of scope.

Routes under test:
- `/` — root / retail dashboard, behind the front-office login modal

**Layout gotchas (LeafyGreen):**
- The login category cards ("Bank Customer", "Backoffice") and the backoffice user
  cards are `<Card onClick>` — a plain `<div>`, **no ARIA role** — so they are
  selected by their exact visible title text (`getByText(..., { exact: true })`).
- A genuine fresh browser load clears the user (UserContext `isFreshBrowserLoad`)
  and shows the login modal; the dashboard content is `visibility: hidden` until
  login completes, so dashboard headings aren't locatable until then.
- Product-card titles are LeafyGreen `Subtitle` (**`<h6>`**); the section headings
  are `<h2>` (Products) / `<h3>` (Recent Activity) — they do not collide here, but
  use `level` on heading assertions where a heading level is known.
- `Send Money` and the NavBar links only appear once logged in; the "Global
  Position" / "Connected to ..." badges require an authorized Open Banking consent
  (out of scope).

## Test Cases

### FS-LBB-01: Root Page Shows the Front-Office Login

**Pre-conditions**: Navigate to `http://localhost:3000` on a fresh browser load.

**Steps**:

1. Open the application and wait for the login modal.
2. Check the modal title and instruction.
3. Confirm both persona options are present.

**Expected Results**:

1. The "Welcome to Leafy Bank" heading is visible.
2. "Choose who you are to get started" is visible.
3. "Bank Customer" and "Backoffice" category cards are visible.

**Status**: Pending - Awaiting implementation

---

### FS-LBB-02: Front-Office Login Reveals the Dashboard

**Pre-conditions**: Navigate to `http://localhost:3000` on a fresh browser load (login modal is up).

**Steps**:

1. Confirm the login modal is showing.
2. Click the "Bank Customer" card.
3. Wait for the login transition to finish and the dashboard to reveal.
4. Confirm the products, recent activity, primary action and NavBar.

**Expected Results**:

1. The "Welcome to Leafy Bank" modal is visible.
2. The dashboard reveals (login completes).
3. The "Products" heading is visible.
4. The "Accounts" product card, the "Recent Activity" heading, the "Send Money"
   button, and the NavBar "Personal Banking" / "Investment Accounts" links are
   visible.

**Status**: Pending - Awaiting implementation

> Account balances and the transaction list are backend-driven. This test
> validates the stable dashboard shell that renders whether or not the
> accounts/transactions/ledger services are live.
