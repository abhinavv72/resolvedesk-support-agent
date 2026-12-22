import { Component, inject } from '@angular/core';
import { SessionService } from '../core/session.service';

/** Shown instead of the Runs pages when the user is not a CSM, or the service can't be reached. */
@Component({
  selector: 'app-no-access',
  template: `
    <section class="card" style="max-width: 640px">
      @if (session.error(); as err) {
        <h1 class="h2">Can't sign in</h1>
        <p class="body">{{ err }}</p>
      } @else {
        <h1 class="h2">This portal is for CSMs</h1>
        <p class="body">
          You're signed in as a client (user {{ session.me()?.userId }}). Clients report and follow their issues
          with the support assistant in the Platform portal.
        </p>
        <p class="muted small">Demo: switch "Demo user" to CSM in the sidebar to open the Runs pages.</p>
      }
    </section>
  `,
})
export class NoAccessComponent {
  protected readonly session = inject(SessionService);
}
