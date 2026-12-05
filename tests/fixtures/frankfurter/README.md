# Made-up Frankfurter responses

**Every rate in these files is made up.** They copy the shape of Frankfurter's NBE feed (`/v2/providers/nbe/rates?base=XXX&quotes=ETB`) so that tests never call the real feed. Do not put real rates here.

| File | What it stands for |
|---|---|
| `usd_rates.json` | A normal reply: two weekdays of USD/ETB |
| `usd_rates_changed.json` | The same two days, but the second value has changed since the last import |
| `jpy_rates.json` | A currency worth less than 1 Birr, with one 5-decimal value |
| `weekend_request.json` | A request for Saturday and Sunday only. The feed returns Friday's rate, which is outside the requested range |
| `no_rates.json` | No rates for the range, for example before 2024-10-01 |
| `too_many_decimals.json` | A rate with 7 decimal places. The import must refuse it instead of rounding |
| `missing_rate.json` | A row without `rate`. The import must refuse it |
| `invalid_currency.json` | The body of a 422 reply for an unknown currency |

Timeouts and 429 replies need no file: tests create them directly.
