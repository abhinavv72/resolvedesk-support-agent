import { DatePipe } from '@angular/common';
import { Component, computed, effect, inject, input, output, signal, untracked } from '@angular/core';
import { CheckStatus, CodeDevelopers, NoCodeCheck, NoCodeChecks } from '../core/models';
import { RunsService } from '../core/runs.service';

/**
 * Checks after a no-code fix (page flag or setup). The CSM applies the change, marks each check passed or
 * failed, then either marks the case fixed (the client is updated) or, when a check failed, raises a IssueTracker
 * bug for a developer who recently changed that code. Every action is a click; the service keeps the state.
 */
@Component({
  selector: 'app-no-code-checks',
  imports: [DatePipe],
  template: `
    @if (st(); as s) {
      @if (s.eligible) {
        <div class="ncc" [class.ncc-done]="!!s.resolution">
          <div class="ncc-head">
            <strong>Verify the fix</strong>
            <span class="muted small">{{ passed() }} of {{ s.checks.length }} checks passed</span>
          </div>
          <div class="ncc-bar" role="progressbar" [attr.aria-valuenow]="passed()" aria-valuemin="0"
               [attr.aria-valuemax]="s.checks.length" aria-label="Checks passed">
            <span [style.width.%]="s.checks.length ? (100 * passed()) / s.checks.length : 0"
                  [class.ncc-bar-fail]="s.anyFailed"></span>
          </div>

          <ol class="ncc-list">
            @for (c of s.checks; track c.idx) {
              <li class="ncc-item" [class.is-passed]="c.status === 'passed'" [class.is-failed]="c.status === 'failed'">
                <div class="ncc-text">
                  <span>{{ c.text }}</span>
                  @if (c.at) {
                    <span class="muted small ncc-who">{{ label(c.status) }} by {{ c.by }} · {{ c.at | date: 'd MMM, HH:mm' }}</span>
                  }
                </div>
                @if (!s.resolution) {
                  <div class="ncc-btns" role="group" [attr.aria-label]="'Result of check ' + (c.idx + 1)">
                    <button type="button" class="btn btn-s" [attr.aria-pressed]="c.status === 'passed'"
                            [class.on-pass]="c.status === 'passed'" [disabled]="busy()"
                            (click)="mark(c, c.status === 'passed' ? 'pending' : 'passed')">✓ Passed</button>
                    <button type="button" class="btn btn-s" [attr.aria-pressed]="c.status === 'failed'"
                            [class.on-fail]="c.status === 'failed'" [disabled]="busy()"
                            (click)="mark(c, c.status === 'failed' ? 'pending' : 'failed')">✗ Failed</button>
                  </div>
                }
                @if (c.status === 'failed') {
                  @if (!s.resolution) {
                    <input class="input ncc-note" type="text" maxlength="500" placeholder="What did you see? (goes into the bug)"
                           [value]="c.note" (change)="note(c, $any($event.target).value)"
                           [attr.aria-label]="'Note for check ' + (c.idx + 1)" />
                  } @else if (c.note) {
                    <div class="muted small">Note: {{ c.note }}</div>
                  }
                }
              </li>
            }
          </ol>

          @if (s.resolution; as r) {
            <div class="ncc-result" [class.ncc-result-warn]="r.kind === 'escalated' && !r.closed" role="status">
              <strong>{{ r.closed ? 'Fixed by the developer · client updated' : r.kind === 'fixed' ? 'Fixed · client updated' : 'Handed to a developer' }}</strong>
              <span class="small">{{ r.detail }} · by {{ r.by }}, {{ r.at | date: 'd MMM, HH:mm' }}</span>
              @if (r.closed) {
                <span class="small">{{ r.closed.detail }} · by {{ r.closed.by }}, {{ r.closed.at | date: 'd MMM, HH:mm' }}</span>
              }
            </div>

            @if (r.bug; as b) {
              <div class="ncc-bug">
                <div class="ncc-bug-head">
                  <a [href]="b.url" target="_blank" rel="noopener"><strong>{{ b.code }}</strong> ↗</a>
                  <span class="chip small" [class.tone-green]="b.group === 'done'" [class.tone-amber]="b.group === 'not_a_bug'">
                    {{ b.status || 'Status not read yet' }}</span>
                  @if (b.assignee) { <span class="muted small">· {{ b.assignee }}</span> }
                  @if (!r.closed) {
                    <button type="button" class="btn btn-s ncc-refresh" [disabled]="busy()" (click)="refreshBug()">
                      {{ busy() ? 'Checking…' : 'Check status now' }}</button>
                  }
                </div>
                @if (b.checkedAt && !r.closed) {
                  <span class="muted small">Read from IssueTracker {{ b.checkedAt | date: 'd MMM, HH:mm' }}. Checked again every 30 minutes.</span>
                }
                @if (!r.closed && b.group === 'open') {
                  <span class="small">The developer is working on it. When the bug is Fixed or Closed, this card lets you update the client.</span>
                }
                @if (!r.closed && b.group === 'not_a_bug') {
                  <span class="small">The developer marked it Not a Bug. Read their comments in IssueTracker before you answer the client.</span>
                }
                @if (!r.closed && b.group === 'done') {
                  <div class="ncc-panel">
                    <label class="small" for="ncc-done"><strong>The bug is {{ b.status }}. Tell the client it is fixed</strong> (edit if needed)</label>
                    <textarea id="ncc-done" class="input" rows="6" [value]="clientText() || s.clientUpdate || ''"
                              (input)="clientText.set($any($event.target).value)"></textarea>
                    <div class="ncc-actions">
                      <button type="button" class="btn btn-p" [disabled]="busy()" (click)="closeAfterBug()">Send update and close case</button>
                    </div>
                  </div>
                }
              </div>
            }
          } @else {
            <div class="ncc-actions">
              <button type="button" class="btn btn-p" [disabled]="!s.allPassed || busy()" (click)="openFixed()"
                      [title]="s.allPassed ? '' : 'Mark every check as passed first'">Mark fixed and update client</button>
              <button type="button" class="btn" [disabled]="!s.anyFailed || busy()" (click)="openStuck()"
                      [title]="s.anyFailed ? '' : 'Mark the check that failed first'">Still not fixed</button>
            </div>

            @if (panel() === 'fixed') {
              <div class="ncc-panel">
                <label class="small" for="ncc-update"><strong>Update to the client</strong> (they see this; edit if needed)</label>
                <textarea id="ncc-update" class="input" rows="7" [value]="clientText()"
                          (input)="clientText.set($any($event.target).value)"></textarea>
                <div class="ncc-actions">
                  <button type="button" class="btn btn-p" [disabled]="busy() || !clientText().trim()" (click)="sendFixed()">Send update and mark fixed</button>
                  <button type="button" class="btn" (click)="panel.set(null)">Cancel</button>
                </div>
              </div>
            }

            @if (panel() === 'stuck') {
              <div class="ncc-panel">
                @if (devs(); as d) {
                  @if (d.developers.length) {
                    <div class="small"><strong>Who recently changed this code</strong>
                      <span class="muted">(most commits in the last {{ d.days }} days)</span></div>
                    <div class="ncc-devs" role="radiogroup" aria-label="Developer to assign">
                      @for (p of d.developers; track p.name) {
                        <label class="ncc-dev" [class.is-picked]="picked() === p.name">
                          <input type="radio" name="ncc-dev" [value]="p.name" [checked]="picked() === p.name"
                                 (change)="picked.set(p.name)" />
                          <span><strong>{{ p.name }}</strong>
                            <span class="muted small">{{ p.commits }} commit{{ p.commits === 1 ? '' : 's' }} · last {{ p.lastAt | date: 'd MMM' }}</span></span>
                        </label>
                      }
                    </div>
                    <p class="muted small">A IssueTracker bug is raised on their name. Its text lists the change you made and
                      every check with its result{{ failedNotes() ? ', with your notes' : '' }}, so they do not start from zero.</p>
                    <div class="ncc-actions">
                      <button type="button" class="btn btn-p" [disabled]="busy() || !picked()" (click)="escalate()">
                        {{ busy() ? 'Raising…' : 'Raise IssueTracker bug for ' + (picked() || '…') }}</button>
                      <button type="button" class="btn" (click)="panel.set(null)">Cancel</button>
                    </div>
                  } @else {
                    <p class="small">No commits on this code in the last {{ d.days }} days. Raise the bug from the
                      IssueTracker card instead, or ask the module owner.</p>
                  }
                } @else {
                  <p class="muted small">Looking up who changed this code…</p>
                }
              </div>
            }
          }
          @if (error()) { <p class="ncc-error small" role="alert">{{ error() }}</p> }
        </div>
      }
    }
  `,
  styles: [`
    .ncc { border: 1px solid var(--line, #e3e6ef); border-radius: 12px; padding: 12px 14px; margin: 12px 0; background: var(--surface, #fff); }
    .ncc-head { display: flex; justify-content: space-between; align-items: baseline; gap: 8px; }
    .ncc-bar { height: 6px; border-radius: 3px; background: var(--line, #e3e6ef); margin: 8px 0 10px; overflow: hidden; }
    .ncc-bar span { display: block; height: 100%; background: #1f9d55; transition: width .2s; }
    .ncc-bar span.ncc-bar-fail { background: #d97706; }
    .ncc-list { list-style: none; margin: 0; padding: 0; display: grid; gap: 8px; counter-reset: ncc; }
    .ncc-item { display: grid; grid-template-columns: 1fr auto; gap: 6px 10px; align-items: start; padding: 8px 10px;
      border-radius: 8px; border: 1px solid var(--line, #e3e6ef); counter-increment: ncc; }
    .ncc-item.is-passed { background: #f0faf3; border-color: #b7e4c7; }
    .ncc-item.is-failed { background: #fff7ed; border-color: #fbd38d; }
    .ncc-text { display: grid; gap: 2px; font-size: 14px; }
    .ncc-text > span:first-child::before { content: counter(ncc) ". "; color: var(--muted, #6b7280); }
    .ncc-who { font-size: 12px; }
    .ncc-btns { display: flex; gap: 6px; }
    .btn-s { padding: 3px 10px; font-size: 13px; }
    .on-pass { background: #1f9d55; color: #fff; border-color: #1f9d55; }
    .on-fail { background: #d97706; color: #fff; border-color: #d97706; }
    .ncc-note { grid-column: 1 / -1; width: 100%; font-size: 13px; }
    .ncc-actions { display: flex; gap: 8px; flex-wrap: wrap; margin-top: 12px; }
    .ncc-panel { margin-top: 10px; padding: 10px; border-radius: 8px; background: var(--surface-2, #f7f8fb); display: grid; gap: 8px; }
    .ncc-panel textarea { width: 100%; font: inherit; font-size: 13px; }
    .ncc-devs { display: grid; gap: 6px; }
    .ncc-dev { display: flex; gap: 8px; align-items: center; padding: 6px 8px; border-radius: 8px; border: 1px solid var(--line, #e3e6ef); cursor: pointer; }
    .ncc-dev.is-picked { border-color: #4f46e5; background: #eef2ff; }
    .ncc-dev span { display: grid; }
    .ncc-result { margin-top: 12px; padding: 8px 10px; border-radius: 8px; background: #f0faf3; border: 1px solid #b7e4c7; display: grid; gap: 2px; }
    .ncc-result-warn { background: #fff7ed; border-color: #fbd38d; }
    .ncc-bug { margin-top: 10px; padding: 10px; border-radius: 8px; border: 1px solid var(--line, #e3e6ef); display: grid; gap: 6px; }
    .ncc-bug-head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
    .ncc-refresh { margin-left: auto; }
    .ncc-error { color: #b42318; margin: 8px 0 0; }
    @media (max-width: 640px) { .ncc-item { grid-template-columns: 1fr; } }
  `],
})
export class NoCodeChecksComponent {
  private readonly svc = inject(RunsService);

  readonly caseId = input.required<string>();
  readonly version = input<number>(1);
  /** The case changed (client updated or bug raised): the parent reloads it. */
  readonly changed = output<void>();
  /** Every new state, so the page's banner and step line follow the outcome. */
  readonly stateChange = output<NoCodeChecks>();

  protected readonly st = signal<NoCodeChecks | null>(null);
  protected readonly busy = signal(false);
  protected readonly error = signal('');
  protected readonly panel = signal<'fixed' | 'stuck' | null>(null);
  protected readonly clientText = signal('');
  protected readonly devs = signal<CodeDevelopers | null>(null);
  protected readonly picked = signal('');

  protected readonly passed = computed(() => (this.st()?.checks ?? []).filter((c) => c.status === 'passed').length);
  protected readonly failedNotes = computed(() => (this.st()?.checks ?? []).some((c) => c.status === 'failed' && c.note));

  constructor() {
    effect(() => {
      const s = this.st();
      if (s) untracked(() => this.stateChange.emit(s));
    });
    effect(() => {
      const id = this.caseId();
      this.version();
      untracked(() => this.load(id));
    });
  }

  protected label(s: CheckStatus): string {
    return s === 'passed' ? 'Passed' : s === 'failed' ? 'Failed' : 'Reset';
  }

  private load(id: string): void {
    this.svc.checks(id).subscribe((s) => this.st.set(s));
  }

  protected mark(c: NoCodeCheck, status: CheckStatus): void {
    this.save(c.idx, status, status === 'failed' ? c.note : '');
  }

  protected note(c: NoCodeCheck, text: string): void {
    if (text.trim() !== c.note) this.save(c.idx, 'failed', text.trim());
  }

  private save(idx: number, status: CheckStatus, note: string): void {
    this.busy.set(true);
    this.error.set('');
    this.svc.setCheck(this.caseId(), idx, status, note).subscribe({
      next: (s) => {
        this.st.set({ ...s, clientUpdate: this.st()?.clientUpdate });
        if (!s.allPassed && this.panel() === 'fixed') this.panel.set(null);
        if (!s.anyFailed && this.panel() === 'stuck') this.panel.set(null);
        this.busy.set(false);
      },
      error: (e) => this.fail(e),
    });
  }

  protected openFixed(): void {
    this.clientText.set(this.st()?.clientUpdate ?? '');
    this.panel.set('fixed');
  }

  protected sendFixed(): void {
    this.busy.set(true);
    this.error.set('');
    this.svc.markFixed(this.caseId(), this.clientText().trim()).subscribe({
      next: (r) => {
        this.st.set(r.state);
        this.panel.set(null);
        this.busy.set(false);
        this.changed.emit();
      },
      error: (e) => this.fail(e),
    });
  }

  protected openStuck(): void {
    this.panel.set('stuck');
    if (this.devs()) return;
    this.svc.checkDevelopers(this.caseId()).subscribe({
      next: (d) => {
        this.devs.set(d);
        if (d.developers.length) this.picked.set(d.developers[0].name);
      },
      error: (e) => this.fail(e),
    });
  }

  protected refreshBug(): void {
    this.busy.set(true);
    this.error.set('');
    this.svc.bugStatus(this.caseId()).subscribe({
      next: (s) => {
        this.st.set(s);
        this.busy.set(false);
      },
      error: (e) => this.fail(e),
    });
  }

  protected closeAfterBug(): void {
    const text = (this.clientText() || this.st()?.clientUpdate || '').trim();
    this.busy.set(true);
    this.error.set('');
    this.svc.closeAfterBug(this.caseId(), text).subscribe({
      next: (r) => {
        this.st.set(r.state);
        this.clientText.set('');
        this.busy.set(false);
        this.changed.emit();
      },
      error: (e) => this.fail(e),
    });
  }

  protected escalate(): void {
    this.busy.set(true);
    this.error.set('');
    this.svc.escalate(this.caseId(), this.picked()).subscribe({
      next: (r) => {
        this.busy.set(false);
        if (r.outcome !== 'created') {
          this.error.set(`No bug raised: ${r.detail}`);
          return;
        }
        this.panel.set(null);
        this.load(this.caseId());
        this.changed.emit();
      },
      error: (e) => this.fail(e),
    });
  }

  private fail(e: { error?: { detail?: string }; message?: string }): void {
    this.busy.set(false);
    this.error.set(e?.error?.detail || e?.message || 'Something went wrong. Try again.');
  }
}
