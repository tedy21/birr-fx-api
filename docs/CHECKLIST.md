# Birr FX API: learning checklist

The full design is in [API_DESIGN.md](API_DESIGN.md). **Read only the part you need for your current step.**

## How to use this list

1. Work on **one step at a time**. Ignore later weeks until you reach them.
2. For each step: **learn** the idea, **build** a small piece, **test** it, then **explain** it in your own words.
3. Tick a box only when the step works and you can explain why. Then commit.
4. If you are stuck for 30 minutes, write down what you tried and ask for help.
5. Put new ideas under [Later](#later), not in the current week.

The weeks are a guide, not a deadline.

**Current step: 6.3**

## Week 0: Plan and repository

- [x] Write the plan
- [x] Create the Git repository with a README and `.gitignore`

## Week 1: Setup and /health

**Learn:** HTTP requests and responses, virtual environments, environment variables, containers, CI.

- [x] 1.1 Check the Frankfurter license and the National Bank of Ethiopia's terms. Record the links, date and decision in `docs/DATA_SOURCE.md`. **Decision on 2026-12-01: use real NBE rates from Frankfurter and credit the source. Permission to republish them is not confirmed.**
- [x] 1.2 Create the Python project and install FastAPI
- [x] 1.3 Build `GET /api/v1/health`, then call it from `/docs` and with `curl`
- [x] 1.4 Write its first test with pytest and HTTPX2
- [x] 1.5 Add Ruff and fix what it reports
- [x] 1.6 Load settings from environment variables and add `.env.example` with no real secrets
- [x] 1.7 Run the API, PostgreSQL and Redis with Docker Compose
- [x] 1.8 Run linting and tests on each push with GitHub Actions

**Explain:** What happens between sending a request to `/api/v1/health` and getting a response? Why do settings live outside the code?

**Done when:** CI passes.

## Week 2: Database and rate import

**Learn:** tables, relationships, constraints, transactions, migrations, decimals, idempotency.

Design: [sections 1 to 3](API_DESIGN.md#1-basic-rules).

- [x] 2.1 Explore the NBE feed on Frankfurter by hand. Request each foreign currency with `quotes=ETB`, compare several values and dates with NBE's own page, and record the results in `docs/DATA_SOURCE.md`. If they do not match, stop and find out why
- [x] 2.2 Create small responses with made-up rates for automated tests, so tests never call the real feed
- [x] 2.3 Connect SQLAlchemy to PostgreSQL and add a database check to `/health`
- [x] 2.4 Create `currencies` and `sources` with an Alembic migration. Add the supported currencies and the `nbe` source with its credit
- [x] 2.5 Create `rate_observations` and `import_runs` with a migration, including the unique rule and checks
- [x] 2.6 Fetch and validate rates without saving them. Parse them as decimals, never floats. Handle timeouts and 429 responses
- [x] 2.7 Save new rates in one transaction. Skip identical rates. If a value has changed, keep the saved rate and record the conflict
- [x] 2.8 Record every import, make the script safe to run again, and import rates from 2024-10-01 onwards
- [x] 2.9 Test with real PostgreSQL, locally and in CI: import twice, change a value in the test feed, return no rates for a currency, and make a request fail

**Explain:** Why use decimals for money? How does the database stop duplicates even if the code has a bug? Why not request `base=ETB` and reverse the rate?

**Done when:** real NBE rates are stored, a second import adds no duplicates, and conflicts and failures are recorded.

## Week 3: Rate and conversion routes

**Learn:** validation, separating routes from logic, rounding, indexes, pagination, error handling.

Design: [sections 4 to 7](API_DESIGN.md#4-endpoints). This is the biggest week, so take two weeks if you need to. These routes have no API key check until week 5. **Keep them local until then.**

- [x] 3.1 Use the same success and error formats everywhere, with a request ID and no submitted values in errors
- [x] 3.2 Build `GET /api/v1/currencies` and `GET /api/v1/sources`
- [x] 3.3 Build `GET /api/v1/rates/latest`, with each rate's source, type, side, date and fetch time, plus the source credit
- [x] 3.4 Write and unit test the conversion logic in both directions: calculation, rounding and very small amounts
- [x] 3.5 Build `GET /api/v1/convert` and return the exact saved rate it used
- [x] 3.6 Build `GET /api/v1/rates/historical` with filters, a clear sort order, `limit` and `offset`: 50 items by default, 200 at most. Check that the query uses a suitable index
- [x] 3.7 Build `GET /api/v1/sources/{source_id}/status`
- [x] 3.8 Test bad input, missing rates, outdated sources, the source credit, and the first, middle and last history pages

**Explain:** Why is a reference rate different from a bank's buying or selling rate? Why do requests read from the database instead of the feed? What can happen to offset pages when new rates are added?

**Done when:** all rate, source and conversion tests pass.

## Week 4: Accounts and tokens

**Learn:** authentication and authorization, password hashing, JWTs, refresh token rotation.

Design: [endpoints](API_DESIGN.md#4-endpoints) and [security](API_DESIGN.md#8-security).

- [x] 4.1 Create the `users` and `refresh_tokens` tables with a migration
- [x] 4.2 Build registration with Argon2 password hashing. A duplicate email returns 409
- [x] 4.3 Build login with a 15-minute access token and a 7-day refresh token. Store only the refresh token's hash
- [x] 4.4 Add a reusable check for valid access tokens
- [x] 4.5 Build refresh, replacing the refresh token on each use
- [x] 4.6 Revoke the whole token family when an old refresh token is reused
- [x] 4.7 Build logout, which revokes the token family
- [x] 4.8 Test wrong passwords, expired tokens, rotation, reuse, logout and two refreshes at the same time

**Explain:** How is hashing different from encryption? Why does reusing a refresh token suggest that it was stolen?

**Done when:** rotation and reuse tests pass.

## Week 5: API keys and rate limits

**Learn:** secure random values, ownership checks, Redis, atomic operations, caching.

Design: [sections 8 to 10](API_DESIGN.md#8-security).

- [x] 5.1 Create the `api_keys` table with a migration, including an optional expiry date
- [x] 5.2 Create keys from at least 32 random bytes. Show each key once and store only its SHA-256 hash and a short prefix
- [x] 5.3 List and revoke keys, so users can manage only their own
- [x] 5.4 Allow at most 3 active keys per account, even when requests arrive together
- [x] 5.5 Require `X-API-Key` on the currency, source, rate and conversion routes. Refuse revoked and expired keys. Let users set `expires_at` when they create a key
- [x] 5.6 Use Redis to limit each key to 60 requests per minute atomically. Add `X-RateLimit-Limit` and `X-RateLimit-Remaining`. Return 429 with `Retry-After` when the limit is exceeded
- [x] 5.7 Limit login and registration attempts by IP address. Check how the real client IP arrives through the host's proxy
- [x] 5.8 Return 503 from limited routes when Redis is unavailable, and add a Redis check to `/health`
- [x] 5.9 Cache `/rates/latest` for 5 minutes, with every filter in the cache key. Start a new cache version after an import saves new rates
- [x] 5.10 Test cached results with different filters and after an import, revoked and expired keys, other users' keys, the 61st request and a Redis outage, with real Redis in CI

**Explain:** Why is SHA-256 suitable for random API keys but not passwords? What could go wrong if the rate-limit counter were not atomic?

**Done when:** key and limit tests pass.

## Week 6: Deployment and documentation

**Learn:** deployment, production settings, secrets, scheduled jobs, logging, API documentation.

- [x] 6.1 Check the current limits of Render, Neon and Upstash. Findings: [DEPLOYMENT_EVALUATION.md](DEPLOYMENT_EVALUATION.md). Chosen: Render
- [x] 6.2 Check that the repository and logs contain no passwords, tokens or keys
- [ ] 6.3 Reach at least 80% line coverage and cover every authentication and rate-limit path
- [ ] 6.4 **Before making real rates public,** check NBE's terms, its reply and the source credit again. Record the final decision in `docs/DATA_SOURCE.md`. Then create the hosted services from `render.yaml` ([DEPLOYMENT.md](DEPLOYMENT.md)). Render creates the secrets, outside the repository
- [ ] 6.5 After CI passes on `main`, apply migrations and then deploy over HTTPS. Then do every check in [DEPLOYMENT.md](DEPLOYMENT.md#check-the-live-service), above all the one with fake IP address headers from two networks. *Prepared and tested locally, not deployed*
- [ ] 6.6 Schedule the daily NBE import with a Render cron job and make failures visible. GitHub Actions cannot reach the private Redis. *Prepared, never run on Render*
- [ ] 6.7 Check that 95% of rate requests finish within 500 ms while the server is awake
- [x] 6.8 Add examples to `/docs` and `/redoc`
- [x] 6.9 Finish the README: live link, setup, architecture, limits and the source credit. Say that these are reference rates and that bank rates may differ. Put the same information in the API docs *(live link pending deployment)*
- [x] 6.10 Write the quick start: register, log in, create a key, call `/api/v1/convert`
- [ ] 6.11 Ask someone new to follow it without help

**Explain:** What happens between pushing to `main` and the new version going live? What would you check first if rates stopped updating?

**Done when:** a new user gets a correct rate, with its date and source, within 10 minutes.

## Known defects

Fix each one in its own commit, separate from the weekly steps.

- [x] `GET /rates/historical` returns 500 instead of 422 when `offset` is too large for PostgreSQL's `BIGINT`, such as `9223372036854775808` (2^63). Found on 2026-12-25. Cause: `HistoryFilters.offset` in `app/rates.py` has no maximum. Fix: add one, and test the largest allowed value and one above it
- [x] When about 60 or more requests that use the database arrive together, most of them stall for up to 30 seconds and then fail with 500. Found on 2026-12-26. It also happens while Redis works, and before step 5.8. Cause: `get_connection` and `get_transaction` in `app/db.py` hold one of the 15 pooled connections while the request waits for one of the 40 worker threads, and all of those threads are waiting for a connection. Fix: open the connection inside the same thread that uses it, or let only as many requests as there are connections go past that point. Test with 100 requests at once, and with many requests waiting when Redis comes back. **Fixed on 2026-12-27** by opening the connection inside the thread that uses it. See [database connections](API_DESIGN.md#database-connections) for the limits that remain

## Later

Start these only after every step above is done.

- [ ] Rate alerts with an `Idempotency-Key` header
- [ ] Cursor pagination for history
- [ ] Rate limits by subscription tier
- [ ] Real buying and selling rates from banks, and `/rates/compare`, after checking each bank's terms and getting permission where needed

**Not in version 1:** rates from individual banks, bank comparisons, conversions between two foreign currencies, web or mobile screens, payments, live market rates and forecasting.
