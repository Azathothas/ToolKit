# Placement after an all-account wait

Release waiters in order to the open account that can fit their expected work, preferring earlier window ends and then lower projected use, and move a bound conversation only on full client history after a finished turn when its owner risks exhausting its budget and the predicted reduction in peak use exceeds the replay cost.

**Why a slower queue cannot solve this.** The installed wait loop releases one request per step. Twelve starts fit before the second opening, two minutes later. The load reservation ends with the turn, and a healthy owner becomes the sole candidate on the next turn. Delaying starts to await a possible second opening would also delay work when only one account returns.

**Placement.** Mark only conversations released from a verified all-account wait. Use the existing eligibility, model preference, admission and window checks. Give the first waiter the only open slot immediately. Where several accounts fit the forecast, prefer the one whose window ends first, then the least projected use. If none fit an estimate, allow the best eligible route. Treat the capped-model conversation limit as a single pool-wide limit through every move.

**Move decision.** Reconsider a marked owner on its next turn after capacity opens. Use local refusal/reset evidence and ordinary admission outcomes. A due Dot probe still needs its usual successful check. Never schedule extra probes solely to balance load. If reopening cannot yet be verified at zero cost, retain affinity until ordinary traffic supplies evidence. Require the existing complete portable transcript, matching prefix, sufficient context window and a finished turn. Receipts, previous-response deltas, environment or artifact bindings, and pending tool calls keep their worker. The existing full-account tool handoff remains available.

For each account, project usage already charged plus the expected remaining work of its active conversations within the window. Estimate remaining work from recent completed turns of comparable scope and model. Estimate replay from the full serialized input including instructions and tools, charged as uncached input. Use comparable fractions of window capacity if accounts differ. For capped models, calibrate token cost against observed window changes independently of Dot. Insufficient evidence keeps the owner. When the owner exceeds its operating budget, compare the higher of source and destination usage before and after moving one conversation, including replay at the destination. Require a reduction strictly larger than the replay charge. Recompute after each reservation.

**Event-driven experiment.** Twelve waiting conversations each consume 100 synthetic units/minute, with work expected through minute 20. Equal window ends and a soft operating budget of 10,000 units isolate load ranking. A move at minute *m* costs 20 + 100*m* input units. Events supply a verified opening and a finished, full-history request from each conversation. The test uses actual wait release, pool affinity, typed refusals and share admission. A test-only compatibility callback enacts the proposed choice. Both credit paths gave these results.

| Minute | Installed, A/B/C/D | Proposed, A/B/C/D |
|---:|---|---|
| 0 | 12/0/0/0 | 12/0/0/0 |
| 2 | 12/0/0/0 | 6/6/0/0 |
| 5 | 12/0/0/0 | 4/4/4/0 |
| 9 | 12/0/0/0 | 3/4/4/1 |
| 11 | 12/0/0/0 | 3/4/4/1 |
| Charged units at 11 | 13,200/0/0/0 | 6,400/5,520/4,480/1,120 |

Peak use fell by 6,800 at minute 11. Total use rose from 13,200 to 17,520, including 4,320 in replay from eleven moves. With only one opening the design added zero delay and zero replay. The first design, without the budget guard, made sixteen moves and spent 8,520 for 7,000 in peak relief.

**Implementation size.** Estimate 30–45 production lines to carry the wait cause and opening evidence across requests, 55–80 for scoped active-work forecasts and both cost conversions, 45–65 for atomic reservations and rollback, and 30–45 for safe candidate selection and revalidation (160–235 before tests). The current load mutex covers concurrent turns only. Reserve expected work before releasing it, retain the reservation across idle turns with bounded expiry, and reconcile it on rejection, completion or retry under the existing conversation identity. On restart discard uncertain forecast data and retain the durable owner. Never persist client history for scoring. Production acceptance also needs simultaneous continuations, unknown and stale forecasts, protected continuations, and failure between reservation and admission.
