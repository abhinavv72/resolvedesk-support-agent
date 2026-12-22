import { HttpClient } from '@angular/common/http';
import { Injectable, inject } from '@angular/core';
import { Observable, catchError, switchMap, takeWhile, timer } from 'rxjs';
import { API_BASE, POLL_MS } from '../core/config';
import { SessionService } from '../core/session.service';
import { Stage, TicketInfo } from '../core/models';
import { streamCaseEvents } from '../core/sse';

/** What GET /cases/{id} returns to a client (CONTEXT.md, "Client view"). Nothing internal. */
export interface ClientCaseView {
  caseId: string;
  stage: Stage;
  title: string;
  intake: { text: string };
  messages: { id: string; author: 'client' | 'client_bot' | 'csm'; onBehalfOf: boolean; text: string; at: string }[];
  questions: { text: string; answer: string | null }[];
  report: { clientMd: string };
  ticket: Pick<TicketInfo, 'status' | 'ticketId' | 'draft'> | null;
}

export interface ConfirmResult {
  status: 'created' | 'declined';
  ticketId: string | null;
  stage: Stage;
}

/** Flow A: the client's chat with the support agent (CONTEXT.md "Entry flows"). */
@Injectable({ providedIn: 'root' })
export class ClientChatService {
  private readonly http = inject(HttpClient);
  private readonly session = inject(SessionService);

  start(orgId: number | undefined, text: string, demoCase: 'A' | 'B' | null): Observable<{ caseId: string }> {
    const body: Record<string, unknown> = { orgId, reporter: 'Client user', channel: 'portal', onBehalfOf: false, text };
    if (demoCase) body['demoCase'] = demoCase;
    return this.http.post<{ caseId: string }>(`${API_BASE}/cases`, body, { headers: this.session.headers() });
  }

  get(id: string): Observable<ClientCaseView> {
    return this.http.get<ClientCaseView>(`${API_BASE}/cases/${encodeURIComponent(id)}`, { headers: this.session.headers() });
  }

  send(id: string, text: string): Observable<unknown> {
    return this.http.post(`${API_BASE}/cases/${encodeURIComponent(id)}/client-messages`, { text }, { headers: this.session.headers() });
  }

  followUp(id: string, text: string): Observable<unknown> {
    return this.http.post(`${API_BASE}/cases/${encodeURIComponent(id)}/follow-up`, { text }, { headers: this.session.headers() });
  }

  watch(id: string, stopStages: Stage[]): Observable<ClientCaseView> {
    const poll = () =>
      timer(0, POLL_MS).pipe(
        switchMap(() => this.get(id)),
        takeWhile((v) => !stopStages.includes(v.stage), true),
      );
    return streamCaseEvents<ClientCaseView>(
      `${API_BASE}/cases/${encodeURIComponent(id)}/events`,
      this.session.headers(),
    ).pipe(catchError(() => poll()));
  }

  confirm(id: string, confirm: boolean, edits?: { title?: string; description?: string }): Observable<ConfirmResult> {
    return this.http.post<ConfirmResult>(
      `${API_BASE}/cases/${encodeURIComponent(id)}/ticket/confirm`,
      edits ? { confirm, edits } : { confirm },
      { headers: this.session.headers() },
    );
  }
}
