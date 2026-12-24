# Leafy Bank (Open Banking Advisor) - Test Definitions

## Info
| Field | Value |
|-------|-------|
| **App** | `leaf-bank-open-banking` |
| **Industry** | fsi |
| **Source repo** | `leaf-bank-bian` (Open Banking Advisor flow inside the Leafy Bank UI) |
| **Local URL** | http://localhost:3000 (same deployment as `leaf-bank-bian`) |
| **Staging Frontend** | `leafy-bank-bian-ui-web-app` (same as `leaf-bank-bian` — verify) |
| **TC ID prefix** | `FS-LBO` |

## Stack Notes

The Open Banking Advisor is the agentic-AI chatbot embedded in the Leafy Bank
core-banking UI. It is tracked as its own app (so the Open Banking flow can be
run/reported independently) but points at the **same** Leafy Bank deployment as
`leaf-bank-bian`.

Entry point: after a front-office login (Bank Customer = Frida), the dashboard
shows a "Get a complete view of your finances with Open Banking" card. Clicking
it opens the advisor modal — header "Open Banking Advisor", a LeafyGreen
`Tabs(aria-label="Open Banking chat tabs")` with an "AI Assistant" tab and
talk-track tabs, a static welcome message, two suggestion chips, a text input
and a Send button.

The agent itself is a LangGraph react agent streamed via
`/api/openfinance-chat/chat/stream`; the chatbot backend
(`OPENFINANCE_CHATBOT_BACKEND_URL`) is its own service in staging and prod
(`openfinance-chatbot-web-app`). FS-LBO-05 POSTs `/api/openfinance-chat/health`,
an unserved path: any status below 500 means the chatbot is reachable, and no
agent run starts.

The welcome message and suggestion chips are static, so FS-LBO-01..04 are
frontend-only and pass without any backend. FS-LBO-05 (streaming) is skipped
when the chatbot backend is unreachable.

Routes under test:
- `/` — root dashboard (front-office login → Open Banking card → advisor modal)

**Layout gotchas:**
- The login "Bank Customer" card is a LeafyGreen `<Card onClick>` — a `<div>`,
  no ARIA role — clicked by its exact visible title text.
- The Open Banking card IS a `<button aria-label="...">` → `getByRole` resolves it.
- The dashboard sits under `visibility: hidden` until the login transition
  finishes; assert the login modal first, then the post-login shell.
- Inactive LeafyGreen tab content is hidden — click the "How to Demo" tab before
  asserting its content.
- `Send` is substring-ambiguous with any other "Send" (only the advisor is open
  here, but `{ exact: true }` is used defensively).

## Test Cases

### FS-LBO-01: Front-Office Login Reveals the Open Banking Card

**Pre-conditions**: Navigate to `http://localhost:3000` on a fresh browser load.

**Steps**:

1. Confirm the login modal, then click the "Bank Customer" card.
2. Wait for the dashboard to reveal.
3. Confirm the Open Banking entry card is present.

**Expected Results**:

1. The "Welcome to Leafy Bank" modal is visible and the "Bank Customer" card is clicked.
2. The "Products" dashboard heading is visible.
3. The "Get a complete view of your finances with Open Banking" button is visible.

**Status**: Pending - Awaiting implementation

---

### FS-LBO-02: Open Banking Card Opens the Advisor Chatbot

**Pre-conditions**: Logged in as Bank Customer; dashboard visible.

**Steps**:

1. Click the "Get a complete view of your finances with Open Banking" card.
2. Confirm the advisor modal renders.

**Expected Results**:

1. The advisor modal opens.
2. "Open Banking Advisor" heading, the "What would you like to do today?" welcome message, the "Open Banking chat tabs" tablist with an "AI Assistant" tab, the question input, and the "Send" button are all visible. (The "Available" status text is not asserted — the FloatingAssistant bubble also renders "Available", making it ambiguous on the page.)

**Status**: Pending - Awaiting implementation

---

### FS-LBO-03: Advisor Talk-Track Tab Renders Demo Guidance

**Pre-conditions**: Advisor modal open (default "AI Assistant" tab).

**Steps**:

1. Click the "How to Demo" tab.
2. Confirm the talk-track content renders.

**Expected Results**:

1. The "How to Demo" tab becomes active.
2. The "1. Select a User Profile" section heading is visible.

**Status**: Pending - Awaiting implementation

---

### FS-LBO-04: Suggestion Chips Are Present and Send a User Message

**Pre-conditions**: Advisor modal open.

**Steps**:

1. Confirm the suggestion chip "Connect a bank for personalized financial advice" is present.
2. Click it to send it as a message.
3. Confirm the user's message appears.

**Expected Results**:

1. The "Connect a bank for personalized financial advice" chip is visible.
2. The chip is sent.
3. "Connect a bank for personalized financial advice" appears as the user's message bubble (appended before any network call, so backend-safe).

**Status**: Pending - Awaiting implementation

---

### FS-LBO-05: Sending a Message Starts the Streaming Agent

**Pre-conditions**: Advisor modal open AND the chatbot backend reachable (a POST to `/api/openfinance-chat/health` returns a status below 500). Skipped otherwise.

**Steps**:

1. Click the "Connect a bank for personalized financial advice" suggestion chip.
2. Observe the input while the agent streams.

**Expected Results**:

1. The message is sent.
2. The input placeholder flips to "Thinking..." (streaming engaged) within ~20s.

**Status**: Pending - Awaiting implementation

> AI output is non-deterministic — assert only that streaming started (the
> "Thinking..." signal), never the generated answer text (QA rule 4). Skipped
> when the chatbot backend is down, so a frontend-only local run stays green.
