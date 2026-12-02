# Schema Fact Checker: check your structured data (JSON-LD schema markup) against what the page actually shows

A free, open-source Python tool that reads the JSON-LD structured data on every page of your site and checks it against the text a visitor can see. Syntax validators such as Google's Rich Results Test and the Schema.org validator tell you whether the markup is well formed. They do not tell you whether the price, rating, review count, FAQ answer, date, author or stock status in the markup is the same as the page. This tool does.

Google's structured data guidelines say markup should describe content that readers can see on the page, and that it should reflect the page honestly. Markup that does not match the page can make a page lose its rich results, and spammy or misleading markup can lead to a structured data manual action. This tool finds those mismatches before Google does. It is a checker for your own pages, not a ruling on what Google will do.

![Sample report: the Issues tab, with what the schema says next to what the page shows](docs/screenshot.png)

> **Made-up data only.** The screenshots and the files in `examples/` come from a made-up bicycle parts shop called Spokeline on `example.com`. This tool has only been run on made-up data, never on a real site. Treat the first real run as a test and read the results with care.

## What you get

- **Facts checked against the page:** price, currency, stock status, rating, review count, FAQ questions and answers, publish and modified dates, headline, author, phone, address, breadcrumbs and how-to steps.
- **Hidden content flagged:** a value that is only in hidden text (`hidden`, `aria-hidden="true"`, `display:none`, `visibility:hidden`) is reported on its own, because visitors cannot see it.
- **Required and recommended properties:** a small table taken from Google's rich result documentation.
- **Site-wide checks:** an Organization whose name, logo, phone or `sameAs` differs between pages, and the same FAQ copied onto many pages.
- **Files:** `report.html` (one offline page: no CDN, no web fonts, light and dark mode, works on a phone), `issues.csv`, `pages.csv` and `summary.json`.

![Sample report: the Overview tab](docs/overview.png)

## Quick start

You need Python 3.9 or newer. There is nothing to install: the tool uses the standard library only.

Download this repo (Code > Download ZIP, or `git clone`), open a terminal in the folder and run the sample end to end:

```bash
python examples/make_sample.py
python schema_check.py --folder examples/site --base https://www.example.com --out examples/sample-report --today 2026-12-01
```

Open `examples/sample-report/report.html` in a browser. The files that `examples/make_sample.py` writes are already in the repo, so you can skip the first command. On some systems the command is `python3`.

Run the tests (no network needed):

```bash
python -m unittest discover -s tests -v
```

The report has four tabs: Overview, Issues, Pages and Site. A link such as `report.html#issues` opens a tab directly.

## Getting your pages

Use one of three inputs.

**Folder of saved HTML:**

```bash
python schema_check.py --folder saved-pages --base https://www.example.com
```

The URL of each file comes from its `<link rel="canonical">`, else `og:url`, else `--base` plus its path. This is the route to use for a JavaScript site: JSON-LD that a script injects into the page is not in the raw HTML, so save the rendered HTML instead. A Screaming Frog export of rendered page source should work with this mode, because the canonical tags give the URLs. **That route is untested.**

**List of URLs:**

```bash
python schema_check.py --urls urls.txt
```

One URL per line. Blank lines and lines starting with `#` are ignored.

**Sitemap:**

```bash
python schema_check.py --sitemap https://www.example.com/sitemap.xml
```

Sitemap index files work, up to three levels deep.

**Crawl politeness (live modes).** The tool stays on one host (the first URL), obeys `robots.txt`, waits 1 second between requests (`--delay`), stops at 500 pages (`--max-pages`), skips files that are not HTML, uses a timeout and sends the plain User-Agent `schema-fact-checker`. The live modes have not been run against a real site. Fetch only sites you own or have permission to check. Pages skipped for any reason are listed in `summary.json`.

## Options

| Option | Default | What it does |
| --- | --- | --- |
| `--folder DIR` with `--base URL` | none | Saved HTML files |
| `--urls FILE` | none | Text file of URLs |
| `--sitemap URL` | none | Sitemap or sitemap index |
| `--out DIR` | `schema-report` | Output folder |
| `--today YYYY-MM-DD` | today | Date used for date checks, so a run can be repeated exactly |
| `--delay` | 1.0 | Seconds between live requests |
| `--max-pages` | 500 | Most pages to fetch live |
| `--faq-dup-max` | 3 | Pages that may share one FAQ before it is flagged |
| `--fail-on error\|warning` | off | Exit with code 1 if issues of that level are found |

Exit codes: 0 ok, 1 issues found with `--fail-on`, 2 bad input.

## Every check

Severity: **error** means a fact does not match or is not visible, or required markup is missing. **warning** means a likely problem. **info** is a note.

| check_id | Severity | What it means | Fix |
| --- | --- | --- | --- |
| `json_invalid` | error | A JSON-LD block is not valid JSON (a trailing comma, a missing quote). Tools may skip the whole block. | Fix the JSON syntax. |
| `price_mismatch` | error | The price, lowPrice or highPrice is not shown on the page, or the page shows a different price. | Make the markup and the page agree. |
| `currency_mismatch` | error | The price is shown, but with a different currency. | Use the currency the page shows. |
| `availability_mismatch` | error | The markup says in stock but the page says sold out or unavailable, or the reverse. | Make both say the same thing. |
| `rating_mismatch` | error | The ratingValue is not shown, or the page shows another rating. | Use the rating visitors see. |
| `review_count_mismatch` | error | reviewCount or ratingCount is not shown, or the page shows another count. | Use the count visitors see. |
| `rating_out_of_range` | error | ratingValue is outside worstRating to bestRating (1 to 5 if not set). | Use a value inside the range, or set bestRating. |
| `faq_question_not_visible` | error or warning | An FAQ question is not on the page (error) or only partly matches (warning). | Show the question or remove it from the markup. |
| `faq_answer_not_visible` | error | An FAQ answer is not on the page. | Show the answer or remove it. |
| `faq_answer_differs` | warning | The answer is on the page but worded differently. | Use the same wording. |
| `value_only_in_hidden_content` | error | The value exists only in hidden content. | Show it to visitors or drop it from the markup. |
| `self_serving_review` | warning | An Organization or LocalBusiness has ratings or reviews about itself on its own site. Google can ignore these, so rich results are unlikely. | Move the review markup to the product or service it is about. |
| `date_in_future` | error | datePublished or dateModified is after `--today`. | Use the real date. |
| `date_order` | error | dateModified is before datePublished. | Fix one of the dates. |
| `date_not_visible` | warning | An Article's datePublished is not shown on the page. | Show the date. |
| `headline_mismatch` | error or warning | The Article headline does not match the h1 or title (error), or only partly matches (warning). | Use the visible heading. |
| `author_not_visible` | error | The author name is not shown on the page. | Add a byline or drop the author. |
| `name_mismatch` | warning | The Product name differs from the h1 or title. | Use the same name. |
| `phone_not_visible` | error | The Organization or LocalBusiness phone is not on the page (digits are compared). | Show the phone number. |
| `address_not_visible` | error | The street address or postal code is not on the page. | Show the address. |
| `breadcrumb_name_not_visible` | warning | A breadcrumb name is not shown. | Show the same trail. |
| `breadcrumb_offsite` | error | A breadcrumb item points to another host. | Use pages on your own site. |
| `howto_step_not_visible` | error | A HowTo step is not on the page. | Show every step. |
| `missing_required` | error | A property in the required table is missing. | Add it. |
| `missing_recommended` | info | A recommended property is missing. | Add it if it applies. |
| `no_structured_data` | info | The page has no JSON-LD. | Add it if the page type can use it. |
| `url_mismatch` | warning | The top-level `url` is not the page's canonical URL. | Use the canonical URL. |
| `relative_url` | warning | An image, logo or url value is not an absolute URL. | Use the full URL. |
| `priceValidUntil_past` | warning | priceValidUntil is before `--today`. | Update or remove it. |
| `org_inconsistent` | warning | Site level: Organization name, logo, telephone or sameAs differs between pages. | Use one value everywhere. |
| `faq_duplicated` | info | Site level: the same FAQ is marked up on more than `--faq-dup-max` pages. | Mark it up once. |

**Required and recommended properties** come from a small table in the code (`REQUIRED` and `RECOMMENDED` in `schema_check.py`). It is a subset of Google's rich result documentation, not a copy of it: Product needs a name and one of offers, review or aggregateRating; Offer needs a price and priceCurrency; AggregateRating needs ratingValue and a count; FAQPage needs questions with answers; BreadcrumbList needs items with a position and name; Review needs an author and reviewRating; Event needs a name, startDate and location. Articles are checked for headline, image, datePublished and author as recommended. Check Google's current documentation for the full and up-to-date lists.

## How matching works

**Visible text.** Everything in the body except `script`, `style`, `noscript`, `template`, `svg` and any element that is `hidden`, `aria-hidden="true"` or styled `display:none` or `visibility:hidden` (including everything inside such an element). Hidden text is kept in a separate bucket, so a value found only there is reported as hidden. The `<title>`, the first `<h1>` and visible `<time datetime>` values are read separately.

**Text.** Both sides are lower-cased, decoded from HTML entities, normalised with Unicode NFKC and have smart quotes turned into plain ones. The tool looks for the whole string first. If that fails it takes the schema words (short and common words ignored) and counts the share found anywhere in the visible text, in any order: 85% or more is a close match and counts as visible, 60% to 85% is partial, below 60% is missing. FAQ answers are matched against the page with the question text removed, so an answer is not matched by its own question.

**Prices.** The schema price is read as a decimal (`49`, `49.00`, `"1,299.00"`). The page is searched for prices that carry a currency symbol or code in many formats (`$1,299`, `1.299,00 €`, `USD 1,299.00`, `Rs. 1,500`) and compared by value. A bare number such as `89` counts only if the page has no price with a currency at all. When the schema price is not shown, the page prices that were found are listed. A `$` sign is accepted for USD, CAD, AUD and other dollar currencies. `£` is GBP, `€` is EUR, `₹` is INR, `Rs` is PKR or INR, `¥` is JPY or CNY.

**Ratings and counts.** A rating is read from patterns such as `4.7 out of 5`, `4,7`, `4.6/5`, `4.5 stars` and `rated 4.8`. A count is read from patterns such as `1,284 reviews`. A number with no such context (like `4.8 mm`) is not taken as a rating.

**Dates.** The schema date is compared with dates on the page in the forms `2026-03-05`, `March 5, 2026`, `5 March 2026`, `Mar 5, 2026` and `05/03/2026` (read both ways, because the order is unclear), and with visible `<time datetime>` values.

**Phone and address.** Phones are compared by digits only, and a missing country code is tolerated. An address matches when the street text and the postal code are both on the page.

**Limits.**

- Only JSON-LD is read. Microdata and RDFa are not.
- Text matching can miss a value that is drawn as an image, or split across elements in an odd way.
- A value that a script writes into the page after load is not in saved or fetched raw HTML.
- Stock status is judged from a short list of phrases in English (`sold out`, `out of stock`, `add to cart` and a few more).
- The check does not know your intent. A product listing page with many products will show some warnings.
- Matching is English-oriented.
- This does not replace Google's Rich Results Test. That test checks syntax and eligibility. This tool checks facts against the page. Use both.

## FAQ

**Is this a schema validator?**
No. A validator checks that markup is well formed and uses the right properties. This tool assumes the markup is well formed and asks a different question: is what the markup says also what the page shows? It reports invalid JSON, but it is not a full schema check.

**Can schema mismatches cause a manual action?**
They can. Google's structured data guidelines say markup should describe content that is visible to readers and should reflect the page, and Google's documentation says spammy or misleading structured data can get a manual action. A manual action removes a page's eligibility for rich results. It is not the same as a ranking change in normal web search. You can see manual actions in the Manual Actions report in Search Console. A single wrong price after a sale is far more likely to be a mistake than spam, but it is worth fixing.

**Why does the tool check FAQ and HowTo markup if Google no longer shows those rich results?**
Since August 2023 Google has shown FAQ rich results only for a small set of well-known government and health sites, so most sites no longer get them. The markup can still be read by other systems, and a mismatch is still a mismatch. If you do not need the markup, removing it is a fair answer. Check Google's current documentation for each type before you rely on it.

**Why does the tool say my value is "only in hidden content"?**
The value is in the HTML, but inside an element that visitors cannot see, such as a `display:none` block. Google's guidelines are about content visitors can see, so this is treated as an error. Tabs and accordions that a visitor can open are usually not hidden in this sense unless they use the `hidden` attribute or `display:none` in the saved HTML.

**Does it work on a JavaScript site?**
Only on the HTML you give it. Save the rendered HTML (the page after scripts have run) into a folder and use `--folder`.

## License

MIT. See `LICENSE`.
