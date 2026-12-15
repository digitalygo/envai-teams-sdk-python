# Waiter model 1.3.0

The 1.2.0 checker returned terminal observations immediately. Its timeout required three polls, so a case ID in the metadata was not evidence that a late response lost. Version 1.3.0 separates dispatch from delivery, including during capability negotiation. It leaves the old artifacts and the 53-case revision 3 corpus intact.

## Reproduce the shared check

From the artifact root, with Python 3 (verified with 3.14.7, standard library only):

```bash
cd evidence/model
sha256sum -c SHA256SUMS.v3
python3 waiter_model_check_v3.py --model waiter-model.v3.json --check --negative --json checker-report.v3.json
sha256sum -c SHA256SUMS.v3
sha256sum -c SHA256SUMS
(cd .. && sha256sum -c accepted-SHA256SUMS)
```

The canonical graph has 992 distinct states, 1,048 edges and maximum BFS depth 10. All 24 witness paths replayed. Each of 18 mutants produced exactly its declared nonempty set of violations. Together they exercised all 20 properties. `checker-report.v3.json` records per-run counts, initial and final witness states, first counterexamples by property, and the checker and model digests. Both files form the executable model: JSON supplies observations, identity rules, bounds, witness expectations and mutation oracles. `transitions` and `violations` in Python define the relation and predicates; the JSON invariant titles document them.

These controls must exit nonzero. The first cuts canonical exploration; the second would allow canonical completion but cuts `reset_after_negotiation` at depth 11.

```bash
python3 waiter_model_check_v3.py --model waiter-model.v3.json --check --negative --max-states 991
python3 waiter_model_check_v3.py --model waiter-model.v3.json --check --negative --max-depth 10
```

## State and limits

- Eight initial states combine independent or delegated mode, required capability present or absent, and original request retained or unavailable. The latter bit is immaterial for independent jobs. No request has started. The caller owns one absolute deadline from entry.
- `start_capability` dispatches `GET /atp/v3/capabilities`. `authorize` requires `independent_jobs` or `delegated_job_lifecycle` according to mode. `deny` fails compatibility before any task read. The Boolean abstracts feature membership, not parsing or cache behavior.
- `ready` includes an interval between reads. `start_poll` counts a dispatched `GET /atp/v3/chats/{chat_id}/tasks/{task_id}`. Only one request can be pending. `receive:running_ok` permits another read. A valid terminal delivery returns immediately. The 13 observations represent status and single identity variations, not all malformed payload combinations.
- Continuous time is abstracted as interleaved arrivals. Elapsed 0 is fresh, optional `spend` advances to 1, and `expire` reaches the original deadline 2 from either live value. A response at or after the boundary is ordered after expiry. `caller_cancel` and `expire` can win at entry, during negotiation, while ready or during an authorized read. The first stop fixes a local failure and unknown outcome. One outstanding response can still arrive as `late:*`, without another dispatch, status return, remote cancellation or resubmission. No response is required for local failure.
- Three reads cover running, running, terminal. At the read bound no further dispatch is modeled; timeout remains a separate event, not an inference from the count. BFS checks every outgoing edge including edges to seen states. More than 60,000 states or a new state beyond depth 16 aborts any run. Witness replay follows actual transitions even when BFS merged paths. This checks finite safety, not liveness, fairness, transport interruption latency, simultaneous clock scheduling, unbounded waits or SDK conformance.

## Case and implementation mapping

P1 and P2 prohibit remote cancellation and resubmission throughout. P3 checks authorization, P4 checks returned statuses, P5 requires protocol failure on rejected identity, P6 checks unknown local outcomes, P7 separates `task_unknown`, P8 prohibits another read after failure, and P9 and P10 distinguish omitted targets. The two origin properties test the decision independently of the acceptance bit. Each mode also checks `whole_wait`, `live_start`, `stop_wins` and `timely_terminal`.

| Frozen case IDs or suffixes | Transition and observable result |
| --- | --- |
| `independent.capability.only_independent_jobs`, `delegated.capability.only_delegated`, `delegated.capability.independent_waiter_refused` | Authorize the correct waiter only. The last case invokes the independent waiter and must deny it with zero reads. |
| `independent.poll.running_to_completed`, `running_to_failed`, `running_to_cancelled`, `delegated.poll.target_match` | Poll running then return the delivered terminal status before expiry. Remote cancelled status is not caller cancellation. |
| `independent.mismatch.task_id`, `target_chat`, `target_chat_omitted`, `origin_present`, `origin_omitted` | Require matching task and execution chat and an explicitly empty origin. Stop on mismatch. |
| `independent.task_unknown`, `independent.status_outside_production` | Distinct API failure and rejected blocked status respectively. |
| `delegated.poll.target_omitted`, `target_conflict`, `origin_mismatch`, `resume_without_request` | Trust receipt task and target. Accept an omitted snapshot target, reject a conflict. Require nonempty origin; compare its value only with a retained request. |
| `independent.timeout`, `delegated.timeout`, `independent.caller_cancellation`, `delegated.caller_cancellation` | Unknown local result, no subsequent poll. Separately exercise stops during negotiation and between reads. |
| `independent.timeout.terminal_after_deadline` | Authorize, read running, dispatch a second read, expire, consume late completed. Two starts total, no result or remote action. Repeated running responses collapse to one in this witness; the fixture's 10 ms interval and 120 ms timeout are not clock measurements by the model. |

Server pin `942e61b745914617d2c146ace2a4b311850729f7`, `apps/execution-plane/internal/chat/delegation.go:32-35,56-58,69-75`, requires a nonempty delegated origin even on receipt-only resume. The frozen resume case is positive, not evidence of empty-origin rejection. Add independent SDK regressions outside the corpus: replay that valid receipt with empty and missing snapshot origin, require protocol failure after one read, and keep a nonempty origin with no retained request as the positive control. Preserve the omitted-target positive case with a valid origin.

## SDK run targets

These are conformance targets, not runs performed by this shared correction. From each SDK root after distributing the identical versioned pair under `tools/waiter-model/`, run the following and the applicable row below. Build TypeScript first. Use the SDK's configured test environment.

```bash
python3 tools/waiter-model/waiter_model_check_v3.py --model tools/waiter-model/waiter-model.v3.json --check --negative
```

| SDK and production entry points | Corpus and focused regression targets |
| --- | --- |
| Go `Client.WaitIndependentJob`, `Client.ResumeDelegatedJob` in `job_waiters.go` | `go test -count=1 .` including `TestSharedSDKParityCorpus` and `job_waiters_test.go` |
| Python sync and async `chats.wait_for_independent_job`, `chats.resume_delegated_job` | `python -m pytest tests/test_shared_parity_corpus.py tests/test_independent_jobs.py` |
| TypeScript `waitForIndependentJob`, `resumeDelegatedJob` in `src/client.ts` | `node --test tests/sdk-parity.test.mjs tests/independent-jobs.test.mjs` |
| PHP `ChatsService::waitForIndependentJob`, `ChatsService::waitForDelegatedJob` | `vendor/bin/phpunit tests/Parity/SharedParityCorpusTest.php tests/Client/IndependentJobWaitTest.php` |

In each focused target, gate capability delivery past timeout or cancellation and verify zero task reads. Then consume part of the budget during negotiation and gate an authorized poll past the original deadline or cancellation. Check both modes, no further GET, no remote mutation, and a timely terminal control. The `shared_budget`, `capability.*`, `ready.*`, `poll.cancelled_local` and delegated late witnesses are supplemental model paths, not new frozen IDs. The shared check makes no claim that any SDK already exercises them.
