# Parallel execution observation ownership — 2026-12-09

Story analysis deliberately runs up to three workflow requests in parallel under
one managed execution context. Previously `ExecutionObservations` stored one
model instance and one receiving-step ID. A sibling start replaced both ownership
checks, so an earlier call could finish normally without closing its observed
wait or receive step. The reported live journal had two such unmatched waits.

Each active call now owns its model counters/timestamps and receiving-step ID.
First output and success/failure close only that call's steps. Finished entries
are released, duplicate/late callbacks are ignored, and a failed sibling cannot
close another call's receiving step. Existing observation bounds remain intact.

The wire snapshot is unchanged: it still carries the newest-started model's
bounded public preview. Earlier calls' optional text cannot overwrite it. Their
actual lifecycle events now continue to reach the existing journal independently.
No request is serialized, retried, duplicated or altered by the observer.

Validation:

- `tests.test_execution_observations`: 17 passed, including interleaved calls,
  failure before/after first output, duplicate/late callbacks, and three actual
  concurrent synthetic CLI processes sharing one managed context. Every CLI
  returns its unchanged prompt's corresponding answer and all authentication,
  waiting, receiving and protocol-check start/end pairs match.
- `tests.test_public_response_text`, `tests.test_managed_execution_progress`,
  `tests.test_generation_progress`: 26 passed, preserving redaction, bounded text,
  scope fencing, cancellation, prompt/result parity and generation/repair order.
- Existing generation fixtures had obsolete assumptions that all events were
  phases and that internal observation routing was a provider input change.
  Baseline `087d7fb` reproduced those failures. The tests now distinguish the
  event types and explicitly assert routing metadata while comparing actual
  provider text/image arguments and results exactly. Pinned templates and all
  production validators are unchanged.

The UI separately groups technical observations by work purpose and identifies
the preview as the latest AI request when multiple requests are observed. Raw
history remains available; absent historical facts are never backfilled. This
change requires no backend schema, history cleanup, new real model invocation
or Salesforce action. The canonical development launcher reloads Agent Python
from its primary source; source integration is performed only after checking
that no managed work is in flight.
