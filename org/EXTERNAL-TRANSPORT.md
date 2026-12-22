# External-service transport and placement (A/B/C)

Status: **A is the home default and the only implemented option.** B is **not built**.
C is **gated on human sign-off**. Companion to the serving-side work in `system/agentsctl/ingress.py`, `system/agentsctl/web.py` (`POST /api/messages`) and
`agentsctl submit`; caller policy is in [`WORKFLOWS.md`](WORKFLOWS.md), the wire contract in
`agents/triage/contract-external-service-v0.1.md`.

The three options answer one question: **how does a calling service's request reach a home
supervisor?** They are not interchangeable flavours of the same endpoint — each one changes
who may reach the port, what fails when the other site is down, and what has to exist in
`org.json`, systemd and the firewall.

| | **A. Loopback HTTP** (chosen) | **B. Outbound-only peer polling** (not built) | **C. Cross-site inbound HTTPS** (gated) |
|---|---|---|---|
| **What it is** | Caller (or its final hop) is co-located with the supervisor and POSTs to `127.0.0.1:8787`, or calls `./agentsctl submit`. Per-caller shared secret. | No listener on either side. Each site makes only outbound connections and exchanges work through a relay/mailbox, polling on a timer. | The supervisor's HTTP surface is reachable from another site over TLS, directly or through a proxy. |
| **Latency** | ~ms to first byte; `202 Accepted` + message id immediately (`200 OK` on an idempotent replay). | Poll interval + relay delay (seconds to minutes). Acceptance is asynchronous by construction; worst case is one full poll period of unknown state. | ms to seconds over WAN; `202` + id immediately; TLS handshake adds a round trip on new connections. |
| **Exposure surface** | Loopback only, except office where the LAN (`0.0.0.0`) bind is the site default. No TLS, no firewall pinhole beyond office's human-allowed port, no DNS. Reachable by local processes — i.e. anything on the host that can read the caller's secret env (and, at office, by LAN peers holding the panel token). | No inbound port anywhere. But task bodies transit a third party (relay) and both sites hold relay credentials; the relay becomes part of the trust and retention story. | Internet-facing API. Needs TLS termination, certificate automation, rate limiting and an IP allowlist at minimum; every HTTP-surface bug becomes remotely reachable, and availability is now a public commitment. |
| **Failure mode when the peer is offline** | Immediate, visible error (`ECONNREFUSED` / `401`). Nothing is queued silently; the caller knows the request did not land. | **Silent staleness.** Nothing is lost, but nothing is visible either: tasks sit at the relay until the peer returns, and the caller cannot distinguish "queued at relay" from "never sent" without correlation ids. | Immediate connect/DNS/TLS error to the caller (visible), but the listener must be monitored; a home outage is visible to the outside world. |
| **What it needs in `org.json`** | `web.host = "127.0.0.1"` (unchanged, except office — see below); `external_callers.<id>` with `agents`, `projects`, `secret_env`, `callback_secret_env`, `mode`. | No `web` change. New relay section (endpoint, credential env, poll interval) and a poller config; not present today. | `web.host` widened or fronted by a proxy; trusted-proxy/caller-IP settings; `external_callers` as above. Policy requires human sign-off before the bind changes. |
| **systemd** | No change: `agentsctl-web.user.service` already runs the loopback listener. | A new timer/service for the poller on both sites. | New reverse-proxy/TLS unit (or drop-in) plus cert renewal; the existing unit stays loopback behind the proxy. |
| **Firewall** | No rule, except office: the human allows the listening port there (agents cannot read or change `ufw`). | Outbound egress to the relay only; inbound stays closed. | Inbound 443 pinhole, NAT/port-forward, DNS record, cert issuance; monitoring and log shipping. |
| **Implemented today** | Yes — WS1 ingress, per-caller secret, allowlist, idempotency. | No. | No. `:8787` stays loopback everywhere except office (below). |

## Decision

**Dated record — 2026-11-23, human-chosen (thread `msg_1795438888632258dee`, choice
`msg_1795439310122715720`, triage ack `msg_17954392709492d4771`): option A.** Stated
framing: **async submit + polling over loopback with a dedicated per-caller token.** B is
the fallback if A cannot be honoured; **C is rejected**. This is settled — do not reopen the
transport question without a new human decision. Contract v0 acceptance is the WS1 path
only: per-caller secret authentication against `external_callers`, `202` + message id
(`200` with the same id on an idempotent replay), then polling to
`runtime/out/<run_id>/result.json`. Caller allowlist echo (WS4, PR #486), the
expired-request sweep (WS2, PR #491) and the retention window for external results (WS3,
PR #490) have since shipped as additive behaviour; a frozen result schema is still
build-later. None of them widen contract v0 acceptance.

Known gaps as configured today (none of them change the bind):

- `external_callers` callers as configured today:
  - `upstream-app` — **office-only since 2026-11-29; registered and serving on office since
    2026-11-27** (home's `upstream-app-home` development instance registered 2026-12-19 and
    its production-like test instance on `7001` added 2026-12-21 do not register this
    caller, and neither home directive reopens it) (`agents = [upstream_search]`, `secret_env = AGENTS_UPSTREAM_APP_CALLER_SECRET`,
    900s, `mode = "pull"`, PR #495 values). Home's tracked `system/config/org.json`
    registers neither `agents.upstream_search` nor `external_callers.upstream-app`, and
    `system/config/upstream_search_mcp.json` is not tracked at home (incident
    `incident.private-data-in-home-repo-2026-11-29`); the block lives only in office's
    `AGENTS_ORG_CONFIG` registry, which replaces the shipped config.
    It was deregistered on 2026-11-23 because the secret was missing and the lane failed
    closed `401`; the secret was provisioned on the serving host on 2026-11-27, the agent
    block and caller were re-registered with the same values, and live acceptance passed
    on `:8787`: `401` with no secret, `401` with a wrong secret, `202` on the first POST,
    `200` with the same message id on an identical replay, and polling reached
    `state=done`. Verify propagation by **stat ordering**, never by reading the process
    environment: compare `shared/.env` mtime against the `projectsv2`
    `ActiveEnterTimestamp` and require the timestamp to be later. `/proc/<MainPID>/environ`
    is root-owned, mode `400`, under `ptrace_scope=1`, so it is not readable evidence. The
    `projectsv2` unit declares no `EnvironmentFile`; `/opt/projectsv2` reads `shared/.env`
    itself at startup, so a `systemctl restart projectsv2` is the only propagation step
    (never a redeploy). A later unset/changed secret silently returns the lane to
    `401 caller secret is not configured`, so re-run the stat check after any restart.
    The lane's data tools are the four deterministic, read-only UpstreamService lookups from
    `system/tools/upstream_lookup_mcp.py` (MCP server wired by the office-local copy of
    `upstream_search_mcp.json`), which load UpstreamApp's `services/upstream_lookup.py`
    with the app's existing encrypted Upstream settings. There is no shell, write, DB or
    generic HTTP tool on the lane.
  - `upstream-app-ai` — the same service under `agents = [implementer, generalist]`,
    `projects = [upstream-app]`, `secret_env = UPSTREAM_APP_AI_AGENTS_SECRET`,
    `max_deadline_seconds = 86400`, `enabled = true`, `mode = "pull"`; it is in the
    shipped config (PR #493) and is not a substitute for `upstream-app`, nor does it widen
    `upstream-app`'s `upstream_search`-only allowlist.

  The ingress rejects any caller id that is not in that map, and a caller whose
  `secret_env` is unset in the host environment fails closed `401`. Secrets are per host:
  because the client is loopback-only it must send the slug whose `secret_env` is set on
  the supervisor it posts to, with an agent from that slug's allowlist (office has
  `AGENTS_UPSTREAM_APP_CALLER_SECRET` only, so `upstream-app` + `upstream_search`; `upstream-app-ai`
  requires `UPSTREAM_APP_AI_AGENTS_SECRET` plus `implementer`/`generalist`).
- `mode = "webhook"` is accepted but never delivered (see above) — clients must poll.

1. **A is the home default.** External submissions go through `./agentsctl submit` or
   `POST 127.0.0.1:8787/api/messages` with `X-Agents-Caller` +
   `X-Agents-Caller-Secret` — or, at office, the same call on the LAN address (see the
   site exception below). Where `AGENTS_WEB_TOKEN` is set, valid caller credentials
   alone authorise the service routes: `POST /api/messages` (submit, PR #516),
   `POST /api/runs/<id>/cancel` and the matching `GET` polls. Every other route stays
   panel-token only, and the caller secret is identity, never a substitute for the panel
   token. **No mTLS, no OIDC in v0.**
2. **B is not built.** Nothing in this repo polls a peer; the mail/outbox path is
   human-shaped and is not a task relay.
3. **C is gated on human sign-off.** At every site except office, do not bind `:8787`
   beyond `127.0.0.1`, do not add a tunnel or proxy, and do not port-forward it. Changing
   that is a separate deploy decision with the firewall/TLS prerequisites above.

### Site exception: office binds the LAN by default

**Human policy 2026-11-23 (thread `msg_17954487381212a2d49`; shared memory
`office.network-installs-lan-only`):** office installs are remote-access only, so the LAN
bind is the office default, not an opt-in.

- **office: bind `0.0.0.0`; never assume loopback.** `127.0.0.1` on the office host is
  unreachable by design. Name the listening port in the install notes (`8787` panel,
  `8790` showcase).
- **This is not option C.** A LAN bind inside the office network adds no cross-site
  inbound leg, no TLS termination and no public exposure; it needs no new sign-off. Loopback
  remains the default at every other site.
- **Agents own the unit/drop-in; the human owns the firewall.** Agents edit the unit or
  drop-in and verify with `ss -ltnp | grep :<port>`. On `office-host` `ufw` is human-only —
  no passwordless sudo and `ufw status` is unreadable by agents — so the human allows the
  port and confirms. Until then do not claim reachability or ask another site to probe it.
  Panel auth is header-only (`X-Agents-Token`, or `Authorization: Bearer` since #591, from
  `AGENTS_WEB_TOKEN`); `?token=` is rejected. Auth stays required, so an off-box
  unauthenticated `401` is the expected pass.

## Placement assumption this creates (state it to the caller)

A is a *transport*, not a *placement*. It presumes the caller process — or a small
co-located bridge that speaks A to the supervisor — runs on the home host. If the caller
must stay at another site and call home directly, that cross-site leg is **C** and is
therefore **not approved**. The contract already says it does not assume remote
reachability; a caller-facing doc must not promise it.

## Accepted status set (WS1 ingress)

The wire status codes are fixed by `system/agentsctl/ingress.py`; clients must treat exactly
this set as accepted:

| Status | Meaning | Client action |
|---|---|---|
| `202 Accepted` | New task accepted; response carries the message id (`task_id`) and `thread_id` | Store the id, then poll |
| `200 OK` | Idempotent replay of the same `(caller, caller_task_id)`; same `task_id`, no second row | Treat as accepted; do not re-submit |

Everything else is a refusal: `400` malformed envelope or privileged field, `401` unknown
caller or bad/missing caller secret, `403` caller disabled, agent/project not in the
caller's allowlist, or a webhook requested by a pull-only caller, `409` `caller_task_id`
reused with a different body, `422` project not registered. The ingress does not throttle
at v0: `429` and `503` are reserved in `external.REJECTION_STATUS` but never returned.
Clients should therefore treat **any non-`2xx`** as a refusal rather than enumerating
codes. There is **no** `201`: this endpoint is asynchronous by construction, so a caller that only
retries on `201` will treat every success as a failure. A `2xx` is the whole success
signal — there is no blocking wait.

## Result delivery and retention (WS3 answer, unchanged)

- Authoritative artifact: `runtime/out/<run_id>/result.json`, also persisted as
  `runs.result_json`. It is **keyed by run_id, not message id**.
- Canonical poll: `agentsctl result <msg_id>` (or `agentsctl show <msg_id> --payload`)
  prints the frozen payload bytes from `external.payload_bytes` — exactly the bytes a
  callback would carry, so poll and callback cannot drift. There is one serializer; do
  not add a second.
- Resolution without the canonical payload: `agentsctl show <msg_id> --json` → `runs[]`
  (`id` = run_id, `result` = parsed JSON) → `runtime/out/<run_id>/result.json`. A message
  may have several attempts; use the terminal run.
- `POST` returns the id only. There is **no** blocking wait, no `refs.wait`, and no result
  endpoint. Poll `result`/`show`/`GET /api/state`/`GET /api/queue`.
- **Webhook callback is declared, not delivered.** A caller may register
  `mode = "webhook"` with `callback_secret_env`, but no sender exists yet. Clients must
  poll; nothing is pushed.
- Retention: **30 days** for finished messages/runs (`retention.prune` default
  `days=30`); run events and transcripts have a shorter 7-day window, so a client must not
  depend on `GET /api/runs/<id>/events`. GC protects `runtime/out/<run_id>` for external
  tasks (`messages.idempotency_key` starts with `external:`) for the same 30-day window,
  and keeps a `needs_input` task's output until it is resolved, so the authoritative result
  file does not disappear at the shorter 14-day runtime window. After the retention window
  the result file and row are gone; a caller that needs a longer record keeps its own copy.
