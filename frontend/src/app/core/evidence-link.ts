import { CODE_REPO_URL, TRACKER_BUG_URL, PORTAL_REPO_URL, RUNBOOK_URL } from './config';
import { Evidence } from './models';

/**
 * Where an evidence item's source opens, or null when there is nothing to open
 * (a search that found nothing, or a source that was not checked).
 * - code: `path/File.cs@<sha>#L987-L1013` opens the file at that commit and lines;
 *   `portal:src/app/...@<sha>#L1-L20` opens it in the Angular portal repo.
 * - runbook: `file.md#Heading` opens the runbook at that section.
 * - tracker: a bug short code such as `PS-2381` opens the bug.
 */
export function evidenceHref(e: Evidence): string | null {
  if (e.outcome !== 'found') return null;
  switch (e.kind) {
    case 'code':
      return codeHref(e.ref);
    case 'runbook':
      return runbookHref(e.ref);
    case 'tracker':
      return /^[A-Z][A-Z0-9]*-\d+$/i.test(e.ref.trim())
        ? `${TRACKER_BUG_URL}${encodeURIComponent(e.ref.trim())}/details`
        : null;
    case 'case':
      return /^case:SC-\d+$/.test(e.ref) ? `/runs/${e.ref.slice(5)}` : null;
    default:
      return null; // logs, history and attachments have no page to open
  }
}

function codeHref(ref: string): string | null {
  const portal = ref.startsWith('portal:');
  const m = /^(.+?)@([0-9a-f]{6,40})(?:#L(\d+)(?:-L(\d+))?)?$/i.exec(portal ? ref.slice(7) : ref);
  if (!m) return null;
  const [, path, sha, from, to] = m;
  const lines = from ? `#L${from}${to ? '-' + to : ''}` : '';
  const repo = portal ? PORTAL_REPO_URL : CODE_REPO_URL;
  return `${repo}/-/blob/${sha}/${path.split('/').map(encodeURIComponent).join('/')}${lines}`;
}

function runbookHref(ref: string): string | null {
  const m = /^([^#\s]+\.md)(?:#(.+))?$/i.exec(ref);
  if (!m) return null;
  const file = m[1].split('/').pop() ?? m[1];
  return `${RUNBOOK_URL}/${encodeURIComponent(file)}${m[2] ? '#' + headingAnchor(m[2]) : ''}`;
}

/** GitLab's anchor for a Markdown heading: lower case, punctuation dropped, spaces to hyphens. */
function headingAnchor(heading: string): string {
  return heading
    .trim()
    .toLowerCase()
    .replace(/[^\p{L}\p{N}_\s-]/gu, '')
    .replace(/\s+/g, '-')
    .replace(/-+/g, '-');
}

/** Short label: file name and lines for code, file and section for runbooks, the ref otherwise. */
export function evidenceLabel(e: Evidence): string {
  if (e.kind === 'code') {
    const m = /([^/]+?)@[0-9a-f]+(?:#L(\d+)(?:-L(\d+))?)?$/i.exec(e.ref);
    if (!m) return e.ref;
    const name = e.ref.startsWith('portal:') ? `${m[1]} (portal)` : m[1];
    return m[2] ? `${name} : L${m[2]}${m[3] ? '–' + m[3] : ''}` : name;
  }
  if (e.kind === 'runbook') {
    const [file, section] = e.ref.split('#', 2);
    const name = file.split('/').pop() ?? file;
    return section ? `${name} › ${section}` : name;
  }
  return e.ref;
}

export const OUTCOME_TEXT: Record<Evidence['outcome'], string> = {
  found: 'Found',
  empty: 'Searched, nothing found',
  denied: 'Not checked',
  timeout: 'Not checked (timed out)',
};

export const OUTCOME_TONE: Record<Evidence['outcome'], string> = {
  found: 'tone-green',
  empty: 'tone-grey',
  denied: 'tone-amber',
  timeout: 'tone-amber',
};
