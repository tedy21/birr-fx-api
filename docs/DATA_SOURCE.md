# Data source check (step 1.1)

Checked: 2026-12-01. This is a project note, not legal advice.

## Question

May this project store National Bank of Ethiopia (NBE) rates and share them through a public API?

## Short answer

**Not confirmed.** In the pages checked, I found no reuse terms from the bank: no clear permission and no clear ban. No published terms does not mean permission.

## Evidence

### Frankfurter

| Finding | Source |
|---|---|
| The code, docs and Docker images use the MIT License. It does not cover the rate data. | [License page](https://frankfurter.dev/license/) |
| "Frankfurter doesn't own the rates, so it can't give you rights the provider doesn't. If a provider publishes terms of use, they apply." | [License page](https://frankfurter.dev/license/) |
| Caching and commercial use are allowed, but data from provider endpoints is still subject to the provider's terms. **This project uses a provider endpoint.** | [FAQ](https://frankfurter.dev/) |
| Terms for NBE are listed as "None published". In the API, `terms_url` is `null`. | [License page](https://frankfurter.dev/license/), [API](https://api.frankfurter.dev/v2/providers/nbe) |
| There is no monthly or daily cap, but requests are rate-limited. No number is given. Attribution is optional but appreciated. | [FAQ](https://frankfurter.dev/) |
| Rates and the API come as is, with no warranty. | [License page](https://frankfurter.dev/license/) |

### National Bank of Ethiopia

- The pages checked show "Copyright © 2025 NBE". None had a license or reuse terms: [home](https://nbe.gov.et/), [market and rates](https://nbe.gov.et/exchange/), [indicative rates](https://nbe.gov.et/exchange/indicatives-rates/), [contact](https://nbe.gov.et/contact/), [publications](https://nbe.gov.et/publications-statistics/) and [downloads](https://nbe.gov.et/multimedia-content-and-downloads/).
- These guessed addresses returned 404: `/terms/`, `/terms-of-use/`, `/terms-and-conditions/`, `/disclaimer/`, `/copyright/` and `/privacy-policy/`. A web search found no terms either. Terms could still exist somewhere else.
- The rate page says the rate is the weighted average of banks' transactions on the previous day. It is "only a reference exchange rate, but is not a mandatory transaction exchange rate".
- The home page says rates are updated only on weekdays.
- `nbeinfo@nbe.gov.et` is the general contact address. The site does not name a contact for data permission.
- `robots.txt` blocks only `/wp-admin/`, apart from one allowed file. It is guidance for web crawlers, not a data license.

### Ethiopian copyright law

Source: [scan of Proclamation No. 410/2004](https://ictpolicyafrica.org/api/files/15652434978971v6bdzc9q43.pdf), gazette page 2679, read from the page image.

- **Article 5(a)** says these are not protected: "Any idea, procedures, system, method of operation, concept, formula, numerical tables and forms of general use, principle, discovery or mere date, even if expressed, described, explained, illustrated or embodied in a work". "Mere date" may be a misprint of "mere data". This has not been checked against the Amharic text.
- **Article 4(1)(b)** protects collections of works, such as databases, if they are "original by reason of the selection or arrangement of their contents".

This may support using individual rates, but it does not settle the question:

- It is unclear how these articles apply to this feed.
- [Proclamation No. 872/2014](https://www.wipo.int/wipolex/en/legislation/details/17814) amended the law. Its text was not checked, so these articles may have changed.
- Other Ethiopian rules, or laws in other countries, may also apply.

## Decision

**Decided by the project owner on 2026-12-01: use real NBE reference rates from Frankfurter and credit the source.** The owner wants real data to show the project, with no other purpose. This replaces the earlier decision to use made-up rates.

- **Permission to republish the rates is not confirmed.** Credit, a copyright notice or a non-commercial purpose does not replace permission where it is needed.
- **Recommended:** email NBE now, and do not make real rates public until this is settled.
- **Before step 6.4:** check the terms, NBE's reply and the copyright notice again. Then record the final decision here.
- **If NBE says no or asks for the rates to be removed:** stop the import and remove NBE rates from the public API, including its cache.
- Do not put real rates in the code repository. Use made-up rates in automated tests.
- Do not mix real and made-up rates in the API.

Credit to show:

> Rates: National Bank of Ethiopia (NBE), via Frankfurter (frankfurter.dev). NBE's website shows "Copyright © 2025 NBE". Birr FX API is independent and is not endorsed by NBE.

Also say that these are reference rates and that bank rates may differ.

- Permission request sent on: not recorded
- Reply: not recorded
- Final decision about making the rates public: pending

## What we know about the feed

Checked on 2026-12-01:

- `base=USD&quotes=ETB` returned a rate with 4 decimal places. The parameter is `quotes`. Using `quote` returned a 422 error.
- `base=ETB` returned a rate for USD with only 5 significant digits. Reversing it gave a result about 0.0009 Birr too low, so rounding loses precision.
- The request for 25 November to 1 December left out 28 and 29 November, which were a weekend. A request for 29 November returned the 27 November rate.
- Frankfurter says it keeps the provider's digits when the requested pair matches the pair it stores. Its docs do not say how NBE's pairs are stored or how other pairs are calculated. [Methodology](https://frankfurter.dev/methodology/)
- Frankfurter calls `date` a publication date. NBE says its rate uses the previous day's transactions.
- Frankfurter's link for NBE, `https://nbe.gov.et/exchange-rate/`, opened a PDF created in 2010, not the daily rates.
- Checked in step 2.1: the feed's values and dates match NBE's own page. See below.

## Feed compared with NBE (step 2.1)

Checked: 2026-12-05.

### How

- **Frankfurter:** one request for each of the 19 foreign currencies, `base=XXX&quotes=ETB&from=2024-09-01&to=2026-12-05`, sent one at a time. All returned 200.
- **NBE:** the indicative rates page fills its table with JavaScript. The script calls `https://api.nbe.gov.et/api/filter-exchange-rates?date=YYYY-MM-DD`, the same request a browser makes when a date is picked on the page. That address was used for 10 dates. It is not a documented API, and this project does not import from it.
- Both were read as decimals, not floats, and compared exactly.

### Results

| NBE date | NBE rows | Matches Frankfurter exactly |
|---|---|---|
| 2024-09-30 (Mon) | 19 | Not in Frankfurter: its NBE data starts on 2024-10-01 |
| 2024-10-01 (Tue) | 19 | 19 of 19 |
| 2025-01-07 (Tue, Ethiopian Christmas) | 0 | Missing in both |
| 2025-05-22 (Thu) | 19 | 19 of 19, including a 5-decimal value |
| 2025-06-16 (Mon) | 19 | 19 of 19 |
| 2026-06-01 (Mon) | 0 | Missing in both |
| 2026-11-28 and 29 (weekend) | 0 | Missing in both |
| 2026-12-01 (Tue) | 19 | 19 of 19 |
| 2026-12-04 (Fri) | 19 | 19 of 19 |

Example: for AED on 2025-05-22, Frankfurter returned exactly NBE's weighted average, a value with 5 decimal places. It was not NBE's buying or selling rate.

### What this means

- **Values:** Frankfurter's `rate` is NBE's `weighted_average`, with the same digits. It is not the buying or selling rate.
- **Dates:** Frankfurter's `date` is the same as NBE's `date`, the day NBE says the rate is "Applicable on". It is not shifted by a day.
- **Currencies:** both list the same 19 foreign currencies. JPY, KES, INR and DJF are worth less than 2 Birr each, so their decimal places matter most.
- **Decimal places:** most values have 4. 148 of the 10,469 values in the feed have 5. None have more, so the 6-place limit in the design is enough.
- **Missing days:** the feed has 551 dates from 2024-10-01 to 2026-12-04, with no weekends. 18 weekdays are missing, such as 7 January and 1 May, which look like public holidays. NBE had no rates for the three that were checked. When there is no rate for a day, NBE's own API returns `"data": []`.
- **Buying and selling:** NBE also publishes buying and selling rates. The weighted average was exactly halfway between them in 66 of the 114 NBE rows checked, but not always, so it cannot be calculated from them. Version 1 stores only the weighted average as `REFERENCE` / `MID`.

### Replies to check in the import (found in step 2.2)

- A range that holds only a weekend, `from=2026-11-28&to=2026-11-29`, returned one row dated `2026-11-27`, which is **before** `from`. The import must accept dates outside the requested range, or ignore them, and must not count them as new.
- A range before 2024-10-01 returned 200 with `[]`.
- An unknown currency returned 422 with `{"status":422,"message":"invalid currency: XYZ"}`. `quote` instead of `quotes` returned 422 with `"unknown parameter: quote"`.

**Conclusion:** the feed matches NBE. Step 2.2 can continue with Frankfurter as planned.

## Individual banks

Not used in version 1. The information below comes from search results on 2026-12-01. The banks' pages and terms have not been reviewed directly.

- **Commercial Bank of Ethiopia:** the search results showed "All right reserved" and a "Terms and Tariff" link. They did not show reuse terms for its rates or an official rate API.
- **Dashen Bank and Bank of Abyssinia:** the search results showed cash and transaction buying and selling rates on their sites. No reuse terms were found.
- **Other websites that collect bank rates:** their terms do not prove that the banks allow reuse.
- Before adding a bank, check its terms and get permission where needed.
