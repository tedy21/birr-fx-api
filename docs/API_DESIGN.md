# Birr FX API: design for version 1

Updated: 2026-12-25. Build this one checklist step at a time.

A versioned REST API to look up and convert **real National Bank of Ethiopia (NBE) reference rates**, with the source credited. It does not provide individual banks' rates, and there is no website.

## 1. Basic rules

- **Base path:** `/api/v1`. Breaking changes need a new version.
- **Format:** JSON. Field names use `snake_case`.
- **Docs:** `/docs`, `/redoc` and `/openapi.json`, outside the base path.
- **Numbers:** send amounts and rates as strings, such as `"160.000000"`. Use `Decimal` in Python and `NUMERIC(18, 6)` for rates in PostgreSQL. Never use floats.
- **Dates and times:** `effective_date` is the date given by the feed. Timestamps use UTC. `fetched_at` is when the importer first fetched the rate.
- **Codes:** currency codes are uppercase, such as `USD`. Source IDs are lowercase, such as `nbe`.

## 2. Rates

### Direction

Each rate says how much Birr **one unit** of foreign currency is worth. `USD/ETB = 160` means 1 USD = 160 ETB. Version 1 stores only foreign currency/ETB pairs: `base_currency` is the foreign currency and `quote_currency` is always `ETB`.

### Source

Version 1 has one source: `nbe`, the National Bank of Ethiopia's daily weighted average rates, through Frankfurter. All of them use the rate type `REFERENCE` and the side `MID`. They are for reference. **They are not a bank's buying or selling prices.**

The database and responses keep `source`, `rate_type` and `side`, so bank rates can be added later without changing what existing rates mean. `CASH` and `TRANSACTIONAL` rates, with `BUYING` and `SELLING` sides, are for later. Never mix real and made-up rates. Use made-up rates only in automated tests.

### Credit

Show this in `/sources`, the README and the API docs, and as `meta.attribution` in every latest, history and conversion response:

> Rates: National Bank of Ethiopia (NBE), via Frankfurter (frankfurter.dev). NBE's website shows "Copyright © 2025 NBE". Birr FX API is independent and is not endorsed by NBE.

Credit shows where the rates came from. **It does not give permission to republish them.** Permission is not confirmed: see [DATA_SOURCE.md](DATA_SOURCE.md). Check the notice again before launch, because it may change.

### Getting rates from Frankfurter

- For each foreign currency, request `/v2/providers/nbe/rates?base=USD&quotes=ETB&from=...&to=...`, changing `USD` each time. The feed listed 19 foreign currencies on 2026-12-01.
- **Do not request `base=ETB` and reverse the result.** Those rates are rounded, so digits are lost. For example, with a made-up USD/ETB rate of `123.4567`, the reversed rate rounded to 5 digits is `0.0081000`, and reversing that gives about `123.4568`.
- Frankfurter says it keeps the provider's published digits when the requested pair matches the pair it stores. Its docs do not say how NBE's pairs are stored, so compare some values with NBE's own page in step 2.1.
- Parse JSON numbers straight to `Decimal`. If a rate has more than 6 decimal places, fail instead of rounding it.
- `effective_date` is the feed's `date`, which Frankfurter calls a publication date. NBE says its rate uses the previous day's transactions.
- Request a date range. In our check, a range left out the weekend. A request for Sunday 29 November returned the rate for Friday 27 November.
- The first import starts on 2024-10-01. Daily imports check the last 14 days, so they can fill gaps. Send requests one at a time and handle 429 responses, because Frankfurter limits requests but does not give a number.

## 3. Database tables

| Table | Main fields |
|---|---|
| `currencies` | `code` (primary key), `name`, `minor_units` (decimal places, such as 2 for USD and 0 for JPY) |
| `sources` | `id` (primary key), `name`, `url`, `attribution`, `created_at` |
| `rate_observations` | `id`, `source_id`, `base_currency`, `quote_currency`, `rate_type`, `side`, `rate`, `effective_date`, `fetched_at` |
| `import_runs` | `id`, `source_id`, `started_at`, `finished_at`, `status`, `inserted_count`, `conflict_count`, `error_code` |
| `users` | `id`, `email` (unique, stored in lowercase), `password_hash`, `created_at` |
| `refresh_tokens` | `id`, `user_id`, `token_hash`, `family_id`, `expires_at`, `used_at`, `revoked_at` |
| `api_keys` | `id`, `user_id`, `name`, `key_prefix`, `key_hash` (unique), `created_at`, `expires_at` (optional), `revoked_at` |

Rules for `rate_observations`:

- Foreign keys link to `sources` and `currencies`.
- `source_id + base_currency + quote_currency + rate_type + side + effective_date` is unique.
- The database checks that `rate` is above 0, `base_currency` is not ETB, `quote_currency` is ETB, and the rate type and side match.
- **Saved rates never change.** Importing the same rate again does nothing. Sources can correct old rates, so if the value is different, keep the saved rate, add to `conflict_count`, log it for review and save the other new rates.

Fetch and check every currency first. If a request fails, or a currency has no rates in the requested dates, the import fails and no rates are saved. Otherwise, save all new rates in one transaction. Save the import result separately, so failures are still recorded. Its status is `success`, `success_with_conflicts` or `failed`. `error_code` must not contain secrets or internal error details.

## 4. Endpoints

All paths below start with `/api/v1`.

### Service, accounts and keys

| Method and path | Auth | Success |
|---|---|---|
| `GET /health` | None | 200, or 503 if a required service is down |
| `GET /health/ready` | None | The same check as `/health` |
| `GET /health/live` | None | 200 while the API itself is running |
| `POST /auth/register` | None | 201, new account without its password |
| `POST /auth/login` | None | 200, access and refresh tokens |
| `POST /auth/refresh` | Refresh token in the body | 200, new token pair |
| `POST /auth/logout` | Refresh token in the body | 204, token family revoked |
| `POST /auth/api-keys` | Access token | 201, full key shown **once** |
| `GET /auth/api-keys` | Access token | 200, the user's active keys without secrets |
| `DELETE /auth/api-keys/{id}` | Access token | 204, key revoked |

**API keys:** a key is **active** if it is not revoked and has not expired. This meaning is the same for the key list, the 3-key limit and access to the data routes.

`POST /auth/api-keys` takes a `name` (1 to 100 characters) and an optional `expires_at`. Any other field returns 422, so a misspelled `expires_at` cannot create a key that never expires:

```json
{"name": "laptop", "expires_at": "2027-01-31T00:00:00Z"}
```

- `expires_at` is text in the form `YYYY-MM-DDTHH:MM:SS`, with optional fractions of a second, then `Z` or an offset such as `+03:00`. Anything else, including text without a time zone or a number, returns 422. Responses show it in UTC.
- If it is missing or `null`, the key never expires.
- It must be later than the current time. Otherwise, return 422 and create no key.
- The key works while the current time is before `expires_at`, and is refused from that exact moment. Use PostgreSQL's clock for every check, so all API servers agree.
- It cannot be changed later. To change it, create a new key and revoke the old one.
- Missing, unknown, revoked and expired keys all get the same 401 with the code `INVALID_API_KEY`, so the response does not say which it was.

An account can have 3 active keys. Creating another returns 409 with the code `API_KEY_LIMIT_REACHED`, and saves nothing. Requests to create keys for the same account take turns, so sending them together cannot pass the limit. Other accounts are not affected.

`GET /auth/api-keys` returns `id`, `name`, `key_prefix`, `created_at`, `expires_at` and `revoked_at` for each active key, sorted by `id`. It never returns the key or its hash. `revoked_at` is always `null` here, because revoked and expired keys are not listed.

`DELETE /auth/api-keys/{id}` returns 204 once the key is revoked, and the key is refused from then on. Revoking cannot be undone. A missing key, another user's key and a key that is already revoked all return the same 404, and the first `revoked_at` is kept. Owners can still revoke an expired key.

In week 1, `/health` checks only that the API is running. Add PostgreSQL in week 2 and Redis in week 5. If a service is down, the 503 names it, such as `{"checks": {"database": "ok", "redis": "unavailable"}}`.

The health routes answer two different questions:

- **`/health/live` (liveness): is the API itself running?** It uses no database, Redis or worker thread, so it answers quickly even while they are down or busy. Use it to decide whether to restart the API.
- **`/health/ready`, also at `/health` (readiness): can the API do its work?** It checks that PostgreSQL has every migration this version needs, and that Redis can save, because a Redis with full memory still answers but refuses every rate limit. A newer database is fine, since the old version keeps running while a new one is deployed. If a migration is missing, `database` is `unavailable` and the log gives the reason. Do not restart the API because of it, since a restart repairs neither. It can be slow when they are: up to 2.5 seconds for Redis, and longer if it has to wait for a database connection or a worker thread.

### Rates

These all need an API key from week 5. Keep them local until then.

| Method and path | Parameters | Result |
|---|---|---|
| `GET /currencies` | None | Supported currencies |
| `GET /sources` | None | Sources, with their links and credit |
| `GET /sources/{source_id}/status` | None | Import status and freshness |
| `GET /rates/latest` | Optional: `base`, `quote`, `source`, `rate_type`, `side` | Newest matching rate for each source, pair, type and side |
| `GET /rates/historical` | Required: `base`. Optional: `quote`, `source`, `rate_type`, `side`, `start_date`, `end_date`, `limit`, `offset` | One page of past rates |
| `GET /convert` | Required: `from`, `to`, `amount` | Converted amount and the exact rate used |

`quote` defaults to `ETB`, the only value version 1 supports. If no rates match, `latest` and `historical` return 200 with an empty list, while `convert` returns 404. Invalid or unsupported parameter values return 422, but an unknown source in `/sources/{source_id}/status` returns 404.

**Latest:** results can have different dates, so every rate shows its own `effective_date`.

**History:** both dates are included. If `start_date` is after `end_date`, return 422. Sort by newest `effective_date`, then highest `id`, so the order is always clear. `limit` is 50 by default and 200 at most. `offset` starts at 0 and can be at most 9223372036854775807, the largest `BIGINT` in PostgreSQL. A value outside these limits returns 422 and is never changed to fit.

**Source status:** returns `last_attempt_at`, `last_success_at`, `last_status`, `latest_effective_date` and `is_stale`. A source is stale if it has no rates, or its newest rate is more than 4 days before today's date in Addis Ababa. This allows for weekends and some holidays. Set the limit through an environment variable. `last_success_at` includes imports with conflicts. Work out `is_stale` for each request. Do not cache it.

### Database connections

SQLAlchemy lends at most 15 connections, and FastAPI runs sync code in 40 worker threads. Many requests share both.

- **Rule:** open, use and return a connection inside one function, with `with connect() as connection:` for reading or `with begin() as connection:` for writing. `begin` commits at the end of the block, or rolls back after an error. Build a success response for a write only after the block.
- **Why:** FastAPI runs each sync dependency and each route as a separate job in a worker thread. Until 2026-12-27, a dependency opened the connection, so a request held it while waiting for its next thread. With about 60 requests at once, all 40 threads waited for a connection, and all 15 connections belonged to requests that waited for a thread. Nothing moved for 30 seconds, and then many requests failed with 500.
- **Now:** a request that holds a connection already has its thread, so it can always finish and return the connection. Dependencies lend only a way to open one. Extra requests wait their turn.

These waits for PostgreSQL have a limit:

| Wait | Limit | Setting |
|---|---|---|
| For a free connection from the pool | 5 seconds | `DATABASE_POOL_TIMEOUT_SECONDS`, from 0.1 to 30 |
| For one SQL statement, including any wait for a lock | 5 seconds | `DATABASE_STATEMENT_TIMEOUT_SECONDS`, from 0.1 to 30 |
| To open a new connection | 3 seconds | Fixed |
| For a lost network | About 10 seconds | Fixed |

- **Why 5 seconds:** with about 10 years of made-up rates, the slowest statement took 0.22 seconds, and rate requests should finish within 0.5 seconds. A statement that needs 5 seconds is stuck. For the pool, 2 seconds was tested too, but with a slow database it refused 23 of 100 requests that 5 seconds let succeed. The limits also apply to the daily import, but not to migrations, which may need longer. A migration waits at most 10 seconds for a lock, because later queries on that table wait behind it.
- **What the caller gets:** a 503 with the code `SERVICE_UNAVAILABLE`, with no database details. The log shows only the type of error, such as `QueryCanceled` for a statement that took too long, or `TimeoutError` when no connection was free.
- **Rollback:** PostgreSQL stops the statement, the whole transaction is rolled back, and the connection goes back to the pool, ready for the next request. The API never repeats the request by itself.
- **If the caller disconnects:** a statement that is already running is not stopped at once. It ends when it finishes or reaches its limit, and then its connection goes back.
- **Limits that remain:**
  - The limit is for each statement. A request that runs several, or also waits for a thread, can take longer in total. When 100 requests at once needed a locked table, the last 503 came after about 20 seconds.
  - While every connection is stuck, other routes and `/health` also wait or get a 503.
  - If PostgreSQL itself freezes while the network still works, nothing stops the wait.
  - If the API disappears in the middle of a transaction, PostgreSQL can keep that session and its locks until it notices.
  - A connection pooler such as PgBouncer may refuse the statement limit or not apply it. Check this before deploying, or connect to PostgreSQL directly.

## 5. Conversion

`GET /convert` only reads data. It does not save a transaction. It uses the newest `nbe` `REFERENCE` rate for the pair.

| Conversion | Side | Calculation |
|---|---|---|
| USD to ETB | `MID` | `amount × rate` |
| ETB to USD | `MID` | `amount ÷ rate` |

- One currency must be ETB and the other must be a supported foreign currency. Otherwise, return 422.
- The amount must be above 0 and at most 1,000,000,000. It cannot have more decimal places than the `from` currency allows.
- Round **only the final result**, using `ROUND_HALF_UP` and the `to` currency's `minor_units`. XDR has no official number of decimal places, so this project uses 2.
- Return the saved rate and its `observation_id`, so the calculation can be checked later. Very small amounts may round to zero.

Example (the rate is illustrative): `GET /api/v1/convert?from=USD&to=ETB&amount=100.00`

```json
{
  "data": {
    "from": "USD",
    "to": "ETB",
    "amount": "100.00",
    "result": "16000.00",
    "observation_id": 123,
    "base_currency": "USD",
    "quote_currency": "ETB",
    "rate": "160.000000",
    "source": "nbe",
    "rate_type": "REFERENCE",
    "side": "MID",
    "effective_date": "2026-11-30",
    "fetched_at": "2026-12-01T08:00:00Z"
  },
  "meta": {
    "timestamp": "2026-12-01T08:01:00Z",
    "attribution": "Rates: National Bank of Ethiopia (NBE), via Frankfurter (frankfurter.dev). NBE's website shows \"Copyright © 2025 NBE\". Birr FX API is independent and is not endorsed by NBE."
  }
}
```

## 6. Responses

Successful JSON responses use `data` and `meta`. `meta.timestamp` is when the response was created. Latest, history and conversion responses also include `meta.attribution`. A 204 response has no body.

History adds pagination to `meta`:

```json
{
  "data": [],
  "meta": {
    "timestamp": "2026-12-01T08:01:00Z",
    "attribution": "The full credit from section 2 goes here.",
    "pagination": {"total": 0, "limit": 50, "offset": 0, "has_more": false}
  }
}
```

Currencies, sources and a user's active keys are short lists, so they do not need pagination in version 1. By default, the key list shows active keys only.

## 7. Errors

Every error uses this format. The same request ID is also sent in the `X-Request-ID` header of every response.

```json
{
  "error": {
    "code": "RATE_NOT_AVAILABLE",
    "message": "No exchange rate is available for this request.",
    "details": {},
    "request_id": "req_123"
  }
}
```

| Status | When it is used |
|---|---|
| 401 | Missing or invalid login details, token or API key |
| 404 | Item or rate not found. Also used for another user's key, so the API does not reveal that it exists |
| 409 | Email already registered, or the user already has 3 active keys |
| 422 | Invalid input, including invalid JSON |
| 429 | Too many requests |
| 500 | Unexpected error, shown with a general message |
| 503 | PostgreSQL or Redis is unavailable, or no database connection became free in time |

- Use this format for FastAPI's own errors too. Validation details may include the field name and reason, but **never the submitted value**, because it could be a password or token.
- Never return internal errors or secrets.
- Version 1 does not need 400, because invalid input uses 422. It does not need 403, because there are no user roles.
- It does not need 502 or 504 either. API requests read from PostgreSQL, so feed failures appear in the source status instead.

## 8. Security

- **Access tokens:** send them as `Authorization: Bearer <access_token>`, only on API key management routes. They last 15 minutes. Check the signature, algorithm, expiry and token type.
- **API keys:** send them as `X-API-Key: <api_key>`, only on currency, source, rate and conversion routes.
- **Passwords:** hash with Argon2. Start with a length of 12 to 128 characters.
- **Hashing limit:** each hash uses 64 MiB of memory, so each running app hashes at most 4 passwords at once (`PASSWORD_HASHES_AT_ONCE`). Other logins and registrations wait up to 5 seconds, then get a 503. They wait before taking a worker thread or a database connection, so other routes keep working. Never make the hashing itself weaker to save memory.
- **Refresh tokens:** last 7 days, are stored as hashes and change after each use. Using an old one again revokes its token family. Handle two refreshes at the same time safely.
- **API key storage:** create keys from at least 32 random bytes. Store only the SHA-256 hash and a short prefix. Show the full key only once.
- **API key access:** refuse revoked and expired keys. Allow 3 active keys per user, even if requests arrive together. Revoked and expired keys do not count.
- Login errors do not reveal whether an email exists. Registration does, because a duplicate returns 409. IP limits make checking many emails slower.
- Use HTTPS when deployed. Never log passwords, tokens or keys.

## 9. Rate limits

Set limits through environment variables. These are the starting values:

| Routes | Counted by | Limit |
|---|---|---|
| All API key routes, sharing one limit | API key ID | 60 per minute |
| Login | IP address | 10 per minute |
| Registration | IP address | 5 per hour |

- Use one atomic Redis operation to count the request and set the expiry. The time window starts with the first request. This is simple, but allows a short burst when one window ends and the next begins.
- Check that an API key is valid before counting its request. Missing, unknown, revoked and expired keys are never counted.
- Add `X-RateLimit-Limit` and `X-RateLimit-Remaining` to every response to a counted request, including errors such as 404 and 422. Add `Retry-After` to 429 responses: the whole seconds until the window ends, rounded up, so waiting that long is always enough.
- If Redis is unavailable, limited routes return 503 with the code `RATE_LIMITER_UNAVAILABLE`. Never let a request through uncounted.
- Never wait long for Redis. Wait at most 1.5 seconds to connect and 1 second for each reply, and at most 2.5 seconds in total to count one request, whatever goes wrong. The cache has its own, shorter limit (section 10). These are settings with an upper limit, so waiting can never be unlimited.
- Never repeat a count automatically. Redis may have counted the request before its reply was lost, so a repeat could count it twice. For the same reason, a request that got a 503 may still have been counted.
- All requests share one pool of at most 20 connections, which closes when the app stops. The app also starts while Redis is down, and works again as soon as Redis does.
- While a request waits for Redis, it holds no database connection and no worker thread, so routes that do not need Redis still work.
- For login and registration, count every attempt, including successful and invalid ones. Only malformed JSON is not counted, because it is refused earlier. Check the limit first, so a refused attempt opens no database connection and hashes no password.
- Trust forwarded IP addresses only when they come from the host's proxy. Uvicorn does this: `FORWARDED_ALLOW_IPS` lists the trusted proxies, and it takes the last address in `X-Forwarded-For` that is not one of them. Entries to the left can be fake. The app refuses to start if the list trusts every address, such as `*`.
- Behind Cloudflare, `CLIENT_IP_HEADER=CF-Connecting-IP` uses the address that Cloudflare sets instead. It is ignored if the connection came from a public address. **This does not prove that Cloudflare sent it,** because every connection inside the host's network looks the same. Only Cloudflare, by refusing or replacing a fake header, stops it. If the header is missing, repeated or invalid, callers share one limit. The app refuses to start if `FORWARDED_ALLOW_IPS` also trusts a private address, because a fake `X-Forwarded-For` would then be used in those cases. It is off by default. See [DEPLOYMENT.md](DEPLOYMENT.md#caller-ip-addresses).
- Redis must not delete counters when its memory is full, so use the policy `noeviction`.
- Count IPv6 clients by their /64 network, because one user usually has all of its addresses.

## 10. Cache

- Cache only `/rates/latest` in version 1, for 5 minutes. History reads directly from PostgreSQL.
- The cache key includes `base`, `quote`, `source`, `rate_type`, `side` and a cache version number. Convert codes to their standard form and apply defaults first.
- Cache `data`, including `effective_date` and `fetched_at`, together with the source credit. Create a new `meta` with the current time for each response. Never cache errors.
- Cached answers still need an API key and still count towards its limit.
- After an import saves new rates, increase the cache version. Do it only after the rates are committed. If that fails, old data can last no longer than 5 minutes. Log the failure, but do not report the import as failed.
- Read the version before the rates, and save the answer under that same version. Then an import that finishes in between cannot leave old rates under the new version.
- The cache only saves time. If reading or writing it fails or takes more than 0.5 seconds, answer from PostgreSQL. If Redis is down completely, the rate limit has already refused the request with 503.

## 11. What changed from the submitted design, and why

| Submitted design | Version 1 | Why |
|---|---|---|
| `cbe` as the source | `nbe` as the only source | Version 1 uses NBE reference rates. No reuse terms were found for CBE's rates |
| Bearer for API keys, and possibly JWTs | Bearer for access tokens, `X-API-Key` for API keys | Each header has one clear purpose |
| No account routes | Added register, login, refresh and logout | Users need an account to create keys |
| `POST /convert` | `GET /convert` | It only reads data |
| `base_currency` and `quote_currency` in conversions | `from` and `to` | Supports both directions without changing what a rate means |
| Caller sends `source`, `rate_type` and `side` to convert | API uses `nbe`, `REFERENCE` and `MID` | These are the only options in version 1 |
| No `side` in rate responses | `side` added | Shows that this is a reference rate, not a buying or selling price |
| `GET /rates/compare` | Later | It needs rates from at least two banks, with their terms checked. Compare only the same pair, rate type and date |
| No source credit | `attribution` added | Keeps the credit with the rates |
| `GET /rates/{base}/{quote}` | Removed | `/rates/latest?base=USD&quote=ETB` already does this |
| 400, 403, 502 and 504 | Not used | Version 1 has no need for them |
| Error without a request ID | `request_id` added | Helps find the matching server log |
| Limits by subscription tier | Later | Version 1 has no subscriptions |
| Pagination on every list | History only | Other lists are short |

Offset pagination stays. It is easy to learn and works well for a small dataset. As data grows, large offsets get slower, and new rates can move results between pages. Cursor pagination is listed under "Later".
