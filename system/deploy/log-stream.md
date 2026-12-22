# Log stream for the supervisor (office side)

Office serves the UpstreamApp **production** log, read-only, over the existing
authenticated LAN listener. It is the remote equivalent of running
`scripts/logs.sh -f prod` in the UpstreamApp checkout: a bounded scrollback followed by
live appended lines.

- Source of truth: `/home/user/production/shared/logs/app.log` (opened `rb` only — the
  stream never writes, rotates or truncates it).
- Listener: the agentsctl web panel, `web.port` **8787** (`system/config/org.json`),
  LAN-bound per human policy 2026-11-23. No new port, no new service.
- Auth: `AGENTS_WEB_TOKEN` from `copilot.env`, presented as the **`X-Agents-Token`**
  header. Query-string `?token=` is deliberately rejected on these routes, so no secret
  can end up in a URL, proxy log or shell history.

## Routes

| Route | Purpose |
|---|---|
| `GET /api/logs/sources` | Configured source names, path, existence, size, mtime |
| `GET /api/logs/tail?source=…&last=N` | One-shot JSON scrollback (`lines`, `offset`) |
| `GET /api/logs/stream?source=…&last=N[&offset=BYTES]` | SSE: `scrollback`, then live batches |

Source resolution: built-in default `upstream-app-prod` →
`/home/user/production/shared/logs/app.log`, overridable with `AGENTS_LOG_SOURCES`
(a JSON object of `name -> path`) in `copilot.env`:

```sh
# copilot.env (not committed)
AGENTS_LOG_SOURCES={"upstream-app-prod":"/home/user/production/shared/logs/app.log"}
AGENTS_LOG_STREAM_SECONDS=1800   # optional, max stream duration
AGENTS_LOG_SEND_TIMEOUT=15       # optional, slow-consumer write timeout
```

## SSE contract (for home ops)

```
event: scrollback
data: {"source":"upstream-app-prod","path":"…","offset":31758974,"lines":["…","…"]}

data: {"source":"upstream-app-prod","offset":31759012,"lines":["…"]}   # live batch
event: reset
data: {"source":"upstream-app-prod","reason":"rotated","offset":0}
event: gap
data: {"source":"upstream-app-prod","dropped":123456,"offset":31758974}
data: {}                                                             # after event: end
```

- `offset` is a byte position; pass it back as `?offset=` to resume without re-reading.
- `: ping` comment every 15 s when idle; `event: end` when the duration cap is reached.
- Rotation/truncation produces `event: reset` and the new file is read from the top.
- A consumer more than 1 MiB behind gets `event: gap` and a skip-ahead, never a backlog
  in memory.

## Bounds

| Bound | Value |
|---|---|
| Scrollback lines per stream | `last`, default 200, hard cap 5000 |
| Bytes read per poll | 64 KiB |
| Lag before skip-ahead | 1 MiB |
| Stream duration | `AGENTS_LOG_STREAM_SECONDS`, default 1800 s |
| Slow-consumer write timeout | `AGENTS_LOG_SEND_TIMEOUT`, default 15 s |

## Verify

```sh
cd /home/user/projects/agents && set -a; . ./copilot.env; set +a
BASE=http://192.0.2.28:8787

# 401 without the token, 401 with it in the query — expected
curl -sS -o /dev/null -w '%{http_code}\n' "$BASE/api/logs/tail?source=upstream-app-prod&last=5"
curl -sS -o /dev/null -w '%{http_code}\n' "$BASE/api/logs/tail?source=upstream-app-prod&last=5&token=$AGENTS_WEB_TOKEN"

# 200 with the header
curl -sS -H "X-Agents-Token: $AGENTS_WEB_TOKEN" \
  "$BASE/api/logs/tail?source=upstream-app-prod&last=5"

# live follow, 200 scrollback lines then appended lines
curl -sS -N -H "X-Agents-Token: $AGENTS_WEB_TOKEN" \
  "$BASE/api/logs/stream?source=upstream-app-prod&last=200"
```

Slow consumer: a client that stops reading blocks the handler; after
`AGENTS_LOG_SEND_TIMEOUT` seconds the server closes that stream instead of queueing
the file in memory.

## Deploy / human-only steps

1. Restart the panel so the routes are live — agent step, no root:
   `systemctl --user restart agentsctl-web.service`, then confirm `/api/health`
   `build` equals `git rev-parse --short HEAD`.
2. Firewall (human, root): allow the office LAN to reach 8787 before enabling ufw —
   `ufw allow 22/tcp`, `ufw allow from 192.0.2.0/24 to any port 8787 proto tcp`,
   then `ufw enable`. `ufw` is currently `ENABLED=no`, so LAN clients already reach
   the listener; the allowlist is not yet enforced.
3. Routing (human): if home is off-subnet, the push fallback is required — run a
   bounded poller on the office that POSTs batches to a home ingest endpoint, rather
   than assuming SSH or adding an inbound NAT rule:

```sh
# office, bounded batch push (no SSH assumption); stop with Ctrl-C
/usr/bin/env python3 - <<'PY'
import json, os, time, urllib.request
LOG = "/home/user/production/shared/logs/app.log"
INGEST = os.environ["HOME_INGEST_URL"]          # e.g. https://ingest.example/api/logs
TOKEN = os.environ["HOME_INGEST_TOKEN"]         # home-side token, header only
off = os.path.getsize(LOG)
while True:
    with open(LOG, "rb") as fh:
        fh.seek(off)
        data = fh.read(64 * 1024)
    if data:
        off += len(data)
        lines = data.decode("utf-8", "replace").splitlines()[-500:]
        req = urllib.request.Request(
            INGEST,
            data=json.dumps({"source": "upstream-app-prod", "lines": lines}).encode(),
            headers={"Content-Type": "application/json", "X-Agents-Token": TOKEN},
        )
        try:
            urllib.request.urlopen(req, timeout=10).read()
        except Exception:
            pass
    time.sleep(1)
PY
```

The push fallback needs a home ingest endpoint that does not exist yet; until home
provides one (or confirms LAN reachability), the pull stream above is the delivery path.

## Notes

- No UpstreamApp repo change is involved: the log file already exists and is the same
  object `scripts/logs.sh -f prod` reads.
- Agents must not restart the supervisor or deploy production. Restarting the web
  panel is a panel-only action.
- Field names published here follow the canonical `sources[]` contract in
  [`docs/log-sources.md`](../../docs/log-sources.md); the `#578` names (`id`, `url`,
  `transport=pull`, `auth{type,token_env}`, `backlog_lines`) are accepted reader
  aliases and are never emitted by office.
