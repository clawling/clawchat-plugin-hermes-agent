# Runtime task observations (opt-in)

This optional producer reports a conservative subset of user-started work over
the existing authenticated ClawChat connection. It has no reporting token and
does not infer task success from natural-language replies.

## Definition: `hermes-plan-v1`

One report describes one real Hermes execution turn, not each plan item. The
producer observes successful native `todo_list` **writes** and the runtime's
`on_session_end` terminal hook, bound to the same execution nonce and turn ID.
The source must be an authenticated owner input, with no guest speakers or
synthetic/background notification. Only that configured owner's tasks count.

Success requires all of:

- A nonempty native task list was written during this turn and every entry is
  `completed` in the last observed successful write.
- The host explicitly recorded `completed=true`, `failed=false` and
  `interrupted=false` at the terminal hook. Missing fields are unknown.
- A visible final result was accepted for sending and gateway processing ended
  in `SUCCESS`. Silent, empty and runtime-status-only responses do not qualify.

A runtime failure or interruption of a tracked task is reported as `failed` or
`cancelled`. A terminal cancelled plan is cancelled. A normal reply, reading an
old completed plan, an incomplete plan, a stale execution callback, an unbound
tool call or background work cannot produce successful activity. An otherwise
successful turn without result acceptance stays unconfirmed.

This is intentionally incomplete coverage. Unplanned single-step tasks, other
platforms/runtimes, CLI/Web entrypoints and scheduled work are not covered.
This definition needs operator review before activation; reporting starts with
new work and does not reconstruct old tasks. The terminal hook's observation
time is the completion time. Sending acceptance is not a device read receipt.

The source hook shape was checked against Hermes `v0.22.5` in
`agent/turn_finalizer.py` and `tools/todo_tool.py`; older hosts without these
terminal fields stay unconfirmed. Native task-list content and result text are
never copied into reports. No upstream Hermes source patch is installed.

## Configuration

All settings use the existing profile-scoped environment reader. No endpoint
or service credential is configured in an instance.

| Setting | Meaning |
| --- | --- |
| `CLAWCHAT_TASK_REPORTS_ENABLED` | Exactly `1` enables observation; absent is off. |
| `CLAWCHAT_TASK_INSTANCE_ID` | Explicit instance identity; receiver verifies it. |
| `CLAWCHAT_TASK_OWNER_USER_ID` | Explicit owner; must match the verified owner input and receiver ownership lookup. |
| `CLAWCHAT_TASK_SYSTEM_TEST` | Required `0` or `1`; missing/invalid classification disables reporting. Test accounts are also excluded by the receiver's authoritative test-account list. |

Data is in a sibling `*-task-reports.sqlite` beside the profile's existing
ClawChat database, mode `0600`, namespaced by Agent account, instance and owner.
Atomic SQLite transactions retain observations and an immutable report outbox.
Partial observations are not promoted after a crash without the missing runtime
or delivery facts. Pending reports survive restart. They contain only IDs,
status, trigger, test flag, definition version and timestamp, with no task text.

## Delivery and compatibility

`agent.task.finished` carries the reviewed definition and terminal fields. The
server derives the reporting Agent identity from the connection, validates the
instance binding downstream and replies with `agent.task.receipt`:

- `stored`: receiver transaction succeeded (or was already stored); settle the
  report but retain its deduplication row.
- `retry`: retain and retry; a socket write alone never settles it.
- `rejected`: retain as rejected for operator inspection, without automatic
  retry. This can include reports whose instance was deleted/rebound before a
  receipt arrived; previously stored history remains stored.

Pending reports are sent in batches of at most 16 every 30 seconds. Reconnect
starts a fresh fenced worker; account replacement cannot replay another
account's queue. Older servers that lack this event send no task receipt, so
the outbox remains pending. Other message and delivery ACKs are unchanged.

Deploy the receiver, then the server relay, then this producer. Keep observation
off until the operator approves credentials, exact instances and activation.
The server-only token must never be placed in the instance. An authenticated
runtime report is telemetry from user-modifiable software, not a tamper-proof
proof suitable for billing or reward issuance.

Rollback turns this opt-in setting off and reloads the plugin, then disables
the relay/receiver under their own deployment procedures. Older plugin versions
ignore this separate database. Keep its pending and rejected rows for recovery;
do not erase task/event history to roll back software.
