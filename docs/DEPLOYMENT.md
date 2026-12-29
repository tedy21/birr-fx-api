# Deploying to Render

**Status: prepared and tested locally, never deployed.** [What still needs a live test](#what-is-verified) is listed below. The API is not ready for the public until every item there has passed.

[render.yaml](../render.yaml) describes everything Render has to run. Why Render was chosen is in [DEPLOYMENT_EVALUATION.md](DEPLOYMENT_EVALUATION.md).

| Part | Render service | Monthly price (2026-12-27) |
|---|---|---:|
| API | Docker web service, 2 GB, 1 CPU | $25.00 |
| PostgreSQL 17 | 256 MB, 0.1 CPU, 1 GB of storage | $6.30 |
| Redis | Key Value (Valkey 8), 256 MB | $10.00 |
| Daily import | Cron job with the same image | $1.00 minimum |
| **Total, before tax** | | **$42.30** |

## Before you start

1. **Settle step 6.4 of the [checklist](CHECKLIST.md) first.** Permission to republish NBE's rates is not confirmed. The import job saves real rates, and the API then shows them.
2. Check the prices again.
3. Commit and push the changes, and wait until CI passes on `main`.

## Deploy

1. Create a Render account and turn on two-factor authentication. Let Render access only this repository.
2. In the Render Dashboard, create a new **Blueprint** from the repository. Render reads `render.yaml`.
3. **Read the list of services and prices before you confirm.** Confirming starts paid services.
4. Wait for the first deployment. Its log should show the migrations from `0001` to `0006`, and then Uvicorn starting **one** process.
5. Do the [checks](#check-the-live-service) below. Do not share the address before they pass.
6. Open the import job and choose **Trigger Run**. The log should end with `Import 1 finished: success`.
7. In Render under **Integrations > Notifications**, choose at least "Only failure notifications" by email. It covers failed deployments, failed cron jobs and unhealthy services.
8. Set up an outside monitor that requests `/api/v1/health/ready` every few minutes and sends an alert if it is not 200.

You do not have to enter any secret. Render creates the database password and `JWT_SECRET`, and passes them to the services.

## What happens on each push to `main`

1. CI runs the tests, builds the image, and runs its migrations. Render deploys only if CI passes (`checksPass`).
2. Render builds the image and runs `alembic upgrade head` in a separate container.
3. **If a migration fails, Render stops the deployment and the old version keeps running.** All pending migrations share one transaction, so a failure changes nothing. **Exception:** a migration that uses `autocommit_block()`, for example to create an index `CONCURRENTLY`, keeps what it did before the failure. None does so today. If you ever add one, make it safe to run twice. A migration waits at most 10 seconds for a lock, because every later query on that table would wait behind it.
4. The new version starts. Render sends it requests once `/api/v1/health/live` answers.

The old version keeps running during steps 2 to 4. So **each migration must work with the old code and the new code**. For example, add a column in one release, and remove the old one in a later release.

The app never runs migrations when it starts. A restart could otherwise change the database.

If two migration commands run at the same moment, they take turns: the second one waits up to 10 seconds, then finds nothing to do or fails and can be run again. In the workspace settings, keep the overlapping deploy policy on **Wait**. "Override" can stop a deployment in the middle of a migration.

The import job is deployed separately, so it may start with new code just before the migration ends. If a run fails during a deployment, trigger it again.

**To go back to an earlier version:**

- **No migration ran since then:** use **Rollback** on the service's Deploys page. It also turns off automatic deploys, so turn them on again after the fix.
- **A migration ran since then: Rollback fails.** Render runs the old version's migration command again, and that version does not know the newer migration (`Can't locate revision`). Undo the code with a new commit instead, but keep the migration file.
- Do not run `alembic downgrade` on the live database, because it can delete data.

## Settings

`render.yaml` sets these. All others keep their defaults from [.env.example](../.env.example).

| Setting | Value | Why |
|---|---|---|
| `DATABASE_URL` | From the database | Private network, direct connection |
| `REDIS_URL` | From Key Value | Private network |
| `JWT_SECRET` | Created by Render | The import job gets a different one, because it never uses it |
| `RATES_SOURCE_URL` | Frankfurter's NBE address | Not a secret |
| `PORT` | `8000` | The image always listens there |
| `WEB_CONCURRENCY` | `1` | Render can set a higher number itself. Each process has its own connections and its own limit on password hashing |
| `FORWARDED_ALLOW_IPS` | `192.0.2.1` | Trusts no proxy, because no proxy can have this address. See below. Do not delete it, since Uvicorn then trusts `127.0.0.1` |
| `CLIENT_IP_HEADER` | `CF-Connecting-IP` | See below |

`PASSWORD_HASHES_AT_ONCE` stays at 4. Each hash needs 64 MiB, so 4 need 256 MiB. Raise it only with more memory **and** more CPU.

Changing `JWT_SECRET` makes every access token invalid at once. Users can get a new one with their refresh token. API keys are not affected.

## Security choices

- **Closed to the internet:** PostgreSQL and Key Value have `ipAllowList: []`. **Without that line, Render opens PostgreSQL to every address.**
- **No pooler:** `connectionPool: none`. PgBouncer refuses or silently drops the 5-second limit on SQL statements. Always use the direct address.
- **No eviction:** `maxmemoryPolicy: noeviction`. Render's default would delete rate-limit counters when memory is full, which gives callers extra attempts. Now a full Redis means 503 instead.
- **HTTPS:** Render provides the certificate and redirects HTTP to HTTPS.
- **Restarts:** Render checks only `/api/v1/health/live`, so a Redis or PostgreSQL failure never restarts the API.

### Caller IP addresses

The login and registration limits count each caller's IP address. If callers could choose that address, they could guess passwords without a limit.

- Render says that all public traffic passes through Cloudflare. Cloudflare puts the caller's address in `CF-Connecting-IP`, always exactly one address. It lists a request that already contains this header as a reason to refuse it.
- `X-Forwarded-For` is not used for this, because callers can add entries to it. Trusting Cloudflare's address ranges there is not enough either: a caller who uses Cloudflare's own network could still fake an address.
- If the header is missing, repeated or invalid, the callers share one limit. That is too strict, but safe.
- **Not proven: that Cloudflare handles every request.** The API ignores the header on a connection from a public address, but on Render every connection probably comes from a private one. So the API believes whatever single address the header holds. Only Cloudflare stops a fake one. Render does not document its proxies, and offers no way to check that a connection really came from Cloudflare, which Cloudflare advises.
- **So the test below decides.** Do not share the address before it passes, and repeat it if Render changes its network.
- Another service in the same Render private network can always send a fake header. Do not run untrusted services there.

The access log shows Render's proxy address, not the caller's. Use the test below instead of the log.

## Check the live service

```bash
API=https://YOUR-SERVICE.onrender.com/api/v1
```

**1. Health.** All three should print 200:

```bash
for path in health/live health/ready health; do
  curl -s -o /dev/null -w "$path %{http_code}\n" "$API/$path"
done
```

**2. Caller IP addresses.** Each attempt is invalid on purpose, but still counts:

```bash
attempt() {
  curl -s -o /dev/null -D - -X POST "$API/auth/login" \
    -H 'Content-Type: application/json' -d '{}' "$@" |
    grep -iE '^HTTP|^x-ratelimit-remaining'
}
attempt
attempt -H 'X-Forwarded-For: 1.1.1.1'
attempt -H 'X-Forwarded-For: 2.2.2.2, 10.0.0.1'
attempt -H 'CF-Connecting-IP: 3.3.3.3'
attempt -H 'CF-Connecting-IP: 4.4.4.4' -H 'X-Forwarded-For: 10.9.9.9'
attempt
```

Within the same minute, run one plain `attempt` from **another network**, such as a phone's mobile data.

| Result | Meaning |
|---|---|
| The number falls by one each time: 9, 8, 7 … Each `CF-Connecting-IP` attempt gets 403, or is counted like the others. The other network starts at 9 | **Correct** |
| A fake header brings the number back to 9 | **Callers can fake their address. Suspend the service and do not launch** |
| The other network continues the first network's numbers | All callers share one limit. It is safe, but one person can block everyone's login. Do not launch |

**3. SQL time limit.** On the web service's **Shell** page:

```bash
/code/.venv/bin/python -c "
from sqlalchemy import text
from app.db import get_engine
print(get_engine().connect().scalar(text('SHOW statement_timeout')))"
```

It should print `5s`.

**4. Closed ports.** In the Dashboard, the database and Key Value should allow no outside addresses.

**5. A Redis outage.** Render documents no restart button for Key Value, but changing its persistence mode between "Journal + Snapshot" and "Snapshot" restarts it. `/health/ready` should return 503 for a moment and then 200, and the API's event list should show no restart. Then change the mode back.

## The daily import

The job runs every day at 15:00 UTC (18:00 in Addis Ababa).

- **Overlaps:** Render runs at most one at a time. Even if two run together, for example one started by hand elsewhere, a unique rule in PostgreSQL makes sure that each rate is saved once. If the first one takes long to save, the second one can fail with `database_error` and send an alert. Nothing is lost.
- **Retries:** running it again is always safe. It saves all new rates in one transaction or none, and never changes a saved rate.
- **Missed days:** each run checks the last 14 days, or longer if imports stopped for longer. So a failed run needs no action if the next one works.
- **Failures:** the job ends with an error, and `/api/v1/sources/nbe/status` shows it.
- **Stopped runs:** if you trigger a run while another is active, Render stops the active one. It saves no rates, but its record in `import_runs` stays `running`.

## Backups

| What | Kept for | Restores |
|---|---|---|
| Render's point-in-time recovery | 3 days, or 7 with the Pro workspace | Any moment in that time |
| Render's logical export, started by you | 7 days, so download it | The moment of the export |

- **Every month, and before each risky migration,** use **Create export** on the database's Recovery page, download the file and store it encrypted somewhere else. It contains email addresses and password hashes. Render keeps no backup of a deleted database.
- **Test a restore before launch:** **Restore database** on the same page creates a new database and leaves the old one alone. Compare the number of rows, then delete the new database.
- **Redis needs no backup.** Losing it only resets the limits and the cache.

## What is verified

**Tested locally**, with the real image, the commands and settings from `render.yaml`, PostgreSQL 17 and Valkey 8:

- Migrations from an empty database, up and down. A failed one changes nothing and returns an error. Two at once take turns.
- `render.yaml` matches Render's published schema.
- Forged and missing address headers, with an imitation of Render's proxies. It cannot show what the real ones do.
- Two imports at the same moment.
- The SQL time limit, also through an address in Render's form (`postgresql://`).
- Redis and PostgreSQL stopped and started again: no restart, and the API recovered.
- Memory: with 512 MB and half a CPU, 100 logins at once used at most 350 MB. With the hashing limit raised to 32, the same container was killed by 60.
- Speed, with 72,542 rates and PostgreSQL limited to 256 MB and 0.1 CPU:

| 95% of rate requests within | Quiet | 20 callers logging in without pause |
|---|---:|---:|
| 512 MB, half a CPU ($7) | 10 ms | 1,752 ms |
| **2 GB, 1 CPU ($25)** | 23 ms | 363 ms |

These times leave out the internet and Render's proxies. Half a CPU handled about 2 logins a second. Further logins wait up to 5 seconds, then get 503.

**Needs the live service:**

- [ ] Fake address headers do nothing, and two networks have separate limits
- [ ] The private address of PostgreSQL works, and `SHOW statement_timeout` prints `5s`
- [ ] The API and the import job reach Key Value
- [ ] One Uvicorn process
- [ ] The overlapping deploy policy is "Wait"
- [ ] A failed migration really stops a deployment
- [ ] A failed import sends an email
- [ ] A backup can be restored
- [ ] 95% of rate requests finish within 500 ms from where users are

## Sources

Read on 2026-12-27.

- Render: [Blueprints](https://render.com/docs/blueprint-spec), [deploys](https://render.com/docs/deploys), [health checks](https://render.com/docs/health-checks), [environment variables](https://render.com/docs/environment-variables), [cron jobs](https://render.com/docs/cronjobs), [notifications](https://render.com/docs/notifications), [rollbacks](https://render.com/docs/rollbacks), [PostgreSQL](https://render.com/docs/postgresql-creating-connecting), [backups](https://render.com/docs/postgresql-backups), [Key Value](https://render.com/docs/key-value), [private network](https://render.com/docs/private-network), [Cloudflare in front of services](https://render.com/articles/how-render-handles-ddos-attacks)
- Cloudflare: [visitor IP headers](https://developers.cloudflare.com/fundamentals/reference/http-headers/), [error 1000](https://developers.cloudflare.com/support/troubleshooting/http-status-codes/cloudflare-1xxx-errors/error-1000/), [which headers rules can change](https://developers.cloudflare.com/rules/transform/request-header-modification/)
