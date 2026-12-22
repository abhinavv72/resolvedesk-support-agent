import { Diagnosis, Evidence, Issue, Report, SupportCase, TimelineItem } from './models';

/** Demo data only: made-up organisations (90xx), made-up people, made-up ticket IDs. */
const ago = (min: number) => new Date(Date.now() - min * 60000).toISOString();

const issue = (p: Partial<Issue>): Issue => ({
  module: '',
  surface: 'portal',
  role: '',
  issueType: 'bug',
  severity: 'Medium',
  symptom: '',
  expected: '',
  actual: '',
  steps: [],
  errorText: '',
  recordRef: null,
  keywords: [],
  ...p,
});

const step = (stage: string, detail: string, min: number, status: TimelineItem['status'] = 'done'): TimelineItem => ({
  stage,
  status,
  detail,
  at: ago(min),
});

/** Case A (CONTEXT.md): what the investigation finds after the CSM answers. */
export const CASE_A_EVIDENCE: Evidence[] = [
  {
    id: 'e1',
    kind: 'runbook',
    outcome: 'found',
    ref: 'qa-guide-work-order-recurring-reminders.md#3. How to test',
    excerpt: 'Repeat reminders are scheduled by the Scheduler after each send.',
    claim: 'Repeats depend on the timer being re-queued.',
    internalOnly: true,
  },
  {
    id: 'e2',
    kind: 'code',
    outcome: 'found',
    ref: 'FieldDesk/Platform.Scheduler/Services/SchedulerService.cs@3f2a9c1#L987-L1013',
    excerpt: 'if (timer.RepeatCount > 0) { ... }',
    claim: 'Repeat scheduling happens here.',
    internalOnly: true,
  },
  { id: 'e3', kind: 'tracker', outcome: 'empty', ref: 'tracker:search', excerpt: '', claim: 'No similar past bug.', internalOnly: true },
];

export const CASE_A_DIAGNOSIS: Diagnosis = {
  outcome: 'low_confidence',
  confidence: 'low',
  checklist: { stepsClear: true, codeLocation: true, trackerMatch: false, configSupports: null, sourcesAgree: true },
  checklistNotes: {
    stepsClear: 'order raised, first reminder arrived, then nothing',
    codeLocation: 'SchedulerService.cs : L987–1013',
    trackerMatch: 'searched, nothing similar found',
    configSupports: 'not checked yet',
  },
  rootCause: null,
  hypotheses: [
    {
      statement: 'The repeat timer may not be re-queued after the first reminder fires, so later reminders never get scheduled.',
      evidenceIds: ['e1', 'e2'],
    },
  ],
  nextAction: { owner: 'Engineering', action: "Check the order's timer queue rows for the next scheduled repeat." },
};

export const CASE_A_REPORT: Report = {
  internalMd: `**Summary:** approver got the first pending-approval reminder, then no repeats while the order stayed pending.

**Likely area:** \`SchedulerService.cs\` repeat scheduling (L987-L1013). Low confidence: no past bug matches.

**Next action:** Engineering to check the timer queue rows for the order.`,
  clientMd: `Thanks for the details. We confirmed the first reminder was sent and the later repeats were not.

Our team is checking how repeat reminders are scheduled for this order. We'll update you as soon as we know more.`,
  privacyFlags: [],
};

export const MOCK_CASES: SupportCase[] = [
  {
    caseId: 'SC-0042',
    ticketRef: 'SA-1042',
    orgId: 9001,
    stage: 'diagnosed',
    version: 2,
    title: 'Video upload never finishes on Submit',
    updatedAt: ago(4),
    intake: {
      reporter: 'Site safety officer (demo)',
      channel: 'webhook',
      onBehalfOf: false,
      text: 'Tried to submit a service alert with a video and it just keeps loading. Alert is still in draft.',
      createdAt: ago(20),
    },
    issue: issue({
      module: 'Service Alerts V2',
      surface: 'mobile app (Android, v4.2)',
      role: 'Site Safety Officer',
      severity: 'High',
      steps: ['Create alert', 'attach a 1 min 20 s video', 'tap Submit'],
      expected: 'Alert submitted with the video',
      actual: 'Spinner never stops; alert stays in Draft',
      errorText: 'None shown to the user',
    }),
    messages: [],
    timeline: [
      step('intake', 'Webhook received', 20),
      step('attachments', 'Attachments processed · 1 video, 1 screenshot', 19),
      step('context', 'Context fetched · org config, alert record, user role', 18),
      step('needs_input', 'Questions answered · round 1, CSM continued', 11),
      step('investigating', 'Investigated · IssueTracker, GitLab, other clients', 9),
      step('diagnosed', 'Diagnosed · code bug, high confidence', 7),
      step('fix', 'Fix built and tested · backend repo', 5),
    ],
    questions: [
      {
        id: 'q1',
        round: 1,
        text: 'Which device and app version is the user on?',
        why: 'Upload handling differs between app versions.',
        suggestedAnswer: 'Android, app v4.2',
        answer: 'Android, app v4.2',
      },
      {
        id: 'q2',
        round: 1,
        text: 'Does it fail with photos too, or only with videos?',
        why: 'Separates a size limit from a format problem.',
        suggestedAnswer: 'Only videos longer than about a minute',
        answer: 'Only videos longer than about a minute',
      },
    ],
    evidence: [
      {
        id: 'e1',
        kind: 'code',
        outcome: 'found',
        ref: 'FieldDesk/Services/ServiceAlerts/AttachmentService.cs@3f2a9c1#L112-L131',
        excerpt: 'var maxSize = 5 * 1024 * 1024;',
        claim: 'Upload limit is hard-coded at 5 MB and ignores the org setting.',
        internalOnly: true,
      },
      {
        id: 'e2',
        kind: 'tracker',
        outcome: 'found',
        ref: 'PS-2381',
        excerpt: 'Large video uploads hang on Submit (Harbor Logistics, October).',
        claim: 'Same symptom reported by another client.',
        internalOnly: true,
      },
    ],
    diagnosis: {
      outcome: 'likely_cause',
      confidence: 'high',
      checklist: { stepsClear: true, codeLocation: true, trackerMatch: true, configSupports: true, sourcesAgree: true },
      checklistNotes: {
        stepsClear: 'video 0:12–1:04',
        codeLocation: 'AttachmentService.cs : L112–131',
        trackerMatch: 'PS-2381, reported by Harbor Logistics in October',
        configSupports: 'org limit 25 MB, code ignores it',
      },
      rootCause:
        "The upload limit is hard-coded at 5 MB in AttachmentService.cs. Videos above that size fail on the server without an error, so the app waits forever. The organisation's configured limit is 25 MB.",
      hypotheses: [{ statement: 'Hard-coded 5 MB limit rejects the video silently.', evidenceIds: ['e1', 'e2'] }],
      nextAction: { owner: 'Engineering', action: 'Approve the fix and open the MR.' },
    },
    report: {
      internalMd: `**Root cause:** upload limit hard-coded at 5 MB in AttachmentService.cs, ignoring the org's setting.

**Same issue:** PS-2381 (Harbor Logistics, October). Bluepeak Mining is at risk.

**Fix:** proposed on \`ai-fix/PS-2381-video-upload-limit\`, build and tests passed, waiting for developer approval.`,
      clientMd: `We found why the service alert stayed in Draft: videos above a certain size were not being accepted, and the app did not show an error.

A fix is ready and is going through our release process.

**Workaround until then:** attach videos shorter than about 30 seconds, or add photos instead.`,
      privacyFlags: [],
    },
    error: null,
    attachments: [
      {
        name: 'screen_recording.mp4',
        kind: 'video',
        meta: '1:04 · video',
        moments: [
          { at: '0:12', text: 'Opens New Service Alert, fills the form' },
          { at: '0:31', text: 'Attaches a video from the gallery (1:20 long)' },
          { at: '0:45', text: 'Taps Submit, spinner appears' },
          { at: '0:48–1:04', text: 'Spinner keeps running, nothing happens' },
        ],
      },
      { name: 'IMG_2231.jpg', kind: 'screenshot', meta: 'screenshot', summary: 'Alert list shows the alert as Draft.' },
    ],
    otherClients: [
      { name: 'Northwind Energy', usesFeature: true, status: 'Reported now' },
      { name: 'Harbor Logistics', usesFeature: true, status: 'Reported in October (PS-2381)' },
      { name: 'Bluepeak Mining', usesFeature: true, status: 'At risk' },
      { name: 'Crestline Chemicals', usesFeature: false, status: 'Not affected' },
    ],
    fix: {
      repo: 'platform-backend',
      branch: 'ai-fix/PS-2381-video-upload-limit',
      diff: `  Services/ServiceAlerts/AttachmentService.cs
- var maxSize = 5 * 1024 * 1024;
+ var maxSize = orgSettings.MaxAttachmentSizeBytes;
+ if (file.Length > maxSize)
+     return UploadResult.TooLarge(maxSize);`,
      checks: [
        { label: 'dotnet build', ok: true },
        { label: 'Tests', ok: true },
      ],
      attempt: 'Attempt 2 of 3',
      state: 'proposed',
    },
  },
  {
    caseId: 'SC-0039',
    ticketRef: 'SA-1039',
    orgId: 9003,
    stage: 'needs_input',
    version: 1,
    title: 'Approver not receiving Work Order reminders',
    updatedAt: ago(31),
    intake: {
      reporter: 'CSM on behalf of site admin',
      channel: 'phone',
      onBehalfOf: true,
      text: 'Client called. Their approver stopped getting Work Order reminders. Not sure since when.',
      createdAt: ago(35),
    },
    issue: issue({
      module: 'Work Order V2',
      role: 'Approver',
      symptom: 'Approver stopped receiving pending-approval reminders',
      expected: 'A reminder every N minutes while the order waits',
      actual: 'Not clear yet',
    }),
    messages: [],
    timeline: [
      step('intake', 'Logged by CSM · phone call', 35),
      step('triage', 'Bug · Work Order V2', 34),
      step('needs_input', 'Waiting for 2 answers', 33, 'active'),
    ],
    questions: [
      {
        id: 'q1',
        round: 1,
        text: 'Was the first message the reminder or the status-change message?',
        why: 'Only the reminder uses the repeat timer.',
        suggestedAnswer: 'The reminder. Order still pending after 30 minutes.',
        answer: null,
      },
      {
        id: 'q2',
        round: 1,
        text: 'What is the order number?',
        why: 'Lets us read the timer rows for that order.',
        suggestedAnswer: 'WP-2024-0183',
        answer: null,
      },
    ],
    evidence: [],
    diagnosis: null,
    report: null,
    error: null,
  },
  {
    caseId: 'SC-0037',
    ticketRef: 'SA-1037',
    orgId: 9002,
    stage: 'done',
    version: 1,
    title: 'CR approvals skip the second reviewer',
    updatedAt: ago(110),
    intake: {
      reporter: 'Quality lead (demo)',
      channel: 'email',
      onBehalfOf: false,
      text: 'Subject: CR second review missing. Since last week, changes go straight to approved after the first reviewer.',
      createdAt: ago(150),
    },
    issue: issue({
      module: 'CR V2',
      role: 'Reviewer',
      steps: ['Raise an CR', 'first reviewer approves'],
      expected: 'CR moves to the second reviewer',
      actual: 'CR is marked approved',
    }),
    messages: [],
    timeline: [
      step('intake', 'Email received', 150),
      step('triage', 'Bug · CR V2', 149),
      step('investigating', 'Investigated · workflow config, runbook', 140),
      step('diagnosed', 'Diagnosed · config, high confidence', 125),
      step('done', 'Report saved', 110),
    ],
    questions: [],
    evidence: [
      {
        id: 'e1',
        kind: 'runbook',
        outcome: 'found',
        ref: 'moc-review-levels.md#Review levels',
        excerpt: 'Review levels come from the org workflow setting.',
        claim: 'Second reviewer only applies when ReviewLevels = 2.',
        internalOnly: true,
      },
    ],
    diagnosis: {
      outcome: 'config',
      confidence: 'high',
      checklist: { stepsClear: true, codeLocation: true, trackerMatch: false, configSupports: true, sourcesAgree: true },
      checklistNotes: { configSupports: 'ReviewLevels changed from 2 to 1 last week' },
      rootCause: 'The organisation workflow was changed to one review level last week.',
      hypotheses: [{ statement: 'Workflow setting changed to one review level.', evidenceIds: ['e1'] }],
      nextAction: { owner: 'CSM', action: 'Ask the client admin to set review levels back to 2.' },
    },
    report: {
      internalMd: `**Root cause:** org workflow set to one review level last week.

**Fix:** config only, no code change.`,
      clientMd: `Your CR workflow is currently set to one review level, so changes are approved after the first reviewer. Setting it back to two levels restores the second review.`,
      privacyFlags: [],
    },
    error: null,
  },
  {
    caseId: 'SC-0031',
    ticketRef: 'SA-1031',
    orgId: 9004,
    stage: 'investigating',
    version: 1,
    title: 'Same reminder pushed many times for one order',
    updatedAt: ago(133),
    intake: {
      reporter: 'Order coordinator (demo)',
      channel: 'email',
      onBehalfOf: false,
      text: "Subject: Same reminder many times. Since yesterday our approvers get the same 'still awaiting your action' push two or three times every interval for one order. The order was re-requested once.",
      createdAt: ago(140),
    },
    issue: issue({
      module: 'Work Order V2',
      surface: 'mobile app',
      role: 'Approver',
      steps: ['Request a order', 're-request it once'],
      expected: 'One reminder per interval',
      actual: 'Two or three identical reminders per interval',
    }),
    messages: [],
    timeline: [
      step('intake', 'Email received', 140),
      step('triage', 'Bug · Work Order V2', 139),
      step('investigating', 'Searching code and past bugs', 133, 'active'),
    ],
    questions: [],
    evidence: [],
    diagnosis: null,
    report: null,
    error: null,
  },
  {
    caseId: 'SC-0028',
    ticketRef: 'SA-1028',
    orgId: 9005,
    stage: 'done',
    version: 1,
    title: 'Closed actions still show in My Actions',
    updatedAt: ago(60 * 26),
    intake: {
      reporter: 'HSE manager (demo)',
      channel: 'portal',
      onBehalfOf: false,
      text: 'Actions I closed yesterday are still in my list.',
      createdAt: ago(60 * 27),
    },
    issue: issue({
      module: 'Task Tracker',
      role: 'Action owner',
      expected: 'Closed actions leave My Actions',
      actual: 'They stay with status Closed',
    }),
    messages: [],
    timeline: [
      step('intake', 'Portal report', 60 * 27),
      step('triage', 'Question · Task Tracker', 60 * 27 - 1),
      step('diagnosed', 'Not a bug, medium confidence', 60 * 26 + 10),
      step('done', 'Report saved', 60 * 26),
    ],
    questions: [],
    evidence: [],
    diagnosis: {
      outcome: 'not_a_bug',
      confidence: 'medium',
      checklist: { stepsClear: true, codeLocation: false, trackerMatch: true, configSupports: null, sourcesAgree: true },
      rootCause: null,
      hypotheses: [{ statement: 'My Actions shows closed items for 7 days by design.', evidenceIds: [] }],
      nextAction: { owner: 'Client', action: 'Use the "Open only" filter.' },
    },
    report: {
      internalMd: `**Outcome:** works as designed. Closed actions stay visible for 7 days.`,
      clientMd: `Closed actions stay in My Actions for 7 days so you can review them. Use the "Open only" filter to hide them.`,
      privacyFlags: [],
    },
    error: null,
  },
];
