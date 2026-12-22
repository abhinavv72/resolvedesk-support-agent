import { HttpClient } from '@angular/common/http';
import { Injectable, computed, inject, signal } from '@angular/core';
import { EMPTY, Observable, catchError, concat, defer, map, of, switchMap, takeWhile, tap, timer } from 'rxjs';
import { API_BASE, ORG_NAMES, POLL_MS, USE_MOCKS } from './config';
import { organisationLabel } from './organisation-label';
import { SessionService } from './session.service';
import { CASE_A_DIAGNOSIS, CASE_A_EVIDENCE, CASE_A_REPORT, MOCK_CASES } from './mock-data';
import { AgentStatus, AnswersRequest, BlastRadius, BugFollow, CaseSummary, CrConfirm, CheckStatus, DevNote, CodeDevelopers, EscalationResult, NoCodeChecks, OutboxItem, IssueTrackerBugPreview, IssueTrackerBugResult, ProposedFix, Reproduction, SplitEmailResult, Stage, SupportCase, TimelineItem, WeekStats } from './models';
import { streamCaseEvents } from './sse';

/** GET /cases/{id}/fix as the service returns it (fix/loop.py, db.get_fix). */
interface ApiFix {
  repo: string;
  branch: string;
  diff: string;
  build: { status: string } | null;
  tests: { baseline?: { status: string }; patched?: { status: string }; summary?: string } | null;
  mrUrl: string | null;
  status: 'proposed' | 'approved' | 'mr_created' | 'rejected';
}

type ApiCase = SupportCase & { fixLoop?: ApiFix | null };

/** One store for runs. Mocks walk the pipeline on timers; with USE_MOCKS off it reads the agent service. */
@Injectable({ providedIn: 'root' })
export class RunsService {
  private readonly http = inject(HttpClient);
  private readonly session = inject(SessionService);

  private readonly store = signal<Record<string, SupportCase>>(
    USE_MOCKS ? Object.fromEntries(MOCK_CASES.map((c) => [c.caseId, structuredClone(c)])) : {},
  );
  private readonly summaries = signal<CaseSummary[]>([]);

  readonly usingMocks = USE_MOCKS;

  clearSessionData(): void {
    if (USE_MOCKS) return;
    this.store.set({});
    this.summaries.set([]);
  }

  /** Runs for the list, newest first. */
  readonly runs = computed<SupportCase[]>(() => {
    if (USE_MOCKS) {
      return Object.values(this.store()).sort((a, b) => (b.updatedAt ?? '').localeCompare(a.updatedAt ?? ''));
    }
    return this.summaries().map((s) => {
      const full = this.store()[s.caseId];
      return full
        ? { ...full, stage: s.stage, updatedAt: s.updatedAt, relatedOrgs: s.relatedOrgs ?? 0, devReplied: s.devReplied ?? false, resolved: s.resolved ?? false }
        : this.fromSummary(s);
    });
  });

  byId(id: string): SupportCase | null {
    return this.store()[id] ?? null;
  }

  orgName(c: Pick<SupportCase, 'orgId' | 'orgName'>): string {
    return organisationLabel(this.session.clientNames()[c.orgId], c.orgName, this.session.sandboxConnected() ? undefined : ORG_NAMES[c.orgId]);
  }

  loadList(): Observable<unknown> {
    if (USE_MOCKS) return of(null);
    return this.http
      .get<CaseSummary[]>(`${API_BASE}/cases`, { headers: this.session.headers() })
      .pipe(tap((list) => this.summaries.set(list)));
  }

  load(id: string, version?: number): Observable<SupportCase | null> {
    if (USE_MOCKS) return of(this.store()[id] ?? null);
    const qs = version !== undefined ? `?version=${version}` : '';
    return this.http
      .get<ApiCase>(`${API_BASE}/cases/${encodeURIComponent(id)}${qs}`, { headers: this.session.headers() })
      .pipe(
        map((c) => this.withFix(c)),
        tap((c) => { if (version === undefined) this.put(c); }),
      );
  }

  /** The case with the fix loop's result (fixLoop) in the shape the fix card shows. */
  private withFix({ fixLoop, ...c }: ApiCase): SupportCase {
    return { ...c, fix: fixLoop ? this.toFix(fixLoop) : undefined };
  }

  /** The fix loop's result in the shape the fix card shows. */
  private toFix(f: ApiFix): ProposedFix {
    const t = f.tests ?? {};
    const checks = [
      { label: 'Bug reproduced (baseline test fails)', ok: t.baseline?.status === 'fail' },
      { label: 'Patched tests pass', ok: t.patched?.status === 'pass' },
    ];
    if (f.build && f.build.status !== 'skipped') checks.push({ label: 'Build', ok: f.build.status === 'pass' });
    const state = f.status === 'proposed' ? 'proposed' : f.status === 'rejected' ? 'rejected' : 'approved';
    const mrNumber = f.mrUrl ? /merge_requests\/(\d+)/.exec(f.mrUrl)?.[1] : undefined;
    return {
      repo: f.repo, branch: f.branch, diff: f.diff, checks, attempt: 'Tested in a throwaway clone',
      state, mrUrl: f.mrUrl, mrRef: f.mrUrl ? (mrNumber ? '!' + mrNumber : 'draft MR') : undefined,
      summary: t.summary,
    };
  }

  /** What the agent can use right now (model engine, code search, email, autopilot). */
  agentStatus(): Observable<AgentStatus | null> {
    if (USE_MOCKS) return of(null);
    return this.http.get<AgentStatus>(`${API_BASE}/agent/status`, { headers: this.session.headers() }).pipe(catchError(() => of(null)));
  }

  /** Other organisations that run the same risky setup as this case's bug (null if it cannot be read). */
  blastRadius(id: string): Observable<BlastRadius | null> {
    if (USE_MOCKS) return of(null);
    return this.http
      .get<BlastRadius>(`${API_BASE}/cases/${encodeURIComponent(id)}/blast-radius`, { headers: this.session.headers() })
      .pipe(catchError(() => of(null)));
  }

  /** The IssueTracker bug the agent would raise for this case (null if it cannot be read). Sends nothing. */
  trackerBug(id: string): Observable<IssueTrackerBugPreview | null> {
    if (USE_MOCKS) return of(null);
    return this.http
      .get<IssueTrackerBugPreview>(`${API_BASE}/cases/${encodeURIComponent(id)}/tracker-bug`, { headers: this.session.headers() })
      .pipe(catchError(() => of(null)));
  }

  /** Raise the IssueTracker bug, assigned to assigneeId (or the next CSM in turn). Once per case. */
  raiseIssueTrackerBug(id: string, assigneeId: number | null): Observable<IssueTrackerBugResult> {
    return this.http.post<IssueTrackerBugResult>(`${API_BASE}/cases/${encodeURIComponent(id)}/tracker-bug`,
      assigneeId ? { assigneeId } : {}, { headers: this.session.headers() });
  }

  /** Save the CSM's steps to reproduce (replaces earlier ones). */
  setSteps(id: string, steps: string[]): Observable<{ caseId: string; stepsToReproduce: string[] }> {
    return this.http.put<{ caseId: string; stepsToReproduce: string[] }>(
      `${API_BASE}/cases/${encodeURIComponent(id)}/steps`, { steps }, { headers: this.session.headers() });
  }

  /** Add a note to the CSM-developer thread. A developer note comes back with a client-safe suggested reply. */
  addDevNote(id: string, text: string, author: 'csm' | 'developer'): Observable<DevNote> {
    return this.http.post<DevNote>(`${API_BASE}/cases/${encodeURIComponent(id)}/dev-notes`, { text, author },
      { headers: this.session.headers() });
  }

  /** The CSM's numbers for the last 7 days (null when the service cannot answer). */
  weekStats(): Observable<WeekStats | null> {
    if (USE_MOCKS) return of(null);
    return this.http.get<WeekStats>(`${API_BASE}/stats/week`, { headers: this.session.headers() }).pipe(catchError(() => of(null)));
  }

  /** Checks after a no-code fix (page flag or setup): their state, null when they cannot be read. */
  checks(id: string): Observable<NoCodeChecks | null> {
    if (USE_MOCKS) return of(null);
    return this.http
      .get<NoCodeChecks>(`${API_BASE}/cases/${encodeURIComponent(id)}/checks`, { headers: this.session.headers() })
      .pipe(catchError(() => of(null)));
  }

  setCheck(id: string, idx: number, status: CheckStatus, note = ''): Observable<NoCodeChecks> {
    return this.http.post<NoCodeChecks>(`${API_BASE}/cases/${encodeURIComponent(id)}/checks/${idx}`,
      { status, note }, { headers: this.session.headers() });
  }

  /** Every check passed: publish the client update and record the case as fixed. */
  markFixed(id: string, text: string): Observable<{ state: NoCodeChecks; email: OutboxItem | null }> {
    return this.http.post<{ state: NoCodeChecks; email: OutboxItem | null }>(
      `${API_BASE}/cases/${encodeURIComponent(id)}/checks/fixed`, { text }, { headers: this.session.headers() });
  }

  /** The code bug's followed IssueTracker bug (raised or linked), or null. Reads IssueTracker at most every few minutes. */
  bugFollow(id: string): Observable<BugFollow | null> {
    return this.http.get<BugFollow | null>(`${API_BASE}/cases/${encodeURIComponent(id)}/bug-follow`,
      { headers: this.session.headers() }).pipe(catchError(() => of(null)));
  }

  /** Read the followed bug's status now (read only). */
  bugFollowStatus(id: string): Observable<BugFollow | null> {
    return this.http.post<BugFollow | null>(`${API_BASE}/cases/${encodeURIComponent(id)}/bug-follow/status`, {},
      { headers: this.session.headers() });
  }

  /** Follow a bug that is already logged in IssueTracker instead of raising a duplicate. */
  linkBug(id: string, code: string): Observable<BugFollow> {
    return this.http.post<BugFollow>(`${API_BASE}/cases/${encodeURIComponent(id)}/bug-follow/link`, { code },
      { headers: this.session.headers() });
  }

  /** The followed bug is Fixed or Closed: publish the client update and close the case. */
  closeCodeBug(id: string, text: string): Observable<BugFollow & { email: OutboxItem | null }> {
    return this.http.post<BugFollow & { email: OutboxItem | null }>(
      `${API_BASE}/cases/${encodeURIComponent(id)}/bug-follow/close`, { text }, { headers: this.session.headers() });
  }

  /** The change request's client confirmation: questions, where they go, replies and answers. */
  crConfirm(id: string): Observable<CrConfirm | null> {
    return this.http.get<CrConfirm>(`${API_BASE}/cases/${encodeURIComponent(id)}/cr-confirm`,
      { headers: this.session.headers() }).pipe(catchError(() => of(null)));
  }

  /** Send the (edited) questions to the client: in the portal chat, by email, or record that the CSM sent them. */
  crSend(id: string, questions: string[], message = ''): Observable<CrConfirm> {
    return this.http.post<CrConfirm>(`${API_BASE}/cases/${encodeURIComponent(id)}/cr-confirm/send`, { questions, message },
      { headers: this.session.headers() });
  }

  /** Record or correct the client's answer to one question. */
  crAnswer(id: string, idx: number, answer: string): Observable<CrConfirm> {
    return this.http.post<CrConfirm>(`${API_BASE}/cases/${encodeURIComponent(id)}/cr-confirm/answers/${idx}`, { answer },
      { headers: this.session.headers() });
  }

  /** The client confirmed: the change request can go to development (IssueTracker bug). */
  crConfirmDone(id: string): Observable<CrConfirm> {
    return this.http.post<CrConfirm>(`${API_BASE}/cases/${encodeURIComponent(id)}/cr-confirm/confirm`, {},
      { headers: this.session.headers() });
  }

  /** Read the handed-over IssueTracker bug's status now (read only). */
  bugStatus(id: string): Observable<NoCodeChecks> {
    return this.http.post<NoCodeChecks>(`${API_BASE}/cases/${encodeURIComponent(id)}/checks/bug-status`, {},
      { headers: this.session.headers() });
  }

  /** The developer's bug is Fixed or Closed: publish the client update and close the case. */
  closeAfterBug(id: string, text: string): Observable<{ state: NoCodeChecks; email: OutboxItem | null }> {
    return this.http.post<{ state: NoCodeChecks; email: OutboxItem | null }>(
      `${API_BASE}/cases/${encodeURIComponent(id)}/checks/closed`, { text }, { headers: this.session.headers() });
  }

  /** Developers with the most recent commits on the cited code. Sends nothing. */
  checkDevelopers(id: string): Observable<CodeDevelopers> {
    return this.http.get<CodeDevelopers>(`${API_BASE}/cases/${encodeURIComponent(id)}/checks/developers`,
      { headers: this.session.headers() });
  }

  /** A check failed: raise one IssueTracker bug for the chosen developer, with the checks the CSM ran. */
  escalate(id: string, developer: string): Observable<EscalationResult> {
    return this.http.post<EscalationResult>(`${API_BASE}/cases/${encodeURIComponent(id)}/checks/escalate`,
      { developer }, { headers: this.session.headers() });
  }

  /** Check this organisation's data for the reported problem. Read only; the result is saved on the case. */
  reproduce(id: string, details: { module?: string; recordRef?: string; observation?: string } = {}): Observable<Reproduction> {
    return this.http.post<Reproduction>(`${API_BASE}/cases/${encodeURIComponent(id)}/reproduce`, details, { headers: this.session.headers() });
  }

  /** Start the fix loop: reproduce with a failing test, patch, re-test. The result shows on the case. */
  proposeFix(id: string): Observable<unknown> {
    return this.http.post(`${API_BASE}/cases/${encodeURIComponent(id)}/fix/propose`, {}, { headers: this.session.headers() });
  }

  /** Send the open questions to the client (chat for portal cases, email when the case has an address). */
  approveQuestions(id: string, questionIds: string[]): Observable<SupportCase> {
    return this.http
      .post<SupportCase>(`${API_BASE}/cases/${encodeURIComponent(id)}/questions/approve`,
        { questions: questionIds.map((questionId) => ({ questionId })) }, { headers: this.session.headers() })
      .pipe(tap(() => this.load(id).subscribe()));
  }

  /** Publish the client update (the agent's draft unless text is given) and email it when the case has an address. */
  sendUpdate(id: string, text?: string): Observable<{ email: OutboxItem | null }> {
    return this.http.post<{ email: OutboxItem | null }>(`${API_BASE}/cases/${encodeURIComponent(id)}/send-update`,
      text ? { text } : {}, { headers: this.session.headers() });
  }

  /**
   * Stream live updates via SSE (/cases/{id}/events), falling back to polling if SSE fails.
   * The stream ends when the case settles; while keepGoing(case) is true (a fix loop still running),
   * polling carries on after it.
   */
  watch(id: string, settled: Stage[], firstDelay = 0,
        keepGoing: (c: SupportCase) => boolean = () => false): Observable<SupportCase | null> {
    const poll = (delay: number) =>
      timer(delay, POLL_MS).pipe(
        switchMap(() => this.load(id)),
        takeWhile((c) => !!c && (!settled.includes(c.stage) || keepGoing(c)), true),
      );
    if (USE_MOCKS) return poll(firstDelay);
    let last: SupportCase | null = null;
    return concat(
      streamCaseEvents<ApiCase>(`${API_BASE}/cases/${encodeURIComponent(id)}/events`, this.session.headers()).pipe(
        map((c) => this.withFix(c)),
        tap((c) => { last = c; this.put(c); }),
      ),
      defer(() => (last && keepGoing(last) ? poll(POLL_MS) : EMPTY)),
    ).pipe(catchError(() => poll(firstDelay)));
  }

  reanalyse(id: string): Observable<{ caseId: string; version: number }> {
    if (USE_MOCKS) {
      let nextVersion = 1;
      this.patch(id, (c) => {
        nextVersion = c.version + 1;
        c.version = nextVersion;
        c.stage = 'investigating';
        c.timeline.push(this.step('intake', `Re-analysis requested (version ${nextVersion})`));
      });
      setTimeout(() => this.finishMockInvestigation(id), 2500);
      return of({ caseId: id, version: nextVersion });
    }
    return this.http.post<{ caseId: string; version: number }>(
      `${API_BASE}/cases/${encodeURIComponent(id)}/reanalyse`,
      {},
      { headers: this.session.headers() },
    );
  }

  splitEmail(text: string): Observable<SplitEmailResult> {
    if (USE_MOCKS) return of(this.splitEmailLocally(text));
    return this.http.post<SplitEmailResult>(
      `${API_BASE}/cases/split-email`,
      { text },
      { headers: this.session.headers() },
    );
  }

  createCase(body: {
    orgId?: number;
    reporter: string;
    channel: 'phone' | 'email';
    text: string;
    onBehalfOf?: boolean;
    demoCase?: 'A' | 'B' | 'C' | null;
    stepsToReproduce?: string[];
  }): Observable<{ caseId: string }> {
    const payload: Record<string, unknown> = {
      orgId: body.orgId,
      reporter: body.reporter,
      channel: body.channel,
      onBehalfOf: body.onBehalfOf ?? true,
      text: body.text,
    };
    if (body.demoCase) payload['demoCase'] = body.demoCase;
    if (body.stepsToReproduce?.length) payload['stepsToReproduce'] = body.stepsToReproduce;
    if (!USE_MOCKS) {
      return this.http.post<{ caseId: string }>(`${API_BASE}/cases`, payload, { headers: this.session.headers() });
    }
    const id = `SC-${String(Object.keys(this.store()).length + 100).padStart(4, '0')}`;
    const email = this.splitEmailLocally(body.text);
    const created: SupportCase = {
      caseId: id,
      orgId: body.orgId ?? this.session.me()?.orgIds?.[0] ?? 0,
      stage: 'intake',
      version: 1,
      title: (email.isEmail && email.subject) || body.text.slice(0, 60),
      updatedAt: new Date().toISOString(),
      intake: {
        reporter: body.reporter,
        channel: body.channel,
        onBehalfOf: body.onBehalfOf ?? true,
        text: body.text,
        createdAt: new Date().toISOString(),
        email: email.isEmail ? { fromName: email.fromName, subject: email.subject, sent: email.sent } : null,
      },
      issue: null,
      messages: [],
      timeline: [this.step('intake', 'Case received')],
      questions: [],
      evidence: [],
      diagnosis: null,
      report: null,
      error: null,
    };
    this.put(created);
    return of({ caseId: id });
  }

  private splitEmailLocally(text: string): SplitEmailResult {
    const lines = text.replace(/\r\n?/g, '\n').split('\n');
    const headers: Record<string, string> = {};
    let i = 0;
    while (i < lines.length && !lines[i].trim()) i++;
    while (i < lines.length) {
      const m = /^(from|to|cc|bcc|subject|date|sent):[ \t]*(.*)$/i.exec(lines[i].trim());
      if (!m) break;
      const k = m[1].toLowerCase();
      if (!(k in headers)) headers[k] = m[2].trim();
      i++;
    }
    if (!('from' in headers) || !('subject' in headers)) {
      return { isEmail: false, fromName: '', subject: '', sent: '', body: text.trim() };
    }
    let sender = headers['from'].replace(/<[^>]*>/g, '').replace(/^"+|"+$/g, '').trim();
    if (sender.includes('@')) sender = '';
    const body = lines.slice(i).join('\n').trim();
    return {
      isEmail: true,
      fromName: sender,
      subject: headers['subject'],
      sent: headers['sent'] || headers['date'] || '',
      body,
    };
  }

  submitAnswers(id: string, body: AnswersRequest): Observable<unknown> {
    if (!USE_MOCKS) {
      return this.http
        .post<SupportCase>(`${API_BASE}/cases/${encodeURIComponent(id)}/answers`, body, { headers: this.session.headers() })
        .pipe(tap((c) => this.put(c)));
    }
    this.patch(id, (c) => {
      for (const a of body.answers) {
        const q = c.questions.find((x) => x.id === a.questionId);
        if (q && a.answer) q.answer = a.answer;
      }
      this.closeActive(c);
      c.timeline.push(this.step('needs_input', body.continueWithout ? 'CSM continued without answers' : 'Questions answered · round 1'));
      c.timeline.push(this.step('investigating', 'Searching code, runbooks and past bugs', 'active'));
      c.stage = 'investigating';
    });
    setTimeout(() => this.finishMockInvestigation(id), 3500);
    return of(null);
  }

  /** Approve the tested fix: the service opens a DRAFT MR (never merged). */
  approveFix(id: string): Observable<unknown> {
    if (!USE_MOCKS) {
      return this.http.post(`${API_BASE}/cases/${encodeURIComponent(id)}/fix/approve`, {}, { headers: this.session.headers() });
    }
    this.patch(id, (c) => {
      if (!c.fix) return;
      c.fix.state = 'approved';
      c.fix.mrRef = '!412';
      c.fix.trackerNote = `${this.orgName(c)} added to IssueTracker bug PS-2381`;
      c.timeline.push(this.step('fix', 'Approved · MR !412 opened'));
    });
    return of(null);
  }

  rejectFix(id: string, reason = ''): Observable<unknown> {
    if (!USE_MOCKS) {
      return this.http.post(`${API_BASE}/cases/${encodeURIComponent(id)}/fix/reject`, { reason }, { headers: this.session.headers() });
    }
    this.patch(id, (c) => {
      if (!c.fix) return;
      c.fix.state = 'rejected';
      c.timeline.push(this.step('fix', 'Fix rejected by developer'));
    });
    return of(null);
  }

  report(id: string, part: 'internal' | 'client'): Observable<string> {
    return this.http.get(API_BASE + '/cases/' + encodeURIComponent(id) + '/report', {
      headers: this.session.headers(), params: { part, format: 'md' }, responseType: 'text',
    });
  }

  draft(id: string, type: 'client_reply' | 'simplify'): Observable<string> {
    if (!USE_MOCKS) {
      return this.http
        .post<{ markdown: string }>(`${API_BASE}/cases/${encodeURIComponent(id)}/drafts`, { type }, { headers: this.session.headers() })
        .pipe(map((r) => r.markdown));
    }
    const body = (this.store()[id]?.report?.clientMd ?? '').replace(/\*\*/g, '');
    if (type === 'simplify') return of(body.split(/\n\s*\n/)[0] ?? '');
    return of(`Hi, thanks for reporting this.\n\n${body}\n\nWe'll update you once it's live.`);
  }

  private finishMockInvestigation(id: string): void {
    this.patch(id, (c) => {
      this.closeActive(c);
      c.timeline.push(this.step('investigating', 'Investigated · runbook, Scheduler code, past bugs'));
      c.evidence = structuredClone(CASE_A_EVIDENCE);
      c.diagnosis = structuredClone(CASE_A_DIAGNOSIS);
      c.timeline.push(this.step('diagnosed', 'Diagnosed · low confidence'));
      c.report = structuredClone(CASE_A_REPORT);
      c.timeline.push(this.step('done', 'Report saved'));
      c.stage = 'done';
    });
  }

  private closeActive(c: SupportCase): void {
    c.timeline = c.timeline.map((t) => (t.status === 'done' || t.status === 'failed' ? t : { ...t, status: 'done' }));
  }

  private step(stage: string, detail: string, status: TimelineItem['status'] = 'done'): TimelineItem {
    return { stage, status, detail, at: new Date().toISOString() };
  }

  private patch(id: string, fn: (c: SupportCase) => void): void {
    const cur = this.store()[id];
    if (!cur) return;
    const next = structuredClone(cur);
    fn(next);
    next.updatedAt = new Date().toISOString();
    this.put(next);
  }

  private put(c: SupportCase): void {
    this.store.update((s) => ({ ...s, [c.caseId]: c }));
  }

  private fromSummary(s: CaseSummary): SupportCase {
    return {
      caseId: s.caseId,
      orgId: s.orgId,
      stage: s.stage,
      version: 1,
      title: s.title,
      updatedAt: s.updatedAt,
      listConfidence: s.confidence,
      listModule: s.module ?? null,
      relatedOrgs: s.relatedOrgs ?? 0,
      devReplied: s.devReplied ?? false,
      resolved: s.resolved ?? false,
      ticketId: s.ticketId ?? null,
      intake: { reporter: '', channel: (s.channel as SupportCase['intake']['channel']) ?? 'portal', onBehalfOf: false, text: '', createdAt: '' },
      issue: null,
      messages: [],
      timeline: [],
      questions: [],
      evidence: [],
      diagnosis: null,
      report: null,
      error: null,
    };
  }
}
