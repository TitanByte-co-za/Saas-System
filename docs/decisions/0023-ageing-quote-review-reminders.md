# Ageing quote review reminders

## Decision

Show managers a bounded dashboard review task when a sent quotation is at least seven days old. The task links to the quotation list and asks the manager to consider a customer follow-up. It does not create a message, alter quote state, contact the customer, or send email.

## Rationale

Customer follow-up is repetitive administrative work, but an automated message could be inaccurate or unwanted. A workspace-scoped, read-only reminder provides useful proactive visibility while preserving human judgment and the existing approval/send boundary.

## Timing

The seven-day age is measured from the timestamp recorded when a staff member marks the quote as sent. Legacy sent quotes that predate this field have no send timestamp, so their age falls back to quote creation time. The dashboard remains a review prompt rather than asserting that a message is overdue.

## Validation

The follow-up task is tenant-scoped, bounded to eight results, and read-only. Focused dashboard-task tests pass on SQLite and PostgreSQL 17. The current full-suite checkpoint is 364 tests on SQLite (36 PostgreSQL-only skips) and 364 on PostgreSQL 17 (no skips).
