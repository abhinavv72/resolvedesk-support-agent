import { DecimalPipe } from '@angular/common';
import { Component, computed, effect, input, signal, untracked } from '@angular/core';
import { failureMessage, Organisation, ResolutionRequest, ResolutionSummary } from './resolution.models';

const CATEGORY_LABELS: Record<string, string> = {
  configuration: 'Configuration or setup', access: 'Permission or access', suspected_defect: 'Suspected product defect',
  data_migration: 'Data or migration', requirement_gap: 'Requirement or communication gap',
  expected_behaviour: 'Expected behaviour', known_issue: 'Known issue', infrastructure: 'Infrastructure',
  insufficient_information: 'Insufficient information',
};

@Component({
  selector: 'app-resolution-summary',
  imports: [DecimalPipe],
  templateUrl: './summary.component.html',
  styleUrl: './resolution.scss',
})
export class ResolutionSummaryComponent {
  readonly organisations = input.required<Organisation[]>();
  readonly request = input.required<ResolutionRequest>();
  readonly revision = input(0);
  protected readonly result = signal<ResolutionSummary | null>(null);
  protected readonly error = signal('');
  protected readonly loading = signal(false);
  protected readonly opened = signal(false);
  protected readonly categoryOptions = Object.entries(CATEGORY_LABELS);
  protected readonly categoryLabel = (name: string) => CATEGORY_LABELS[name] ?? name;
  protected readonly pickedOrg = signal<number | null>(null);
  protected readonly currentOrg = computed(() => {
    const list = this.organisations();
    return list.find((org) => org.id === this.pickedOrg()) ?? list[0];
  });
  private readonly filters = signal<Record<string, string>>({});
  private readonly refreshCount = signal(0);

  constructor() {
    effect((cleanup) => {
      const org = this.currentOrg();
      const open = this.opened();
      const request = this.request();
      const filters = this.filters();
      this.revision();
      this.refreshCount();
      untracked(() => {
        this.result.set(null);
        this.error.set('');
        this.loading.set(false);
      });
      if (!open || !org) return;
      const pending = new AbortController();
      cleanup(() => pending.abort());
      untracked(() => void this.load(org.id, filters, request, pending.signal));
    });
  }

  protected apply(module: string, category: string, fromDate: string, toDate: string, resolutionType: string): void {
    if (fromDate && toDate && fromDate > toDate) {
      this.error.set('The start date must be on or before the end date.');
      return;
    }
    this.filters.set({ module: module.trim(), category, fromDate, toDate, resolutionType });
  }

  protected minutes(value: number | null): string {
    return value == null ? 'Not measured' : value.toLocaleString(undefined, { maximumFractionDigits: 2 }) + ' min';
  }

  protected refresh(): void { this.refreshCount.update((n) => n + 1); }

  private async load(orgId: number, filters: Record<string, string>, request: ResolutionRequest, signal: AbortSignal): Promise<void> {
    this.loading.set(true);
    const query = new URLSearchParams({ orgId: String(orgId) });
    for (const [field, value] of Object.entries(filters)) if (value) query.set(field, value);
    try {
      const result = await request<ResolutionSummary>('/resolution/summary?' + query.toString(), signal);
      if (!signal.aborted && result.orgId === orgId) this.result.set(result);
      else if (!signal.aborted) this.error.set('The agent returned a different organisation. No metrics were shown.');
    } catch (error) {
      if (!signal.aborted) this.error.set(failureMessage(error, 'Could not load the resolution summary.'));
    } finally {
      if (!signal.aborted) this.loading.set(false);
    }
  }
}