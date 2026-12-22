# Work Order V2 recurring reminders (sample runbook)

This is made-up guidance for the sample platform.

## How a recurring reminder works
A Work Order V2 reminder rule sends the first reminder to the pending approver after the configured offset.
With repeat enabled, it repeats at that interval while the record stays in a pending status.

## The reminder stopped after the first one
Check that the rule is active, that repeat is enabled, and that the record's current status is one of the
rule's valid statuses. A rule with repeat turned off sends a single reminder only.

## The pending approver gets no reminder
Check that the approver is an active member of the organisation and that the reminder rule is turned on.
