export type ResolutionAction = 'start' | 'complete_step' | 'resolve' | 'still_exists' | 'escalate' | 'link_duplicate';
export interface ResolutionChange {
  action: ResolutionAction;
  stepId?: string;
  note?: string;
  verified?: boolean;
  developerRef?: string;
  duplicateCaseId?: string;
}
export type ResolutionRequest = <T>(path: string, signal: AbortSignal, body?: ResolutionChange) => Promise<T>;
export interface Organisation {
  id: number;
  name: string;
}
export interface CaseResolution {
  caseId: string;
  orgId: number;
  status: 'open' | 'troubleshooting' | 'still_exists' | 'resolved';
  startedAt: string | null;
  completedSteps: string[];
  resolvedAt: string | null;
  resolutionNote: string | null;
  escalatedAt: string | null;
  developerRef: string | null;
  duplicateCaseId: string | null;
  reopenCount: number;
  events: { action: string; at: string; note: string | null }[];
  steps: { id: string; label: string }[];
  similarCases: { caseId: string; title: string; module: string | null; resolvedAt: string | null; developerRef: string | null; resolutionNote: string | null; similarity: number }[];
  developerDraft: { title: string; description: string } | null;
  category: string | null;
  module: string | null;
}
export interface ResolutionSummary {
  orgId: number;
  totalCases: number;
  resolvedCases: number;
  csmResolvedCases: number;
  developerInterventionCases: number;
  selfResolutionRate: number | null;
  averageAcknowledgementMinutes: number | null;
  averageResolutionMinutes: number | null;
  averageDeveloperResolutionMinutes: number | null;
  duplicateTicketsAvoided: number;
  reopenedCases: number;
  slaBreaches: number;
  modules: { name: string; total: number }[];
  categories: { name: string; total: number }[];
}
export class ResolutionRequestError extends Error {
  constructor(readonly status: number) { super('Resolution API request failed'); }
}
export function failureMessage(error: unknown, fallback: string): string {
  if (error instanceof ResolutionRequestError) {
    if (error.status === 401 || error.status === 403) return 'This organisation is not available to your current sign-in.';
    if (error.status === 404) return 'These resolution records are not available from the current agent.';
    if (error.status === 409) return 'The case state has changed or the selected action is not applicable. Refresh and try again.';
    if (error.status === 422) return 'The agent needs more information to accept this action. Check the fields and try again.';
  }
  return fallback;
}