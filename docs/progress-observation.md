# Bounded current progress observations

Managed executions publish schema-v3 current observations independently from the
recent technical journal. Seven business-stage aggregates, active/recent model
calls, monotonic revision/coverage and the newest public response summary keep
updating after the journal reaches 240 entries. Job/attempt and scope ownership
remain unchanged. Observer failures do not retry or complete work.

Public response summaries use actual allowlisted JSON paths before the 32k tail
moves, retaining at most eight facts and six file-receipt metadata entries. The
parser has explicit input/depth/token bounds and a partial flag; it never keeps
complete source files as summary metadata. Public text, summaries and AI notes
share credential/minimum-personal-data protection, including up to four Unicode
escape layers. Hidden thought/tool channels and raw stdout are not forwarded.
Canonical prompt, result and generated artifact bytes are untouched.

The backend owns persistence, preview expiry and read authority. The normative
cross-service contract/configuration is SFDC_BACK's
`docs/architecture/progress-observation-v3.md`; the UI validates the same bounded
shape and provides legacy compatibility. Snapshot/model data alone cannot mark a
job successful or authorize an Org change. Backend registration remains owned by
the backend. This change does not enable multiple Uvicorn workers or replica
routing; existing scope-dedicated deployment acceptance gates still apply.

Targeted checks cover semantic state/routes (41), public response/notes (41), and
core headless/generation protocol regression (16). Synthetic CLI tests preserve
prompt/result bytes and do not invoke a real model or Salesforce deployment.
