import { DatePipe } from '@angular/common';
import { CaseSounds } from '../core/case-sounds';
import { Component, ElementRef, OnDestroy, computed, effect, inject, input, signal, untracked, viewChild } from '@angular/core';
import { RouterLink } from '@angular/router';
import { DiffViewComponent } from '../diff-view/diff-view.component';
import { CsmPanelComponent } from '../csm-panel/csm-panel.component';
import { NoCodeChecksComponent } from '../no-code-checks/no-code-checks.component';
import { CrConfirmComponent } from '../cr-confirm/cr-confirm.component';
import { Subscription, exhaustMap, takeWhile, timer } from 'rxjs';
import { POLL_MS } from '../core/config';
import { downloadMarkdown } from '../core/download';
import { OUTCOME_TEXT, OUTCOME_TONE, evidenceHref, evidenceLabel } from '../core/evidence-link';
import { CHECKLIST_LINES, OUTCOME_LABELS, Tone, cap, channelLabel, confidenceTone, mdToHtml, shortTime, statusOf, toWhatsAppText } from '../core/labels';
import { BlastRadius, BugFollow, CaseMessage, Checklist, Evidence, NoCodeChecks, IssueTrackerBugPreview, Question, Stage, SupportCase, TimelineItem } from '../core/models';
import { CaseResolutionComponent } from '../resolution/case-resolution.component';
import { ResolutionService } from '../resolution/resolution.service';
import { friendlyOrganisationText, organisationLabel } from '../core/organisation-label';
import { RunsService } from '../core/runs.service';
import { planChangeRequest } from './change-request-plan';

type PhaseState = 'done' | 'current' | 'waiting' | 'failed' | 'upcoming' | 'skipped';
interface JourneyPhase { key: string; title: string; doing: string; state: PhaseState; note: string; at: string }
interface SourceCheck { name: string; found: number; searched: boolean; blocked: string | null }
type DevTab = 'map' | 'diagnosis';
interface MapNode { key: string; title: string; state: PhaseState; steps: TimelineItem[]; from: string; to: string; took: string }

const PHASES = [
  { key: 'received', title: 'Received', doing: 'Reading the report' },
  { key: 'triage', title: 'Triage', doing: 'Sorting the issue' },
  { key: 'clarify', title: 'Questions', doing: 'Asking the client' },
  { key: 'ticket', title: 'Ticket', doing: 'Drafting the ticket' },
  { key: 'investigate', title: 'Investigate', doing: 'Searching sources' },
  { key: 'diagnose', title: 'Diagnose', doing: 'Working out the cause' },
  { key: 'report', title: 'Report', doing: 'Writing the report' },
] as const;

/** Where the case's current stage sits in PHASES. */
const STAGE_PHASE: Partial<Record<Stage, number>> = {
  intake: 0, triage: 1, needs_input: 2, awaiting_confirmation: 3, cancelled: 3,
  investigating: 4, diagnosed: 6, done: 6, change_request: 6,
};

/** Which phase a progress step belongs to (null: not part of the journey row). */
function phaseOf(t: TimelineItem): number | null {
  switch (t.stage) {
    case 'intake': return 0;
    case 'triage': return 1;
    case 'needs_input': case 'questions_emailed': return 2;
    case 'awaiting_confirmation': case 'ticket': case 'cancelled': return 3;
    case 'investigating': return /answered/i.test(t.detail) ? 2 : 4;
    case 'diagnosed': case 'change_request': return 5;
    case 'done': case 'update_sent': case 'note_emailed': case 'fix': case 'tracker_bug': case 'autopilot': return 6;
    default: return null;
  }
}

/** Same names the service uses for its "not able to fetch" notes. */
function sourceName(e: Evidence): string {
  const kind = e.kind as string;
  if (kind === 'log') return e.ref.startsWith('logstore:') ? 'LogStore logs' : 'Local logs';
  if (kind === 'code') return e.ref.startsWith('api:') ? 'API endpoints' : 'Platform code';
  return ({ tracker: 'IssueTracker', runbook: 'Runbooks', case: 'Earlier cases', history: 'Git history', attachment: 'Client attachments', config: 'Platform setup' } as Record<string, string>)[kind] ?? kind;
}
const rank = (s: SourceCheck) => (s.found ? 0 : s.searched ? 1 : 2);

/** How long a phase took, as "45s" or "3m". Empty when unknown or under a second. */
function span(from?: string, to?: string): string {
  if (!from || !to) return '';
  const ms = new Date(to).getTime() - new Date(from).getTime();
  if (!(ms >= 1000)) return '';
  const s = Math.round(ms / 1000);
  return s < 60 ? `${s}s` : s < 3600 ? `${Math.round(s / 60)}m` : `${Math.round(s / 360) / 10}h`;
}

const SETTLED: Stage[] =['needs_input', 'awaiting_confirmation', 'done', 'failed', 'change_request', 'cancelled'];

@Component({
  selector: 'app-run-detail',
  imports: [DatePipe, RouterLink, DiffViewComponent, CsmPanelComponent, NoCodeChecksComponent, CrConfirmComponent, CaseResolutionComponent],
  templateUrl: './run-detail.component.html',
  host: { '(document:keydown.escape)': 'onEscape()' },
})
export class RunDetailComponent implements OnDestroy {
  /** Route param :id (component input binding). */
  readonly id = input.required<string>();

  private readonly svc = inject(RunsService);
  protected readonly resolutionRequest = inject(ResolutionService).request;
  private readonly liveRun = computed(() => this.svc.byId(this.id()));
  protected readonly selectedVersion = signal<number | null>(null);
  protected readonly historicalRun = signal<SupportCase | null>(null);
  protected readonly run = computed(() => this.historicalRun() ?? this.liveRun());
  protected readonly changePlan = computed(() => planChangeRequest(this.run()));
  protected readonly showReproduction = computed(() => {
    const run = this.run();
    return !this.historicalRun() && run?.issue?.issueType === 'bug'
      && run.stage !== 'change_request' && run.stage !== 'cancelled'
      && run.diagnosis?.outcome !== 'config' && run.diagnosis?.outcome !== 'not_a_bug'
      && run.diagnosis?.outcome !== 'change_request';
  });
  protected readonly loadFailed = signal(false);
  protected readonly answers = signal<Partial<Record<string, string>>>({});
  protected readonly sending = signal(false);
  protected readonly reanalysing = signal(false);
  protected readonly copied = signal<'questions' | 'reply' | 'reply_wa' | 'report_wa' | 'criteria' | null>(null);
  protected readonly panel = signal<'report' | 'reply' | null>(null);
  protected readonly reply = signal('');
  /** Developer view: a side drawer with the live map of agent steps and the full diagnosis. */
  protected readonly devView = signal<DevTab | null>(null);
  private readonly devDrawer = viewChild<ElementRef<HTMLElement>>('devDrawer');
  /** The control that opened the developer view, so focus goes back to it on close. */
  private devOpener: HTMLElement | null = null;
  /** Chat summary popup: what the client and the support bot said to each other. */
  protected readonly chatOpen = signal(false);
  /** Also show copilot analysis and CSM internal notes in the transcript. */
  protected readonly chatInternal = signal(false);
  private readonly chatDialog = viewChild<ElementRef<HTMLElement>>('chatDialog');
  private chatOpener: HTMLElement | null = null;
  protected readonly simpler = signal<string | null>(null);
  /** Which report the report panel shows: what the client gets, or the internal one. */
  protected readonly reportTab = signal<'client' | 'internal'>('client');
  private sub?: Subscription;
  /** Set when the CSM starts the fix loop, so the page keeps polling until its result shows. */
  protected readonly fixRequestedAt = signal<string | null>(null);
  protected readonly busy = signal<'fix' | 'reproduce' | 'questions' | 'update' | 'decide' | 'draft' | 'download' | 'bug' | 'follow' | null>(null);
  /** The IssueTracker bug the agent prepared for a diagnosed code bug (loaded once the case is done). */
  protected readonly tracker = signal<IssueTrackerBugPreview | null>(null);
  protected readonly bugAssignee = signal<number | null>(null);
  /** The code bug's IssueTracker bug, followed until it is Fixed or Closed (bug_follow.py). */
  protected readonly bugFollow = signal<BugFollow | null>(null);
  protected readonly bugUpdate = signal('');
  protected readonly linkCode = signal('');
  /** A code bug that can be raised in IssueTracker must be raised before the draft MR is approved
   * (the MR then names the bug). The server refuses the approval too. */
  protected readonly bugFirst = computed(() => {
    const p = this.tracker();
    return !!p && p.eligible && p.enabled && !p.created;
  });
  private trackerFor: string | null = null;
  protected readonly notice = signal<string | null>(null);
  /** "More details": the background panels (other organisations, blast radius, autopilot, other clients). */
  protected readonly showMore = signal(false);

  /** Earlier cases that look the same (any organisation). Internal only. */
  protected readonly relatedEvidence = computed(() =>
    (this.run()?.evidence ?? []).filter((e) => e.kind === 'case' && e.outcome === 'found'),
  );
  /** Other organisations with the same risky setup (blast radius). Loaded once the case is done. */
  protected readonly blast = signal<BlastRadius | null>(null);

  /** Questions not yet sent to the client (chat or email). */
  protected readonly unsentQuestions = computed(() =>
    (this.run()?.questions ?? []).filter((q) => q.answer === null && !q.sentToClient),
  );
  /** Where "Send to client" goes: email when the case has an address, else the portal chat. */
  protected readonly sendTarget = computed(() => {
    const r = this.run();
    if (!r) return null;
    if (r.replyTo) return 'email';
    return 'chat';
  });
  /** The agent's latest drafted client reply (internal copilot message). */
  protected readonly agentDraft = computed(() => {
    const drafts = (this.run()?.messages ?? []).filter((m) => m.author === 'copilot');
    return drafts.length ? drafts[drafts.length - 1].text : '';
  });
  protected readonly updateSent = computed(() =>
    (this.run()?.timeline ?? []).some((t) => t.stage === 'update_sent' || /Client update sent/.test(t.detail)),
  );
  protected readonly canProposeFix = computed(() => {
    const r = this.run();
    return !!r && r.stage === 'done' && r.diagnosis?.outcome === 'likely_cause' && !r.fix && !this.fixRunning();
  });
  protected readonly fixRunning = computed(() => {
    const r = this.run();
    return !!r && this.fixPending(r);
  });
  protected readonly autopilotSteps = computed(() => (this.run()?.timeline ?? []).filter((t) => t.stage === 'autopilot'));

  protected readonly status = computed(() => {
    const r = this.run();
    return r ? statusOf(r) : null;
  });

  /** Checks after a no-code fix and what came of them (fixed, with a developer, fixed by the developer). */
  protected readonly outcome = signal<NoCodeChecks | null>(null);
  private outcomeKey = '';

  /** The banner once the CSM is verifying a no-code fix or it has an outcome; null otherwise. */
  private readonly outcomeLine = computed<{ tone: Tone; title: string; text: string } | null>(() => {
    const o = this.outcome();
    if (!o?.eligible) return this.codeBugLine();
    const r = o.resolution;
    const passed = o.checks.filter((c) => c.status === 'passed').length;
    if (r?.closed) {
      return { tone: 'green', title: 'Resolved', text: `Fixed by the developer${r.bug ? ` (${r.bug.code} ${r.bug.status})` : ''} and the client was updated.` };
    }
    if (r?.kind === 'fixed') {
      return { tone: 'green', title: 'Resolved', text: `Fixed with no code change: ${passed} of ${o.checks.length} checks passed, client updated.` };
    }
    if (r?.kind === 'escalated') {
      const b = r.bug;
      if (b?.group === 'done') return { tone: 'amber', title: 'Developer fix ready', text: `${b.code} is ${b.status}. Update the client from "Verify the fix".` };
      if (b?.group === 'not_a_bug') return { tone: 'amber', title: 'Developer says not a bug', text: `${b.code} was marked Not a Bug. Read their comments before answering the client.` };
      return { tone: 'blue', title: 'With a developer', text: `${b ? `${b.code} · ${b.status || 'status not read yet'}` : 'IssueTracker bug raised'}${b?.assignee ? ` · ${b.assignee}` : ''}.` };
    }
    if (o.checks.some((c) => c.status !== 'pending')) {
      return { tone: 'blue', title: 'Verifying the fix', text: `${passed} of ${o.checks.length} checks passed${o.anyFailed ? ' · one failed' : ''}.` };
    }
    return null;
  });

  /** This version's steps only, so a re-analysis starts the journey again. */
  private readonly currentSteps = computed(() => {
    const r = this.run();
    if (!r) return [];
    return r.timeline.filter((t) => !t.version || t.version === r.version);
  });

  /** The case as a short row of phases: what is done, what runs now, what is still to come. */
  protected readonly journey = computed<JourneyPhase[]>(() => {
    const r = this.run();
    if (!r) return [];
    const steps = this.currentSteps();
    const byPhase = PHASES.map(() => [] as TimelineItem[]);
    for (const t of steps) {
      const i = phaseOf(t);
      if (i !== null) byPhase[i].push(t);
    }
    let at = STAGE_PHASE[r.stage] ?? 0;
    if (r.stage === 'failed') {
      const before = [...steps].reverse().find((t) => t.stage !== 'failed' && phaseOf(t) !== null);
      at = before ? (phaseOf(before) ?? 0) : 0;
    }
    const phases: JourneyPhase[] = PHASES.map((p, i) => {
      const items = byPhase[i];
      const last = items[items.length - 1];
      let state: PhaseState;
      if (i < at) state = items.length ? 'done' : 'skipped';
      else if (i > at) state = 'upcoming';
      else if (r.stage === 'failed' || r.stage === 'cancelled') state = 'failed';
      else if (r.stage === 'done' || r.stage === 'change_request') state = 'done';
      else if (r.stage === 'needs_input' || r.stage === 'awaiting_confirmation' || r.stage === 'diagnosed') state = 'waiting';
      else state = 'current';
      return { ...p, state, note: this.phaseNote(r, i, state, items), at: last ? shortTime(last.at) : '' };
    });
    // Once the client was updated after a no-code fix, the report step says so (a re-analysis drafts a reply again).
    const res = this.outcome()?.resolution;
    if (res && (res.kind === 'fixed' || res.closed)) {
      const report = phases.find((p) => p.key === 'report');
      if (report) report.note = 'Client updated';
    }
    return [...phases, ...this.resolvePhase()];
  });

  /** A last step after a no-code fix: verify, then fixed or with a developer. Empty for other cases. */
  /** Banner for a code bug followed in IssueTracker. */
  private codeBugLine(): { tone: Tone; title: string; text: string } | null {
    const f = this.bugFollow();
    if (!f) return null;
    const b = f.bug;
    if (f.closed) return { tone: 'green', title: 'Resolved', text: `Fixed by the developer (${b.code} ${b.status}) and the client was updated.` };
    if (b.group === 'done') return { tone: 'amber', title: 'Developer fix ready', text: `${b.code} is ${b.status}. Update the client from the IssueTracker bug card.` };
    if (b.group === 'not_a_bug') return { tone: 'amber', title: 'Developer says not a bug', text: `${b.code} was marked Not a Bug. Read their comments before answering the client.` };
    return { tone: 'blue', title: 'With a developer', text: `${b.code} · ${b.status || 'status not read yet'}${b.assignee ? ` · ${b.assignee}` : ''}.` };
  }

  private codeBugPhase(): JourneyPhase[] {
    const f = this.bugFollow();
    if (!f) return [];
    const base = { key: 'resolve', title: 'Resolve', doing: 'With a developer' };
    if (f.closed) return [{ ...base, state: 'done', note: `Fixed by developer · ${f.bug.code}`, at: shortTime(f.closed.at) }];
    if (f.bug.group === 'done') return [{ ...base, state: 'current', note: `${f.bug.code} ${f.bug.status}: update the client`, at: '' }];
    return [{ ...base, state: 'waiting', note: `${f.bug.code} · ${f.bug.status || 'with developer'}`, at: '' }];
  }

  private resolvePhase(): JourneyPhase[] {
    const o = this.outcome();
    if (!o?.eligible) return this.codeBugPhase();
    const r = o.resolution;
    const passed = o.checks.filter((c) => c.status === 'passed').length;
    const base = { key: 'resolve', title: 'Resolve', doing: 'Verifying the fix' };
    if (r?.closed) return [{ ...base, state: 'done', note: `Fixed by developer${r.bug ? ` · ${r.bug.code}` : ''}`, at: shortTime(r.closed.at) }];
    if (r?.kind === 'fixed') return [{ ...base, state: 'done', note: 'Fixed, client updated', at: shortTime(r.at) }];
    if (r?.kind === 'escalated') {
      const b = r.bug;
      return [{ ...base, state: 'waiting', note: b ? `${b.code} · ${b.status || 'with developer'}` : 'With a developer', at: shortTime(r.at) }];
    }
    const started = o.checks.some((c) => c.status !== 'pending');
    return [{ ...base, state: started ? 'current' : 'upcoming', note: started ? `${passed} of ${o.checks.length} checks passed` : 'Checks to run', at: '' }];
  }

  /** The live map: every step the agent logged (all versions), grouped under its phase. */
  protected readonly liveMap = computed<MapNode[]>(() => {
    const r = this.run();
    if (!r) return [];
    const phases = this.journey();
    const byPhase = PHASES.map(() => [] as TimelineItem[]);
    const other: TimelineItem[] = [];
    for (const t of r.timeline) {
      const i = phaseOf(t);
      (i === null ? other : byPhase[i]).push(t);
    }
    const node = (key: string, title: string, state: PhaseState, steps: TimelineItem[]): MapNode => {
      const first = steps[0]?.at, last = steps[steps.length - 1]?.at;
      return { key, title, state, steps, from: shortTime(first), to: shortTime(last), took: span(first, last) };
    };
    const out = phases.map((p, i) => node(p.key, p.title, p.state, byPhase[i]));
    if (other.length) out.push(node('other', 'Other steps', 'done', other));
    return out;
  });
  /** The client and bot conversation, summed up for the chat summary popup. */
  protected readonly chat = computed(() => {
    const r = this.run();
    if (!r) return null;
    const all = r.messages ?? [];
    const shared = all.filter((m) => m.visibility === 'client');
    const fromClient = shared.filter((m) => m.author === 'client');
    const fromBot = shared.filter((m) => m.author === 'client_bot');
    const fromCsm = shared.filter((m) => m.author === 'csm');
    // What the bot asked: the questions sent to the client, with what the client answered.
    const asked = r.questions
      .filter((q) => q.sentToClient || q.answer !== null)
      .map((q) => ({ round: q.round, text: q.clientText || q.text, answer: q.answer }));
    return {
      reported: r.intake.text,
      clientLater: fromClient.slice(1),
      asked,
      answered: asked.filter((q) => q.answer !== null).length,
      lastBot: fromBot.at(-1) ?? null,
      counts: { client: fromClient.length, bot: fromBot.length, csm: fromCsm.length, internal: all.length - shared.length },
      from: all[0]?.at ?? r.intake.createdAt,
      to: all.at(-1)?.at ?? r.intake.createdAt,
      transcript: this.chatInternal() ? all : shared,
    };
  });

  protected readonly liveStepCount = computed(() => (this.run()?.timeline ?? []).filter((t) => t.status === 'active' || t.status === 'running').length);

  /** One sentence: what the agent is doing now, or what it is waiting for and from whom. */
  protected readonly nowLine = computed<{ tone: Tone; title: string; text: string } | null>(() => {
    const r = this.run();
    if (!r) return null;
    const after = this.outcomeLine();
    if (after && (r.stage === 'change_request' || r.stage === 'done')) return after;
    const d = r.diagnosis;
    switch (r.stage) {
      case 'intake':
        return { tone: 'violet', title: 'Working', text: 'Reading the report and attachments.' };
      case 'triage':
        return { tone: 'violet', title: 'Working', text: 'Sorting the issue: type, module and what is missing.' };
      case 'investigating':
        return { tone: 'violet', title: 'Working', text: 'Searching code, runbooks, IssueTracker, logs and earlier cases.' };
      case 'needs_input': {
        const n = this.openQuestions().length;
        const sent = r.questions.some((q) => q.answer === null && q.sentToClient);
        return {
          tone: 'amber', title: 'Waiting for the client',
          text: `${n} question${n === 1 ? '' : 's'} to answer${sent ? ' · already sent to the client' : ' · not sent yet'}.`,
        };
      }
      case 'awaiting_confirmation':
        return { tone: 'amber', title: 'Waiting for the client', text: 'A ticket is drafted. The client needs to confirm it.' };
      case 'diagnosed':
        return { tone: 'blue', title: 'Waiting for a developer', text: 'A fix is proposed and needs approval.' };
      case 'change_request':
        return { tone: 'blue', title: 'Change request', text: 'Not a bug. Confirm the acceptance criteria with the client.' };
      case 'cancelled':
        return { tone: 'grey', title: 'Stopped', text: 'The client chose not to create a ticket.' };
      case 'failed':
        return { tone: 'red', title: 'Stopped with an error', text: r.error ?? 'The analysis did not finish. Try Re-analyse.' };
      case 'done':
        return {
          tone: d?.confidence === 'high' ? 'green' : d?.confidence === 'medium' ? 'amber' : 'grey',
          title: d ? `${OUTCOME_LABELS[d.outcome]}${d.outcome === 'low_confidence' ? '' : ' · ' + cap(d.confidence) + ' confidence'}` : 'Done',
          text: d?.nextAction?.action ? `Next: ${d.nextAction.action} (${d.nextAction.owner})` : 'The report is ready.',
        };
    }
  });

  /** Each source the investigation tried, and whether it was searched or could not be reached. */
  protected readonly sources = computed<SourceCheck[]>(() => {
    const out = new Map<string, SourceCheck>();
    for (const e of this.run()?.evidence ?? []) {
      const name = sourceName(e);
      const s = out.get(name) ?? { name, found: 0, searched: false, blocked: null };
      if (e.outcome === 'found') s.found++;
      else if (e.outcome === 'empty') s.searched = true;
      else s.blocked ??= (e.claim || e.outcome).replace(/^[^:]*:\s*/, '').replace(/[.\s]+$/, '');
      out.set(name, s);
    }
    // A source with any result counts as checked even if one query was blocked.
    return [...out.values()].sort((a, b) => rank(a) - rank(b));
  });

  /** Evidence grouped by source: what was found, searched with no match, or could not be reached.
   *  Repeated "not checked" notes for one source show once. */
  protected readonly sourceGroups = computed(() => {
    const groups = new Map<string, { name: string; status: 'found' | 'empty' | 'blocked'; found: Evidence[]; notes: string[]; firstId: string }>();
    for (const e of this.run()?.evidence ?? []) {
      const name = sourceName(e);
      const g = groups.get(name) ?? { name, status: 'blocked' as const, found: [], notes: [], firstId: e.id };
      if (e.outcome === 'found') g.found.push(e);
      else if (e.claim && !g.notes.includes(e.claim)) g.notes.push(e.claim);
      if (e.outcome === 'found') g.status = 'found';
      else if (e.outcome === 'empty' && g.status === 'blocked') g.status = 'empty';
      groups.set(name, g);
    }
    const order = { found: 0, empty: 1, blocked: 2 };
    return [...groups.values()].sort((a, b) => order[a.status] - order[b.status]);
  });

  protected readonly blockedSources = computed(() => this.sources().filter((s) => !s.found && !s.searched));

  private phaseNote(r: SupportCase, i: number, state: PhaseState, items: TimelineItem[]): string {
    const key = PHASES[i].key;
    if (state === 'upcoming') return '';
    if (state === 'skipped') return key === 'clarify' ? 'No questions needed' : key === 'ticket' ? 'Not needed' : 'Skipped';
    if (key === 'diagnose' && r.diagnosis) {
      const d = r.diagnosis;
      return d.outcome === 'low_confidence' ? 'Low confidence' : `${OUTCOME_LABELS[d.outcome]} · ${cap(d.confidence)}`;
    }
    if (key === 'investigate') {
      const found = (r.evidence ?? []).filter((e) => e.outcome === 'found').length;
      const blocked = this.blockedSources().length;
      if (r.evidence?.length) return `${found} found${blocked ? ` · ${blocked} source${blocked === 1 ? '' : 's'} not reached` : ''}`;
    }
    if (key === 'clarify') {
      const asked = r.questions.length;
      const answered = r.questions.filter((q) => q.answer !== null).length;
      if (asked) return state === 'waiting' ? `${answered}/${asked} answered` : `${asked} answered · ${this.round()} round${this.round() === 1 ? '' : 's'}`;
    }
    if (key === 'ticket' && r.ticketId) return r.ticketId;
    if (key === 'report') {
      if (state === 'waiting') return 'Fix awaiting approval';
      if (this.updateSent()) return 'Update sent to client';
      if (r.stage === 'done') return 'Report ready';
    }
    if (state === 'current') return PHASES[i].doing;
    const last = items[items.length - 1];
    return last ? last.detail : '';
  }
  protected readonly orgName = computed(() => {
    const r = this.run();
    return r ? this.svc.orgName(r) : '';
  });
  protected readonly latestVersion = computed(() => this.liveRun()?.version ?? this.run()?.version ?? 1);
  protected readonly isHistorical = computed(() => {
    const sel = this.selectedVersion();
    return sel !== null && sel < this.latestVersion();
  });
  protected readonly canReanalyse = computed(() => {
    const r = this.run();
    return !!r && !this.isHistorical() && SETTLED.includes(r.stage);
  });
  protected readonly versions = computed(() => {
    const v = this.latestVersion();
    return Array.from({ length: v }, (_, i) => v - i);
  });
  protected readonly openQuestions = computed(() => this.run()?.questions.filter((q) => q.answer === null) ?? []);
  protected readonly canAnswer = computed(
    () => !this.isHistorical() && this.run()?.stage === 'needs_input' && this.openQuestions().length > 0,
  );
  protected readonly allAnswered = computed(() => this.openQuestions().every((q) => (this.answers()[q.id] ?? '').trim()));
  protected readonly round = computed(() => Math.max(1, ...(this.run()?.questions.map((q) => q.round) ?? [1])));
  protected readonly summary = computed(() => {
    const d = this.run()?.diagnosis;
    // Low confidence: say what is not known instead of showing a lead as if it were the assessment.
    return d ? (d.rootCause ?? d.notDetermined ?? d.hypotheses[0]?.statement ?? '') : '';
  });
  /** The summary without its "Searched: … Could not check: …" tail: the source chips show that. */
  protected readonly shortSummary = computed(() => this.summary().replace(/\s*Searched:[\s\S]*$/, '').trim() || this.summary());
  /** Only evidence cited by the leading hypothesis and actually found supports it. */
  protected readonly supportingEvidence = computed(() => {
    const r = this.run();
    const ids = new Set(r?.diagnosis?.hypotheses[0]?.evidenceIds ?? []);
    return (r?.evidence ?? []).filter((e) => ids.has(e.id) && e.outcome === 'found');
  });
  /** Empty is a completed search with no match; denied and timeout are unchecked sources. */
  protected readonly unresolvedEvidence = computed(() =>
    (this.run()?.evidence ?? []).filter((e) => e.outcome !== 'found'),
  );
  /** Evidence by id, so each hypothesis can open the sources it cites. */
  protected readonly evidenceById = computed(() =>
    Object.fromEntries((this.run()?.evidence ?? []).map((e) => [e.id, e] as const)) as Partial<Record<string, Evidence>>,
  );
  protected readonly highlighted = signal<string | null>(null);
  protected readonly internalHtml = computed(() => mdToHtml(this.run()?.report?.internalMd));
  protected readonly clientHtml = computed(() => mdToHtml(this.simpler() ?? this.run()?.report?.clientMd));

  protected readonly checklist = CHECKLIST_LINES;
  protected readonly outcomeLabels = OUTCOME_LABELS;
  protected readonly outcomeText = OUTCOME_TEXT;
  protected readonly outcomeTone = OUTCOME_TONE;
  protected readonly cap = cap;
  protected readonly channelLabel = channelLabel;
  protected readonly confidenceTone = confidenceTone;
  protected readonly shortTime = shortTime;
  // A local SHA may not exist in the hackathon fork. Open the captured source lines instead.
  protected readonly evidenceHref = (e: Evidence) => e.kind === 'code' ? null : evidenceHref(e);
  protected readonly evidenceLabel = evidenceLabel;

  private readonly sounds = inject(CaseSounds);

  constructor() {
    effect(() => {
      const current = this.run();
      if (current) untracked(() => this.sounds.observe(current));
    });
    // Checks after a no-code fix: load them for the banner and step line when the case could have them.
    effect(() => {
      const r = this.run();
      const could = !!r && (r.stage === 'change_request' || r.diagnosis?.outcome === 'config');
      const key = could ? `${r!.caseId}|${r!.version}|${r!.timeline.length}` : '';
      if (key === this.outcomeKey) return;
      this.outcomeKey = key;
      untracked(() => {
        if (!could) { this.outcome.set(null); return; }
        this.svc.checks(r!.caseId).subscribe((o) => this.outcome.set(o));
      });
    });
    effect(() => {
      const id = this.id();
      untracked(() => {
        this.panel.set(null);
        this.devView.set(null);
        this.chatOpen.set(false);
        this.chatInternal.set(false);
        this.reply.set('');
        this.answers.set({});
        this.notice.set(null);
        this.showMore.set(false);
        this.fixRequestedAt.set(null);
        this.simpler.set(null);
        this.reportTab.set('client');
        this.selectedVersion.set(null);
        this.historicalRun.set(null);
        this.blast.set(null);
        this.blastFor = null;
        this.tracker.set(null);
        this.trackerFor = null;
        this.scanning.set(false);
        this.scanFailed.set(false);
        this.watch(id, 0);
      });
    });
    effect(() => {
      this.run()?.stage;
      untracked(() => { this.loadBlastRadius(); this.loadIssueTrackerBug(); });
    });
  }

  /** Reload the case now (after a change made in the CSM panel). */
  protected refresh(): void {
    const r = this.run();
    if (r) this.watch(r.caseId, 0);
  }

  protected exposedNames(b: BlastRadius): string {
    return b.exposed.map((e) => organisationLabel(e.orgName)).join(', ');
  }

  protected ruleSummary(b: BlastRadius, orgId: number): string {
    const e = b.exposed.find((x) => x.orgId === orgId);
    return e ? `${e.ruleCount} of ${e.totalRules} rule(s) match` : '';
  }

  protected readonly scanning = signal(false);
  protected readonly scanFailed = signal(false);
  private blastFor: string | null = null;

  protected loadBlastRadius(retry = false): void {
    const r = this.run();
    const key = r && r.caseId === this.id() && r.stage === 'done' ? r.caseId + '/' + r.version : null;
    if (!retry && this.blastFor === key) return;
    this.blastFor = key;
    this.blast.set(null);
    this.scanFailed.set(false);
    this.scanning.set(!!key);
    if (!key || !r) return;
    this.svc.blastRadius(r.caseId).subscribe((b) => {
      if (this.blastFor !== key) return;
      this.scanning.set(false);
      this.scanFailed.set(!b);
      this.blast.set(b);
    });
  }

  protected loadIssueTrackerBug(force = false): void {
    const r = this.run();
    const key = r && r.caseId === this.id() && (r.stage === 'done' || r.stage === 'change_request') && !this.historicalRun() ? r.caseId + '/' + r.version : null;
    if (!force && this.trackerFor === key) return;
    this.trackerFor = key;
    if (!key || !r) { this.tracker.set(null); return; }
    this.svc.trackerBug(r.caseId).subscribe((p) => {
      if (this.trackerFor !== key) return;
      this.tracker.set(p);
      this.bugAssignee.set(p?.assignee?.id ?? null);
    });
    this.svc.bugFollow(r.caseId).subscribe((f) => {
      if (this.trackerFor !== key) return;
      this.setFollow(f);
    });
  }

  /** The client confirmed the change request (or it was undone): re-read the IssueTracker card, which unlocks now. */
  protected onCrConfirmed(confirmed: boolean): void {
    if (confirmed !== this.crConfirmed) {
      const first = this.crConfirmed === null;
      this.crConfirmed = confirmed;
      if (!first) this.loadIssueTrackerBug(true);
    }
  }
  private crConfirmed: boolean | null = null;

  private setFollow(f: BugFollow | null): void {
    this.bugFollow.set(f);
    if (f?.clientUpdate && !this.bugUpdate()) this.bugUpdate.set(f.clientUpdate);
  }

  protected checkBugNow(): void {
    const r = this.run();
    if (!r) return;
    this.busy.set('follow');
    this.svc.bugFollowStatus(r.caseId).subscribe({
      next: (f) => { this.busy.set(null); this.setFollow(f); this.notice.set(f ? `${f.bug.code} is ${f.bug.status || 'not readable right now'}.` : 'No IssueTracker bug is followed.'); },
      error: (e) => { this.sounds.error(); this.busy.set(null); this.notice.set(e?.error?.detail ?? 'Could not read the IssueTracker bug.'); },
    });
  }

  protected linkExistingBug(): void {
    const r = this.run();
    const code = this.linkCode().trim();
    if (!r || !code) return;
    this.busy.set('follow');
    this.svc.linkBug(r.caseId, code).subscribe({
      next: (f) => { this.busy.set(null); this.linkCode.set(''); this.setFollow(f); this.notice.set(`Linked to ${f.bug.code}; the agent follows it until it is fixed.`); this.watch(r.caseId, 0); },
      error: (e) => { this.sounds.error(); this.busy.set(null); this.notice.set(e?.error?.detail ?? 'Could not link the IssueTracker bug.'); },
    });
  }

  protected closeCodeBug(): void {
    const r = this.run();
    if (!r) return;
    this.busy.set('follow');
    this.svc.closeCodeBug(r.caseId, this.bugUpdate()).subscribe({
      next: (f) => { this.busy.set(null); this.setFollow(f); this.notice.set('Client updated and case closed.'); this.watch(r.caseId, 0); },
      error: (e) => { this.sounds.error(); this.busy.set(null); this.notice.set(e?.error?.detail ?? 'Could not close the case.'); },
    });
  }

  protected raiseBug(): void {
    const r = this.run();
    if (!r) return;
    this.busy.set('bug');
    this.svc.raiseIssueTrackerBug(r.caseId, this.bugAssignee()).subscribe({
      next: (res) => {
        this.busy.set(null);
        this.notice.set(res.outcome === 'created' || res.outcome === 'already_created'
          ? `IssueTracker bug ${res.shortCode ?? ''} raised.` : `IssueTracker bug not raised: ${res.detail}`);
        if (res.outcome !== 'created' && res.outcome !== 'already_created') this.sounds.error();
        this.loadIssueTrackerBug(true);
        this.watch(r.caseId, 0);
      },
      error: (e) => { this.sounds.error(); this.busy.set(null); this.notice.set(e?.error?.detail ?? 'Could not raise the IssueTracker bug.'); },
    });
  }

  protected copyBug(p: IssueTrackerBugPreview): void {
    if (!p.bug) return;
    void navigator.clipboard?.writeText(p.bug.markdown);  // already starts with the title, one block per box
    this.notice.set('Bug text copied. Paste it into IssueTracker.');
  }

  /** Opens the developer view on a tab; the same button again closes it. */
  protected openDev(tab: DevTab): void {
    if (this.devView() === tab) {
      this.closeDev();
      return;
    }
    this.rememberOpener();
    this.devView.set(tab);
    setTimeout(() => this.devDrawer()?.nativeElement.focus());
  }

  protected closeDev(): void {
    if (!this.devView()) return;
    this.devView.set(null);
    this.devOpener?.focus();
    this.devOpener = null;
  }

  protected openChat(): void {
    this.chatOpener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    this.chatOpen.set(true);
    setTimeout(() => this.chatDialog()?.nativeElement.focus());
  }

  protected closeChat(): void {
    if (!this.chatOpen()) return;
    this.chatOpen.set(false);
    this.chatOpener?.focus();
    this.chatOpener = null;
  }

  /** Esc closes the chat summary first, then the developer view. */
  protected onEscape(): void {
    if (this.chatOpen()) this.closeChat();
    else this.closeDev();
  }

  protected speaker(m: CaseMessage): string {
    switch (m.author) {
      case 'client':
        return 'Client';
      case 'client_bot':
        return 'Support bot';
      case 'copilot':
        return 'Copilot (internal)';
      default:
        return m.visibility === 'internal' ? 'CSM note (internal)' : m.onBehalfOf ? 'CSM, for the client' : 'CSM';
    }
  }

  private rememberOpener(): void {
    if (!this.devView()) this.devOpener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  }

  /** Evidence with no link of its own (nothing found, not checked): scroll to it in Sources. */
  protected jumpTo(id: string): void {
    if (!this.run()?.diagnosis) return;
    if (this.devView() !== 'diagnosis') {
      this.rememberOpener();
      this.devView.set('diagnosis');
      setTimeout(() => this.jumpTo(id), 50);
      return;
    }
    const el = document.getElementById('ev-' + id);
    if (!el) return;
    const excerpt = el.querySelector('details');
    if (excerpt) excerpt.open = true;
    el.scrollIntoView({ behavior: 'smooth', block: 'center' });
    el.focus({ preventScroll: true });
    this.highlighted.set(id);
    setTimeout(() => this.highlighted.set(null), 1600);
  }

  ngOnDestroy(): void {
    this.sub?.unsubscribe();
  }

  /** Stream live updates via SSE until settled, falling back to polling if needed. */
  private watch(id: string, firstDelay: number): void {
    this.sub?.unsubscribe();
    this.loadFailed.set(false);
    // live updates (SSE, polling fallback); keep going while an answer or the autopilot's result is still due
    let settledReads = 0;
    const keepGoing = (c: SupportCase) =>
      (c.stage === 'needs_input' && c.questions.some((q) => q.sentToClient && !q.answer)) ||
      (c.stage === 'done' && !c.fix && ++settledReads < 4) ||
      this.fixPending(c);
    this.sub = this.svc.watch(id, SETTLED, firstDelay, keepGoing).subscribe({
      error: () => { this.sounds.error(); this.loadFailed.set(true); },
    });
  }

  protected reload(): void {
    this.watch(this.id(), 0);
  }

  protected readonly confidenceReason = computed(() => {
    const c = this.run()?.diagnosis?.checklist;
    if (!c) return '';
    if (!c.stepsClear) return 'The reproduction steps are still unclear.';
    if (!c.codeLocation && !c.trackerMatch) return 'No verified code location or matching past issue supports this diagnosis.';
    if (!c.sourcesAgree) return 'The available sources do not establish agreement.';
    if (!c.codeLocation) return 'A past issue matches, but the code location is unverified.';
    if (!c.trackerMatch && !c.configSupports) return 'The code location needs corroboration from a past issue or configuration.';
    return 'The steps, code location and supporting evidence agree.';
  });

  protected selectVersion(version: number): void {
    const id = this.id();
    if (!id || Number.isNaN(version)) return;
    if (version >= this.latestVersion()) {
      this.selectedVersion.set(null);
      this.historicalRun.set(null);
      this.simpler.set(null);
      this.watch(id, 0);
      return;
    }
    this.sub?.unsubscribe();
    this.selectedVersion.set(version);
    this.simpler.set(null);
    this.loadFailed.set(false);
    this.svc.load(id, version).subscribe({
      next: (c) => this.historicalRun.set(c),
      error: () => this.loadFailed.set(true),
    });
  }

  protected reanalyse(): void {
    const r = this.run();
    if (!r || this.reanalysing()) return;
    this.reanalysing.set(true);
    this.svc.reanalyse(r.caseId).subscribe({
      next: () => {
        this.reanalysing.set(false);
        this.selectedVersion.set(null);
        this.historicalRun.set(null);
        this.simpler.set(null);
        this.watch(r.caseId, 0);
      },
      error: () => { this.sounds.error(); this.reanalysing.set(false); this.notice.set('Could not start the re-analysis.'); },
    });
  }

  /** The fix loop is running: started by the autopilot or by the CSM, and no result yet. */
  private fixPending(c: SupportCase): boolean {
    if (c.fix) return false;
    const fixSteps = c.timeline.filter((t) => t.stage === 'fix');
    const started = c.timeline.filter((t) => t.stage === 'autopilot' && t.detail.startsWith('Starting the fix loop'));
    const requested = this.fixRequestedAt();
    const lastStart = [...started.map((t) => t.at), requested ?? ''].sort().pop() ?? '';
    if (!lastStart) return false;
    return !fixSteps.some((t) => t.at >= lastStart.slice(0, 19));
  }

  protected proposeFix(): void {
    const r = this.run();
    if (!r) return;
    this.busy.set('fix');
    this.fixRequestedAt.set(new Date().toISOString().slice(0, 19));
    this.svc.proposeFix(r.caseId).subscribe({
      next: () => { this.busy.set(null); this.watch(r.caseId, 0); },
      error: () => { this.sounds.error(); this.busy.set(null); this.fixRequestedAt.set(null); this.notice.set('Could not start the fix loop.'); },
    });
  }

  protected reproduce(module = '', recordRef = '', observation = ''): void {
    const r = this.run();
    if (!r || !this.showReproduction()) return;
    this.busy.set('reproduce');
    this.svc.reproduce(r.caseId, { module, recordRef, observation }).subscribe({
      next: () => { this.busy.set(null); this.watch(r.caseId, 0); },
      error: (error) => {
        this.sounds.error();
        this.busy.set(null);
        const detail = error.status === 422 && typeof error.error?.detail === 'string' ? error.error.detail : '';
        this.notice.set(detail || 'Could not check the database.');
      },
    });
  }

  protected sendQuestions(): void {
    const r = this.run();
    if (!r) return;
    this.busy.set('questions');
    this.svc.approveQuestions(r.caseId, this.unsentQuestions().map((q) => q.id)).subscribe({
      next: () => { this.busy.set(null); this.notice.set(this.sendTarget() === 'email' ? 'Questions queued. Check the outbox for delivery.' : 'Questions sent to the client chat.'); this.watch(r.caseId, 0); },
      error: () => { this.sounds.error(); this.busy.set(null); this.notice.set('Could not send the questions.'); },
    });
  }

  /** "Review the diff": bring the full-width diff into view and give it keyboard focus. */
  protected scrollToFix(): void {
    const el = document.getElementById('proposed-fix');
    if (!el) return;
    const reduce = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
    el.scrollIntoView({ behavior: reduce ? 'auto' : 'smooth', block: 'start' });
    el.setAttribute('tabindex', '-1');
    el.focus({ preventScroll: true });
  }

  protected sendUpdate(): void {
    const r = this.run();
    if (!r) return;
    this.busy.set('update');
    const edited = this.panel() === 'reply' && this.reply().trim() ? this.reply().trim() : undefined;
    this.svc.sendUpdate(r.caseId, edited).subscribe({
      next: (res) => {
        this.busy.set(null);
        const mail = res.email;
        this.notice.set(mail ? (mail.status === 'sent' ? `Update published and emailed to ${mail.to}.` : `Update published. Email ${mail.status}: ${mail.error ?? ''}`) : 'Update published to the client.');
        this.watch(r.caseId, 0);
      },
      error: (e) => { this.sounds.error(); this.busy.set(null); this.notice.set(e?.error?.detail ?? 'Could not send the update.'); },
    });
  }

  protected check(v: boolean | null): string {
    return v === true ? '✓' : v === false ? '✗' : '?';
  }

  protected checkLabel(v: boolean | null): string {
    return v === true ? 'Yes' : v === false ? 'No' : 'Unknown';
  }

  protected note(key: keyof Checklist): string {
    return this.run()?.diagnosis?.checklistNotes?.[key] ?? '';
  }

  protected unknownDetail(e: Evidence): string {
    switch (e.outcome) {
      case 'empty': return 'Search completed; no matching result was found.';
      case 'denied': return 'This source could not be checked.';
      case 'timeout': return 'This source did not respond in time.';
      case 'found': return '';
    }
  }

  protected setAnswer(q: Question, value: string): void {
    this.answers.update((a) => ({ ...a, [q.id]: value }));
  }

  protected send(continueWithout: boolean): void {
    const r = this.run();
    if (!r) return;
    const answers = this.openQuestions()
      .map((q) => ({ questionId: q.id, answer: (this.answers()[q.id] ?? '').trim() }))
      .filter((a) => a.answer);
    this.sending.set(true);
    this.svc.submitAnswers(r.caseId, { continueWithout, answers }).subscribe({
      next: () => {
        this.sending.set(false);
        this.notice.set(continueWithout ? 'Continuing without answers.' : 'Answers saved.');
        this.answers.set({});
        this.watch(r.caseId, 0);
      },
      error: () => { this.sounds.error(); this.sending.set(false); this.notice.set('Answers could not be saved. Please retry.'); },
    });
  }

  protected async copyQuestions(): Promise<void> {
    const text = ['*Hi, to look into this we need a few quick details:*', ...this.openQuestions().map((q, i) => `${i + 1}. ${q.text}`)].join('\n');
    await this.copy(text, 'questions');
  }

  protected async copyReply(): Promise<void> {
    await this.copy(this.reply(), 'reply');
  }

  protected async copyReplyWhatsApp(): Promise<void> {
    await this.copy(toWhatsAppText(this.reply()), 'reply_wa');
  }

  protected async copyReportWhatsApp(): Promise<void> {
    const r = this.run();
    const md = this.simpler() ?? r?.report?.clientMd;
    if (!md) return;
    await this.copy(toWhatsAppText(md), 'report_wa');
  }

  protected async copyCriteria(): Promise<void> {
    const plan = this.changePlan();
    if (!plan) return;
    const cr = this.run()?.changeRequest;
    const lines = [
      cr?.summary || 'Change request: confirm the customer requirements.',
      '',
      plan.route + ': ' + plan.explanation,
      ...plan.steps.map((step, index) => (index + 1) + '. ' + step),
    ];
    if (cr?.criteria?.length) {
      lines.push('', 'Proposed acceptance criteria:', ...cr.criteria.map((item) => '- ' + item));
    }
    if (cr?.openQuestions?.length) {
      lines.push('', 'To confirm with the client:', ...cr.openQuestions.map((item) => '- ' + item));
    }
    await this.copy(lines.join('\n'), 'criteria');
  }

  private async copy(text: string, what: 'questions' | 'reply' | 'reply_wa' | 'report_wa' | 'criteria'): Promise<void> {
    try {
      await navigator.clipboard.writeText(text);
      this.copied.set(what);
      setTimeout(() => this.copied.set(null), 2000);
    } catch {
      this.copied.set(null);
    }
  }

  protected showReport(): void {
    this.panel.set(this.panel() === 'report' ? null : 'report');
    this.scrollToPanel();
  }

  /** Client follow-up: a draft reply the CSM edits before sending. */
  protected followUp(): void {
    const r = this.run();
    if (!r) return;
    this.panel.set('reply');
    this.reply.set('');
    this.requestDraft(r.caseId, 'client_reply');
    this.scrollToPanel();
  }

  protected simplify(): void {
    const r = this.run();
    if (!r) return;
    if (this.simpler() !== null) {
      this.simpler.set(null);
      return;
    }
    this.requestDraft(r.caseId, 'simplify');
  }

  private requestDraft(id: string, type: 'client_reply' | 'simplify'): void {
    this.busy.set('draft');
    this.svc.draft(id, type).subscribe({
      next: md => {
        this.busy.set(null);
        if (this.id() !== id) return;
        if (type === 'simplify') this.simpler.set(md);
        else this.reply.set(md);
        this.notice.set(md ? 'Draft ready for review.' : 'No draft available yet.');
      },
      error: () => { this.sounds.error(); this.busy.set(null); this.notice.set('Draft unavailable. Please retry.'); },
    });
  }

  protected approve(): void {
    const r = this.run();
    if (!r) return;
    this.busy.set('decide');
    this.svc.approveFix(r.caseId).subscribe({
      next: () => { this.busy.set(null); this.notice.set('Decision saved.'); this.watch(r.caseId, 0); },
      error: (e) => {
        this.sounds.error(); this.busy.set(null);
        this.notice.set(e?.status === 409 && e?.error?.detail ? e.error.detail : 'Could not approve the fix.');
      },
    });
  }

  protected reject(): void {
    const r = this.run();
    if (!r) return;
    this.busy.set('decide');
    this.svc.rejectFix(r.caseId).subscribe({
      next: () => { this.busy.set(null); this.notice.set('Decision saved.'); this.watch(r.caseId, 0); },
      error: () => { this.sounds.error(); this.busy.set(null); this.notice.set('Could not reject the fix.'); },
    });
  }

  protected readonly organisationLabel = organisationLabel;

  protected displayEvidence(text: string): string {
    const run = this.run();
    return run ? friendlyOrganisationText(text, this.orgName(), run.orgId) : text;
  }

  protected relatedCaseId(e: Evidence): string {
    return e.ref.replace(/^case:/, '');
  }

  /** Save the report shown in the open tab as Markdown (the simplified text, if the CSM simplified it). */
  protected download(): void {
    const r = this.run();
    if (!r?.report) return;
    const client = this.reportTab() === 'client';
    if (this.isHistorical()) {
      const text = client ? (this.simpler() ?? r.report.clientMd) : r.report.internalMd;
      if (text) downloadMarkdown(`${r.caseId}-v${r.version}-${client ? 'client-note' : 'internal-report'}.md`, text);
      return;
    }
    this.busy.set('download');
    this.svc.report(r.caseId, client ? 'client' : 'internal').subscribe({
      next: md => {
        this.busy.set(null);
        if (this.id() !== r.caseId) return;
        downloadMarkdown(`${r.caseId}-${client ? 'client-note' : 'internal-report'}.md`, client ? this.simpler() ?? md : md);
        this.notice.set('Markdown download started.');
      },
      error: () => { this.sounds.error(); this.busy.set(null); this.notice.set('Could not download this report. Please retry.'); },
    });
  }

  protected print(): void {
    window.print();
  }

  private scrollToPanel(): void {
    setTimeout(() => document.getElementById('run-panel')?.scrollIntoView({ behavior: 'smooth', block: 'start' }));
  }
}
