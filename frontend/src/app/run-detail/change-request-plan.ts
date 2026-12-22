import type { SupportCase } from '../core/models';

export interface ChangeRequestPlan {
  route: string;
  explanation: string;
  steps: string[];
}

export function planChangeRequest(run: SupportCase | null): ChangeRequestPlan | null {
  if (!run || run.stage !== 'change_request') return null;
  const change = run.changeRequest;
  const acceptance = 'Confirm the requested behaviour, affected roles, and acceptance criteria with the client.';
  const test = 'Verify the change in the affected organisation in sandbox; check the previous behaviour and unaffected organisations.';
  if (change?.pageFlags?.keys?.length) {
    return {
      route: 'Setup first',
      explanation: 'A matching page flag was found. Confirm it meets the request before asking for code.',
      steps: [acceptance, 'Have an authorised admin record the current values and trial the identified flag in sandbox.', test,
        'If the flag cannot meet the criteria, use the unmet criteria for the engineering handoff.'],
    };
  }
  if (change?.languageFiles?.applies) {
    return {
      route: 'Organisation-specific text change',
      explanation: 'The request points to display text. Review the organisation and localisation files listed below.',
      steps: [acceptance, 'Update only the approved text values for this organisation. Preserve translation keys and other organisations.',
        'Check each supported language for fallback or unintended display changes.', test],
    };
  }
  if (change?.setup?.areas?.length) {
    return {
      route: 'Verify configuration before code',
      explanation: 'There is a possible Setup path, but it has not been confirmed for this organisation.',
      steps: [acceptance, 'Compare the proposed settings and permissions with the current sandbox configuration.', test,
        'If configuration cannot meet the criteria, record why and hand off just the missing behaviour.'],
    };
  }
  return {
    route: change ? 'Proposed implementation plan' : 'Request needs clarification',
    explanation: change
      ? 'No supported setup route is confirmed. Treat this as a proposed enhancement, not a verified defect.'
      : 'The case is classified as a change request, but the requirements are not detailed enough to propose code.',
    steps: [acceptance, 'Identify the owning module and the smallest change that meets the agreed criteria.',
      'Add an acceptance test for the requested behaviour and a regression test for existing behaviour. Review a draft before release.', test],
  };
}
