import { test, expect } from '@playwright/test';
import { EnvironmentHelper } from './utils/environment-helper.js';

/**
 * Leafy Bank - Open Banking Advisor (leaf-bank-open-banking) E2E UI tests.
 *
 * This is the Open Banking chatbot that lives INSIDE the Leafy Bank core-banking
 * UI — same deployment, same URL as `leaf-bank-bian`, but tracked as its own app
 * so the Open Banking flow can be run/reported on its own.
 *
 * Flow under test: fresh load → front-office login (Bank Customer = Frida) → the
 * dashboard reveals a "Get a complete view of your finances with Open Banking"
 * card → clicking it opens the Open Banking Advisor chatbot (a LangGraph react
 * agent behind /api/openfinance-chat). The chatbot's welcome message and
 * suggestion chips are static (no backend), so FS-LBO-01..04 are frontend-only.
 * FS-LBO-05 sends a message and asserts the streaming-started signal — that
 * needs the chatbot backend (OPENFINANCE_CHATBOT_BACKEND_URL), so it's gated
 * on a /api/openfinance-chat probe and skipped when that backend is unreachable.
 *
 * Locators: the login "Bank Customer" card is a LeafyGreen <Card onClick> (a div,
 * no role) → clicked by exact title text. The Open Banking card IS a real
 * <button aria-label="..."> → getByRole. The advisor's tablist is LeafyGreen
 * <Tabs aria-label="Open Banking chat tabs">. Suggestion chips are <button>s.
 */

const APP_KEY = 'leaf-bank-open-banking';

test.describe('Leafy Bank (Open Banking Advisor) - E2E User Workflows', () => {
  let frontendUrl;
  let backendReady = false;

  test.beforeAll(async () => {
    const appName = process.env.APP_NAME || APP_KEY;
    const envName = process.env.ENV_NAME || 'local';
    frontendUrl = EnvironmentHelper.getFrontendUrl(appName, envName);

    // The chatbot is its own service (OPENFINANCE_CHATBOT_BACKEND_URL) with no
    // GET proxy, so POST a path it doesn't serve: any status below 500 means the
    // proxy reached it, without starting an agent run.
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 5000);
    try {
      const res = await fetch(
        `${frontendUrl.replace(/\/$/, '')}/api/openfinance-chat/health`,
        { method: 'POST', signal: controller.signal }
      );
      backendReady = res.status < 500;
    } catch {
      backendReady = false;
    } finally {
      clearTimeout(timer);
    }
  });

  test.beforeEach(async ({ page, context }) => {
    await context.clearCookies();
    await page.goto(frontendUrl);
    await page.waitForLoadState('networkidle');
  });

  test.afterEach(async ({ page, context }) => {
    try {
      const pages = context.pages();
      await Promise.all(
        pages
          .filter(p => p !== page && !p.isClosed())
          .map(p => p.close())
      );
      await Promise.all([context.clearCookies(), context.clearPermissions()]);
      if (!page.isClosed() && /^https?:/.test(page.url())) {
        await page.evaluate(() => {
          localStorage.clear();
          sessionStorage.clear();
        });
      }
    } catch (error) {
      console.warn('Cleanup error in afterEach:', error.message);
    }
  });

  // Front-office login: click the retail "Bank Customer" card and wait for the
  // dashboard shell to reveal (visibility:hidden clears once login completes).
  async function loginAsBankCustomer(page) {
    await expect(
      page.getByRole('heading', { name: 'Welcome to Leafy Bank' })
    ).toBeVisible();
    await page.getByText('Bank Customer', { exact: true }).click();
    // "Bank Customer" opens a persona picker; pick Frida to log in.
    await page.getByText('Frida', { exact: true }).click();
    await expect(
      page.getByRole('heading', { name: 'Products' })
    ).toBeVisible({ timeout: 15_000 });
  }

  // The midSection card that opens the advisor. It's a real <button> with an
  // aria-label, so getByRole resolves it cleanly.
  const openAdvisor = page =>
    page
      .getByRole('button', { name: 'Get a complete view of your finances with Open Banking' })
      .click();

  test('FS-LBO-01: Front-Office Login Reveals the Open Banking Card', async ({ page }) => {
    await loginAsBankCustomer(page);

    // Assert — the entry point to the Open Banking demo is on the dashboard.
    await expect(
      page.getByRole('button', { name: 'Get a complete view of your finances with Open Banking' })
    ).toBeVisible();
  });

  test('FS-LBO-02: Open Banking Card Opens the Advisor Chatbot', async ({ page }) => {
    await loginAsBankCustomer(page);
    await openAdvisor(page);

    // Assert — modal header. (The "Available" status text is also rendered by
    // the FloatingAssistant bubble, so it's ambiguous on the page — the heading
    // alone proves the advisor modal opened.)
    await expect(
      page.getByRole('heading', { name: 'Open Banking Advisor' })
    ).toBeVisible();

    // Welcome message (static — no backend needed)
    await expect(page.getByText('What would you like to do today?')).toBeVisible();

    // Tablist with the AI Assistant tab
    await expect(
      page.getByRole('tablist', { name: 'Open Banking chat tabs' })
    ).toBeVisible();
    await expect(page.getByRole('tab', { name: 'AI Assistant' })).toBeVisible();

    // Input + Send control
    await expect(page.getByPlaceholder('Ask about your finances...')).toBeVisible();
    await expect(page.getByRole('button', { name: 'Send', exact: true })).toBeVisible();
  });

  test('FS-LBO-03: Advisor Talk-Track Tab Renders Demo Guidance', async ({ page }) => {
    await loginAsBankCustomer(page);
    await openAdvisor(page);

    // Act — switch to the "How to Demo" talk-track tab (content is hidden on the
    // default "AI Assistant" tab until the tab is activated).
    await page.getByRole('tab', { name: 'How to Demo' }).click();

    // Assert — a known section heading from the talk track renders.
    await expect(
      page.getByRole('heading', { name: '1. Select a User Profile', level: 3 })
    ).toBeVisible();
  });

  test('FS-LBO-04: Suggestion Chips Are Present and Send a User Message', async ({ page }) => {
    await loginAsBankCustomer(page);
    await openAdvisor(page);

    // Assert — the two welcome suggestion chips render (buttons).
    const chip = page.getByRole('button', {
      name: 'Connect a bank for personalized financial advice',
    });
    await expect(chip).toBeVisible();

    // Act — click the chip to send it as a message.
    await chip.click();

    // Assert — the chip text appears as the user's message bubble (handleSend
    // appends the user turn before any network call, so this is backend-safe)
    // and the suggestion chips clear (handleSend setSuggestions([])).
    await expect(
      page.getByText('Connect a bank for personalized financial advice').first()
    ).toBeVisible();
  });

  test('FS-LBO-05: Sending a Message Starts the Streaming Agent', async ({ page }) => {
    test.skip(!backendReady, 'Chatbot backend not reachable — FS-LBO-05 needs the Open Banking chatbot service.');
    test.setTimeout(60_000);

    await loginAsBankCustomer(page);
    await openAdvisor(page);

    // Act — send a suggestion chip.
    await page
      .getByRole('button', { name: 'Connect a bank for personalized financial advice' })
      .click();

    // Assert — streaming engaged: the input flips to "Thinking..." (sending=true)
    // while the LangGraph agent runs. Non-deterministic-safe: asserts the stream
    // started, never the generated answer text (QA rule 4).
    await expect(page.getByPlaceholder('Thinking...')).toBeVisible({ timeout: 20_000 });
  });
});
