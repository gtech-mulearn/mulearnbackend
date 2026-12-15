# Load tests

Two [k6](https://grafana.com/docs/k6/latest/) scenarios gate the gunicorn cut-over ([0047](../docs/architecture/github-issues/0047-rollout-gunicorn-cutover.md)). They are the load tests in [09-performance-and-caching.md](../docs/architecture/09-performance-and-caching.md#load-tests):

| Scenario | What it does | Passes when |
|---|---|---|
| [`k6/steady_state.js`](k6/steady_state.js) | Signed-in learners read the busiest routes (profile, leaderboard, task list, interest groups) at `RATE` requests a second for 30 minutes. Each virtual user renews its session through the backend every 10 minutes from its sign-in, and at once when a read is refused for its token, as the dashboard does. | p95 of learner reads < 300 ms; fewer than 0.5% of requests fail |
| [`k6/slow_dependency.js`](k6/slow_dependency.js) | Learners read at 60% of `RATE` while toxiproxy holds every auth server answer back 5 s, and sessions are renewed at `AUTH_RATE`. The toxic is then removed; after 60 s with no renewals, renewals must work again. | p99 of learner reads < 1 s and fewer than 0.5% of them failed, while auth is slow and after; every renewal while auth is slow ends within 2.5 s as a 503; renewals work from 60 s after recovery |

Use k6 1.0 or later. The scripts are plain JavaScript; [`tests/test_loadtest.py`](../tests/test_loadtest.py) runs them under node with k6 stubbed, so CI checks what they send and refuse without k6.

## Staging or this machine, never production

Run them against **staging** or **your own machine** only. Never against production, and never against the shared development server: real people use it, and its database is theirs.

The scripts refuse any other target before they send a request:

- Every `mulearn.org` host is refused unless the label right before `mulearn.org` has `staging` in it (`staging.mulearn.org`, `be-staging.mulearn.org`, `api.staging.mulearn.org`). `staging.dev.mulearn.org` is refused: it is in dev's zone.
- Any other host is refused unless it is this machine (`localhost`, `127.x.x.x`, `::1`, `0.0.0.0`, `host.docker.internal`) or a host you name with `-e ALLOW_HOST=<host>[,<host>…]`, such as a staging box you reach on a private network and its toxiproxy.
- `ALLOW_HOST` takes private hosts only: an RFC 1918 address (`10.x`, `172.16–31.x`, `192.168.x`), a shared one (`100.64–127.x`, as Tailscale gives), an IPv6 unique-local one (`fd…`), or a name public DNS never answers (one label such as `toxiproxy`, or one ending in `.internal`, `.local`, `.lan`, `.home.arpa`, `.test` or `.localhost`). A public address is refused, since production's is one; reach a public staging box by its `mulearn.org` staging name. A private address or an internal name can still lead to production, through a VPC, a tailnet or internal DNS: name only a staging box, and check where the name leads.
- `ALLOW_HOST` never allows a `mulearn.org` host that isn't staging.
- The URL must be a plain origin: `https://staging.mulearn.org`, not one with a path or `user@`.

`TOXIPROXY_URL` is checked the same way.

The check reads names and addresses, not where they lead: a staging name pointed at production would pass it. Before a run, check what the target resolves to (`dig +short staging.mulearn.org`).

## Test users, never real ones

The scenarios sign in as **seeded load-test accounts**, never as a real learner. Nobody hands out tokens: `setup()` signs each account in through the backend and gets its own tokens.

1. On staging, sign each account up through the normal sign-up, with an email address in a mailbox the team controls, so the verification mail reaches the team. One mailbox with plus addresses (`loadtest+1@…`, `loadtest+2@…`) works when the mail provider delivers them. Give every account a long random password. No role is needed: every route the scenarios read takes any signed-in account.
2. Put them in `loadtest/k6/users.json`:

   ```json
   [
     { "emailOrMuid": "loadtest+1@example.org", "password": "…" },
     { "emailOrMuid": "loadtest+2@example.org", "password": "…" }
   ]
   ```

   Git ignores `loadtest/**/users*.json`, and the image leaves out `loadtest/`. Keep the passwords in the team's password manager, not in chat. To use another file, pass `-e USERS_FILE=<path>`, relative to `loadtest/k6/`; name it `users<something>.json` inside `loadtest/`, or git won't ignore it.
3. Ten to twenty accounts are enough: virtual users share them in turn, so `RATE` doesn't need more. When a sign-in fails, the run stops and names the account by its position in the file, never by its email.

On your own machine, use accounts in your local database the same way.

## Run them

### Steady state

```bash
k6 run -e BASE_URL=http://localhost:8000 -e RATE=5 loadtest/k6/steady_state.js
k6 run -e BASE_URL=https://staging.mulearn.org -e RATE=40 loadtest/k6/steady_state.js
```

For the gate, set `RATE` to twice the modelled peak (09-performance-and-caching.md).

| Setting (`-e`) | Default | Meaning |
|---|---|---|
| `BASE_URL` | none | The backend's origin. Required. |
| `USERS_FILE` | `users.json` | The test users, relative to `loadtest/k6/`. |
| `ALLOW_HOST` | none | More hosts to allow, separated by commas: private ones only (see above). |
| `RATE` | 20 | Learner requests a second, a whole number. |
| `DURATION` | `30m` | How long. |
| `RENEW_SECONDS` | 600 | How often each session is renewed, counted from its sign-in. Access tokens last 15 minutes. |
| `MAX_VUS` | 200 | The most virtual users k6 may start to keep the rate, a whole number. |

### Slow dependency

This scenario needs [toxiproxy](https://github.com/Shopify/toxiproxy) between the backend and the auth server:

1. Run toxiproxy on staging's private network, where the backend and you can reach it, with a proxy named `authserver` that forwards to the auth server's **plain-HTTP** port: 8001 on the auth server's host (its `docker-compose.yml` publishes the container's 8000 there), or 8000 inside its Docker network. Not its public HTTPS address: toxiproxy passes bytes through untouched, so an `http://` `AUTH_DOMAIN` must reach a server that speaks plain HTTP.

   ```bash
   toxiproxy-server -host <toxiproxy host's private address> &
   toxiproxy-cli create -l 0.0.0.0:8666 -u <auth server host>:8001 authserver
   ```

   `toxiproxy-server` serves its API (port 8474) on localhost unless `-host` says otherwise. The API has no authentication, and anyone who reaches it can slow or cut the auth server, so bind it to the private network only, never a public address, and stop it after the run.
2. Point the backend's `AUTH_DOMAIN` at the proxy (`http://<toxiproxy host>:8666`) and restart it. The auth server now sees `<toxiproxy host>:8666` as the request's host, so add `<toxiproxy host>` to its `ALLOWED_HOSTS` too, or it answers 400 to every call. Check a sign-in still works before you go on.
3. Run the scenario with toxiproxy's API, which listens on port 8474. Its host must pass the check above, so name it in `ALLOW_HOST` by a private address or an internal name:

   ```bash
   k6 run -e BASE_URL=https://staging.mulearn.org -e ALLOW_HOST=<toxiproxy host> \
          -e TOXIPROXY_URL=http://<toxiproxy host>:8474 loadtest/k6/slow_dependency.js
   ```

4. Afterwards, point `AUTH_DOMAIN` back at the auth server, take `<toxiproxy host>` out of its `ALLOWED_HOSTS`, and stop `toxiproxy-server`.

The users sign in first. Then `setup()` adds a latency toxic named `loadtest-latency` to the proxy, and the toxic stays for `SLOW_FOR`. Then, once a renewal sent at the end has had `LATENCY_MS` and a second more to end, the toxic is removed. Learners read for 2 more minutes, and renewals are checked from 60 s after the removal. `teardown()` removes the toxic again. If you kill a run before its teardown, remove the toxic yourself, or the auth server stays slow for everyone on staging:

```bash
curl -X DELETE http://<toxiproxy host>:8474/proxies/authserver/toxics/loadtest-latency
```

The next run also removes a toxic left behind before it adds its own.

| Setting (`-e`) | Default | Meaning |
|---|---|---|
| `BASE_URL`, `USERS_FILE`, `ALLOW_HOST`, `RATE` | as above | Learners read at `LOAD_SHARE` of `RATE`, rounded, at least 1 a second. |
| `TOXIPROXY_URL` | none | toxiproxy's API. Required; checked like `BASE_URL`. |
| `PROXY` | `authserver` | The toxiproxy proxy in front of the auth server. |
| `LOAD_SHARE` | 0.6 | The share of `RATE`, at most 1. |
| `AUTH_RATE` | 1 | Session renewals a second, a whole number: while slow, and from 60 s after recovery. |
| `LATENCY_MS` | 5000 | How late the auth server answers, at most 30000. |
| `SLOW_FOR` | `5m` | How long it stays slow, at most `10m`: the run must end within the 15 minutes the sign-in's access tokens last. |

**This scenario fails today.** The auth proxy (`api/auth/auth_views.py`) waits for the auth server for up to its 30 s read timeout, cut to the request's time left once `REQUEST_DEADLINES` is on. With 5 s of latency it answers 200 after about 5 s, not 503 within 2.5 s. The target is in [11-reliability-and-observability.md](../docs/architecture/11-reliability-and-observability.md#degraded-modes): login, OTP and refresh fail fast with 503 `dependency_unavailable`. Until the proxy does that ([#3585](https://github.com/gtech-mulearn/mulearnbackend/issues/3585)), the `auth_slow` thresholds fail, and the cut-over can't pass this gate.

## Results

Write each run that counts to `docs/perf/<date>-<scenario>.md`, for example `docs/perf/2027-01-18-steady_state.md`. Include:

- the commit and the image digest;
- the target and its size: nodes, gunicorn workers and threads, database class;
- the settings;
- k6's summary: thresholds, p95 and p99 per route, the failure rate;
- what you saw on the dashboards: connections, CPU, threads busy.
