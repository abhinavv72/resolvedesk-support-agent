import { CasePreview } from './case-preview';
import { CountUp } from './count-up';
import { CaseSounds } from '../core/case-sounds';
import { Component, OnDestroy, OnInit, computed, inject, signal } from '@angular/core';
import { Router, RouterLink } from '@angular/router';
import { Subscription, switchMap, timer } from 'rxjs';
import { POLL_MS } from '../core/config';
import {
  CHANNEL_FILTERS,
  STATUS_FILTERS,
  cap,
  channelLabel,
  confidenceTone,
  normalizeChannel,
  shortTime,
  statusOf,
} from '../core/labels';
import { AgentStatus, SplitEmailResult, SupportCase, WeekStats } from '../core/models';
import { RunsService } from '../core/runs.service';
import { ResolutionSummaryComponent } from '../resolution/summary.component';
import { ResolutionService } from '../resolution/resolution.service';
import { SessionService } from '../core/session.service';

@Component({
  selector: 'app-runs',
  imports: [RouterLink, CountUp, CasePreview, ResolutionSummaryComponent],
  templateUrl: './runs.component.html',
})
export class RunsComponent implements OnInit, OnDestroy {
  private readonly sounds = inject(CaseSounds);
  protected readonly svc = inject(RunsService);
  private readonly router = inject(Router);
  private readonly session = inject(SessionService);
  protected readonly resolutionRequest = inject(ResolutionService).request;
  protected readonly statuses = STATUS_FILTERS;
  protected readonly channels = CHANNEL_FILTERS;
  protected readonly client = signal('');
  protected readonly status = signal('');
  protected readonly channel = signal('');
  protected readonly error = signal(false);
  /** What the agent can use right now (GET /agent/status). */
  protected readonly agent = signal<AgentStatus | null>(null);
  protected readonly logOpen = signal(false);
  protected readonly logChannel = signal<'email' | 'phone'>('email');
  /** The organisation picked in the form; until then, the signed-in user's first one. */
  private readonly pickedOrgId = signal<number | null>(null);
  protected readonly logOrgId = computed(() => {
    const own = this.session.me()?.orgIds ?? [];
    const picked = this.pickedOrgId();
    return picked !== null && own.includes(picked) ? picked : own[0];
  });
  protected readonly logReporter = signal('');
  protected readonly logText = signal('');
  protected readonly logSteps = signal('');
  /** The last 7 days in numbers (null until loaded, or when the service cannot answer). */
  protected readonly week = signal<WeekStats | null>(null);
  protected readonly logDemo = signal<'' | 'A' | 'B' | 'C'>('');
  protected readonly emailSplit = signal<SplitEmailResult | null>(null);
  protected readonly splitting = signal(false);
  protected readonly creating = signal(false);
  protected readonly createError = signal<string | null>(null);
  protected readonly orgOptions = computed(() =>
    (this.session.me()?.orgIds ?? []).map((id) => ({ id, name: this.svc.orgName({ orgId: id }) })),
  );
  protected pickOrg(id: number): void {
    this.pickedOrgId.set(id);
  }
  private sub?: Subscription;
  private weekSub?: Subscription;

  /** Every client, with or without a case, plus any other organisation that has one. */
  protected readonly clients = computed(() =>
    [...new Set([...Object.values(this.session.clientNames()), ...this.svc.runs().map((r) => this.svc.orgName(r))])].sort());

  protected readonly query = signal('');
  protected readonly loading = signal(!this.svc.runs().length);
  /** Stages picked by clicking a status card; null shows every case. */
  protected readonly bucket = signal<readonly string[] | null>(null);

  protected readonly metrics = computed(() => {
    const cases = this.svc.runs();
    const count = (...stages: SupportCase['stage'][]) => cases.filter(c => stages.includes(c.stage)).length;
    return [
      { label: 'Total cases', stages: null, value: cases.length, path: 'M3 5h7l2 3h9v12H3z' },
      { label: 'Needs input', stages: ['needs_input'], value: count('needs_input'), path: 'M3 4h18v13H9l-6 4zM12 7v4m0 2v1' },
      { label: 'In progress', stages: ['intake', 'triage', 'investigating', 'diagnosed', 'awaiting_confirmation'], value: count('intake', 'triage', 'investigating', 'diagnosed', 'awaiting_confirmation'), path: 'M12 3a9 9 0 1 0 9 9 9 9 0 0 0-9-9M12 7v5l4 2' },
      { label: 'Done', stages: ['done'], value: count('done'), path: 'M12 3a9 9 0 1 0 9 9 9 9 0 0 0-9-9M8 12l3 3 5-6' },
    ];
  });

  protected readonly rows = computed(() =>
    this.svc
      .runs()
      .filter(r => [r.caseId, r.ticketId, r.ticketRef, this.svc.orgName(r), this.module(r)]
        .join(' ').toLowerCase().includes(this.query().trim().toLowerCase()))
      .filter((r) => !this.bucket() || this.bucket()!.includes(r.stage))
      .filter((r) => !this.client() || this.svc.orgName(r) === this.client())
      .filter((r) => !this.status() || statusOf(r).label.startsWith(this.status()))
      .filter((r) => !this.channel() || normalizeChannel(r.intake.channel) === this.channel()),
  );

  protected readonly statusOf = statusOf;
  protected readonly channelLabel = channelLabel;
  protected readonly shortTime = shortTime;
  protected readonly cap = cap;
  protected readonly confidenceTone = confidenceTone;

  protected conf(r: SupportCase) {
    return r.diagnosis?.confidence ?? r.listConfidence ?? null;
  }

  protected engineLabel(a: AgentStatus): string {
    const e = a.engine;
    if (e.realProvider) return `${e.realProvider} ${e.model}`.trim() + (e.localFallback ? ' + local fallback' : '');
    if (e.provider === 'auto' || e.provider === 'local') return 'Local rules (no API key) + recorded demo cases';
    return e.provider === 'fixture' ? 'Recorded demo answers only' : e.provider;
  }

  protected module(r: SupportCase): string {
    if (!r.issue) return r.listModule ?? '–';
    return `${r.issue.module} · ${/app/i.test(r.issue.surface) ? 'App' : 'Portal'}`;
  }

  protected toggleLog(): void {
    this.logOpen.update((v) => !v);
    this.createError.set(null);
  }

  protected onLogTextInput(value: string): void {
    this.logText.set(value);
    if (this.logChannel() === 'email' && /^from:/im.test(value) && /^subject:/im.test(value)) {
      this.splitPastedEmail();
    } else if (!value.trim()) {
      this.emailSplit.set(null);
    }
  }

  protected splitPastedEmail(): void {
    const text = this.logText().trim();
    if (!text) return;
    this.createError.set(null);
    this.splitting.set(true);
    this.svc.splitEmail(text).subscribe({
      next: (res) => {
        this.splitting.set(false);
        if (text !== this.logText().trim()) return;
        if (!res.isEmail) this.createError.set('No email headers recognised. Include From and Subject or create the case as written.');
        this.emailSplit.set(res.isEmail ? res : null);
        if (res.isEmail && res.fromName && !this.logReporter().trim()) {
          this.logReporter.set(res.fromName);
        }
      },
      error: () => { this.sounds.error(); this.splitting.set(false); this.createError.set('Could not split the email. Retry or create the case as written.'); },
    });
  }

  protected submitIssue(): void {
    const text = this.logText().trim();
    const reporter = this.logReporter().trim() || 'Client contact';
    if (!text) {
      this.createError.set('Paste the email or enter the issue summary first.');
      return;
    }
    this.creating.set(true);
    this.createError.set(null);
    this.svc
      .createCase({
        orgId: this.logOrgId(),
        reporter,
        channel: this.logChannel(),
        text,
        onBehalfOf: true,
        demoCase: this.logDemo() || null,
        stepsToReproduce: this.logSteps().split('\n').map((s) => s.trim()).filter(Boolean),
      })
      .subscribe({
        next: ({ caseId }) => {
          this.sounds.created(caseId);
          this.creating.set(false);
          this.logOpen.set(false);
          this.logText.set('');
          this.logSteps.set('');
          this.logReporter.set('');
          this.emailSplit.set(null);
          void this.router.navigate(['/runs', caseId]);
        },
        error: () => {
          this.sounds.error();
          this.creating.set(false);
          this.createError.set("Couldn't create the case. Check that the agent service is running.");
        },
      });
  }

  /** "4 m", "2 h 10 m", "1 d 2 h" (same as the CSM card). */
  protected duration(mins: number): string {
    const d = Math.floor(mins / 1440), h = Math.floor((mins % 1440) / 60), m = mins % 60;
    if (d) return h ? `${d} d ${h} h` : `${d} d`;
    if (h) return m ? `${h} h ${m} m` : `${h} h`;
    return `${m} m`;
  }

  /** "2 developer miss, 1 QA miss": the known causes of this week's bugs. */
  protected bugCauses(w: WeekStats): string {
    const labels: [keyof WeekStats['why'], string][] = [
      ['dev_miss', 'developer miss'], ['qa_miss', 'QA miss'], ['miscommunication', 'miscommunication']];
    return labels.filter(([k]) => w.why[k]).map(([k, l]) => `${w.why[k]} ${l}`).join(', ');
  }

  ngOnInit(): void {
    this.svc.agentStatus().subscribe((a) => this.agent.set(a));
    this.weekSub = timer(0, 60_000).pipe(switchMap(() => this.svc.weekStats())).subscribe((w) => this.week.set(w));
    this.sub = timer(0, POLL_MS)
      .pipe(switchMap(() => this.svc.loadList()))
      .subscribe({
        next: () => {
          this.loading.set(false);
          this.error.set(false);
          this.svc.runs().forEach(c => this.sounds.observe(c));
        },
        error: () => {
          this.loading.set(false);
          this.error.set(true);
          this.sounds.error();
        },
      });
  }

  ngOnDestroy(): void {
    this.sub?.unsubscribe();
    this.weekSub?.unsubscribe();
  }
}
