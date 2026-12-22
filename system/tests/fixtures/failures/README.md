# Frozen failure-replay corpus (SI-132)

Twenty payloads captured from `runtime/db/agents.sqlite` on 2026-12-12, each
with the class a classifier must return. The corpus exists so classifier and
recovery changes (SI-111, SI-113, SI-116, SI-117, SI-133) can be measured
against fixed evidence instead of a fresh sample.

Verify with:

    python3 -m unittest system.tests.test_failure_corpus -v

The suite loads the manifest, re-hashes every fixture, and replays all twenty
payloads through `agentsctl.failure_corpus.classify`; it reports `20/20`.

## Composition

| Class | Acceptance name | Count | Captured surfaces |
|---|---|---|---|
| `thinking_400` | thinking-400 | 4 | `runs.error`, `session.error` |
| `create_exists` | create-exists | 4 | `tool.execution_complete` (`create`) |
| `kill_pid` | kill-PID | 4 | `tool.execution_complete` (`bash`) |
| `turn_budget` | turn-budget | 4 | `runs.error` |
| `external_sigterm` | sigterm | 4 | `runs.error` |

Every fixture names `source.run_id`, the agent and message, and the capture
time, so a replay can be traced back to the run it came from. The payload text
is the captured failure text, not a paraphrase. `create` fixtures elide the
non-classifying `file_text` body and keep its byte count; every other request
field used to trigger the failure is kept.

## Fixture shape

```json
{
  "schema": 1,
  "id": "kill-pid-1",
  "captured_at": "2026-12-12T03:30:00Z",
  "source": {
    "kind": "tool.execution_complete",
    "run_id": "run_17967928966007306a1",
    "agent": "ops",
    "message_id": "msg_1796792895125fefe29",
    "run_started_at": "2026-12-09T05:08:17Z",
    "event_type": "tool.execution_complete",
    "tool_call_id": "call_00_QZifOqhppe7VtuFsw3Uf2439",
    "tool": "bash"
  },
  "expected_class": "kill_pid",
  "payload": {
    "surface": "tool.execution_complete",
    "tool": "bash",
    "tool_call_id": "call_00_QZifOqhppe7VtuFsw3Uf2439",
    "request": {"command": "...; kill %1 2>/dev/null; ..."},
    "result": {
      "success": false,
      "content": "Command not executed. The 'kill' command must specify at least one numeric PID. Usage: kill <PID> or kill -9 <PID>"
    }
  },
  "payload_sha256": "c19820f9...",
  "note": "kill %1: a job spec is not a numeric PID"
}
```

`source.kind` must equal `payload.surface`. The three surfaces are
`runs.error` (`text`), `session.error` (an exact event object; the classifier
reads `event.data.message`) and `tool.execution_complete` (the classifier reads
`result.content`).

## Freeze contract

`agentsctl.failure_corpus.load_corpus()` refuses to load when:

- the file set differs from `_manifest.json`;
- a fixture `id`, class or file hash differs from the manifest;
- `payload_sha256` no longer matches the payload;
- `source.kind` and `payload.surface` disagree;
- the manifest class counts differ from the fixtures.

An intentional change must update the fixture values and `_manifest.json` in the
same commit. Do not edit a captured payload to make a classifier pass: add a new
fixture for a newly observed shape and record it in the manifest instead.

## Classification precedence

Terminal run causes outrank an embedded provider or tool error in the same
captured tail:

1. `turn_budget`
2. `external_sigterm`
3. `thinking_400`
4. `create_exists`
5. `kill_pid`

So a run that hit its 80-turn budget and then logged a 503 is a `turn_budget`
payload, while a provider 400 that ended a run is `thinking_400`. The reference
matcher is intentionally small; production code keeps its own classifier
(`metrics.classify_error`, `stop_policy`, and the tool-error taxonomy) and this
corpus is the fixed expectation those classifiers are compared against.
