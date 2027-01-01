# Quick start

This guide walks through registering an account, logging in, creating an API key, and calling `/api/v1/convert`.

> **Reference rates only:** Rates returned by this API are National Bank of Ethiopia (NBE) reference rates for informational use only. Individual banks' buying and selling rates may differ.

All examples below use `http://127.0.0.1:8000/api/v1` (the local Docker Compose or Uvicorn address) and made-up sample rates. Interactive docs are also available at `/docs` and `/redoc`.

## 1. Check that the API is ready

```bash
BASE="http://127.0.0.1:8000/api/v1"
curl -s "$BASE/health"
```

You should see `"status": "ok"` for both `database` and `redis`.

## 2. Register an account

Passwords must be between 12 and 128 characters.

```bash
curl -s -X POST "$BASE/auth/register" \
  -H "Content-Type: application/json" \
  -d '{"email":"user@example.com","password":"correct-horse-battery-staple"}'
```

## 3. Log in

Logging in returns a 15-minute `access_token` and a 7-day rotating `refresh_token`.

```bash
curl -s -X POST "$BASE/auth/login" \
  -H "Content-Type: application/json" \
  -d '{"email":"user@example.com","password":"correct-horse-battery-staple"}'
```

Save the `access_token` from `data.access_token`:

```bash
ACCESS_TOKEN="<paste-access-token>"
```

## 4. Create an API key

Data endpoints require an active `X-API-Key`. Each account can hold up to 3 active keys. `expires_at` is optional and must include a time zone (for example `2030-01-31T00:00:00Z`); omit it for a key that works until revoked.

```bash
curl -s -X POST "$BASE/auth/api-keys" \
  -H "Authorization: Bearer $ACCESS_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"name":"quickstart-key","expires_at":"2030-01-31T00:00:00Z"}'
```

Copy `data.key` right away — it is shown only once.

```bash
API_KEY="<paste-api-key>"
```

## 5. Convert an amount

Call `GET /api/v1/convert` with your `X-API-Key` header:

```bash
curl -s "$BASE/convert?from=USD&to=ETB&amount=10.00" \
  -H "X-API-Key: $API_KEY"
```

Example response (with a made-up rate):

```json
{
  "data": {
    "observation_id": 1,
    "source": "nbe",
    "base_currency": "USD",
    "quote_currency": "ETB",
    "rate_type": "REFERENCE",
    "side": "MID",
    "rate": "123.456700",
    "effective_date": "2026-01-07",
    "fetched_at": "2026-01-07T15:00:00Z",
    "from": "USD",
    "to": "ETB",
    "amount": "10.00",
    "result": "1234.57"
  },
  "meta": {
    "timestamp": "2026-01-07T15:05:00Z",
    "attribution": "Rates: National Bank of Ethiopia (NBE), via Frankfurter (frankfurter.dev)"
  }
}
```

You can also query:

- `GET /api/v1/rates/latest?base=USD` — newest reference rates (cached in Redis for 5 minutes)
- `GET /api/v1/rates/historical?base=USD&limit=50&offset=0` — paginated rate history
- `GET /api/v1/currencies` and `GET /api/v1/sources/nbe/status` — supported currencies and import freshness

## Rate limits and key management

- Every data response includes `X-RateLimit-Limit` (60 by default) and `X-RateLimit-Remaining`. Exceeding the limit returns `429` with a `Retry-After` header.
- List your active keys with `GET /api/v1/auth/api-keys` and revoke one with `DELETE /api/v1/auth/api-keys/{key_id}` using your `Authorization: Bearer $ACCESS_TOKEN` header.
- Rotate an expired access token with `POST /api/v1/auth/refresh`, or end the session with `POST /api/v1/auth/logout`.
