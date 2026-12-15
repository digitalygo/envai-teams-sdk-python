# Waiter lifecycle model

This directory holds the byte-identical shared copies of the finite-state model of
the two Envai Teams job waiters and of its standalone checker.

| File | Role | sha256 |
| --- | --- | --- |
| `waiter_model_check_v3.py` | checker 1.3.0 | `8133d72c7fd3620dca6a010eee52a514a2fbefad4ee10a9d61067d596a410b58` |
| `waiter-model.v3.json` | dispatch and delivery model | `20def64d01fa96113695c3ea83fbbb6eb1b7ac7a4d2e31db09bb525f59c93c1a` |
| `checker-report.v3.json` | recorded check of 1.3.0 | `c13c710a58efd64b2a281b1c27c70abf5f25429193341c166461b1eb4c4cccb0` |
| `waiter_model_check.py` | preserved checker | `070d03165011b0fe1ac24d36890910c62613505639a8af66bc4ad91f5c7ffb5d` |
| `waiter-model.v2.json` | accepted model 1.2.0 | `3ef96e4391ac8c27d528ad4c611a141032a6e0d917c97c24512a358fb1be8168` |
| `checker-report.v2.json` | recorded check of 1.2.0 | `1f727e470040dec8e81a400f3f346e37ab450d4b7856e11c5013c79bad1247ab` |
| `waiter-model.json` | preserved 1.1.0 baseline | `13b10c1e095d38c55c787328bb1a3eaf55384ca2a654bdcb5bec51ed2b55b017` |
| `checker-report.json` | preserved 1.1.0 report | `30a6ff404d3d2e31a9f35478d980e1bc7ad15e140cb442ffc0d425a71a8902cf` |

Model 1.2.0 listed `independent.timeout.terminal_after_deadline` but did not
separate dispatch from delivery. Version 1.3.0 checks both orderings of a stop
and a response, including during negotiation. [Shared model notes](README.v3.md)
describe all 24 witnesses, 18 mutation oracles and two truncation controls.

All required files are standard-library only, use no network and are pinned to
server commit `942e61b745914617d2c146ace2a4b311850729f7`. Any change to the model
or to the checker requires a new `model_version` and a new evidence digest;
`tests/test_waiter_model_distribution.py` fails when a copy drifts.

## Reproducible command

```bash
(cd tools/waiter-model && sha256sum -c SHA256SUMS.v3)
python3 tools/waiter-model/waiter_model_check_v3.py \
  --model tools/waiter-model/waiter-model.v3.json --check --negative
python -m pytest -vs tests/test_shared_parity_corpus.py tests/test_independent_jobs.py tests/test_waiter_model_distribution.py
```

Expect 992 states and 1,048 edges at depth 10, all 20 properties satisfied and
18 mutants caught. Exploration stops with an error above 60,000 states or depth
16. Three polls and two abstract time steps bound this safety check. It does not
establish transport interruption latency, liveness or unbounded behavior.

## Deterministic mapping to this SDK

The model observes a waiter through `GET /atp/v3/chats/{chat_id}/tasks/{task_id}`.
The two public entry points are `ChatsService.wait_for_independent_job` and
`ChatsService.resume_delegated_job` (with their `AsyncChatsService` twins) in
`src/envai/client.py`; both read the raw snapshot under the capability they already
negotiated (`negotiated_gate` in `src/envai/_transport.py`) and never call
`cancelDetachedTask`, `startIndependentJob` or `delegateToTeam`.

| Invariant | Model rule | Python behavior | Corpus cases |
| --- | --- | --- | --- |
| P1 | never cancels remotely | no remote cancellation call exists in either waiter | `independent.timeout`, `independent.caller_cancellation`, `delegated.timeout`, `delegated.caller_cancellation`, `independent.timeout.terminal_after_deadline` |
| P2 | never resubmits a job | the waiters only read; an identity failure raises before the next read | `independent.mismatch.*`, `delegated.poll.target_conflict`, `delegated.poll.origin_mismatch` |
| P3 | the capability gate precedes the first read | `independent_jobs` or `delegated_job_lifecycle` is negotiated before the first task read | `independent.capability.only_independent_jobs`, `delegated.capability.only_delegated`, `delegated.capability.independent_waiter_refused` |
| P4 | only completed, failed or cancelled can be returned | `_job_status` raises `ProtocolError("unknown task status")` | `independent.status_outside_production` |
| P5 | stops after an identity failure | `_independent_snapshot` and `_delegated_snapshot` raise `ProtocolError` immediately | `independent.mismatch.task_id`, `independent.mismatch.target_chat`, `independent.mismatch.origin_present` |
| P6 | local stops leave the outcome unknown | `check_cancel` and `_late_read` raise `DeadlineExceeded` or `CancelledError` | `independent.timeout`, `delegated.timeout`, `independent.timeout.terminal_after_deadline`, `independent.caller_cancellation`, `delegated.caller_cancellation` |
| P7 | `task_unknown` is not `cancelled` | the 404 envelope surfaces as an API error | `independent.task_unknown` |
| P8 | no poll after failure | exceptions leave the polling loop immediately | `independent.timeout`, `delegated.timeout`, `independent.timeout.terminal_after_deadline` |
| P9 | a delegated omitted target is accepted | the receipt target is authoritative; only a conflicting target fails | `delegated.poll.target_omitted`, `delegated.poll.target_conflict` |
| P10 | an independent omitted target is rejected | the execution chat must be confirmed, so an omitted target is an identity failure | `independent.mismatch.target_chat_omitted`, `independent.mismatch.origin_omitted` |

`D.origin_required` and `D.origin_comparison` map to `_delegated_snapshot`.
`test_receipt_only_delegated_identity` advertises both capabilities and checks one
task GET, a nonempty unknown origin, empty and missing origins, omitted and
conflicting targets, and a conflicting task ID. `delegated.poll.origin_mismatch`
checks the retained request. The receipt never authorizes an independent task.

For both modes, `test_waiter_budget` controls the SDK clock without changing the
event loop. Each waiter creates one `RequestOptions.deadline` before negotiation.
A stop during negotiation permits no task GET (`live_start`). After negotiation
uses four of ten seconds, delivery at eleven must lose (`whole_wait`), whereas
completion at nine succeeds (`timely_terminal`). Cancellation during a poll and
advancing the clock after transport decoding exercise `stop_wins` and `_late_read`.
The tests compare every request with the allowed GET sequence.

In the frozen `independent.timeout.terminal_after_deadline` case, the loopback
server answers running once, records the next GET before the 120 ms invocation
deadline and attempts completed after expiry. `assert_late_terminal` and the
corpus error check require two task reads, timeout and no mutation. The socket
may already be closed, so the separate `late_delivery` control passes a decoded
terminal snapshot to each waiter after expiry. These controls do not add case IDs.
