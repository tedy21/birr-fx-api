# Deployment host evaluation

**Evaluated on 2026-12-27**, for commit `880b7dc`. Prices are in US dollars per month unless stated, before tax. Nothing has been deployed.

> **Update, 2026-12-27: Render was chosen.** [DEPLOYMENT.md](DEPLOYMENT.md) has the steps. Checking this evaluation against the code changed these points:
>
> - **Fixed since:** the image contains the migrations, password hashing is limited to 4 at once, and the import is prepared as a Render cron job. "What the project needs" and the measurements below describe the code before that.
> - **Caller IP:** trusting Cloudflare's address ranges is **no longer recommended**, because callers on Cloudflare's own network could fake an address. The API now reads `CF-Connecting-IP`, and trusts no proxy for `X-Forwarded-For`. Whether callers can fake that header on Render is **not proven** until the live test.
> - **512 MB is now safe** in local tests, but slow during a login attack. 2 GB stays the recommendation. With 512 MB, the total would be $24.30.
> - **Missed before:** Render opens PostgreSQL to the internet and lets Key Value delete rate-limit counters, unless told otherwise. `render.yaml` prevents both.
> - `/api/v1/health/ready` is the readiness check. `/api/v1/health` still gives the same answer.

How sure each statement is:

- **Documented:** the provider's own documentation or pricing page says so. The number in brackets is the [source](#sources).
- **Measured:** tested on a local computer with this project's code.
- **Reported:** from provider staff in a forum, or from another project. It can change without notice.
- **Assumed:** our own conclusion. Test it before launch.

## Summary

- **Recommended:** Render for the API, PostgreSQL, Redis and the daily import, all in one region. About **$42 a month**.
- **Fallback:** one virtual server (VPS) with Docker Compose and Caddy. About **$16 a month**, plus a domain name and your time to maintain it.
- **Free demo:** Render, Neon and Upstash free plans. $0, with limits that make it unsuitable for real users.
- **Not recommended now:** Railway. Its staff say not to do what this app needs to find a caller's IP address.

Two problems need attention before launch on any host that has them:

1. **Finding the caller's real IP address.** The login and registration limits depend on it. Render does not document its proxy addresses.
2. **Memory.** Seven password hashes at the same moment stop a 512 MB container.

## What the project needs

| Need | Detail |
|---|---|
| Container | One Docker image, one process, Python 3.12, not run as root. It always listens on port 8000 and ignores `PORT` |
| PostgreSQL | CI tests version 17. At most 15 connections for each API process. Small: 10 years of rates is about 70,000 rows |
| Statement limit | Sent when connecting, as `options=-c statement_timeout=5000`. **The connection must accept it** |
| Redis | `EVAL`, `INCR`, `PTTL`, `PEXPIRE`, `GET`, `SET` with `EX`, `PING`. At most 20 connections for each process. Losing the data only resets limits and the cache |
| Redis address | `redis://` or `rediss://`, with nothing after a `?` |
| Database address | `postgresql+psycopg://` or `postgresql://`. **`postgres://` fails** (measured) |
| Client IP | Uvicorn reads `X-Forwarded-For`, but only from addresses in `FORWARDED_ALLOW_IPS`. The app refuses to start with `*` |
| Secrets | `DATABASE_URL`, `REDIS_URL`, `JWT_SECRET`. `RATES_SOURCE_URL` is also required, but is not secret |
| Health | `/api/v1/health/live` checks only the API. `/api/v1/health` also checks PostgreSQL and Redis |
| Daily job | `python -m app.importer`. It needs PostgreSQL **and** Redis, because it renews the cache |
| Migrations | `alembic upgrade head`. **The Docker image does not contain the migrations** |
| Disk | None for the API. Only PostgreSQL needs one |

### Measurements

**Statement limit through a connection pooler** (PgBouncer 1.26.2, transaction mode, limit set to 1 second):

| Connection | Result |
|---|---|
| Direct to PostgreSQL | Works. A 3-second query was stopped after 1.0 s |
| PgBouncer, default settings | **Refused:** `unsupported startup parameter in options: statement_timeout` |
| PgBouncer with `ignore_startup_parameters = options` | Connects, but **the limit is silently lost**. The 3-second query finished |

The third case is the dangerous one, because nothing looks wrong. **Connect directly to PostgreSQL.** With 15 connections for each process, the app does not need an external pooler.

**Memory for password hashing.** Each Argon2 hash uses 64 MiB, and the API itself uses about 73 MiB. These containers ran hashes at the same moment, with no swap:

| Container memory | Completed | Stopped for lack of memory |
|---|---|---|
| 512 MB | 5 and 6 at once | 7, 8 and 10 at once |
| 2 GB | 10 and 25 at once | 40 at once |

Login and registration hash while they hold a database connection, so one process can reach 15 hashes at once. That fits in 2 GB but not in 512 MB. One IP address may try to log in 10 times a minute, so **a single caller could stop a 512 MB instance**.

**Client address for a forged `X-Forwarded-For`.** `1.1.1.1` is the forged entry and `203.0.113.9` is the real caller:

| Situation | Address used | Effect |
|---|---|---|
| Render-like chain, trusting everything (`*`) | `1.1.1.1` | Anyone can avoid the limits |
| Render-like chain, app default | `10.1.2.3` (a proxy) | All users share one limit |
| Render-like chain, trusting only `10.0.0.0/8` | `172.70.1.2` (Cloudflare) | Users share limits |
| Render-like chain, also trusting Cloudflare's ranges | `203.0.113.9` | Correct |
| The same, but the caller's own address is in a Cloudflare range | `1.1.1.1` | That caller can avoid the limits |
| One known proxy that replaces the header, such as Caddy | `203.0.113.9` | Correct |

**Other checks:** the app's Redis code works on Valkey 8.1, which Render uses. When PostgreSQL has no free connections, the API returns 503, and `/health/live` still returns 200.

## Comparison

"Render" means its own PostgreSQL and Key Value. Neon and Upstash are compared separately, because they can be combined with any host.

| | Render | Railway | VPS with Docker |
|---|---|---|---|
| FastAPI | Docker image or Python [1] | Docker image (assumed) | Docker image; the existing Compose file is a start |
| Port | `PORT` is 10000 by default; other ports are usually detected [1] | App should listen on `PORT` [12] | Your choice |
| PostgreSQL | Managed, versions 13 to 19 [4] | Template that Railway maintains; you handle upgrades and disk size [14] | You run it |
| Connection limit | 100 below 8 GB of RAM [5] | Not found | Yours to set; PostgreSQL's default is 100 |
| Pooler | Optional PgBouncer on port 6432. Port 5432 is direct [6] | Optional PgBouncer. It then takes over `DATABASE_URL` [15] | None, unless you add one |
| Redis | Managed Valkey 8. Free plan loses data on restart [7] | Single Redis container [16] | You run it |
| Client IP | Not in the reference docs. Articles disagree [8][9] | `X-Real-IP` [11]. Staff: do not use `FORWARDED_ALLOW_IPS` [17] | Caddy ignores forged values by default [18] |
| Health check | One path, also while running. Fails after 5 s without an answer; restart after 60 s of failures [2] | One path, also while running; restarts by policy [10] | Docker checks and Caddy checks; you decide |
| Secrets | Environment variables, secret files [3] | Variables, which can be sealed [13] | A file on the server that only its owner can read |
| Before-deploy command | Yes, on paid services [1] | Yes [12] | Your own script |
| Persistent disk | Included with PostgreSQL and paid Key Value | Volumes | The server's disk |
| Backups | Any moment in the last 3 days, or 7 on the Pro workspace. None on free [19] | Volume backups; about 4 weeks of point-in-time recovery if turned on [20] | You create, copy and test them |
| HTTPS | Automatic [21] | Automatic (assumed) | Automatic with Caddy, if ports 80 and 443 are open [22] |
| Maintenance | Low | Low to medium | **High:** updates, firewall, backups, monitoring |
| Free plan | API sleeps after 15 minutes and takes about a minute to wake. PostgreSQL expires after 30 days [23] | $5 of usage a month, 0.5 GB of RAM [24] | None |

### Neon (PostgreSQL)

- **Two addresses.** The pooled one has `-pooler` in its name. It refuses unknown startup settings with the same message we measured, and says to use the direct address [25][26]. **Use the direct address.** That it accepts `statement_timeout` is assumed; test it.
- **Connections:** 112 on the smallest size, about 105 of them for the app [25].
- **Free plan:** 1 GB and 100 compute hours a month for each project. It sleeps after 5 minutes without queries, and this cannot be turned off [27].
- **Trap:** the smallest size (0.25 units) can be awake for 400 hours a month. If something calls `/health` every few minutes, the database never sleeps, uses up the hours in about 17 days, and is then suspended until the next month.
- Neon gives both "a few hundred milliseconds" and "a few seconds" for waking up. This app gives up connecting after 3 seconds, so a first request may get 503.

### Upstash (Redis)

- **Free plan:** 1 database, 500,000 commands a month [28]. After that, commands fail [29], and this app then returns 503 on every limited route.
- **A script is billed as one command plus one for each command inside it** [30]. Each API request therefore costs 3 or 4 commands, and `/rates/latest` costs 5 or more.
- So the free plan allows about 100,000 `/rates/latest` requests a month. **One key used at its full 60 requests a minute would use that up in just over a day.**
- Free databases are deleted after about 30 days without requests [29].
- TLS is always on [31], so use `rediss://`. The connection limit was not found.

## Hard questions

| Question | Render | Railway | VPS |
|---|---|---|---|
| Can the app set its statement limit? | Yes, on port 5432 (assumed from the documented direct connection) | Yes, without its pooler (assumed) | Yes (measured on the same PostgreSQL image) |
| Does the pooler support it? | Assume no. It is PgBouncer in transaction mode, and its startup settings are not documented | Assume no, for the same reason | No pooler needed |
| Can the app find the client's IP? | Probably, with the right trusted ranges. **Not documented** | Not with the current code. It would have to read `X-Real-IP` | Yes |
| Can forwarded headers be trusted safely? | Partly. See below | `X-Real-IP` only, for public traffic. Staff call this current behaviour, not a guarantee | Yes, if only Caddy can reach the API |
| Can `/health/live` be the liveness check? | Yes | Yes | Yes |
| Can `/health` be a readiness check? | Not separately: there is one check, and it also restarts the service | Not separately, for the same reason | Yes, but it is rarely useful with one API container |
| Redis is down for a while | Same on every host: limited routes return 503, `/health` returns 503, `/health/live` stays 200, and the app recovers by itself | Same | Same |
| PostgreSQL has no free connections | Same on every host: 503, after up to 5 seconds of waiting when the app's own pool is full | Same | Same |

**Never use `/health` as the host's health check.** On Render and Railway, a Redis outage would then restart a healthy API again and again. Call it from an outside monitor that sends an alert instead.

### Client IP addresses on Render

- Render's reference documentation does not describe the header or the proxy addresses.
- Its articles say that all public traffic passes through Cloudflare [9], which **adds to** `X-Forwarded-For`, so callers control the first entry [8]. Another of its articles uses that first entry in an example [9]. **Do not copy that example.**
- Another project tested a live service in December 2026 [32]. The header arrived as `<forged>, <client>, <Cloudflare>, <Render 10.x>`, and the direct connection came from `127.0.0.1`. It trusted `127.0.0.1`, `10.0.0.0/8` and [Cloudflare's published ranges](https://www.cloudflare.com/ips/), and forged headers then failed.
- Render sets `FORWARDED_ALLOW_IPS=*` for its Python runtime, but documents no such default for Docker [3]. Use Docker, and set it yourself.
- **Remaining gap:** a caller whose own address is in a Cloudflare range could still forge one. Reading `CF-Connecting-IP`, as Render's article suggests [8], would avoid this, but it needs a code change.

## Recommended architecture: Render

| Part | Choice |
|---|---|
| API | Docker web service, `1c-2g` (2 GB), one instance, Frankfurt or another single region |
| PostgreSQL | Render Postgres `0.1c-256mb`, **version 17** as in CI (Render's default is 18), 1 GB of storage |
| Redis | Render Key Value `256mb`, internal address, closed to the internet (the default) |
| Pooling | The app's own pool, through the internal address on port 5432. No PgBouncer |
| Health check | `/api/v1/health/live`. An outside monitor calls `/api/v1/health` |
| Migrations | Before-deploy command `alembic upgrade head`. If it fails, the old version keeps running |
| Daily import | Render cron job with the same image |
| Secrets | Render environment variables. New values, never the development ones |
| Backups | Render's point-in-time recovery (3 days), and a regular `pg_dump` kept somewhere else |

**Why:** the database, Redis and API share a private network, PostgreSQL is reached directly, backups and HTTPS are included, and there is no server to maintain. That leaves more time for the API itself.

**Trade-offs:** it costs more than a VPS, and it is the option whose client IP handling must be proven by a test.

**Settings to add:**

- `WEB_CONCURRENCY=1`. Render sets this variable itself on new services [3], and Uvicorn starts that many processes. Each process has its own 15 database connections, its own 20 Redis connections and its own memory for hashing.
- `PORT=8000`, to match the image.
- `FORWARDED_ALLOW_IPS`, as described above.

**Changes this would need, each a separate task:**

1. Add `migrations/` and `alembic.ini` to the Docker image. Without them, the before-deploy command cannot work.
2. Change checklist step 6.6 from GitHub Actions to a Render cron job, or open Key Value and PostgreSQL to the internet. GitHub's servers cannot reach a private Key Value.
3. Recommended: limit how many passwords are hashed at once. This removes the memory risk on every host, and would make the $7 instance usable.

**Migrations and running code:** the old version keeps serving while a migration runs. Each migration must therefore work with both the old and the new code. For example, add a column in one release and remove the old one in a later release.

## Fallback: VPS with Docker Compose

- A 2 GB server (DigitalOcean `$12`, or Hetzner from €9.99 excluding VAT) runs Caddy, the API, PostgreSQL and Redis. Hetzner's page showed its plans as unavailable on the evaluation date [33].
- Only Caddy opens ports to the internet (80 and 443). Give it a fixed address on the Docker network, and set `FORWARDED_ALLOW_IPS` to that address.
- **Docker's published ports bypass the `ufw` firewall** [34]. Never publish the ports of PostgreSQL or Redis.
- Run migrations as a separate step before starting the new version, and the import with the server's scheduler.
- Turn on server backups **and** copy a daily `pg_dump` to another provider.
- PostgreSQL, Redis and password hashing share the 2 GB. Limit simultaneous hashing first, or use 4 GB.

**Choose it if** Render fails the client IP test, or the price matters more than your time. It is the only option whose client IP behaviour is documented and works with the current code. One server is also one point of failure.

## Costs

### Small development deployment

| Option | API | PostgreSQL | Redis | Other | Total |
|---|---:|---:|---:|---:|---:|
| Free plans: Render, Neon, Upstash | $0 | $0 | $0 | – | **$0** |
| Render, always on, 512 MB | $7 | $6.30 | $0 | – | **$13.30** |
| Railway Hobby | usage | usage | usage | $5 minimum, includes $5 of usage | **about $5–7** (assumed usage) |
| VPS 2 GB, no backups | $12 | on server | on server | domain | **$12 + domain** |

### Modest production deployment

| Option | API | PostgreSQL | Redis | Other | Total |
|---|---:|---:|---:|---:|---:|
| **Render (recommended)** | $25 | $6.30 | $10 | $1 cron job | **$42.30** |
| Render with 1 GB PostgreSQL | $25 | $19.30 | $10 | $1 cron job | **$55.30** |
| Railway Pro | usage | usage | usage | $20 minimum, includes $20 of usage | **about $20** (assumed usage) |
| **VPS 2 GB (fallback)** | $12 | on server | on server | $3.60 daily backups + domain | **$15.60 + domain** |
| VPS 4 GB | $24 | on server | on server | $7.20 daily backups + domain | **$31.20 + domain** |

- Render's PostgreSQL price is $6 or $19, plus $0.30 for 1 GB of storage. Its pages do not say whether any storage is included, so this assumes none is.
- Render includes 5 GB of traffic a month, then charges $0.15 per GB [35]. Its Pro workspace costs $25 more and extends recovery to 7 days.
- Neon's first paid plan, always on at the smallest size, would be about $20 (182.5 unit hours × $0.106, plus storage).
- The Railway totals assume about 0.5 GB of memory and very little CPU. They were not measured.
- Domain names were not priced. No promotional prices are used. **Check every price again before paying.**

## Risks and open questions

| # | Risk | What to do |
|---|---|---|
| 1 | **Wrong client IP.** Either callers avoid the login limit, or all users share it: 10 logins a minute and 5 registrations an hour for everyone | Forged-header test before launch. If it fails, change the code or use the fallback |
| 2 | **512 MB instance stopped by simultaneous logins** | 2 GB, or limit simultaneous hashing |
| 3 | A pooler silently removes the statement limit | Direct address only; run `SHOW statement_timeout` from the deployed app |
| 4 | Several processes start because of `WEB_CONCURRENCY` | Set it to 1 |
| 5 | Permission to republish NBE's rates is **not confirmed** | Settle step 6.4 first. This could stop a public launch on any host |
| 6 | Render's proxy, or Cloudflare's ranges, change later | Repeat the forged-header test regularly |

**Not verified:**

- Anything on a live account. No accounts were created.
- The statement limit on Render, Railway or Neon servers.
- Whether the smallest Render PostgreSQL (0.1 CPU) is fast enough for step 6.7.
- Speed from Ethiopia to any region.
- Upstash's connection limit and Railway's PostgreSQL connection limit.
- Who in a Render workspace can see secret values.

## Checks before launch

- [ ] NBE decision recorded in [DATA_SOURCE.md](DATA_SOURCE.md) (step 6.4)
- [ ] Prices and free plan limits checked again
- [ ] New `JWT_SECRET` and passwords created. None are in Git or the logs
- [ ] Database address starts with `postgresql`, is direct (port 5432, no `-pooler`), and uses version 17
- [ ] `SHOW statement_timeout` from the deployed app returns `5s`, and `SELECT pg_sleep(6)` is stopped
- [ ] Migrations run before the new version starts, and a failed one stops the deployment
- [ ] `WEB_CONCURRENCY=1`, and the log shows one process
- [ ] A forged `X-Forwarded-For` does not change the logged address, tested from **two different networks**
- [ ] Those two networks have separate login limits
- [ ] 15 simultaneous logins do not restart the API
- [ ] Redis stopped for 2 minutes: limited routes return 503, the API does **not** restart, and it recovers
- [ ] Host health check uses `/api/v1/health/live`; an outside monitor calls `/api/v1/health`
- [ ] PostgreSQL and Redis cannot be reached from the internet
- [ ] A backup has been restored into a new database and checked
- [ ] The daily import has run once, and a failed run sends an alert

## Sources

All read on 2026-12-27.

1. Render: [web services](https://render.com/docs/web-services), [deploys](https://render.com/docs/deploys), [Docker](https://render.com/docs/docker)
2. Render: [health checks](https://render.com/docs/health-checks)
3. Render: [default environment variables](https://render.com/docs/environment-variables), [secrets](https://render.com/docs/configure-environment-variables)
4. Render: [PostgreSQL versions](https://render.com/docs/postgresql-upgrading)
5. Render: [PostgreSQL connections and storage](https://render.com/docs/postgresql-creating-connecting), [compute plans](https://render.com/docs/compute-plans)
6. Render: [connection pooling](https://render.com/docs/postgresql-connection-pooling)
7. Render: [Key Value](https://render.com/docs/key-value)
8. Render article: [PocketBase on Render](https://render.com/articles/host-pocketbase-on-render)
9. Render article: [DDoS attacks](https://render.com/articles/how-render-handles-ddos-attacks)
10. Railway: [health checks](https://docs.railway.com/reference/healthchecks), [restart policy](https://docs.railway.com/deployments/restart-policy)
11. Railway: [public networking limits](https://docs.railway.com/networking/public-networking/specs-and-limits)
12. Railway: [health checks and `PORT`](https://docs.railway.com/reference/healthchecks), [pre-deploy command](https://docs.railway.com/guides/pre-deploy-command)
13. Railway: [variables](https://docs.railway.com/variables)
14. Railway: [databases](https://docs.railway.com/databases)
15. Railway: [PgBouncer](https://docs.railway.com/databases/postgresql-pgbouncer)
16. Railway: [Redis](https://docs.railway.com/databases/redis)
17. Railway forum, answers confirmed by staff: [Uvicorn and trusted proxies](https://station.railway.com/questions/fastapi-uvicorn-trusted-proxy-configura-9c06fa12), [client IP](https://station.railway.com/questions/need-authoritative-client-ip-proxy-tru-090eac86)
18. Caddy: [reverse_proxy](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)
19. Render: [PostgreSQL backups](https://render.com/docs/postgresql-backups)
20. Railway: [backups](https://docs.railway.com/reference/backups), [point-in-time recovery](https://docs.railway.com/volumes/point-in-time-recovery)
21. Render: [TLS](https://render.com/docs/tls)
22. Caddy: [automatic HTTPS](https://caddyserver.com/docs/automatic-https)
23. Render: [free plans](https://render.com/docs/free)
24. Railway: [pricing](https://railway.com/pricing), [plans](https://docs.railway.com/reference/pricing/plans)
25. Neon: [connection pooling](https://neon.com/docs/connect/connection-pooling)
26. Neon: [connection errors](https://neon.com/docs/connect/connection-errors)
27. Neon: [plans](https://neon.com/docs/introduction/plans), [pricing](https://neon.com/pricing)
28. Upstash: [pricing](https://upstash.com/pricing/redis)
29. Upstash: [request limit](https://upstash.com/docs/redis/troubleshooting/max_requests_limit), [FAQ](https://upstash.com/docs/redis/help/faq)
30. Upstash: [billing](https://upstash.com/docs/redis/overall/billing.md)
31. Upstash: [security](https://upstash.com/docs/redis/features/security)
32. Another project's test on Render, not an official source: [fire-sight pull request 179](https://github.com/yehorm14/fire-sight/pull/179)
33. DigitalOcean: [server prices](https://www.digitalocean.com/pricing/droplets), [backup prices](https://docs.digitalocean.com/products/backups/details/pricing/). Hetzner: [cloud servers](https://www.hetzner.com/cloud/regular-performance/)
34. Docker: [packet filtering and firewalls](https://docs.docker.com/engine/network/packet-filtering-firewalls/)
35. Render: [pricing](https://render.com/pricing), [cron jobs](https://render.com/docs/cronjobs)
