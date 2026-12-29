# Placement after an all-account wait

Release waiters in the order of their arrival, to an open account that can fit their expected work. Prefer the account whose window ends first, then the one with the lower projected use.

Move a bound conversation only after a finished turn and only with its full client history. Its owner must be likely to use up its budget, and the lower peak must be worth more than the replay.

**Why a slower queue cannot solve this.** The installed wait loop releases one request per step. Twelve starts fit before the second opening, two minutes later. The load reservation ends with the turn, and a healthy owner becomes the sole candidate on the next turn. Delaying starts to await a possible second opening would also delay work when only one account returns.

**Placement.** Mark only conversations released from a verified wait for all accounts. Use the existing eligibility, model preference, admission and window checks. Give the first waiter the only open slot at once. Where several accounts fit the forecast, prefer the one whose window ends first, then the least projected use. If none fit an estimate, allow the best eligible route.

The limit of conversations for the capped models stays one limit for the whole pool through every move.

**Move decision.** Reconsider a marked owner on its next turn after capacity opens. Use local refusal and reset evidence and ordinary admission outcomes. A due Dot probe still needs its usual successful check. Never schedule extra probes only to balance load. If a reopening cannot be verified at no cost, keep the owner until ordinary traffic gives evidence.

Require the complete portable transcript, a matching prefix, a large enough context window and a finished turn. Receipts, deltas of an earlier response, bindings to an environment or artifact, and pending tool calls keep their worker. The handoff of tool calls from a full account stays available.

For each account, add the usage already charged and the expected remaining work of its active conversations within the window. Estimate remaining work from recent completed turns of similar scope and model. Estimate the replay from the full serialized input with instructions and tools, charged as uncached input. Use comparable fractions of window capacity if accounts differ. For capped models, calibrate token cost against observed window changes, apart from Dot.

Missing evidence keeps the owner. When the owner exceeds its operating budget, compare the higher use of source and destination before and after the move of one conversation. The replay counts at the destination. Require a reduction larger than the replay charge. Calculate again after each reservation.

**Event-driven experiment.** Twelve waiting conversations each consume 100 synthetic units/minute, with work expected through minute 20. Equal window ends and a soft operating budget of 10,000 units isolate load ranking. A move at minute *m* costs 20 + 100*m* input units. Events supply a verified opening and a finished, full-history request from each conversation. The test uses actual wait release, pool affinity, typed refusals and share admission.

A test-only compatibility callback enacts the proposed choice. Both credit paths gave these results.

| Minute | Installed, A/B/C/D | Proposed, A/B/C/D |
|---:|---|---|
| 0 | 12/0/0/0 | 12/0/0/0 |
| 2 | 12/0/0/0 | 6/6/0/0 |
| 5 | 12/0/0/0 | 4/4/4/0 |
| 9 | 12/0/0/0 | 3/4/4/1 |
| 11 | 12/0/0/0 | 3/4/4/1 |
| Charged units at 11 | 13,200/0/0/0 | 6,400/5,520/4,480/1,120 |

Peak use fell by 6,800 at minute 11. Total use rose from 13,200 to 17,520, including 4,320 in replay from eleven moves. With only one opening the design added zero delay and zero replay. The first design, without the budget guard, made sixteen moves and spent 8,520 for 7,000 in peak relief.

**Reservations.** The load mutex covers concurrent turns only. Reserve expected work before it is released, and keep the reservation across idle turns with a bounded expiry. Settle it on rejection, completion or retry under the same conversation identity. On restart, discard uncertain forecast data and keep the durable owner. Never store client history for scoring.
