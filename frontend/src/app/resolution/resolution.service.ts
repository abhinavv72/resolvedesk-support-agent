import { Injectable, inject } from '@angular/core';
import { API_BASE } from '../core/config';
import { SessionService } from '../core/session.service';
import { ResolutionChange, ResolutionRequestError } from './resolution.models';

export async function requestResolution<T>(
  origin: string, headers: Record<string, string>, path: string, signal: AbortSignal, body?: ResolutionChange,
): Promise<T> {
  const response = await fetch(new URL(path, origin), {
    method: body ? 'POST' : 'GET', credentials: 'omit', cache: 'no-store',
    referrerPolicy: 'no-referrer', redirect: 'error', signal,
    headers: { ...headers, Accept: 'application/json', ...(body ? { 'Content-Type': 'application/json' } : {}) },
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!response.ok) throw new ResolutionRequestError(response.status);
  return await response.json() as T;
}

@Injectable({ providedIn: 'root' })
export class ResolutionService {
  private readonly session = inject(SessionService);
  readonly request = <T>(path: string, signal: AbortSignal, body?: ResolutionChange) =>
    requestResolution<T>(API_BASE, this.session.requestHeaders(), path, signal, body);
}