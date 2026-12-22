import { Checklist, Confidence, Outcome, SupportCase } from './models';

export type Tone = 'blue' | 'amber' | 'green' | 'grey' | 'violet' | 'red';

export const OUTCOME_LABELS: Record<Outcome, string> = {
  low_confidence: 'Low confidence',
  likely_cause: 'Code bug',
  already_fixed: 'Already fixed',
  config: 'Config fix',
  not_a_bug: 'Not a bug',
  change_request: 'Change request',
};

export const STATUS_FILTERS = ['Needs info', 'Analysing', 'Awaiting approval', 'Done', 'Resolved', 'Failed'] as const;

export const CHANNEL_FILTERS: { value: string; label: string }[] = [
  { value: 'portal', label: 'Portal chatbot' },
  { value: 'service_alert', label: 'Service Alert' },
  { value: 'support_ticket', label: 'Support ticket' },
  { value: 'email', label: 'Email' },
  { value: 'phone', label: 'Phone' },
];

export function normalizeChannel(channel: string | null | undefined): string {
  return channel === 'webhook' ? 'service_alert' : (channel ?? '');
}

export function channelLabel(channel: string | null | undefined): string {
  switch (normalizeChannel(channel)) {
    case 'portal':
      return 'Portal chatbot';
    case 'service_alert':
      return 'Service Alert';
    case 'support_ticket':
      return 'Support ticket';
    case 'email':
      return 'Email';
    case 'phone':
      return 'Phone';
    default:
      return channel || 'Unknown';
  }
}

export function statusOf(c: Pick<SupportCase, 'stage' | 'diagnosis' | 'fix'> & Partial<Pick<SupportCase, 'resolved' | 'timeline'>>):
  { label: string; tone: Tone } {
  // Closed by the CSM (fixed without code, or the IssueTracker bug done and the client updated): whatever the stage,
  // a change request included, the case is finished
  if (c.resolved || c.timeline?.some((t) => t.stage === 'resolved')) return { label: 'Resolved', tone: 'green' };
  switch (c.stage) {
    case 'needs_input':
      return { label: 'Needs info', tone: 'amber' };
    case 'awaiting_confirmation':
      return { label: 'Client to confirm ticket', tone: 'amber' };
    case 'cancelled':
      return { label: 'Cancelled by client', tone: 'grey' };
    case 'intake':
    case 'triage':
    case 'investigating':
      return { label: 'Analysing', tone: 'violet' };
    case 'failed':
      return { label: 'Failed', tone: 'red' };
    case 'change_request':
      return { label: 'Change request', tone: 'grey' };
    case 'diagnosed':
      if (c.fix?.state === 'approved') return { label: 'MR opened', tone: 'blue' };
      if (c.fix?.state === 'rejected') return { label: 'Fix rejected', tone: 'grey' };
      return { label: 'Awaiting approval', tone: 'blue' };
    case 'done': {
      const o = c.diagnosis?.outcome;
      return { label: o ? `Done · ${OUTCOME_LABELS[o].toLowerCase()}` : 'Done', tone: 'grey' };
    }
  }
}

export function confidenceTone(c: Confidence | null | undefined): Tone {
  return c === 'high' ? 'green' : c === 'medium' ? 'amber' : 'grey';
}

export function cap(s: string): string {
  return s ? s[0].toUpperCase() + s.slice(1) : s;
}

export const CHECKLIST_LINES: { key: keyof Checklist; label: string }[] = [
  { key: 'stepsClear', label: 'Steps clear' },
  { key: 'codeLocation', label: 'Code location' },
  { key: 'trackerMatch', label: 'Past bug' },
  { key: 'configSupports', label: 'Config supports it' },
  { key: 'sourcesAgree', label: 'No contradictions' },
];

/** "10:58" today, "Yesterday", otherwise "3 Dec". */
export function shortTime(iso: string | undefined): string {
  if (!iso) return '–';
  const d = new Date(iso);
  if (isNaN(d.getTime())) return '–';
  const day = (x: Date) => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime();
  const diff = (day(new Date()) - day(d)) / 86400000;
  if (diff === 0) return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hour12: false });
  if (diff === 1) return 'Yesterday';
  return d.toLocaleDateString([], { day: 'numeric', month: 'short' });
}

/**
 * Small, safe Markdown renderer for the agent's reports: headings, paragraphs, bullet and numbered
 * lists, GitHub-style tables, fenced code, horizontal rules, **bold**, *italic*, `code` and http(s)
 * links. Everything is HTML-escaped first, so report text can never inject markup.
 */
export function mdToHtml(md: string | null | undefined): string {
  if (!md) return '';
  const lines = md.replace(/\r\n?/g, '\n').trim().split('\n');
  const out: string[] = [];
  let para: string[] = [];

  const flushPara = () => {
    if (para.length) out.push(`<p>${para.map(inline).join('<br>')}</p>`);
    para = [];
  };

  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    const t = line.trim();

    if (!t) {
      flushPara();
      continue;
    }

    // Fenced code block
    if (/^```/.test(t)) {
      flushPara();
      const code: string[] = [];
      for (i++; i < lines.length && !/^```/.test(lines[i].trim()); i++) code.push(lines[i]);
      out.push(`<pre class="md-code"><code>${esc(code.join('\n'))}</code></pre>`);
      continue;
    }

    // Heading: # .. ####  (shown one level smaller than h1, the page already has its title)
    const h = /^(#{1,6})\s+(.*?)\s*#*$/.exec(t);
    if (h) {
      flushPara();
      const level = Math.min(h[1].length + 2, 6);
      out.push(`<h${level} class="md-h">${inline(h[2])}</h${level}>`);
      continue;
    }

    // Horizontal rule
    if (/^(-{3,}|\*{3,}|_{3,})$/.test(t)) {
      flushPara();
      out.push('<hr>');
      continue;
    }

    // Table: header row, then a |---|---| separator row
    if (t.startsWith('|') && i + 1 < lines.length && isTableSeparator(lines[i + 1])) {
      flushPara();
      const head = splitRow(t);
      const rows: string[][] = [];
      for (i += 2; i < lines.length && lines[i].trim().startsWith('|'); i++) rows.push(splitRow(lines[i].trim()));
      i--;
      out.push(
        '<div class="md-table"><table><thead><tr>' +
          head.map((c) => `<th scope="col">${inline(c)}</th>`).join('') +
          '</tr></thead><tbody>' +
          rows.map((r) => '<tr>' + head.map((_, k) => `<td>${inline(r[k] ?? '')}</td>`).join('') + '</tr>').join('') +
          '</tbody></table></div>',
      );
      continue;
    }

    // Lists (a run of "- x" / "* x" or "1. x" lines)
    const bullet = /^[-*+]\s+/;
    const numbered = /^\d+[.)]\s+/;
    if (bullet.test(t) || numbered.test(t)) {
      flushPara();
      const ordered = numbered.test(t);
      const re = ordered ? numbered : bullet;
      const items: string[] = [];
      for (; i < lines.length && re.test(lines[i].trim()); i++) items.push(lines[i].trim().replace(re, ''));
      i--;
      const tag = ordered ? 'ol' : 'ul';
      out.push(`<${tag}>${items.map((it) => `<li>${inline(it)}</li>`).join('')}</${tag}>`);
      continue;
    }

    para.push(t);
  }
  flushPara();
  return out.join('');
}

function esc(s: string): string {
  return s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}

function inline(s: string): string {
  const codes: string[] = [];
  let html = esc(s).replace(/`([^`]+)`/g, (_, c: string) => `\u0000${codes.push(c) - 1}\u0000`);
  html = html
    .replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>')
    .replace(/(^|[^*\w])\*(?!\s)([^*]+?)\*(?!\w)/g, '$1<em>$2</em>')
    .replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>');
  return html.replace(/\u0000(\d+)\u0000/g, (_, n: string) => `<code>${codes[Number(n)]}</code>`);
}

function isTableSeparator(line: string): boolean {
  return /^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$/.test(line);
}

function splitRow(row: string): string[] {
  return row
    .replace(/^\|/, '')
    .replace(/\|$/, '')
    .split(/(?<!\\)\|/)
    .map((c) => c.trim().replace(/\\\|/g, '|'));
}

/** Convert Markdown into WhatsApp-friendly plain text (*bold*, _italic_, bullet dots). */
export function toWhatsAppText(md: string | null | undefined): string {
  if (!md) return '';
  const B = '\u0001';
  const lines = md
    .replace(/\r\n?/g, '\n')
    .trim()
    .split('\n')
    .map((raw) => {
      const t = raw.trim();
      if (/^(-{3,}|\*{3,}|_{3,})$/.test(t)) return '---';
      const h = /^(#{1,6})\s+(.*?)\s*#*$/.exec(t);
      if (h) return `${B}${h[2]}${B}`;
      if (/^[-*+]\s+/.test(t)) return '• ' + t.replace(/^[-*+]\s+/, '');
      return raw.trimEnd();
    });

  return lines
    .join('\n')
    .replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '$1')
    .replace(/`([^`]+)`/g, '$1')
    .replace(/\*\*(.+?)\*\*/g, `${B}$1${B}`)
    .replace(/__(.+?)__/g, `${B}$1${B}`)
    .replace(/(^|[^*\w])\*(?!\s)([^*]+?)\*(?!\w)/g, '$1_$2_')
    .replaceAll(B, '*')
    .replace(/\n{3,}/g, '\n\n')
    .trim();
}
