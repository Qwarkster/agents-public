# Supervisor log sources — canonical contract and alias rules

Status: **canonical**. The ACK `sources[]` shape below is authoritative for every
log-source producer and reader (office and home). The schema frozen in
[#578](https://github.com/Qwarkster/agents/pull/578) is **superseded** by this
document: its field names are accepted as reader aliases, never emitted by writers.
The operational runbook for the office listener stays in
[`system/deploy/log-stream.md`](../system/deploy/log-stream.md).

## Canonical shape (ACK `sources[]`)

```json
{
  "sources": [
    {
      "name": "upstream-app-prod",
      "site": "office",
      "transport": "sse",
      "endpoint": "http://192.0.2.28:8787/api/logs/upstream-app-prod/stream",
      "auth": {
        "token_ref": "AGENTS_WEB_TOKEN",
        "header": "X-Agents-Token",
        "scheme": "header"
      },
      "scrollback_lines": 200,
      "latency_budget_ms": 2000,
      "fallback": {
        "transport": "http-tail",
        "endpoint": "http://192.0.2.28:8787/api/logs/upstream-app-prod?limit=200"
      }
    }
  ]
}
```

Field rules:

- `name` — URL-safe, unique; used as `?source=`. Required.
- `site` — `office` | `home`; routing/display only.
- `scope` — absent for a portable entry; `"site"` marks a source that exists only
  at `site`. A reader at any other site never creates a follower: no connect, no
  retry, and the rest of the file still loads. Instead the entry is listed as a
  **display-only placeholder** (`state: "error"`, `error: "only available at site
  <site>"`, additive `available_at`/`remote`) so the panel can explain why the
  source is unreadable there rather than showing no sources at all. Reading one
  addressed by `id` returns 404 naming the owning site. The reading site is
  `AGENTS_SITE`, falling back to `AGENTS_LOCATION`, then `home`.
- `transport` — `sse` (live stream), `http-tail` (one-shot scrollback), or `push`
  (bounded ingest into a receiver that exists). `sse` is the default for a live source.
- `endpoint` — absolute HTTP(S) URL; no secret may appear in it, and the `?token=`
  query form is rejected with 401 by design.
- `auth` — `token_ref` is the **environment variable name** only, never the token;
  `header` is the wire header; `scheme` is `header` (the only accepted scheme).
- `scrollback_lines` — lines served on attach; office default 200, hard cap 5000.
- `latency_budget_ms` — publish-to-panel budget the producer commits to; office 2000.
- `fallback` — optional `{transport, endpoint}` used when `sse` is unreachable.

Producers may return **additive** extras that are not part of the contract (office
publishes `id`, `label`, `state`, `path`, `exists`, `size`, `mtime`; a foreign-site
placeholder publishes `scope`, `available_at` and `remote`). `id` and `label`
are aliases (see below); the rest are display/status fields a reader may ignore.

## Alias rules

Readers **must** accept the aliases below and prefer the canonical key. Writers
**must** emit canonical keys only (plus the documented additive `id`/`label`
aliases). Precedence is always `canonical ?? alias ?? default`.

| Canonical | Accepted alias (#578) | Rule |
|---|---|---|
| `name` | `id` | Same value. `name` wins if both are present and differ. |
| `endpoint` | `url` | Same value. |
| `transport: sse` | `transport: pull` | `pull` means "stream from `endpoint`" → treat as `sse`. |
| `transport: http-tail` | — | No alias. A polling reader with no `fallback` uses `endpoint` with one-shot tail. |
| `auth.token_ref` | `auth.token_env` | Env var name; the token is read from the environment on both sides. |
| `auth.scheme: header` | `auth.type: bearer` | A `bearer` reader presents the token in the published `header` (office accepts `Authorization: Bearer` too). |
| `scrollback_lines` | `backlog_lines` | `scrollback_lines ?? backlog_lines ?? 200`. |
| `latency_budget_ms` | — | No alias; absent means 2000. |
| `fallback` | — | No alias; absent means `…/api/logs/tail?source=<name>`. |
| `label` (additive) | — | Display only; no canonical counterpart. |

Not aliases — a reader must not treat these as equivalent:

- `?token=` query auth → always 401; use the header.
- `transport: push` → not `sse`; push requires a receiver ingest endpoint that does not
  exist yet, so `push` sources stay error/disabled until one is published.
- `format`, `poll_ms`, `timeout_ms`, `max_lines`, `backoff_ms` → reader-side tuning from
  #578, not wire-contract fields. A reader may honor them locally and must tolerate
  their absence.

Writer rule: any new panel-visible field must be added to the table above in the same
PR that starts emitting it, so the panel and both sites never disagree.

## Routes served (office)

| Route | Purpose |
|---|---|
| `GET /api/logs/sources` | `sources[]` entries plus live path/size/mtime |
| `GET /api/logs/tail?source=…&last=N[&offset=]` | One-shot JSON scrollback (`http-tail`); `offset` returns lines appended after that byte offset, identical resume token to the stream |
| `GET /api/logs/stream?source=…&last=N[&offset=]` | SSE scrollback + live batches (default `sse`) |
| `GET /api/logs/<id>[?cursor=&limit=]` | One-shot JSON scrollback addressed by source `id` |
| `GET /api/logs/<id>/stream[?last=N]` | SSE scrollback + live batches, `Last-Event-ID` resume |
| `POST /api/logs/<id>/ingest` | Bounded push ingest (`transport: push` sources only) |
| `POST /api/logs/<id>/pause` | Pause/resume the follower for one source |

The `<id>` cursor routes ship with `#578` (merged as `aa94536`) and read the same
`system/config/log-sources.json` registry as `/api/logs/sources`. The legacy
`?source=` routes keep working for existing clients, but new integrations should use
the `<id>` form; `offset` and `Last-Event-ID` are the two resume tokens.

## Panel UI contract (frozen, do not re-shape)

The UI-facing surface frozen by `#578` (merge `aa94536`) is unchanged by this
document. Row **values** still come from `system/config/log-sources.json`: since
`#593` (merge `a8bbe92`) the office row is `transport: pull` (normalized to `sse`),
so consumers must read `transport` per row and must not hardcode `file`. The panel
consumes exactly these shapes:

- `GET /api/logs/sources` → `{"sources": [...]}`: a **list**, one entry per source,
  each carrying `id`, `label`, `transport`, `state`, `error`, `paused`, `drops` and
  the live path/size/mtime fields. A site-scoped entry owned by another site is
  listed as a display-only row (`state: "error"`, `error` naming the owning site,
  `available_at`), so an empty list means "no source is configured for any site"
  — never "this site's only source was filtered out".
- `GET /api/logs/<id>?cursor=&limit=` → `{"lines": [{"seq": int, "text": str, …}],
  "cursor": int, "truncated": bool}`. `cursor` is the next positional token to send.
- `GET /api/logs/<id>/stream` → SSE events `line` (data: line object, with `id:`
  set to the seq), `state` and `error` (data: `{id, state|error, …}`), and a final
  `end`; `retry: 1000` and `: ping` comments are expected. Resume with
  `Last-Event-ID` or `?cursor=`.
- `truncated: true` means the ring buffer no longer reaches the requested cursor;
  the panel keeps the active transcript, restarts from the oldest retained line and
  says the history was truncated.

**Permanently rejected** (`#580`, closed unmerged, 2026-11-24): a `sources` **map**
keyed by source name, `GET …/lines?after=`, and `next_seq`. Do not port those shapes
from `agent/ops/log-source`; nothing on `main` emits or accepts them. Changing any
bullet above requires a PR co-signed by frontend.

## Office source row (verified)

| Field | Value |
|---|---|
| `id` / `name` | `upstream-app-prod` |
| `site` | `office` |
| `scope` | `site` — office-only; a home reader lists a display-only placeholder (`available_at: "office"`, state `error`, no follower) |
| `transport` | `sse` (server-side `file` follower on the office host; pull, not push) |
| `endpoint` | published address: `http://192.0.2.28:8787/api/logs/upstream-app-prod/stream`; home does not read it (site-scoped, see below) |
| reader `endpoint` | `http://192.0.2.28:8787/api/logs/stream?source=upstream-app-prod` |
| `fallback` | `http://192.0.2.28:8787/api/logs/tail?source=upstream-app-prod&last=200` (`http-tail`) |
| `auth.token_env` | `AGENTS_WEB_TOKEN` (env var name only; sent as `X-Agents-Token`) |
| `config` | `system/config/log-sources.json` → `sources[0]` |

The office reader must pull the file-backed `?source=` route, **not** its own
`/api/logs/upstream-app-prod/stream`: the `<id>` routes are served from the registry
buffer, so a config row pointing at them makes the source read itself — an empty
buffer stuck in `connecting` (fixed 2026-11-24, `agent/ops/logs-panel-connecting`).
The `<id>` row remains the published address a peer site may point at, but since
`#595` the shared row is site-scoped, so the home reader lists it only as a
placeholder and never fetches it.

Verified 2026-11-24T14:2xZ against the live panel after an
`agentsctl-web.service` restart: `401 {"error":"unauthorized"}` without the header,
`200` with `X-Agents-Token` returning real `/home/user/production/shared/logs/app.log`
lines (`event: scrollback` / `event: line` on the SSE route). `?token=` query auth is
rejected with 401 by design.

Bounds, auth and the SSE event grammar are in `system/deploy/log-stream.md`.

## History

- `#579` (merged) added the office production log stream.
- `#578` froze `id`/`url`/`transport=pull`/`auth{type,token_env}`/`backlog_lines`
  before the ACK contract existed; those names are aliases now.
- `#587` (merge `f909c53`) and `#588` (merge `6115d5a`) conformed the office
  source to this contract and froze the panel surface; `#593` (merge `a8bbe92`)
  replaced the dead local `file` path with `transport: pull` + SSE endpoint +
  `http-tail` fallback. `#581` is superseded and closed by that series.

## Implementation note (#578, merged)

`agent/ops/log-follower-panel` serves the canonical `?source=` routes above **and**
adds per-source cursor routes as an additive surface for the panel:
`GET /api/logs/<id>`, `GET /api/logs/<id>/stream` (resume via `Last-Event-ID`),
`POST /api/logs/<id>/ingest` (push) and `POST /api/logs/<id>/pause`. They share the
same header-only auth; `sources[]` rows carry the additive `id`/`label` aliases, so
the panel can address a source by `id` while `?source=<name>` clients keep working.

The config reader (`system/agentsctl/logs.py`) accepts the canonical keys above
(`name`, `endpoint`, `transport: sse|http-tail|push`, `auth{token_ref,header,scheme}`,
`scrollback_lines`, `latency_budget_ms`, `fallback`) and still accepts the #578 names
through the alias table. `sse` follows the upstream event grammar with `offset`
resume and drops to `fallback.endpoint` (`http-tail`) when the stream cannot be
opened; `http-tail` polls with `offset` and sends `last=<scrollback_lines>` on the
first request. `pull` is normalized to `sse`.
