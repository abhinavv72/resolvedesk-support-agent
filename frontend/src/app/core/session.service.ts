import { HttpClient, HttpHeaders } from '@angular/common/http';
import { Injectable, computed, inject, signal } from '@angular/core';
import { Observable, catchError, of, shareReplay, tap } from 'rxjs';
import { API_BASE, DEMO_ROLE, ORG_NAMES, USE_MOCKS } from './config';
import { organisationLabel, UNKNOWN_ORGANISATION } from './organisation-label';
import { ClientOrg, DemoUser, Me } from './models';

const STORAGE_KEY = 'platform-support.demoUser';

/**
 * Who is using the portal. Calls GET /me once and caches it. In AUTH_MODE=demo the service picks
 * the user from the X-Demo-User header, so the sidebar's "Demo user" switch changes it. Demo only.
 */
@Injectable({ providedIn: 'root' })
export class SessionService {
  private readonly http = inject(HttpClient);

  readonly demoUser = signal<DemoUser>(readStoredUser());
  readonly me = signal<Me | null>(null);
  readonly error = signal<string | null>(null);
  readonly isCsm = computed(() => this.me()?.role === 'csm');
  /** Display name per client organisation (GET /clients, CSM only). */
  readonly clientNames = signal<Record<number, string>>({});

  private request$: Observable<Me | null> | null = null;
  private readonly sandbox = signal('');
  readonly sandboxConnected = computed(() => this.sandbox() !== '');
  private generation = 0;

  /** Memory only, and only for the exact loopback API used by Runs and Case Detail. */
  async useSandboxCsm(origin: string, token: string, signal: AbortSignal): Promise<boolean> {
    if (origin !== API_BASE || USE_MOCKS) return false;
    const started = this.generation;
    const response = await fetch(new URL('/me', origin), {
      headers: { Authorization: 'Bearer ' + token, Accept: 'application/json' },
      credentials: 'omit', cache: 'no-store', referrerPolicy: 'no-referrer', redirect: 'error', signal,
    });
    if (!response.ok) return false;
    const user = await response.json() as Me;
    if (signal.aborted || started !== this.generation || user.role !== 'csm' || !Array.isArray(user.orgIds)) return false;
    this.generation++;
    this.sandbox.set(token);
    this.request$ = null;
    this.clientNames.set({});
    this.me.set(user);
    this.error.set(null);
    this.loadClientNames();
    return true;
  }

  sandboxToken(origin: string | null): string {
    return origin === API_BASE ? this.sandbox() : '';
  }

  signOutSandbox(): void {
    this.generation++;
    this.sandbox.set('');
    this.request$ = null;
    this.clientNames.set({});
    this.me.set(null);
    this.error.set(null);
  }

  requestHeaders(): Record<string, string> {
    const token = this.sandbox();
    return token ? { Authorization: 'Bearer ' + token } : { 'X-Demo-User': this.demoUser() };
  }

  headers(): HttpHeaders {
    return new HttpHeaders(this.requestHeaders());
  }

  /** GET /me, once per demo user. Emits null (and sets error) when the service can't be reached. */
  load(): Observable<Me | null> {
    if (this.me()) return of(this.me());
    const started = this.generation;
    this.request$ ??= (USE_MOCKS ? of(this.mockMe()) : this.http.get<Me>(`${API_BASE}/me`, { headers: this.headers() })).pipe(
      tap((me) => {
        if (started !== this.generation) return;
        this.me.set(me);
        this.error.set(null);
        if (me.role === 'csm' && !USE_MOCKS) this.loadClientNames();
      }),
      catchError((err: { status?: number }) => {
        if (started !== this.generation) return of(this.me());
        this.error.set(
          err.status === 0
            ? `Couldn't reach the agent service at ${API_BASE}. Start it, then reload.`
            : `The agent service refused the sign-in (${err.status ?? 'error'}).`,
        );
        this.request$ = null;
        return of(null);
      }),
      shareReplay(1),
    );
    return this.request$;
  }

  switchUser(user: DemoUser): void {
    if (user === this.demoUser() || this.sandboxConnected()) return;
    this.generation++;
    this.demoUser.set(user);
    try {
      localStorage.setItem(STORAGE_KEY, user);
    } catch {
      /* storage blocked: the choice lasts until reload */
    }
    this.me.set(null);
    this.clientNames.set({});
    this.error.set(null);
    this.request$ = null;
  }

  private loadClientNames(): void {
    const started = this.generation;
    this.http
      .get<ClientOrg[]>(`${API_BASE}/clients`, { headers: this.headers() })
      .pipe(catchError(() => of([] as ClientOrg[])))
      .subscribe((list) => {
        if (started !== this.generation) return;
        this.clientNames.set(Object.fromEntries(list
          .map((c) => [c.orgId, organisationLabel(c.name)] as const)
          .filter(([, name]) => name !== UNKNOWN_ORGANISATION)));
      });
  }

  private mockMe(): Me {
    return {
      userId: this.demoUser() === 'csm' ? 101 : 5001,
      role: this.demoUser(),
      orgIds: Object.keys(ORG_NAMES).map(Number),
    };
  }
}

function readStoredUser(): DemoUser {
  try {
    const v = localStorage.getItem(STORAGE_KEY);
    if (v === 'csm' || v === 'client') return v;
  } catch {
    /* ignore */
  }
  return DEMO_ROLE;
}
