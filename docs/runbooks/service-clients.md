# Service clients: create, rotate, disable

**What they are:** machine callers of the internal API (`/api/v1/internal/`), such as the Discord bot ([ADR-046](../architecture/adr/ADR-046-tokens-keys-service-clients.md), issue 0090).
**Code:** `building_blocks/auth/service_clients.py`, `building_blocks/management/commands/service_client.py`.
**Where to run it:** a shell on one backend instance of the environment, as for any `manage.py` command.

Every change takes `--reason` and `--by` (your user id). Both are logged with the change; the secret never is. A secret is printed once: copy it straight into the client's secret store, never into a ticket or a chat.

## Create a client

```sh
manage.py service_client create discord-bot \
    --scope contributions.write --act-as discord_member --quota 600 \
    --reason "The Discord bot records members' submissions" --by <your user id>
```

- `--scope` names an endpoint family the client may call, `<module>.<action>`; repeat it for each. An internal view states the one it needs (`required_scope`). The Discord bot needs `contributions.write` and `integrations.heartbeat` (its heartbeat, [integrations](../architecture/modules/integrations.md#heartbeat)). Scopes are set here only: a client made without one can't gain it later.
- `--act-as discord_member` lets the client act for a member named by `X-Act-As-Discord-Id`. Leave it out for a client that only acts as itself.
- `--quota` is calls a minute (default 600). Past it the client gets 429 with `Retry-After`.

The client then sends `Authorization: Service discord-bot:<secret>`.

## Rotate a secret

Rotate on schedule, when someone who saw the secret leaves, or at once if it may have leaked.

```sh
manage.py service_client rotate discord-bot --grace-hours 24 --reason "Quarterly rotation" --by <your user id>
```

1. The command prints the new secret. Put it into the client's secret store.
2. The old secret keeps working for `--grace-hours` (default 24, at most 168), so the client can be redeployed in that time without an outage.
3. Redeploy or restart the client so it reads the new secret.
4. Check it calls successfully, then let the grace period run out. `manage.py service_client list` shows when the previous secret stops working.

**If the secret leaked:** rotate with `--grace-hours 0`. The old secret stops working at once, so the client fails until it has the new one. If it can't be updated quickly, disable it instead (below).

A second rotation ends the first one's old secret at once: only the current secret and the one before it ever work.

## Disable a client

```sh
manage.py service_client disable discord-bot --reason "Secret leaked" --by <your user id>
```

Every secret the client had is refused from the next call, in every process. To bring it back, create a client with a new name: disabling is not undone in place.

## Check the clients

```sh
manage.py service_client list
```

It prints each client's state, scopes, capabilities, quota and any rotation in progress. Never a secret or a hash.

## When a client is refused

| Response | Code | Meaning |
|---|---|---|
| 401 | `unauthorized` | No `Service` credentials, a wrong secret, or an unknown or disabled client. |
| 429 on sign-in | `rate_limited` | Ten failed sign-ins this minute from that caller address. It clears within a minute. |
| 403 | `identity_access.scope_missing` | The client lacks the endpoint's scope. Create a client with it, or check the endpoint. |
| 429 on a call | `rate_limited` | The client is over its quota this minute. |
| 403 | `identity_access.act_as_refused` | `X-Act-As-Discord-Id` sent by a client without `discord_member`. |
| 400 | `identity_access.invalid_act_as` | The header isn't a Discord id (17 to 20 digits). |
| 404 | `identity_access.member_not_linked` | No active member (not suspended, not deleted) has that Discord id. |
| 400 | `identity_access.act_as_required` | The endpoint is made for a member, and the call named none in `X-Act-As-Discord-Id`. |
| 400 | `platform.invalid_dry_run` | `X-Dry-Run` is neither `true` nor `false`. Nothing was written. |

**Dry runs.** A call with `X-Dry-Run: true` writes nothing and answers as the real call would, with `X-Dry-Run: true` in the response. It still counts against the client's quota.

Each act_as use logs `service client <name> acts as user <user id>: <method> <path>`. Until `audit_event` exists (ADR-032), those lines and the change lines are the audit trail.
