import { HttpHeaders } from '@angular/common/http';
import { Observable } from 'rxjs';

/**
 * Read a Server-Sent Events stream (`GET /cases/{id}/events`) using fetch + ReadableStream so custom
 * auth headers (`X-Demo-User` or `Authorization: Bearer ...`) work in every AUTH_MODE.
 * Emits each `event: case` payload and completes on `event: end`.
 */
export function streamCaseEvents<T>(url: string, headers: HttpHeaders): Observable<T> {
  return new Observable<T>((observer) => {
    const controller = new AbortController();
    const hdrs: Record<string, string> = { Accept: 'text/event-stream' };
    for (const k of headers.keys()) {
      const v = headers.get(k);
      if (v) hdrs[k] = v;
    }

    (async () => {
      try {
        const res = await fetch(url, { headers: hdrs, signal: controller.signal });
        if (!res.ok || !res.body) {
          throw new Error(`SSE HTTP ${res.status}`);
        }
        const reader = res.body.getReader();
        const decoder = new TextDecoder();
        let buffer = '';
        let eventName = 'message';
        let dataLines: string[] = [];

        const dispatch = () => {
          if (!dataLines.length) {
            eventName = 'message';
            return;
          }
          const raw = dataLines.join('\n');
          const kind = eventName;
          eventName = 'message';
          dataLines = [];
          if (kind === 'end') {
            observer.complete();
            controller.abort();
            return;
          }
          if (kind === 'case' || kind === 'message') {
            observer.next(JSON.parse(raw) as T);
          }
        };

        while (!controller.signal.aborted) {
          const { value, done } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true }).replace(/\r\n?/g, '\n');
          let nl: number;
          while ((nl = buffer.indexOf('\n')) >= 0) {
            const line = buffer.slice(0, nl);
            buffer = buffer.slice(nl + 1);
            if (!line) {
              dispatch();
              if (controller.signal.aborted) return;
              continue;
            }
            if (line.startsWith(':')) continue;
            if (line.startsWith('event:')) {
              eventName = line.slice(6).trim();
            } else if (line.startsWith('data:')) {
              dataLines.push(line.slice(5).trimStart());
            }
          }
        }
        dispatch();
        observer.complete();
      } catch (err) {
        if (!controller.signal.aborted) {
          observer.error(err);
        }
      }
    })();

    return () => controller.abort();
  });
}
