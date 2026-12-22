import { HttpClient } from '@angular/common/http';
import { Component, OnInit, computed, inject, signal } from '@angular/core';
import { API_BASE } from '../core/config';
import { organisationLabel } from '../core/organisation-label';
import { SessionService } from '../core/session.service';

/** One row of GET /ticket-queue: a Product Support ticket with its place and why it has it. */
interface QueueRow {
  ticketId: number;
  reference: string;
  rank: number;
  score: number;
  title: string;
  client: string;
  module: string;
  status: string;
  severity: string | null;
  reasons: string[];
  action: string;
  ballWith: string;
  assignee: string;
  override: { direction: 'top' | 'lower'; reason: string } | null;
}

@Component({
  selector: 'app-queue',
  templateUrl: './queue.component.html',
})
export class QueueComponent implements OnInit {
  private readonly http = inject(HttpClient);
  private readonly session = inject(SessionService);

  protected readonly rows = signal<QueueRow[]>([]);
  protected readonly loading = signal(true);
  protected readonly error = signal<string | null>(null);
  protected readonly client = signal('');
  protected readonly clients = computed(() =>
    [...new Set([...Object.values(this.session.clientNames()), ...this.rows().map((r) => r.client)])].sort());
  protected readonly shown = computed(() => this.rows().filter((r) => !this.client() || r.client === this.client()));
  /** The ticket whose override form is open. */
  protected readonly editing = signal<number | null>(null);
  protected readonly reason = signal('');

  ngOnInit(): void {
    this.load();
  }

  protected load(): void {
    this.http.get<QueueRow[]>(`${API_BASE}/ticket-queue?scope=month`, { headers: this.session.headers() }).subscribe({
      next: (rows) => {
        this.rows.set(rows.map((row) => ({ ...row, client: organisationLabel(row.client) })));
        this.loading.set(false);
        this.error.set(null);
      },
      error: () => {
        this.loading.set(false);
        this.error.set('The queue could not be read. Check that the agent service can reach the Platform database.');
      },
    });
  }

  protected edit(id: number): void {
    this.editing.set(this.editing() === id ? null : id);
    this.reason.set('');
  }

  protected override(id: number, direction: 'top' | 'lower' | 'none'): void {
    this.http
      .post(`${API_BASE}/ticket-queue/${id}/override`, { direction, reason: this.reason() }, { headers: this.session.headers() })
      .subscribe({
        next: () => {
          this.editing.set(null);
          this.load();
        },
        error: () => this.error.set('The change was not saved.'),
      });
  }
}
