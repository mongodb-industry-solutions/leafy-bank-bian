import { test, expect } from '@playwright/test';
import { EnvironmentHelper } from './utils/environment-helper.js';

/**
 * Leafy Bank - Core Banking (leaf-bank-bian) E2E UI tests.
 *
 * Scope (per request): the ROOT page and the front-office login. The other
 * routes (/accounts, /credit-cards, /loans, /portfolio, /bank-login) and the
 * backoffice GL pipeline monitor are intentionally out of scope here.
 *
 * The home page is a BIAN v14 core-banking demo. On a genuine fresh browser
 * load it shows a front-office login modal ("Welcome to Leafy Bank") because
 * UserContext clears the session when isFreshBrowserLoad() is true. Selecting
 * "Bank Customer" opens a persona picker; choosing Frida runs a short transition and then
 * reveals the dashboard. The dashboard's Accounts list and the float values are
 * backend-driven, so the assertions target the stable shell (Products / Recent
 * Activity / Send Money / NavBar links / Accounts card) that renders regardless
 * of whether the FastAPI backends (accounts/transactions/ledger) are up.
 *
 * Locators: the login category cards ("Bank Customer" / "Backoffice") and the
 * backoffice user cards are plain LeafyGreen <Card onClick> — a <div>, NOT a
 * button — so the retail card is selected by its exact visible title text. The
 * product card titles are LeafyGreen Subtitle (<h6>), and the section headings
 * are <h2>/<h3>; they do not substring-collide here.
 */

const APP_KEY = 'leaf-bank-bian';

test.describe('Leafy Bank (Core Banking) - E2E User Workflows', () => {
  let frontendUrl;

  test.beforeAll(() => {
    const appName = process.env.APP_NAME || APP_KEY;
    const envName = process.env.ENV_NAME || 'local';
    frontendUrl = EnvironmentHelper.getFrontendUrl(appName, envName);
  });

  test.beforeEach(async ({ page, context }) => {
    await context.clearCookies();
    // localStorage must start clean so the app's fresh-load logic shows the
    // login; the template's afterEach clears it, and a new context is isolated
    // per test, but clear explicitly to be safe (login persists selectedUser).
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
      // Only clear storage on a real http(s) document — after a failed goto the
      // page sits on a chromium error page where localStorage is inaccessible
      // and evaluate would throw a SecurityError.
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

  test('FS-LBB-01: Root Page Shows the Front-Office Login', async ({ page }) => {
    // Assert — the fresh-load login modal is on screen with both personas.
    await expect(
      page.getByRole('heading', { name: 'Welcome to Leafy Bank' })
    ).toBeVisible();
    await expect(page.getByText('Choose who you are to get started')).toBeVisible();

    // Category cards are LeafyGreen <Card onClick> (a div, no role) — assert by
    // their exact visible title text.
    await expect(page.getByText('Bank Customer', { exact: true })).toBeVisible();
    await expect(page.getByText('Backoffice', { exact: true })).toBeVisible();
  });

  test('FS-LBB-02: Front-Office Login Reveals the Dashboard', async ({ page }) => {
    // Assert — pre-login state (login modal present)
    await expect(
      page.getByRole('heading', { name: 'Welcome to Leafy Bank' })
    ).toBeVisible();

    // Act — "Bank Customer" now opens a persona picker (Frida / Loan Borrower)
    // instead of logging in directly. Both are div cards → click by text.
    await page.getByText('Bank Customer', { exact: true }).click();
    await expect(
      page.getByText('Select a bank customer to login as:')
    ).toBeVisible();
    await page.getByText('Frida', { exact: true }).click();

    // Assert — the dashboard shell reveals once the login transition finishes.
    // Data fetches resolve fast even with the backends down (coreApi resolves to
    // { data: null, error } on failure), so the overlay clears quickly.
    await expect(
      page.getByRole('heading', { name: 'Products' })
    ).toBeVisible({ timeout: 15_000 });
    await expect(
      page.getByRole('heading', { name: 'Recent Activity' })
    ).toBeVisible();

    // Accounts product card (LeafyGreen Subtitle = <h6>)
    await expect(
      page.getByRole('heading', { name: 'Accounts', level: 6 })
    ).toBeVisible();

    // Primary action + NavBar switch to the logged-in customer view
    await expect(page.getByRole('button', { name: 'Send Money' })).toBeVisible();
    await expect(page.getByRole('link', { name: 'Personal Banking' })).toBeVisible();
    await expect(
      page.getByRole('link', { name: 'Investment Accounts' })
    ).toBeVisible();
  });
});
