import { Component, OnDestroy, OnInit, computed, effect, inject, signal } from '@angular/core';
import { DatePipe } from '@angular/common';
import { organisationLabel } from '../core/organisation-label';
import { API_BASE } from '../core/config';
import { RouterLink } from '@angular/router';
import { SessionService } from '../core/session.service';
import { RunsService } from '../core/runs.service';
import { CaseResolutionComponent } from '../resolution/case-resolution.component';
import { ResolutionSummaryComponent } from '../resolution/summary.component';
import { ResolutionChange, ResolutionRequestError } from '../resolution/resolution.models';
import { requestResolution } from '../resolution/resolution.service';

interface ProductSupportTicket {
  id: number;
  reference: string | null;
  state: string;
  createdAt: string | null;
  updatedAt: string | null;
}
interface IntakeCase {
  caseId: string;
  source: 'email' | 'service_alert';
  createdAt: string;
  acknowledgedAt: string | null;
  canReviewEmail?: boolean;
  sla: 'new' | 'reminder' | 'escalated' | 'acknowledged';
}
interface EmailDraft {
  to: string;
  subject: string;
  body: string;
  reviewToken: string;
  canSend: boolean;
}
interface IntakePage {
  orgId: number;
  orgName?: string | null;
  total?: number;
  cases: IntakeCase[];
  slaRules?: { kind: string; minutes: number; audience: string }[];
}
interface TicketPage {
  orgId: number;
  orgName?: string | null;
  total: number;
  offset: number;
  limit: number;
  tickets: ProductSupportTicket[];
}

@Component({
  selector: 'app-product-support',
  imports: [DatePipe, RouterLink, CaseResolutionComponent, ResolutionSummaryComponent],
  templateUrl: './product-support.component.html',
})
export class ProductSupportComponent implements OnInit, OnDestroy {
  protected readonly session = inject(SessionService);
  private readonly runs = inject(RunsService);
  protected readonly caseLinks = computed(() => this.session.sandboxConnected() && this.agentAddress() === API_BASE);
  protected readonly page = signal<TicketPage | null>(null);
  protected readonly loading = signal(false);
  protected readonly slaRules = signal<NonNullable<IntakePage['slaRules']>>([]);
  protected ruleLabel(kind: string): string {
    return ({ immediate: 'New ticket', new: 'New ticket', received: 'New ticket', notify: 'New ticket',
      reminder: 'Acknowledgement reminder', escalation: 'Unacknowledged ticket escalation',
      escalated: 'Unacknowledged ticket escalation' } as Record<string, string>)[kind] ?? 'Notification';
  }
  protected audienceLabel(audience: string): string {
    return /^(?:csm|csms|primary_csm)$/i.test(audience) ? 'CSM' : (/^(?:next.level|stakeholders|management|escalation)$/i.test(audience)
      ? 'Next-level stakeholders' : audience.replace(/[_-]/g, ' '));
  }
  protected readonly expanded = signal(false);
  protected readonly ticketCap = 500;
  protected readonly maxOffset = 10_000;
  protected readonly intakeTotal = signal<number | null>(null);
  protected readonly intakeOffset = signal(0);
  protected readonly intakePageSize = 20;
  private readonly feedName = signal<string | null>(null);
  protected readonly organisationName = computed(() => {
    const id = this.resolutionOrgId();
    return organisationLabel(this.feedName(), id === null ? undefined : this.session.clientNames()[id]);
  });
  protected readonly intake = signal<IntakeCase[] | null>(null);
  protected readonly resolutionOrgId = signal<number | null>(null);
  protected readonly caseResolution = signal<string | null>(null);
  protected readonly resolutionRevision = signal(0);
  protected readonly resolutionOrganisations = computed(() => {
    const id = this.resolutionOrgId();
    return id === null ? [] : [{ id, name: this.organisationName() }];
  });
  protected readonly resolutionRequest = <T>(path: string, signal: AbortSignal, body?: ResolutionChange): Promise<T> => {
    const origin = this.agentAddress();
    if (!origin || !this.token || !this.connected()) return Promise.reject(new ResolutionRequestError(401));
    return requestResolution<T>(origin, { Authorization: 'Bearer ' + this.token }, path, signal, body);
  };
  protected readonly intakeError = signal('');
  protected readonly followup = signal<{ caseId: string; draft: EmailDraft } | null>(null);
  protected readonly followupNotice = signal('');
  private refreshTimer?: ReturnType<typeof setInterval>;
  protected readonly error = signal('');
  protected readonly connected = signal(false);
  protected readonly agentAddress = signal(approvedAgentOrigin(
    new URLSearchParams(window.location.search).get('productApi') ?? API_BASE,
  ));
  private token = '';
  private sharedSession = false;
  private pending?: AbortController;
  private readonly pageSize = 20;

  constructor() {
    effect(() => {
      if (!this.session.sandboxConnected() && this.sharedSession) this.resetPage();
    });
  }

  ngOnInit(): void {
    this.token = this.session.sandboxToken(this.agentAddress());
    this.sharedSession = !!this.token;
    if (this.token) void this.load(0);
  }

  private async shareCsmSession(origin: string, signal: AbortSignal): Promise<void> {
    if (this.session.sandboxToken(origin) === this.token) return;
    try {
      // Runs, Queue and outbox can only reuse the token at the same configured local address.
      if (await this.session.useSandboxCsm(origin, this.token, signal)) {
        this.sharedSession = true;
        this.runs.clearSessionData();
      }
    } catch { /* The Product Support feed can still be useful independently. */ }
  }

  protected connect(input: HTMLInputElement, address: string): void {
    const token = input.value.trim();
    input.value = '';
    if (!token || !/^[A-Za-z0-9._~+\/=-]+$/.test(token)) {
      this.error.set('Enter a valid API key.');
      return;
    }
    this.disconnect();
    this.agentAddress.set(approvedAgentOrigin(address.trim()));
    if (!this.agentAddress()) {
      this.error.set('Use a local agent API on localhost or 127.0.0.1.');
      return;
    }
    this.token = token;
    void this.load(0);
  }

  protected refreshPage(): void {
    void this.load(this.page()?.offset ?? 0, this.expanded());
  }

  protected loadMoreIntake(offset: number): void {
    void this.load(this.page()?.offset ?? 0, this.expanded(), offset, true);
  }

  protected async load(offset: number, expand = false, intakeOffset = this.intakeOffset(), intakeOnly = false): Promise<void> {
    if (!this.token || this.loading()) return;
    const origin = this.agentAddress();
    if (!origin) {
      this.disconnect();
      this.error.set('Use a local agent API on localhost or 127.0.0.1.');
      return;
    }
    const request = new AbortController();
    this.pending = request;
    this.loading.set(true);
    if (!intakeOnly) this.error.set('');
    try {
      const intakeUrl = new URL('/product-support/intake', origin);
      intakeUrl.searchParams.set('limit', String(this.intakePageSize));
      intakeUrl.searchParams.set('offset', String(intakeOffset));
      const [response, intake] = await Promise.all([
        intakeOnly ? Promise.resolve(null) : this.ticketResponse(origin, offset, expand ? 50 : this.pageSize, request).catch(() => null),
        this.request(intakeUrl, request).catch(() => null),
      ]);
      if (this.pending !== request) return;
      if (response?.ok || intake?.ok) await this.shareCsmSession(origin, request.signal);
      if (this.pending !== request) return;
      this.intakeError.set('');
      if (intake?.ok) {
        const payload = await intake.json() as IntakePage;
        if (this.pending !== request) return;
        if (!Number.isSafeInteger(payload.orgId) || !Array.isArray(payload.cases)) throw new Error('Unexpected intake response');
        if (this.resolutionOrgId() !== payload.orgId) {
          this.page.set(null);
          this.feedName.set(null);
        }
        this.resolutionOrgId.set(payload.orgId);
        if (payload.orgName?.trim()) this.feedName.set(payload.orgName);
        this.intake.set(payload.cases);
        this.slaRules.set(Array.isArray(payload.slaRules) ? payload.slaRules.filter((rule) =>
          typeof rule.kind === 'string' && Number.isInteger(rule.minutes) && rule.minutes >= 0 &&
          typeof rule.audience === 'string') : []);
        this.intakeTotal.set(Number.isSafeInteger(payload.total) ? payload.total! : null);
        this.intakeOffset.set(intakeOffset);
        const selected = this.caseResolution();
        if (selected && !payload.cases.some((item) => item.caseId === selected)) this.caseResolution.set(null);
        if (this.followup()?.caseId && !payload.cases.some((item) => item.caseId === this.followup()?.caseId)) this.closeFollowup();
        this.connected.set(true);
        this.refreshTimer ??= setInterval(() => this.loadMoreIntake(this.intakeOffset()), 30_000);
      } else {
        this.intake.set(null);
        this.slaRules.set([]);
        this.intakeTotal.set(null);
        this.caseResolution.set(null);
        this.closeFollowup();
        this.intakeError.set('The local CSM intake queue is unavailable.');
        if (!intakeOnly && !response?.ok) {
          this.resolutionOrgId.set(null);
          this.feedName.set(null);
        }
      }
      if (intakeOnly) {
        if ([401, 403].includes(intake?.status ?? 0)) {
          this.disconnect();
          this.error.set('The CSM session expired or access changed. Connect again.');
        }
        return;
      }
      if (!response?.ok) {
        this.page.set(null);
        if (!intake?.ok && [401, 403, 404].includes(response?.status ?? 0)) this.disconnect();
        this.error.set(response?.status === 401 ? 'Sign-in failed. Check the API key.'
          : response?.status === 403 ? 'This CSM does not have access to the configured organisation.'
          : response?.status === 404 ? 'This agent is not serving the live feed. Check the API address and Platform login mode.'
          : 'The ticket feed is unavailable. Check the agent configuration and try again.');
        return;
      }
      const data = await this.parseTicketPage(response, offset);
      if (this.pending !== request) return;
      if (intake?.ok && this.resolutionOrgId() !== data.orgId) throw new Error('Organisation changed');
      if (this.resolutionOrgId() !== data.orgId) this.feedName.set(null);
      if (data.orgName?.trim()) this.feedName.set(data.orgName);
      this.resolutionOrgId.set(data.orgId);
      this.connected.set(true);
      if (expand) {
        const collected = new Map(data.tickets.map((ticket) => [ticket.id, ticket]));
        let next = data.offset + data.limit;
        let total = data.total;
        while (next < Math.min(total, data.offset + this.ticketCap, this.maxOffset + 1)) {
          const batchResponse = await this.ticketResponse(origin, next, 50, request);
          if (this.pending !== request) return;
          if ([401, 403].includes(batchResponse.status)) {
            this.disconnect();
            this.error.set('The CSM session expired or access changed. Connect again.');
            return;
          }
          if (!batchResponse.ok) throw new Error('A ticket batch could not be loaded');
          const batch = await this.parseTicketPage(batchResponse, next);
          if (this.pending !== request) return;
          if (batch.orgId !== data.orgId) throw new Error('Organisation changed');
          if (!batch.tickets.length) break;
          for (const ticket of batch.tickets) collected.set(ticket.id, ticket);
          next += batch.limit;
          total = batch.total;
        }
        data.total = total;
        data.tickets = [...collected.values()];
      }
      this.expanded.set(expand);
      this.page.set(data);
    } catch {
      if (this.pending === request) {
        if (!intakeOnly) {
          this.page.set(null);
          this.error.set('Could not load Product Support tickets. Check the local agent and retry.');
        } else this.intakeError.set('Could not refresh the local inbox. Try again.');
      }
    } finally {
      if (this.pending === request) {
        this.pending = undefined;
        this.loading.set(false);
        if (!this.connected()) this.token = '';
      }
    }
  }

  private ticketResponse(origin: string, offset: number, limit: number, request: AbortController): Promise<Response> {
    const url = new URL('/product-support/tickets', origin);
    url.searchParams.set('scope', 'month');
    url.searchParams.set('limit', String(limit));
    url.searchParams.set('offset', String(offset));
    return this.request(url, request);
  }

  private async parseTicketPage(response: Response, offset: number): Promise<TicketPage> {
    const data = await response.json() as TicketPage;
    if (!Number.isSafeInteger(data.orgId) || !Number.isSafeInteger(data.total) ||
        data.offset !== offset || !Number.isSafeInteger(data.limit) || data.limit < 1 ||
        !Array.isArray(data.tickets)) throw new Error('Unexpected ticket response');
    return data;
  }

  private request(url: URL, controller: AbortController, method = 'GET', body?: object): Promise<Response> {
    return fetch(url, {
      method,
      body: body ? JSON.stringify(body) : undefined,
      headers: { Authorization: 'Bearer ' + this.token, Accept: 'application/json',
        ...(body ? { 'Content-Type': 'application/json' } : {}) },
      credentials: 'omit', cache: 'no-store', referrerPolicy: 'no-referrer', redirect: 'error',
      signal: controller.signal,
    });
  }

  protected async acknowledge(caseId: string): Promise<void> {
    const origin = this.agentAddress();
    if (!origin || !this.token || this.loading()) return;
    const pending = new AbortController();
    this.pending = pending;
    this.loading.set(true);
    this.intakeError.set('');
    let changed = false;
    try {
      const url = new URL('/product-support/intake/' + encodeURIComponent(caseId) + '/acknowledge', origin);
      changed = (await this.request(url, pending, 'POST')).ok;
    } catch { /* Preserve existing rows; report below. */ }
    if (this.pending !== pending) return;
    this.pending = undefined;
    this.loading.set(false);
    if (changed) {
      this.resolutionRevision.update((revision) => revision + 1);
      this.loadMoreIntake(this.intakeOffset());
    } else this.intakeError.set('Could not acknowledge this ticket. Try again.');
  }

  protected async reviewFollowup(caseId: string): Promise<void> {
    this.followup.set(null);
    await this.followupRequest(caseId);
  }

  protected closeFollowup(): void {
    this.followup.set(null);
    this.followupNotice.set('');
  }

  protected async sendFollowup(): Promise<void> {
    const item = this.followup();
    if (item?.draft.canSend) await this.followupRequest(item.caseId, item.draft.reviewToken);
  }

  private async followupRequest(caseId: string, reviewToken?: string): Promise<void> {
    const origin = this.agentAddress();
    if (!origin || !this.token || this.loading()) return;
    const pending = new AbortController();
    this.pending = pending;
    this.loading.set(true);
    this.followupNotice.set('');
    let refresh = false;
    try {
      const url = new URL('/product-support/intake/' + encodeURIComponent(caseId) + '/follow-up', origin);
      const response = await this.request(url, pending, reviewToken ? 'POST' : 'GET', reviewToken ? { reviewToken } : undefined);
      if (this.pending !== pending) return;
      const payload = await response.json();
      if (this.pending !== pending) return;
      if (!response.ok) {
        this.followupNotice.set(typeof payload.detail === 'string' ? payload.detail : 'Could not load this follow-up.');
      } else if (!reviewToken) {
        this.followup.set({ caseId, draft: payload as EmailDraft });
      } else {
        this.followup.set(null);
        refresh = true;
        this.followupNotice.set(payload.status === 'sent' ? 'Follow-up email accepted by the mail server.'
          : 'Email delivery did not succeed. Check the case outbox before trying again.');
      }
    } catch {
      if (this.pending === pending) this.followupNotice.set(reviewToken
        ? 'Email status is unknown. Check the case outbox before trying again.' : 'Could not load this follow-up.');
    } finally {
      if (this.pending === pending) {
        this.pending = undefined;
        this.loading.set(false);
        if (refresh) this.loadMoreIntake(this.intakeOffset());
      }
    }
  }

  protected disconnect(): void {
    if (this.session.sandboxToken(this.agentAddress())) {
      this.session.signOutSandbox();
      this.runs.clearSessionData();
    }
    this.resetPage();
  }

  private resetPage(): void {
    this.sharedSession = false;
    this.closeFollowup();
    clearInterval(this.refreshTimer);
    this.refreshTimer = undefined;
    this.intake.set(null);
    this.intakeOffset.set(0);
    this.intakeTotal.set(null);
    this.feedName.set(null);
    this.expanded.set(false);
    this.slaRules.set([]);
    this.resolutionOrgId.set(null);
    this.caseResolution.set(null);
    this.intakeError.set('');
    this.pending?.abort();
    this.pending = undefined;
    this.token = '';
    this.page.set(null);
    this.connected.set(false);
    this.loading.set(false);
    this.error.set('');
  }

  ngOnDestroy(): void { this.resetPage(); }
}

function approvedAgentOrigin(value: string): string | null {
  try {
    const url = new URL(value);
    if (!['localhost', '127.0.0.1'].includes(url.hostname) ||
        !['http:', 'https:'].includes(url.protocol) ||
        url.username || url.password || url.pathname !== '/' || url.search || url.hash) return null;
    return url.origin;
  } catch {
    return null;
  }
}