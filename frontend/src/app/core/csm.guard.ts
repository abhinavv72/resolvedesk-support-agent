import { inject } from '@angular/core';
import { CanActivateFn, Router } from '@angular/router';
import { map } from 'rxjs';
import { SessionService } from './session.service';

/** Runs pages are for CSMs only. Anyone else (or no service) goes to /no-access. */
export const csmGuard: CanActivateFn = () => {
  const session = inject(SessionService);
  const router = inject(Router);
  return session.load().pipe(map((me) => (me?.role === 'csm' ? true : router.createUrlTree(['/no-access']))));
};
