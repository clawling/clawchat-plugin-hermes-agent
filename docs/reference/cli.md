# CLI reference

The plugin exposes activation, installation recovery/status, and output visibility
commands. The activation surfaces wrap the same
`clawchat_gateway.activate.activate_and_maybe_restart` coroutine; pick whichever
matches the host. `/clawchat-output` sets the output visibility preset. The plugin additionally
backs the host's own `hermes gateway setup` flow (Interactive setup, below) via
`setup_fn`; that command belongs to Hermes, not to this plugin.

## In-session slash command

```text
/clawchat-activate CODE [--restart] [--no-restart] [--new-account] [--repair]
```

- Registered through `ctx.register_command("clawchat-activate", ...)`
  (`__init__._register_commands`).
- Handler: `clawchat_gateway.commands.handle_clawchat_activate_command`.
- Requests a detached gateway restart by default. Use `--no-restart` to skip it.
  The reply says where the outcome is logged, or gives the next step instead
  when no restart is possible (see
  [`../activation.md`](../activation.md#restart-or-reload)).

## Top-level `hermes clawchat …`

```bash
hermes clawchat activate CODE [--restart] [--no-restart] [--new-account] [--repair]
```

- Registered through `ctx.register_cli_command("clawchat", ...)`
  (`__init__._register_cli_commands`).
- Available on Hermes builds that surface plugin CLI commands through
  the top-level parser. **Not** available on plain v0.12.0.
- Handler: `clawchat_gateway.cli.handle_clawchat_cli`.

## v0.12.0 compatibility script

```bash
python "${HERMES_HOME:-$HOME/.hermes}/plugins/clawchat/clawchat_cli.py" activate CODE [--restart] [--no-restart] [--new-account] [--repair]
```

- Standalone Python entrypoint at `clawchat_cli.py`.
- Adds the plugin root to `sys.path` and re-uses the same
  `setup_clawchat_cli` parser as `hermes clawchat …` above, so it accepts the
  same flags.
- Use this when `hermes clawchat …` is not exposed.

## Installation recovery and status

`hermes clawchat status` prints JSON with a short install ID, superseded state
(time, winner version, owner notice outcome), and the last lock holder record. Lock state is available for in-process gateways;
a separate CLI process reports `unknown` because the record can outlive its holder.
JSON also includes [`compression`](../configuration.md#effective-compression-point) settings and provenance; when a host cap overrides an explicitly set plugin cap, stderr prints one warning line.
JSON also includes `local_database`, a read-only snapshot of the profile's local SQLite store (it never creates directories or databases and never runs migrations):

- `state`: `"ok"`, `"not_created"`, `"pending_migrations"`, or `"unavailable"`. `pending_migrations` is normal between a plugin upgrade and the next gateway start; if it persists while the gateway runs, check its log and free disk space.
- `source`: `"gateway"` when read from the sidecar `<db-filename>.status.json` published by the gateway, or `"probe"` when inspected directly by the CLI (opening the file read-only, checking `schema_migrations`, and checking write access on the file and its parent directory, or on the nearest existing parent when no database exists yet; for the default profile, a legacy SQLite file at `$HERMES_HOME/clawchat.sqlite` is probed if the new path does not yet exist).
- When `state` is `"unavailable"`, the object also carries `reason` (an error classification without paths or raw exception text) and, for readable gateway records, `failed_at` (UTC ISO timestamp); stderr prints `clawchat: local database unavailable / 本地数据库不可用 (<reason>)`, while the exit code remains `0`.
- An unreadable or malformed status file is reported as `state: "unavailable"`, `source: "gateway"`, `reason: "unreadable status record"`.
- If the gateway exits while the database is unavailable, its sidecar status file remains on disk as the last recorded failure until the gateway recovers or restarts cleanly.

`hermes clawchat reclaim` clears superseded state; a running gateway reconnects
within 30 seconds, otherwise it connects on next startup. `/clawchat-reclaim` takes
no arguments and also immediately wakes this process's waiting connections.
Run recovery on the installation you intend to use: it can displace the other one.
A missing state is a successful no-op. The compatibility script also accepts
`status` and `reclaim`. Successful activation clears superseded state as well.

## Output-visibility slash command

```text
/clawchat-output minimal|normal|full
```

- Registered through `ctx.register_command("clawchat-output", ...)`
  (`__init__._register_commands`).
- Handler: `clawchat_gateway.commands.handle_clawchat_output_command`.
- Takes exactly one argument; anything else returns
  `usage: /clawchat-output minimal|normal|full`. An unsupported mode returns the
  same usage line plus the validation message.
- Applies the preset by rewriting `$HERMES_HOME/config.yaml`
  (`output_visibility.apply_output_visibility`): `platforms.clawchat.extra`
  (`output_visibility`, `runtime_status_messages`),
  `display.platforms.clawchat`, and `agent.gateway_notify_interval` /
  `agent.gateway_timeout_warning`. It is a host-wide platform setting, not a
  per-chat or per-session preference, and it does **not** restart the gateway.
- On success it replies with the resolved visibility, runtime-status state, and
  detail level. The change applies to new ClawChat messages.
- Full preset-to-config mapping: [`../output-visibility.md`](../output-visibility.md).

## Interactive setup

```bash
hermes gateway setup
```

- Backed by `clawchat_gateway.setup.setup_clawchat_platform` (passed
  into `register_platform` as `setup_fn`).
- Prompts for the activation code and the API base URL, then exchanges
  the code **without** scheduling a restart so the surrounding
  `hermes gateway setup` flow can manage the lifecycle.

## Flag summary

| Flag           | Default                              | Behavior                                                                                  |
|----------------|--------------------------------------|-------------------------------------------------------------------------------------------|
| `CODE`         | required                             | Single-use activation code. Use exactly as provided; do not normalize, lowercase, or retry. |
| `--restart`    | absent                               | Compatibility flag; activation requests a detached Hermes gateway restart by default. |
| `--no-restart` | absent                               | Skip the detached Hermes gateway restart after activation. |
| `--new-account` | absent                              | Replace this profile's ClawChat identity with a brand-new agent. Drops the stored `extra.user_id` from the replay so the code pairs a fresh agent instead of re-binding to the incumbent one. Required when the profile is already paired and you want a *second* agent under the same profile — or when the identity was inherited from a cloned config. |
| `--repair`     | absent                               | Re-pair the agent this profile already holds, keeping its identity. Replays the stored `extra.user_id` and spends the code on it; it never creates a new agent. Only for "this profile paired its own agent and lost its token". Refused with `UnprovenRepairError` when the profile cannot prove it owns that identity (no matching `extra.profile` stamp and no local pairing record) — the shape of a cloned or copied `config.yaml`. |

Without `--new-account` or `--repair`, activation on an already-paired profile
is refused up front with `ExistingActivationError` (exit code `1`), and the
single-use connect code is **not** spent — the message names both flags and the
`hermes profile create` path for a second agent.

## Exit codes

| Code | Meaning                                                                                              |
|------|------------------------------------------------------------------------------------------------------|
| `0`  | Activation succeeded. Prints `clawchat: activation complete for <user_id>` to stdout.                |
| `1`  | `ClawChatApiError` (validation, auth, network, etc.). The CLI prints `clawchat: activation failed (<kind> [<path>] [status=N] [code=N]): <message>` to stderr, followed by `clawchat: next_action=<value> [retry_after_seconds=N]` and `clawchat: hint: <sentence>` lines when the server sent them (see `docs/activation.md` § Connect-code failure guidance). |
| `1`  | `ExistingActivationError` / `UnprovenRepairError` — a local precondition failure, refused before the code is spent. The CLI prints `clawchat: activation refused — <message>` to stderr. |
| `2`  | `clawchat_cli.py` / `cli.handle_clawchat_cli` got no subcommand — prints help.                       |

## What activation writes

See [`../install.md`](../install.md) for the install-level summary. The
authoritative implementation is in
`clawchat_gateway/activate.py:persist_activation`.
