# ADR 0001: LangGraph runs one round, Temporal runs the dispute's lifetime, and rules and money stay in code

Status: accepted (step 1)

## Context

A dispute lives for weeks: evidence is due by a deadline, the issuer decides later, and a
second round may follow. Within that life, one round is a burst of model work: choosing the
evidence agents, gathering evidence in parallel, writing and reviewing a response, then
waiting for a person to approve it.

## Decision

- **LangGraph runs one round**, from the dispute to evidence submitted: the supervisor, the
  evidence agents, the writer and reviewer, the approval (an interrupt), and the submission.
  Its state is checkpointed in Postgres on one thread per run (`<dispute_id>:<run>`), so a
  dropped draft never leaks into the next.
- **Temporal (step 4) runs the dispute's lifetime**: deadlines, reminders, outcomes, and
  second rounds. It calls the round through two functions, `start_round` and
  `resume_round`, which become its activities; until then the command line calls them.
- **Rules and money stay in code**, never with a model: which evidence counts (a source a
  tool returned), whether a citation is valid, the idempotency key (`<dispute_id>:<round>`,
  so a round is submitted at most once), and, from step 2, fight or accept and the amounts.
  The models gather, write, and review; code decides what may be submitted and when.

## Consequences

- A round can be retried or resumed from its checkpoint without submitting twice.
- The graph holds no timers or long waits; an approval that never comes is Temporal's to
  chase, not the graph's.
- Each round is one trace (the round's span, continued by the decision), with the gateway's
  generations under the agents that made them.

**Note:** the fix after step 1 changes thread ids to `<merchant>:<dispute_id>:run-<n>`, and idempotency keys to `<dispute_id>:round-<n>`; see `docs/DESIGN.md`, section 5.3.
