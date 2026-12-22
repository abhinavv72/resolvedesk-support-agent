import { DatePipe } from '@angular/common';
import { Component, effect, inject, input, output, signal, untracked } from '@angular/core';
import { CrConfirm } from '../core/models';
import { RunsService } from '../core/runs.service';

/** Step 1 of a change request: confirm the open questions with the client before it goes to development.
 *  The questions go where the client asked (the portal chat for chatbot cases), replies sync back, the CSM
 *  confirms, and the IssueTracker bug can then be raised for the developer. */
@Component({
  selector: 'app-cr-confirm',
  imports: [DatePipe],
  template: `
    @if (st(); as s) {
      @if (s.eligible && s.questions.length) {
        <section class="crc" aria-label="Confirm with the client">
          <div class="crc-head">
            <span class="crc-step" aria-hidden="true">1</span>
            <strong>Confirm with the client</strong>
            <span class="chip small tone-{{ s.confirmed ? 'green' : s.sent ? 'blue' : 'amber' }}">
              {{ s.confirmed ? 'Confirmed' : s.sent ? (s.allAnswered ? 'All answered' : 'Waiting for the client') : 'Not sent yet' }}
            </span>
          </div>

          @if (!s.sent) {
            <p class="small muted crc-lead">Check the questions, change any wording, then send them. Nothing goes to development until the client answers.</p>
            <ol class="crc-list">
              @for (q of draft(); track $index; let i = $index) {
                <li>
                  <textarea class="input crc-q" rows="2" [value]="q" (input)="setDraft(i, $any($event.target).value)" [attr.aria-label]="'Question ' + (i + 1)"></textarea>
                  @if (draft().length > 1) {
                    <button type="button" class="btn crc-x" (click)="removeDraft(i)" [attr.aria-label]="'Remove question ' + (i + 1)">Remove</button>
                  }
                </li>
              }
            </ol>
            <div class="crc-where small"><span aria-hidden="true">➜</span> {{ s.channel.label }}</div>
            <div class="row crc-foot">
              @if (s.channel.via === 'copy') {
                <button type="button" class="btn" (click)="copy(s)">{{ copied() ? 'Copied ✓' : 'Copy message' }}</button>
                <button type="button" class="btn btn-p" (click)="send()" [disabled]="busy()">I sent it to the client</button>
              } @else {
                <button type="button" class="btn btn-p" (click)="send()" [disabled]="busy() || !hasQuestions()">
                  {{ s.channel.via === 'chat' ? 'Send in the client chat' : 'Email to the client' }}
                </button>
              }
            </div>
          } @else {
            <p class="small muted crc-lead">
              Sent {{ s.sent.via === 'chat' ? 'in the portal chat' : s.sent.via === 'email' ? 'by email' : 'by the CSM' }}
              · {{ s.sent.at | date: 'd MMM, HH:mm' }}.
              @if (!s.confirmed) { {{ s.sent.via === 'chat' ? "The client's reply fills the answers here by itself." : 'Record the answers when the client replies.' }} }
            </p>
            <ol class="crc-list">
              @for (q of s.questions; track q.idx) {
                <li class="crc-qa">
                  <div class="crc-qtext">{{ q.text }}</div>
                  @if (s.confirmed) {
                    <div class="crc-answer">{{ q.answer }}</div>
                  } @else {
                    <textarea class="input crc-q" rows="2" placeholder="The client's answer"
                      [value]="answers()[q.idx] ?? q.answer" (input)="setAnswer(q.idx, $any($event.target).value)"
                      (blur)="saveAnswer(q.idx)" [attr.aria-label]="'Answer to question ' + (q.idx + 1)"></textarea>
                    @if (q.answeredBy === 'client') { <span class="muted small">From the client's reply</span> }
                  }
                </li>
              }
            </ol>
            @if (!s.confirmed && s.replies.length) {
              <details class="small crc-replies">
                <summary>Client replies ({{ s.replies.length }})</summary>
                @for (m of s.replies; track m.at) { <p>“{{ m.text }}” <span class="muted">· {{ m.at | date: 'd MMM, HH:mm' }}</span></p> }
              </details>
            }
            @if (s.confirmed) {
              <div class="crc-done small"><span aria-hidden="true">✓</span> Confirmed {{ s.confirmed.at | date: 'd MMM, HH:mm' }}. Raise the IssueTracker bug for the developer below.</div>
            } @else {
              <div class="row crc-foot">
                <button type="button" class="btn btn-p" (click)="confirm()" [disabled]="busy() || !allFilled(s)">Confirmed: ready for the developer</button>
              </div>
            }
          }
          @if (error()) { <p class="small" role="alert" style="color: #b42318; margin: 6px 0 0">{{ error() }}</p> }
        </section>
      }
    }
  `,
  styles: [`
    .crc { border: 1px solid #c7d7fe; background: #f5f8ff; border-radius: 12px; padding: 14px 16px; margin: 0 0 14px; }
    .crc-head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
    .crc-head .chip { margin-left: auto; }
    .crc-step { width: 22px; height: 22px; border-radius: 50%; background: var(--ink); color: #fff; display: grid; place-items: center; font-size: 12px; font-weight: 700; }
    .crc-lead { margin: 6px 0 10px; }
    .crc-list { margin: 0; padding-left: 20px; display: flex; flex-direction: column; gap: 10px; }
    .crc-list li { display: flex; flex-direction: column; gap: 4px; }
    .crc-q { min-height: 44px; line-height: 1.4; }
    .crc-x { align-self: flex-start; font-size: 12px; min-height: 28px; padding: 0 10px; }
    .crc-qtext { font-size: 14px; font-weight: 600; color: var(--ink); }
    .crc-answer { font-size: 14px; padding: 6px 10px; border-radius: 8px; background: #fff; border: 1px solid var(--border); }
    .crc-where { margin: 10px 0 0; color: var(--blue-ink); }
    .crc-foot { margin-top: 12px; justify-content: flex-end; gap: 8px; }
    .crc-replies { margin-top: 10px; }
    .crc-done { margin-top: 10px; padding: 8px 12px; border-radius: 8px; background: var(--green-soft); color: var(--green-ink); }
  `],
})
export class CrConfirmComponent {
  private readonly svc = inject(RunsService);
  readonly caseId = input.required<string>();
  readonly version = input<number>(1);
  /** Tells the page when the client confirmed, so it can offer the IssueTracker bug. */
  readonly confirmedChange = output<boolean>();

  protected readonly st = signal<CrConfirm | null>(null);
  protected readonly draft = signal<string[]>([]);
  protected readonly answers = signal<Record<number, string | undefined>>({});
  protected readonly busy = signal(false);
  protected readonly copied = signal(false);
  protected readonly error = signal<string | null>(null);

  constructor() {
    effect(() => {
      const id = this.caseId();
      this.version();
      untracked(() => this.load(id));
    });
  }

  private load(id: string): void {
    this.svc.crConfirm(id).subscribe((s) => this.set(s));
  }

  private set(s: CrConfirm | null): void {
    this.st.set(s);
    if (s?.eligible && !s.sent) this.draft.set(s.questions.map((q) => q.text));
    this.answers.set({});
    this.confirmedChange.emit(!!s?.confirmed);
  }

  protected setDraft(i: number, v: string): void { this.draft.update((d) => d.map((q, j) => (j === i ? v : q))); }
  protected removeDraft(i: number): void { this.draft.update((d) => d.filter((_, j) => j !== i)); }
  protected hasQuestions(): boolean { return this.draft().some((q) => q.trim()); }
  protected setAnswer(i: number, v: string): void { this.answers.update((a) => ({ ...a, [i]: v })); }
  protected allFilled(s: CrConfirm): boolean {
    return s.questions.every((q) => ((this.answers()[q.idx] ?? q.answer) || '').trim());
  }

  protected copy(s: CrConfirm): void {
    const text = s.message.replace(/(?:^|\n)\d+\. .*(?:\n\d+\. .*)*/m, '\n' + this.draft().filter((q) => q.trim()).map((q, i) => `${i + 1}. ${q}`).join('\n'));
    navigator.clipboard?.writeText(text).then(() => { this.copied.set(true); setTimeout(() => this.copied.set(false), 1800); });
  }

  protected send(): void {
    this.run(this.svc.crSend(this.caseId(), this.draft().filter((q) => q.trim())));
  }

  protected saveAnswer(i: number): void {
    const v = this.answers()[i];
    const q = this.st()?.questions.find((x) => x.idx === i);
    if (v === undefined || v.trim() === (q?.answer ?? '').trim()) return;
    this.svc.crAnswer(this.caseId(), i, v).subscribe({
      next: (s) => this.st.set(s),
      error: (e) => this.error.set(e?.error?.detail ?? 'Could not save the answer.'),
    });
  }

  protected confirm(): void {
    const pending = Object.entries(this.answers()).filter((e): e is [string, string] => e[1] !== undefined);
    if (!pending.length) { this.run(this.svc.crConfirmDone(this.caseId())); return; }
    // save typed answers first, then confirm
    this.busy.set(true);
    let left = pending.length;
    for (const [i, v] of pending) {
      this.svc.crAnswer(this.caseId(), +i, v).subscribe({
        next: () => { if (--left === 0) { this.busy.set(false); this.run(this.svc.crConfirmDone(this.caseId())); } },
        error: (e) => { this.busy.set(false); this.error.set(e?.error?.detail ?? 'Could not save the answers.'); },
      });
    }
  }

  private run(obs: ReturnType<RunsService['crConfirmDone']>): void {
    this.busy.set(true);
    this.error.set(null);
    obs.subscribe({
      next: (s) => { this.busy.set(false); this.set(s); },
      error: (e) => { this.busy.set(false); this.error.set(e?.error?.detail ?? 'Something went wrong.'); },
    });
  }
}
