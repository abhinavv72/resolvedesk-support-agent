/** Shapes follow CONTEXT.md "Case JSON". Fields marked "portal" are extras the
 *  service does not send yet; the detail page hides their sections when absent. */
export type Stage =
  | 'intake'
  | 'triage'
  | 'needs_input'
  | 'awaiting_confirmation'
  | 'investigating'
  | 'diagnosed'
  | 'done'
  | 'failed'
  | 'change_request'
  | 'cancelled';

export type Confidence = 'low' | 'medium' | 'high';

export type Outcome = 'low_confidence' | 'likely_cause' | 'already_fixed' | 'config' | 'not_a_bug' | 'change_request';

export interface EmailMeta {
  fromName: string;
  subject: string;
  sent: string;
}

export interface SplitEmailResult extends EmailMeta {
  isEmail: boolean;
  body: string;
}

export interface IntakeFile {
  name: string;
  contentType: string | null;
  size: number | null;
}

export interface SetupArea {
  key: string;
  heading: string;
  summary: string;
}

/** Whether the organisation's own Platform setup can do it (service setup_scope.py). CSM view only. */
export interface SetupAnalysis {
  areas: SetupArea[];
  setupScreen: string | null;
  live: { outcome: 'found' | 'empty' | 'denied' | 'timeout'; claim: string; excerpt: string }[];
}

/** Page flags, separate from Setup: per-organisation switches set in the Platform admin portal (service page_flags.py). */
export interface PageFlagAnalysis {
  flags: string[];
  keys: string[];
  where: string;
  items: { outcome: 'found' | 'empty' | 'denied' | 'timeout'; claim: string; excerpt: string; ref: string }[];
}

/** Checks after a no-code fix (service setup_checks.py). CSM view only. */
export type CheckStatus = 'pending' | 'passed' | 'failed';

export interface NoCodeCheck {
  idx: number;
  text: string;
  status: CheckStatus;
  note: string;
  by: string | null;
  at: string | null;
}

/** A code bug's IssueTracker bug, followed until it is Fixed or Closed (raised from the case or linked). */
export interface BugFollow {
  bug: { code: string; url: string; status: string | null; group: 'open' | 'done' | 'not_a_bug' | 'unknown';
         assignee: string | null; checkedAt: string | null; source: 'raised' | 'linked' };
  closed: { by: string; at: string; detail: string } | null;
  /** The default client update once the bug is done (the CSM can edit it); empty otherwise. */
  clientUpdate: string;
}

/** A change request's open questions, confirmed with the client before it goes to development (cr_followup.py). */
export interface CrConfirm {
  eligible: boolean;
  questions: { idx: number; text: string; answer: string; answeredBy: string | null; answeredAt: string | null }[];
  /** Set once the questions went to the client; via chat = the portal chatbot, email, or copy (sent by the CSM). */
  sent: { at: string; by: string; via: 'chat' | 'email' | 'copy' } | null;
  message: string;
  confirmed: { at: string; by: string } | null;
  channel: { via: 'chat' | 'email' | 'copy'; label: string };
  replies: { text: string; at: string }[];
  allAnswered: boolean;
}

export interface NoCodeChecks {
  eligible: boolean;
  kind?: 'page_flag' | 'setup';
  fix?: string;
  keys?: string[];
  checks: NoCodeCheck[];
  allPassed: boolean;
  anyFailed: boolean;
  resolution: {
    kind: 'fixed' | 'escalated';
    detail: string;
    by: string;
    at: string;
    /** The IssueTracker bug handed to a developer, with its status as last read from IssueTracker. */
    bug: { code: string; url: string; status: string | null; group: 'open' | 'done' | 'not_a_bug' | 'unknown';
           assignee: string | null; checkedAt: string | null } | null;
    /** Set once the CSM updated the client after the bug was done. */
    closed: { by: string; at: string; detail: string } | null;
  } | null;
  clientUpdate?: string;
}

export interface CodeDeveloper {
  name: string;
  emails: string[];
  commits: number;
  lastAt: string;
}

export interface CodeDevelopers {
  days: number;
  scope: string[];
  developers: CodeDeveloper[];
}

export interface EscalationResult {
  outcome: string;
  detail: string;
  shortCode?: string | null;
  url?: string | null;
  developer?: CodeDeveloper;
}

export interface ChangeRequest {
  summary: string;
  criteria: string[];
  openQuestions: string[];
  setupAnswer?: string;
  setup?: SetupAnalysis;
  pageFlagAnswer?: string;
  pageFlags?: PageFlagAnalysis;
  /** Screen text (module names, menus, titles): the organisation's own language files, a code change. */
  languageAnswer?: string;
  languageFiles?: LanguageFiles;
}

export interface LanguageFiles {
  applies: boolean;
  old?: string;
  new?: string;
  orgId?: number;
  hasOrgFolder?: boolean;
  total?: number;
  files: { path: string; texts: number; keys: string[] }[];
  answer: string;
}

export interface Intake {
  reporter: string;
  channel: 'phone' | 'email' | 'portal' | 'service_alert' | 'support_ticket' | 'webhook';
  onBehalfOf: boolean;
  text: string;
  createdAt: string;
  email?: EmailMeta | null;
  file?: IntakeFile | null;
}

export interface Issue {
  module: string;
  surface: string;
  role: string;
  issueType: string;
  severity: string;
  symptom: string;
  expected: string;
  actual: string;
  steps: string[];
  errorText: string;
  recordRef: string | null;
  keywords: string[];
}

export interface TimelineItem {
  version?: number;
  stage: string;
  status: 'done' | 'active' | 'running' | 'waiting' | 'failed';
  detail: string;
  at: string;
}

export interface Question {
  id: string;
  round: number;
  text: string;
  why: string;
  suggestedAnswer: string;
  answer: string | null;
  /** The client was sent this question (chat or email). */
  sentToClient?: boolean;
  clientText?: string | null;
}

export interface Evidence {
  id: string;
  kind: 'code' | 'tracker' | 'runbook' | 'case' | 'log' | 'history' | 'attachment' | 'config';
  outcome: 'found' | 'empty' | 'denied' | 'timeout';
  ref: string;
  excerpt: string;
  claim: string;
  internalOnly: boolean;
}

export interface Checklist {
  stepsClear: boolean | null;
  codeLocation: boolean | null;
  trackerMatch: boolean | null;
  configSupports: boolean | null;
  sourcesAgree: boolean | null;
}

export interface Diagnosis {
  outcome: Outcome;
  confidence: Confidence;
  checklist: Checklist;
  rootCause: string | null;
  hypotheses: { statement: string; evidenceIds: string[] }[];
  nextAction: { owner: 'Engineering' | 'CSM' | 'Client'; action: string };
  /** portal: one short note per checklist line */
  checklistNotes?: Partial<Record<keyof Checklist, string>>;
  /** What to do about it, built from the evidence. */
  proposedSolution?: string | null;
  /** Low confidence only: what was searched, found and not checked (no cause, no solution). */
  notDetermined?: string | null;
  /** Earlier cases that look the same, in any organisation (internal only). */
  relatedCases?: { count: number; otherOrgIds: number[]; caseIds: string[] };
}

/** One email the agent sent, or kept because email is off (GET /cases/{id}/outbox). */
export interface OutboxItem {
  id: number;
  caseId: string | null;
  kind: 'questions' | 'client_update' | 'csm_summary' | string;
  to: string | null;
  subject: string;
  body: string;
  status: 'sent' | 'kept' | 'failed';
  error: string | null;
  at: string;
}

export interface CaseMessage {
  id: string;
  author: 'client' | 'client_bot' | 'csm' | 'copilot';
  visibility: 'client' | 'internal';
  onBehalfOf: boolean;
  text: string;
  at: string;
}

/** GET /cases/{id}/blast-radius (CSM only): other organisations that share the same risky setup. */
/** GET /cases/{id}/tracker-bug: the bug the agent would raise for a diagnosed code bug. Nothing is sent. */
export interface IssueTrackerPerson { id: number; name: string }
export interface IssueTrackerBug {
  title: string;
  markdown: string;
  severity: string;
  priority: string;
  bugType: string;
  reproducible: string;
  /** The case's files and whether each goes on the bug (first comment): exists, not empty, at most 14 MB. */
  files?: { name: string; ok: boolean; why: string }[];
}
export interface IssueTrackerBugPreview {
  eligible: boolean;
  /** Why the case does not qualify (empty when it does). */
  reason: string;
  /** False when TRACKER_WRITE_ENABLED is off or TRACKER_BUG_TASK_CODE is not set: the bug text can still be copied. */
  enabled: boolean;
  created: { shortCode: string | null; url: string | null; detail: string } | null;
  bug: IssueTrackerBug | null;
  assignee: IssueTrackerPerson | null;
  assignees: IssueTrackerPerson[];
}
export interface IssueTrackerBugResult {
  outcome: 'created' | 'already_created' | 'not_a_code_bug' | 'bad_assignee' | 'disabled' | 'needs_task_code' | 'unconfirmed' | 'denied' | 'timeout';
  detail: string;
  shortCode: string | null;
  url: string | null;
}

export interface BlastRadius {
  caseId: string;
  /** True when the org settings are mock data (live Platform not configured or not readable). Show that on screen. */
  mock: boolean;
  /** Where the settings came from, in words. */
  source: string;
  /** Why the live read fell back to mock, if it did. */
  note: string | null;
  scannedOrgs: number;
  pattern: { id: string; title: string; module: string } | null;
  exposed: { orgId: number; orgName: string; ruleCount: number; totalRules: number; exampleRules: string[] }[];
  /** Proactive advisory drafts, one per exposed organisation. Never sent automatically. */
  advisories: { orgId: number; orgName: string; status: 'draft'; subject: string; body: string }[];
}

/** GET /agent/status (CSM only). */
export interface AgentStatus {
  engine: { provider: string; realProvider: string | null; model: string; localFallback: boolean };
  codeSearch: { ready: boolean; ref: string };
  tracker: boolean;
  emailIn: { webhook: boolean; imap: boolean };
  autopilot: { enabled: boolean; sendUpdates: boolean; fix: boolean; fixConfigured: boolean; email: boolean; csmNotify: boolean };
  authMode: string;
  platformMode: string;
}

export interface Report {
  internalMd: string;
  clientMd: string;
  privacyFlags: string[];
}

/** portal */
export interface Attachment {
  name: string;
  kind: 'video' | 'screenshot' | 'file';
  meta: string;
  summary?: string;
  moments?: { at: string; text: string }[];
}

/** portal: internal only, never shown to a client */
export interface OtherClient {
  name: string;
  usesFeature: boolean;
  status: string;
}

/** portal */
export interface ProposedFix {
  repo: string;
  branch: string;
  diff: string;
  checks: { label: string; ok: boolean }[];
  attempt: string;
  state: 'proposed' | 'approved' | 'rejected';
  mrRef?: string;
  /** The draft MR link, once opened. */
  mrUrl?: string | null;
  summary?: string;
  trackerNote?: string;
}

/** Flow A / B: the Service Alert ticket linked to a case (CONTEXT.md "Entry flows"). */
export interface TicketInfo {
  status: 'draft' | 'creating' | 'created' | 'failed' | 'declined';
  ticketId: string | null;
  draft: { title: string; description: string; module?: string; severity?: string } | null;
  error?: string | null;
}

export interface RecommendedCsmAction {
  route: 'verify_setup' | 'review_duplicate' | 'prepare_handoff' | 'plan_change' | 'clarify' | 'follow_existing' | 'verified' | 'inactive';
  title: string;
  why: string;
  unverified: string[];
  evidenceIds: string[];
  relatedCaseId?: string | null;
}

export interface SupportCase {
  /** Internal CSM recommendation for the latest case version. */
  recommendedAction?: RecommendedCsmAction | null;
  caseId: string;
  /** Flow A / B: Platform Service Alert ticket id */
  ticketId?: string | null;
  ticket?: TicketInfo | null;
  /** portal: the Platform ticket that started the run */
  ticketRef?: string;
  orgId: number;
  /** portal */
  orgName?: string;
  stage: Stage;
  version: number;
  title: string;
  /** portal */
  updatedAt?: string;
  /** portal: confidence from the list endpoint, before the full case loads */
  listConfidence?: Confidence | null;
  /** From the list endpoint, before the full case loads. */
  listModule?: string | null;
  /** Other organisations that reported the same issue (list endpoint). */
  relatedOrgs?: number;
  intake: Intake;
  issue: Issue | null;
  messages: CaseMessage[];
  timeline: TimelineItem[];
  questions: Question[];
  evidence: Evidence[];
  diagnosis: Diagnosis | null;
  changeRequest?: ChangeRequest | null;
  report: Report | null;
  error: string | null;
  attachments?: Attachment[];
  otherClients?: OtherClient[];
  fix?: ProposedFix;
  /** The client's email address, when the case came in by email (CSM view only). */
  replyTo?: string | null;
  outbox?: OutboxItem[];
  /** The last "Reproduce with AI" database check (CSM view only). */
  reproduction?: Reproduction | null;
  /** The five-line CSM card (CSM view only). */
  csmCard?: CsmCard | null;
  /** The CSM-developer thread (CSM view only, never shown to the client). */
  devThread?: DevNote[];
  /** Steps to reproduce the CSM entered (CSM view only). */
  stepsToReproduce?: string[];
  /** From the list endpoint: a developer answered and the client has not been updated since. */
  devReplied?: boolean;
  /** List only: the CSM closed the case (a "resolved" step on the current version). */
  resolved?: boolean;
}

export type VerdictKind = 'setup' | 'code' | 'data' | 'change_request' | 'not_sure';
export type WhyCategory = 'dev_miss' | 'qa_miss' | 'miscommunication' | 'new_request' | 'setup' | 'data' | 'not_released' | 'unknown';

/** GET /cases/{id} csmCard: what is wrong, setup or code, what we are doing, why it happened, how long. */
export interface CsmCard {
  what: string;
  verdict: { kind: VerdictKind; label: string; reason: string; settingToChange: string; evidenceIds: string[] };
  doing: string;
  why: { category: WhyCategory; label: string; reason: string; evidenceIds: string[] };
  time: {
    openedAt: string | null;
    firstReplyMins: number | null;
    reportReadyMins: number | null;
    devFixMins: number | null;
    resolvedMins: number | null;
    openMins: number | null;
    text: string;
  };
}

/** One note in the CSM-developer thread. A developer note carries a client-safe suggested reply (or null). */
export interface DevNote {
  id: string;
  author: 'csm' | 'developer';
  text: string;
  at: string;
  suggestedReply: string | null;
}

/** GET /stats/week: the CSM's numbers for the last days. */
export interface WeekStats {
  days: number;
  cases: number;
  setup: number;
  code: number;
  data: number;
  changeRequest: number;
  notSure: number;
  firstReplyMins: number | null;
  resolvedMins: number | null;
  devReplies: number;
  why: Partial<Record<WhyCategory, number>>;
}

/** POST /cases/{id}/reproduce: does the organisation's own data show the reported problem? */
export interface Reproduction {
  verdict: 'reproduced' | 'not_reproduced' | 'could_not_test';
  summary: string;
  module: string | null;
  recordRef: string | null;
  supportedModules?: string[];
  moduleSource?: 'csm_selected' | 'report' | null;
  checks: { name: string; outcome: 'problem' | 'fine' | 'info'; detail: string }[];
  source: 'database';
  checkedAt: string;
}

export type DemoUser = 'csm' | 'client';

/** GET /me */
export interface Me {
  userId: number;
  role: DemoUser;
  orgIds: number[];
}

export interface CaseSummary {
  caseId: string;
  channel?: string;
  ticketId?: string | null;
  orgId: number;
  stage: Stage;
  title: string;
  confidence: Confidence | null;
  updatedAt: string;
  module?: string | null;
  /** Other organisations that reported the same issue. */
  relatedOrgs?: number;
  /** A developer answered in the thread and the client has not been updated since. */
  devReplied?: boolean;
  /** The CSM closed the case: fixed without code, or the IssueTracker bug was done and the client updated. */
  resolved?: boolean;
}

export interface AnswersRequest {
  answers: { questionId: string; answer: string }[];
  continueWithout: boolean;
}

/** GET /clients: a client organisation from the Product Support sites. */
export interface ClientOrg {
  orgId: number;
  siteCode: string;
  domain: string;
  name: string;
}
