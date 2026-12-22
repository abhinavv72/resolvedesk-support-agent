import { DatePipe } from '@angular/common';
import { Component, computed, effect, inject, input, output, signal, untracked } from '@angular/core';
import { RunsService } from '../core/runs.service';
import { SupportCase, VerdictKind, WhyCategory } from '../core/models';

const VERDICT_TONE: Record<VerdictKind, string> = {
  setup: 'green', code: 'violet', data: 'amber', change_request: 'blue', not_sure: 'grey',
};
const WHY_TONE: Record<WhyCategory, string> = {
  dev_miss: 'red', qa_miss: 'amber', miscommunication: 'blue', new_request: 'blue', setup: 'green', data: 'amber',
  not_released: 'violet', unknown: 'grey',
};
const TERMINAL = ['done', 'failed', 'change_request', 'cancelled', 'awaiting_confirmation', 'needs_input'];

/** The CSM's part of a case: the five-line card, steps to reproduce and any existing internal developer notes. */
@Component({
  selector: 'app-csm-panel',
  imports: [DatePipe],
  templateUrl: './csm-panel.component.html',
})
export class CsmPanelComponent {
  readonly run = input.required<SupportCase>();
  /** Something changed on the case: the page reloads it. */
  readonly changed = output<void>();
  /** A message for the page's notice line. */
  readonly notice = output<string>();

  private readonly svc = inject(RunsService);

  protected readonly card = computed(() => this.run().csmCard ?? null);
  protected readonly thread = computed(() => this.run().devThread ?? []);
  protected readonly steps = computed(() => this.run().stepsToReproduce ?? []);
  protected readonly canReanalyse = computed(() => TERMINAL.includes(this.run().stage));

  protected readonly editingSteps = signal(false);
  protected readonly stepsText = signal('');
  protected readonly busy = signal<'steps' | null>(null);

  constructor() {
    effect(() => {
      this.run().caseId; // a different case: close the editors
      untracked(() => this.editingSteps.set(false));
    });
  }

  protected verdictTone(kind: VerdictKind): string { return VERDICT_TONE[kind] ?? 'grey'; }
  protected whyTone(cat: WhyCategory): string { return WHY_TONE[cat] ?? 'grey'; }

  protected editSteps(): void {
    this.stepsText.set(this.steps().join('\n'));
    this.editingSteps.set(true);
  }

  protected saveSteps(reanalyse: boolean): void {
    const id = this.run().caseId;
    const steps = this.stepsText().split('\n').map((s) => s.replace(/^\s*\d+[.)]\s*/, '').trim()).filter(Boolean);
    this.busy.set('steps');
    this.svc.setSteps(id, steps).subscribe({
      next: () => {
        if (!reanalyse) { this.done('Steps to reproduce saved.'); this.editingSteps.set(false); return; }
        this.svc.reanalyse(id).subscribe({
          next: () => { this.done('Steps saved. Re-analysing the case with them.'); this.editingSteps.set(false); },
          error: (e) => this.failed(e, 'Steps saved, but the re-analysis did not start.'),
        });
      },
      error: (e) => this.failed(e, 'Could not save the steps.'),
    });
  }

  private done(message: string): void {
    this.busy.set(null);
    this.notice.emit(message);
    this.changed.emit();
  }

  private failed(e: { error?: { detail?: unknown } } | undefined, fallback: string): void {
    this.busy.set(null);
    const detail = e?.error?.detail;
    this.notice.emit(typeof detail === 'string' ? detail : fallback);
  }
}
