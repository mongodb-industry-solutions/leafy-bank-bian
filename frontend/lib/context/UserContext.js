"use client";

import React, { createContext, useContext, useState, useEffect, useCallback, useMemo } from "react";
import { coreApi, setSessionToken } from "@/lib/api/client";
import { USER_MAP, USER_LIST } from "@/lib/constants";

const PAYMENTS_ANALYST_ROLE = "Payments Analyst";

const UserContext = createContext(null);

// True once the app runtime has mounted. Lives at module scope (not on
// `window`) so it survives client-side navigation but resets on any full page
// load — a refresh, a new tab, or an in-app `window.location.href` navigation.
let runtimeMounted = false;
// Breadcrumb set immediately before an intentional in-app full-page navigation
// (e.g. jumping to a backoffice route, or switching back from one). Its presence
// on the next full load distinguishes that navigation from a genuine refresh.
const INTENTIONAL_NAV_KEY = "leafy_intentional_nav";

// --- BIAN PartyAuthentication (SD 38917) -----------------------------------
//
// Authenticating a persona now means asking the accounts service for a signed, expiring
// assessment token, instead of writing an identity into localStorage and having the
// backend trust it. `customerId` used to be a body field this app chose freely.
//
// It is still a SIMULATION of a login — selecting a persona IS the credential, and
// nothing verifies a secret. What is real: the token is server-issued, signed, expires,
// and the transactions service refuses a payment whose `customerId` disagrees with it.
//
// A back-office persona is staff, not a bank customer, so it has no `customers` document
// and authenticates as an OPERATOR. That distinction is what lets an operator initiate a
// payment FOR a customer while a customer token cannot initiate for anybody else.
const partyReferenceFor = (user) =>
  user.section === "backoffice"
    ? `OPS-${user.bankUsername || user.name}`
    : `CUST-${String(user.id).slice(-8)}`;

const callerTypeFor = (user) => (user.section === "backoffice" ? "OPERATOR" : "CUSTOMER");

async function authenticateParty(user) {
  const { data, error } = await coreApi("PartyAuthentication/Evaluate", {
    method: "POST",
    body: { partyReference: partyReferenceFor(user), callerType: callerTypeFor(user) },
  });
  if (error) {
    // Deliberately not fatal. `REQUIRE_AUTHENTICATION` is off during the rollout, so a
    // failed Evaluate degrades to the pre-token behaviour: the payment still goes through
    // and stage 2 records `customer_authenticated` as SKIP — which is the honest reading
    // of "nothing authenticated". Flipping that flag to "true" is what makes this fatal,
    // and it should not be flipped until this call is reliable.
    console.warn("PartyAuthentication/Evaluate failed:", error);
    return [null, null];
  }
  // The assessment id travels with the token: a step-up above the entitlement threshold
  // has to name the session it is strengthening.
  return [data?.accessToken ?? null, data?.partyAuthenticationId ?? null];
}

// setSessionToken takes (token, ref); authenticateParty resolves to that pair.
const applySession = ([token, ref]) => setSessionToken(token, ref);

// Bumped on every persona change (and logout). Evaluate calls race: switching A → B while
// A's request is slower would otherwise let A's token land last and authenticate B's next
// payment as A. Only the response for the latest generation is applied.
let authGeneration = 0;

function startPartySession(user) {
  const generation = ++authGeneration;
  setSessionToken(null);
  authenticateParty(user).then((session) => {
    if (generation === authGeneration) applySession(session);
  });
}

function endPartySession() {
  authGeneration++;
  setSessionToken(null);
}

export function UserProvider({ children, showPaymentsAnalyst = true }) {
  const users = useMemo(
    () =>
      showPaymentsAnalyst
        ? USER_LIST
        : USER_LIST.filter((u) => u.role !== PAYMENTS_ANALYST_ROLE),
    [showPaymentsAnalyst],
  );
  const [selectedUser, setSelectedUser] = useState(null);
  // True from the moment a login flow calls selectUser() to start prefetching data
  // until it visually finishes (modal closed / overlay dismissed). selectedUser is
  // set early (deliberately) so the destination page can start fetching in the
  // background; anything that renders a "you are logged in as X" UI (NavBar) should
  // gate on `!loginInProgress` too, or it flashes that state while the login modal
  // is still on screen.
  const [loginInProgress, setLoginInProgress] = useState(false);
  // Multi-bank: Map<consentId, { status, institution }>
  const [consents, setConsents] = useState(new Map());
  const [consentRefreshKey, setConsentRefreshKey] = useState(0);
  // Bumped to force core data (accounts/transactions) re-fetch, e.g. after a payment.
  const [dataRefreshKey, setDataRefreshKey] = useState(0);

  // Chat state — persists across navigation (e.g. bank-login redirect and back)
  const [chatMessages, setChatMessages] = useState(null); // null = fresh session, [] = cleared
  const [chatThreadId, setChatThreadId] = useState(null);

  // Hydrate from localStorage on mount (needed for bank-login tab)
  useEffect(() => {
    const stored = localStorage.getItem("selectedUser");
    if (stored) {
      try {
        const parsed = JSON.parse(stored);
        // A persisted session for a persona that is now hidden must not resume.
        if (!showPaymentsAnalyst && parsed?.role === PAYMENTS_ANALYST_ROLE) {
          localStorage.removeItem("selectedUser");
          return;
        }
        // Backfill bankUsername for sessions persisted before this field existed,
        // so openfinance calls send the DB username, not the display name.
        if (parsed && !parsed.bankUsername) {
          const details = USER_MAP[parsed.id];
          parsed.bankUsername = details?.BankUserName ?? details?.UserName ?? parsed.name;
        }
        setSelectedUser(parsed);
        // The token lives in module scope, so a full page load loses it while the persona
        // survives in localStorage. Re-issue rather than persist it: a stored token would
        // outlive its own `exp` and be indistinguishable from a live one.
        startPartySession(parsed);
      } catch {
        localStorage.removeItem("selectedUser");
      }
    }
  }, [showPaymentsAnalyst]);

  const selectUser = useCallback((user) => {
    // Clear previous session
    setConsents(new Map());
    setChatMessages(null);
    setChatThreadId(null);

    // Set new user
    setSelectedUser(user);
    localStorage.setItem("selectedUser", JSON.stringify(user));

    // Not awaited, so login and its data prefetch are not held up by it. The window
    // between selecting a persona and the token arriving is a few hundred ms; a payment
    // initiated inside it records the authentication check as SKIP rather than failing,
    // because the token is optional during the rollout.
    startPartySession(user);
  }, []);

  const clearUser = useCallback(() => {
    endPartySession();
    localStorage.removeItem("selectedUser");
    setSelectedUser(null);
    setConsents(new Map());
  }, []);

  // Record that the next full page load is an intentional in-app navigation, so
  // the destination isn't misread as a fresh browser load that ends the session.
  // Call before any `window.location.href`/`router.push` that may cross a route
  // reached via a full page load (backoffice personas navigate this way).
  const markIntentionalNavigation = useCallback(() => {
    try {
      sessionStorage.setItem(INTENTIONAL_NAV_KEY, "1");
    } catch {
      /* sessionStorage unavailable (SSR/private mode) — fall back to clearing */
    }
  }, []);

  // Decide, once per runtime, whether this mount is a genuine fresh browser load
  // (refresh / new tab) versus a continuation of an in-app session. Returns false
  // for client-side navigations (runtime already mounted) and for intentional
  // full-page navigations (breadcrumb present, consumed here).
  const isFreshBrowserLoad = useCallback(() => {
    if (runtimeMounted) return false;
    runtimeMounted = true;
    let intentional = false;
    try {
      intentional = sessionStorage.getItem(INTENTIONAL_NAV_KEY) === "1";
      sessionStorage.removeItem(INTENTIONAL_NAV_KEY);
    } catch {
      /* treat as fresh load if sessionStorage is unavailable */
    }
    return !intentional;
  }, []);

  // Update bearer token (e.g. from bank-login get-authorization)
  const updateBearerToken = useCallback((token) => {
    setSelectedUser((prev) => {
      if (!prev) return prev;
      const updated = { ...prev, bearerToken: token };
      localStorage.setItem("selectedUser", JSON.stringify(updated));
      return updated;
    });
  }, []);

  // Force accounts/transactions hooks to re-fetch (e.g. after a payment settles).
  const refreshData = useCallback(() => setDataRefreshKey((k) => k + 1), []);

  // Multi-bank: add a consent (appends, doesn't overwrite)
  const addConsent = useCallback((consentId, status, institution) => {
    setConsents((prev) => {
      const next = new Map(prev);
      next.set(consentId, { status, institution });
      return next;
    });
    setConsentRefreshKey((k) => k + 1);
  }, []);

  // Multi-bank: remove a specific consent (revocation)
  const removeConsent = useCallback((consentId) => {
    setConsents((prev) => {
      const next = new Map(prev);
      next.delete(consentId);
      return next;
    });
    setConsentRefreshKey((k) => k + 1);
  }, []);

  // Listen for consent completion broadcast from the bank-login tab.
  // useBankLogin posts { type: "consent_complete", consentId, institution, bearerToken }
  // on the "leafy-bank-consent" channel. Register the consent, store the token,
  // then prime the backend cache so the dashboard can read it once per user.
  useEffect(() => {
    const channel = new BroadcastChannel("leafy-bank-consent");

    channel.onmessage = (event) => {
      const msg = event.data;
      if (msg?.type !== "consent_complete" || !msg.consentId) return;

      if (msg.bearerToken) updateBearerToken(msg.bearerToken);
      addConsent(msg.consentId, "authorized", msg.institution);

      // Prime the cache (fetch-and-cache) so useCachedExternalData has data to read.
      const userName = selectedUser?.bankUsername;
      if (userName && msg.bearerToken) {
        coreApi(
          `openfinance/secure/customers/${userName}/fetch-and-cache`,
          {
            method: "POST",
            bearerToken: msg.bearerToken,
            params: { consent_id: msg.consentId },
          },
        ).then(() => {
          // Re-read the cache once population completes.
          setConsentRefreshKey((k) => k + 1);
        });
      }
    };

    return () => channel.close();
  }, [selectedUser?.name, addConsent, updateBearerToken]);

  // Reconcile local consents against backend status: the ConsentSweeper expires
  // consents server-side (and purges their cached data) with no push to the client,
  // so poll and drop any we track that are no longer AUTHORISED. Empties
  // authorizedConsents on expiry → "Connected to X" badges + Global Position vanish
  // on their own (both derive from authorizedConsents).
  useEffect(() => {
    if (!selectedUser?.name || !selectedUser?.bearerToken || consents.size === 0) return;

    let cancelled = false;
    const reconcile = async () => {
      // Trailing slash matches the router's `@router.get("/")` — without it
      // FastAPI 307-redirects to the slash form (extra round-trip, and some
      // proxies drop the Authorization header on the redirect hop).
      const { data, error } = await coreApi(
        `openfinance/secure/consents/`,
        { bearerToken: selectedUser.bearerToken, params: { consumer_id: selectedUser.bankUsername } },
      );
      if (cancelled || error || !data?.consents) return;

      const stillActive = new Set(
        data.consents
          .filter((c) => c.Status === "AUTHORISED")
          .map((c) => c.ConsentId),
      );
      for (const consentId of consents.keys()) {
        if (!stillActive.has(consentId)) removeConsent(consentId);
      }
    };

    reconcile(); // immediate check on mount / dependency change
    const id = setInterval(reconcile, 30000); // and every 30s
    const onFocus = () => reconcile();
    window.addEventListener("focus", onFocus);

    return () => {
      cancelled = true;
      clearInterval(id);
      window.removeEventListener("focus", onFocus);
    };
  }, [selectedUser?.name, selectedUser?.bearerToken, consents, removeConsent]);

  // Derived: all authorized consents as array
  const authorizedConsents = useMemo(
    () =>
      [...consents.entries()]
        .filter(([, c]) => c.status === "authorized")
        .map(([id, c]) => ({ consentId: id, ...c })),
    [consents]
  );

  const authorizedConsentIds = useMemo(
    () => authorizedConsents.map((c) => c.consentId),
    [authorizedConsents]
  );

  const hasActiveConsent = authorizedConsents.length > 0;

  // Backward compat bridge (deprecated — use authorizedConsents instead)
  const activeConsentId = authorizedConsents[0]?.consentId ?? null;
  const consentStatus = authorizedConsents[0]?.status ?? null;
  const sourceInstitution = authorizedConsents[0]?.institution ?? null;
  const setConsent = addConsent;

  const value = {
    users,
    selectedUser,
    selectUser,
    clearUser,
    loginInProgress,
    setLoginInProgress,
    markIntentionalNavigation,
    isFreshBrowserLoad,
    updateBearerToken,
    // Multi-bank API
    consents,
    addConsent,
    removeConsent,
    authorizedConsents,
    authorizedConsentIds,
    hasActiveConsent,
    // Backward compat (deprecated)
    activeConsentId,
    consentStatus,
    sourceInstitution,
    setConsent,
    consentRefreshKey,
    dataRefreshKey,
    refreshData,
    chatMessages,
    setChatMessages,
    chatThreadId,
    setChatThreadId,
  };

  return <UserContext.Provider value={value}>{children}</UserContext.Provider>;
}

export function useUser() {
  const ctx = useContext(UserContext);
  if (!ctx) throw new Error("useUser must be used within UserProvider");
  return ctx;
}
