import { CaseSounds } from './core/case-sounds';
import { Component, inject } from '@angular/core';
import { Router, RouterLink, RouterLinkActive, RouterOutlet } from '@angular/router';
import { RunsService } from './core/runs.service';
import { SessionService } from './core/session.service';
import { DemoUser } from './core/models';

@Component({
  selector: 'app-root',
  host: { '(document:click)': 'sounds.unlock()' },
  imports: [RouterOutlet, RouterLink, RouterLinkActive],
  templateUrl: './app.html',
  styleUrl: './app.scss',
})
export class App {
  protected readonly sounds = inject(CaseSounds);
  private readonly router = inject(Router);
  private readonly runs = inject(RunsService);
  protected readonly mocks = this.runs.usingMocks;
  protected readonly session = inject(SessionService);

  constructor() {
    this.session.load().subscribe();
  }

  protected signOutSandbox(): void {
    this.session.signOutSandbox();
    this.runs.clearSessionData();
    void this.router.navigateByUrl('/product-support');
  }

  /** Demo only: pick who the agent service sees (X-Demo-User), then re-check the pages. */
  protected switchUser(user: string): void {
    const id = /^\/(?:runs|chat)\/(SC-\d+)/.exec(this.router.url)?.[1];
    this.session.switchUser(user as DemoUser);
    this.session.load().subscribe((me) => void this.router.navigateByUrl((me?.role === 'client' ? '/chat' : '/runs') + (id ? '/' + id : '')));
  }
}
