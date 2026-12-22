import { DatePipe } from '@angular/common';
import { Component, effect, input, output, signal, untracked } from '@angular/core';
import { friendlyOrganisationText } from '../core/organisation-label';
import { CaseResolution, failureMessage, ResolutionChange, ResolutionRequest } from './resolution.models';

@Component({
  selector: 'app-case-resolution',
  imports: [DatePipe],
  templateUrl: './case-resolution.component.html',
  styleUrl: './resolution.scss',
})
export class CaseResolutionComponent {
  readonly caseId = input.required<string>();
  readonly orgId = input.required<number>();
  readonly orgName = input.required<string>();
  readonly request = input.required<ResolutionRequest>();
  readonly sourceVersion = input<string | number>(0);
  readonly clientResponse = input<string | null>(null);
  readonly changed = output<void>();
  readonly state = signal<CaseResolution | null>(null);
  protected readonly busy = signal(false);
  protected readonly error = signal('');
  protected readonly notice = signal('');
  protected readonly note = signal('');
  protected readonly verified = signal(false);
  protected readonly draftTitle = signal<string | null>(null);
  protected readonly draftDescription = signal<string | null>(null);
  protected readonly reference = signal('');
  protected readonly duplicate = signal<string | null>(null);
  protected readonly edit = signal<'resolve' | 'still_exists' | 'escalate' | null>(null);
  protected readonly actionLabels: Partial<Record<string, string>> = {
    start: 'Troubleshooting started', complete_step: 'Troubleshooting step completed',
    resolve: 'Verified resolution recorded', still_exists: 'Issue still occurs',
    escalate: 'Developer escalation recorded', link_duplicate: 'Existing issue linked',
  };
  private readonly revision = signal(0);
  private active?: AbortController;

  constructor() {
    effect((cleanup) => {
      const id = this.caseId();
      const request = this.request();
      const orgId = this.orgId();
      this.revision();
      this.sourceVersion();
      const controller = new AbortController();
      this.active = controller;
      cleanup(() => { controller.abort(); this.active?.abort(); });
      untracked(() => {
        this.state.set(null);
        this.notice.set('');
        this.draftTitle.set(null);
        this.draftDescription.set(null);
        this.clearForm();
        void this.load(id, orgId, request, controller);
      });
    });
  }

  protected clearForm(): void {
    this.edit.set(null);
    this.duplicate.set(null);
    this.note.set('');
    this.verified.set(false);
    this.reference.set('');
  }

  protected refresh(): void { this.revision.update((value) => value + 1); }

  private async load(id: string, orgId: number, request: ResolutionRequest, controller: AbortController): Promise<void> {
    this.busy.set(true);
    this.error.set('');
    try {
      const state = await request<CaseResolution>(this.path(id), controller.signal);
      if (!controller.signal.aborted && state.orgId === orgId) this.state.set(state);
      else if (!controller.signal.aborted) this.error.set("The agent returned a different organisation. No details were shown.");
    } catch (error) {
      if (!controller.signal.aborted) this.error.set(failureMessage(error, 'Could not load this case resolution.'));
    } finally {
      if (!controller.signal.aborted) this.busy.set(false);
    }
  }

  protected async change(change: ResolutionChange): Promise<void> {
    if (this.busy() || !this.state()) return;
    const controller = new AbortController();
    this.active = controller;
    this.busy.set(true);
    this.error.set('');
    this.notice.set('');
    try {
      const state = await this.request()<CaseResolution>(this.path(this.caseId()), controller.signal, change);
      if (controller.signal.aborted) return;
      if (state.orgId !== this.orgId()) {
        this.state.set(null);
        this.error.set("The agent returned a different organisation. No details were shown.");
        return;
      }
      this.state.set(state);
      this.notice.set((this.actionLabels[change.action] ?? 'Resolution updated') + '.');
      this.clearForm();
      this.changed.emit();
    } catch (error) {
      if (!controller.signal.aborted) this.error.set(failureMessage(error, 'Could not record the action. Refresh this case before trying again.'));
    } finally {
      if (!controller.signal.aborted) this.busy.set(false);
    }
  }

  protected save(): void {
    const action = this.edit();
    if (!action) return;
    const note = this.note().trim();
    if (action === 'resolve' && (note.length < 10 || !this.verified())) return;
    const developerRef = this.reference().trim();
    if (action === 'escalate' && developerRef && !/^[A-Za-z0-9][A-Za-z0-9#._-]{0,79}$/.test(developerRef)) return;
    void this.change({ action, note, ...(action === 'resolve' ? { verified: true } : {}),
      ...(action === 'escalate' && developerRef ? { developerRef } : {}) });
  }

  protected async copyDraft(title: string, description: string): Promise<void> {
    const id = this.caseId();
    try {
      await navigator.clipboard.writeText(title + '\n\n' + description);
      if (this.caseId() === id) this.notice.set('Developer draft copied. No ticket was created.');
    } catch {
      if (this.caseId() === id) this.notice.set('Clipboard unavailable. Select the draft text to copy it manually.');
    }
  }

  protected async copyCustomerResponse(response: string): Promise<void> {
    const id = this.caseId();
    try {
      await navigator.clipboard.writeText(response);
      if (this.caseId() === id) this.notice.set('Customer response copied. Nothing was sent.');
    } catch {
      if (this.caseId() === id) this.notice.set('Clipboard unavailable. Open the existing report to copy the customer response.');
    }
  }

  protected draftText(value: string): string {
    return friendlyOrganisationText(value, this.orgName(), this.orgId());
  }

  private path(caseId: string): string { return '/cases/' + encodeURIComponent(caseId) + '/resolution'; }
}