/** Agent service from CONTEXT.md. Set USE_MOCKS to true to use the made-up sample runs instead. */
export const API_BASE = apiBase();

/** The agent service address: http://localhost:8000, or a local one chosen once with ?api=http://localhost:8021
 *  (kept in this browser). Only addresses on this machine are accepted. */
function apiBase(): string {
  const fallback = 'http://localhost:8000';
  try {
    const asked = new URLSearchParams(window.location.search).get('api');
    const local = /^https?:\/\/(localhost|127\.0\.0\.1)(:\d+)?$/;
    if (asked && local.test(asked)) {
      localStorage.setItem('apiBase', asked);
      return asked;
    }
    const saved = localStorage.getItem('apiBase');
    return saved && local.test(saved) ? saved : fallback;
  } catch {
    return fallback;
  }
}
export const USE_MOCKS = false;
/** AUTH_MODE=demo: the service picks the role from this header. Demo only. */
export const DEMO_ROLE: 'csm' | 'client' = 'csm';
export const POLL_MS = 3000;

/** Organisation labels for the sample organisations. */
export const ORG_NAMES: Record<number, string> = {
  9001: 'Northwind Energy',
  9002: 'Harbor Logistics',
  9003: 'Bluepeak Mining',
  9004: 'Crestline Chemicals',
  9005: 'Lumen Works',
};

/** Read-only Platform source the agent cites (AGENTS.md). */
export const CODE_REPO_URL = 'https://gitlab.example.com/acme/app';
/** The Angular portal source (client screens); its evidence refs start with `portal:`. */
export const PORTAL_REPO_URL = 'https://gitlab.example.com/acme/app';

/** Runbooks the agent reads (service RUNBOOK_DIR, default docs/runbooks in this repo). */
export const RUNBOOK_URL = 'https://gitlab.example.com/acme/app';

/** A IssueTracker bug by its short code (the portal's Bug route takes the short code). */
export const TRACKER_BUG_URL = 'https://tracker.example.com/dashboard.html#/bugs/';
