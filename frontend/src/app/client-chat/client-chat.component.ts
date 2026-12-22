import { Component, OnDestroy, computed, effect, inject, input, signal, untracked } from '@angular/core';
import { Router } from '@angular/router';
import { Subscription } from 'rxjs';
import { Stage } from '../core/models';
import { SessionService } from '../core/session.service';
import { ClientCaseView, ClientChatService } from './client-chat.service';

const STOP: Stage[] = ['done', 'failed', 'change_request', 'cancelled'];

/** Plain words for the client; never internal detail. */
function clientStatus(stage: Stage): { label: string; tone: string } {
  switch (stage) {
    case 'needs_input':
      return { label: 'We need your reply', tone: 'amber' };
    case 'awaiting_confirmation':
      return { label: 'Please confirm your ticket', tone: 'amber' };
    case 'done':
      return { label: 'Update available', tone: 'green' };
    case 'failed':
      return { label: 'Something went wrong. Your support team will follow up.', tone: 'red' };
    case 'cancelled':
      return { label: 'No ticket created', tone: 'grey' };
    case 'change_request':
      return { label: 'Request received', tone: 'grey' };
    default:
      return { label: "We're looking into it", tone: 'violet' };
  }
}

/**
 * Flow A (CONTEXT.md "Entry flows"): the client reports in the chat, answers the support assistant's
 * questions, then confirms "Create ticket?" so our service creates the Service Alert ticket as the client.
 * Everything shown comes from the client view of the API; text is rendered with interpolation only.
 */
@Component({
  selector: 'app-client-chat',
  templateUrl: './client-chat.component.html',
  styleUrl: './client-chat.component.scss',
})
export class ClientChatComponent implements OnDestroy {
  /** Route param :id (component input binding). Empty on /chat (new report). */
  readonly id = input<string | undefined>(undefined);

  private readonly api = inject(ClientChatService);
  private readonly router = inject(Router);
  protected readonly session = inject(SessionService);

  protected readonly view = signal<ClientCaseView | null>(null);
  protected readonly error = signal<string | null>(null);
  protected readonly busy = signal(false);
  protected readonly newText = signal('');
  protected readonly demoCase = signal<'' | 'A' | 'B'>('');
  protected readonly reply = signal('');
  protected readonly title = signal('');
  protected readonly description = signal('');
  protected readonly ticketError = signal<string | null>(null);
  private sub?: Subscription;
  private draftLoadedFor: string | null = null;

  protected readonly status = computed(() => {
    const v = this.view();
    return v ? clientStatus(v.stage) : null;
  });
  protected readonly needsConfirm = computed(() => {
    const v = this.view();
    return !!v && v.stage === 'awaiting_confirmation' && !!v.ticket && ['draft', 'failed'].includes(v.ticket.status);
  });
  protected readonly isMockTicket = computed(() => (this.view()?.ticket?.ticketId ?? '').startsWith('SA-MOCK-'));

  constructor() {
    effect(() => {
      const id = this.id();
      untracked(() => this.watch(id));
    });
  }

  ngOnDestroy(): void {
    this.sub?.unsubscribe();
  }

  protected who(author: string, onBehalfOf: boolean): string {
    if (author === 'client') return 'You';
    if (author === 'client_bot') return 'Support assistant';
    return onBehalfOf ? 'Support team (recorded from your call)' : 'Support team';
  }

  protected startReport(): void {
    const text = this.newText().trim();
    if (!text) {
      this.error.set('Describe the problem first.');
      return;
    }
    // Not known yet: the service fills in the signed-in user's organisation.
    const orgId = this.session.me()?.orgIds?.[0];
    this.busy.set(true);
    this.error.set(null);
    this.api.start(orgId, text, this.demoCase() || null).subscribe({
      next: ({ caseId }) => {
        this.busy.set(false);
        this.newText.set('');
        void this.router.navigate(['/chat', caseId]);
      },
      error: (e) => this.fail(e, "We couldn't send your report."),
    });
  }

  protected sendReply(): void {
    const id = this.id();
    const text = this.reply().trim();
    if (!id || !text) return;
    this.busy.set(true);
    const stage = this.view()?.stage;
    const req$ = stage && STOP.includes(stage) ? this.api.followUp(id, text) : this.api.send(id, text);
    req$.subscribe({
      next: () => {
        this.busy.set(false);
        this.reply.set('');
        this.watch(id);
      },
      error: (e) => this.fail(e, "We couldn't send your reply. Your text is still here."),
    });
  }

  protected answerTicket(confirm: boolean): void {
    const id = this.id();
    if (!id) return;
    const d = this.view()?.ticket?.draft;
    const edits: { title?: string; description?: string } = {};
    if (confirm && d) {
      if (this.title().trim() && this.title().trim() !== d.title) edits.title = this.title().trim();
      if (this.description().trim() && this.description().trim() !== d.description) edits.description = this.description().trim();
    }
    this.busy.set(true);
    this.ticketError.set(null);
    this.api.confirm(id, confirm, Object.keys(edits).length ? edits : undefined).subscribe({
      next: () => {
        this.busy.set(false);
        this.watch(id);
      },
      error: (e: { error?: { detail?: string } }) => {
        this.busy.set(false);
        this.ticketError.set(e?.error?.detail ?? "The ticket wasn't created. Please try again.");
      },
    });
  }

  /** Ctrl+Enter sends. */
  protected onReportKey(ev: KeyboardEvent): void {
    if (ev.key === 'Enter' && (ev.ctrlKey || ev.metaKey)) {
      ev.preventDefault();
      this.startReport();
    }
  }

  protected onReplyKey(ev: KeyboardEvent): void {
    if (ev.key === 'Enter' && (ev.ctrlKey || ev.metaKey)) {
      ev.preventDefault();
      this.sendReply();
    }
  }

  private watch(id: string | undefined): void {
    this.sub?.unsubscribe();
    this.view.set(id ? this.view() : null);
    if (!id) return;
    this.sub = this.api.watch(id, STOP).subscribe({
      next: (v) => {
        this.view.set(v);
        this.error.set(null);
        if (v.ticket?.draft && this.draftLoadedFor !== id) {
          this.draftLoadedFor = id;
          this.title.set(v.ticket.draft.title);
          this.description.set(v.ticket.draft.description);
        }
      },
      error: (e) => this.fail(e, "We couldn't load your case."),
    });
  }

  private fail(e: { status?: number }, message: string): void {
    this.busy.set(false);
    this.error.set(e?.status === 0 ? `${message} The support service isn't reachable.` : message);
  }
}
