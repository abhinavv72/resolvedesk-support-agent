# What Platform is (background for every step)

Platform is example's workplace safety (EHS) platform for factories, plants and construction sites. Client organisations use it to report incidents, control hazardous work, inspect, audit, train and keep safety records. It has a web portal (Angular) for admins and safety staff, a mobile app for people on site that reads the same setup, and a .NET backend: API (Controller, BLL, Repository, MySQL) plus background services over a message queue (notifications, Scheduler for reminders and escalations, Module Trigger Engine, renewal reminders). IssueTracker project PRJ tracks it: tasks PRJT-, bugs PRJB-.

Client words: WO or work order (approval before hazardous work), LOTO (lock-out tag-out), Risk Review (hazard identification and risk assessment), LMRA (last minute risk assessment), CR (change management), PSSR (pre-startup safety review), NCR (non-conformance report), CAPA or task tracker (follow-up actions), Kaizen (improvement suggestion), TNI (training need identification), PMC (periodic medical checkup), toolbox talk, near miss, FIR (first information report). R1 to R12 are module slots renamed per client.

## Setup decides most behaviour

Most screens are built from each organisation's own setup, not from code:
- Form fields, labels, sections, order, field types, options, required flags, validations and show or hide rules are setup (per organisation, module and category).
- Workflow statuses, the buttons that move a record, who may act and approval steps are setup (State Router).
- Reminder and escalation timing, auto status changes and webhooks are setup (Scheduler rules).
- Automatic records in another module are setup (trigger configuration). Module access is role privileges (Access Control Matrix).
- Only the text of Setup-built forms (field labels, section names, form translations) is edited in Setup.

Setup only stores the form. The portal draws every Setup-built form with one shared component, the form renderer (`components/dynamic-configuration/form-renderer/`); the mobile app draws the same setup with its own code. So when a property set in Setup (placeholder, label, tooltip, default value, required, options) is right in the app but wrong or missing in the portal, the setup is fine and the cause is in the portal's form renderer: name it as the code location (the `code` items with `form-renderer` refs). Do not call this a setup change.

Screen text is not setup. Module names, menu names, page titles, buttons and messages come from the portal's
language files, and each organisation that has its own wording has its own full copy of them in the portal code
(`src/assets/i18n/<orgId>/<lang>.json`, served by the API for that organisation). Renaming a module or changing
screen text for an organisation is a small code change in those files by the development team, never something
the CSM or the client's admin can do in Setup.

Page flags are separate from setup. Each organisation has page flags (`PageFlagsJson`, one entry per module), for example `HideFilters` and `HideColumns` (hide a list filter or column), `FilterOrder`, and module switches. Client admins cannot change them on any Setup screen: the Platform team sets them in the Platform admin portal. So "it is hardcoded, it is not in Setup" from a client can still be a page-flag change with no code change. Evidence of kind `config` can be a page flag: its claim then names the flag, the key and the admin portal.

So for every case ask first: can setup or a page flag already do this or explain this? A request to rename a field, make a field required, add an option, change who approves, or change a reminder interval is usually a setup change for the CSM or the client's admin, not development. Behaviour that differs between organisations on the same release usually comes from their setup. It is code when the setup is right and the screen still misbehaves, when every organisation is affected, when there is an error or crash, or when no setup option exists for it. Evidence of kind `config` is this setup analysis: treat it as a source like code. Never state an organisation's setup as fact unless a `config` item read it.
