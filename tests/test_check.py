"""Tests for schema-fact-checker. No network. Run: python -m unittest discover -s tests -v"""
import csv
import datetime
import json
import subprocess
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import schema_check as sc  # noqa: E402

TODAY = datetime.date(2026, 12, 1)
BASE = "https://www.example.com"
URL = BASE + "/p/"


def run(*args):
    return subprocess.run([sys.executable] + [str(a) for a in args], capture_output=True, text=True, cwd=str(ROOT))


def read_csv(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def page_html(body="", ld=None, title="Test page", h1=None, extra_head=""):
    blocks = ""
    for b in (ld if isinstance(ld, list) else ([ld] if ld else [])):
        blocks += '<script type="application/ld+json">%s</script>' % (b if isinstance(b, str) else json.dumps(b))
    h1 = "<h1>%s</h1>" % h1 if h1 else ""
    return ('<!doctype html><html><head><title>%s</title><link rel="canonical" href="%s">%s%s</head><body>%s%s</body></html>'
            % (title, URL, extra_head, blocks, h1, body))


def check(body="", ld=None, title="Test page", h1=None, today=TODAY, url=URL):
    pg = sc.parse_page(page_html(body, ld, title, h1), url)
    return sc.check_page(pg, today)


def ids(issues):
    return sorted(i["check_id"] for i in issues)


def product(price="49.00", cur="USD", avail="InStock", extra=None, name="Widget"):
    offer = {"@type": "Offer", "price": price, "priceCurrency": cur, "availability": "https://schema.org/" + avail}
    d = {"@context": "https://schema.org", "@type": "Product", "name": name, "image": "https://www.example.com/a.jpg",
         "description": "A widget.", "offers": offer}
    if extra:
        d.update(extra)
    return d


class Normalising(unittest.TestCase):
    def test_us_prices(self):
        p = sc.find_prices("Now $1,299.00 only")
        self.assertEqual(p[0]["amounts"], {Decimal("1299.00")})
        self.assertIn("USD", p[0]["codes"])

    def test_eu_prices(self):
        self.assertEqual(sc.find_prices("Preis: 1.299,00 €")[0]["amounts"], {Decimal("1299.00")})
        self.assertEqual(sc.find_prices("nur 49,99 €")[0]["amounts"], {Decimal("49.99")})

    def test_code_prefix_and_plain_number(self):
        self.assertEqual(sc.find_prices("USD 1,299.00")[0]["amounts"], {Decimal("1299.00")})
        self.assertEqual(sc.find_prices("Total 1299 EUR")[0]["codes"], {"EUR"})
        self.assertEqual(sc.find_prices("no price here, only 1299 apples"), [])

    def test_ambiguous_thousands(self):
        self.assertEqual(sc.amount_candidates("1,299"), {Decimal("1299"), Decimal("1.299")})

    def test_currency_symbols(self):
        self.assertEqual(sc.find_prices("£12.50")[0]["codes"], {"GBP"})
        self.assertIn("PKR", sc.find_prices("Rs. 1,500")[0]["codes"])
        self.assertEqual(sc.find_prices("₹499")[0]["codes"], {"INR"})
        self.assertIn("JPY", sc.find_prices("¥500")[0]["codes"])
        self.assertIn("CAD", sc.find_prices("$10")[0]["codes"])

    def test_schema_number(self):
        for v in ("1299", 1299, "1299.00", "1,299.00"):
            self.assertEqual(sc.parse_schema_number(v), Decimal("1299"))
        self.assertEqual(sc.parse_schema_number("49,99"), Decimal("49.99"))
        self.assertIsNone(sc.parse_schema_number("free"))

    def test_ratings_and_counts(self):
        self.assertEqual(sc.find_ratings("4.7 out of 5")[0][0], Decimal("4.7"))
        self.assertEqual(sc.find_ratings("Rated 4,7 by buyers")[0][0], Decimal("4.7"))
        self.assertEqual(sc.find_ratings("4.6/5")[0][0], Decimal("4.6"))
        self.assertEqual(sc.find_ratings("★ 4.5")[0][0], Decimal("4.5"))
        self.assertEqual(sc.find_ratings("fits 4.8 mm tubes"), [])
        self.assertEqual(sc.find_counts("based on 1,284 reviews")[0][0], 1284)
        self.assertEqual(sc.find_counts("Reviews: 64")[0][0], 64)

    def test_dates(self):
        d = datetime.date(2026, 3, 5)
        for text in ("March 5, 2026", "5 March 2026", "Mar 5, 2026", "2026-03-05", "5th March 2026", "Mar. 5th, 2026"):
            self.assertIn(d, sc.find_dates(text), text)
        both = sc.find_dates("05/03/2026")
        self.assertEqual(both, {datetime.date(2026, 3, 5), datetime.date(2026, 5, 3)})
        self.assertEqual(sc.find_dates("13/03/2026"), {datetime.date(2026, 3, 13)})
        self.assertEqual(sc.parse_schema_date("2026-03-05T10:00:00+00:00"), d)

    def test_norm_and_match_levels(self):
        self.assertEqual(sc.norm("  Café ’Quoted’ &amp; “More” "), "café 'quoted' & \"more\"")
        txt = sc.norm("Our wheel building service takes about a week")
        toks = set(sc.tokens(txt))
        self.assertEqual(sc.match_level("wheel building service", txt, toks)[0], "exact")
        self.assertEqual(sc.match_level("service wheel building", txt, toks)[0], "close")
        self.assertEqual(sc.match_level("wheel building service pricing guide", txt, toks)[0], "partial")
        self.assertEqual(sc.match_level("tyres brakes saddles", txt, toks)[0], "missing")


class Parsing(unittest.TestCase):
    def parse(self, body):
        return sc.parse_page(page_html(body), URL)

    def test_hidden_variants(self):
        pg = self.parse('<p>shown</p><div hidden>h1</div><div aria-hidden="true">h2</div>'
                        '<div style="color:red; display: none">h3</div><span style="visibility:hidden">h4</span>')
        self.assertIn("shown", pg.vis)
        for k in ("h1", "h2", "h3", "h4"):
            self.assertIn(k, pg.hid)
            self.assertNotIn(k, pg.vis)

    def test_nested_hidden(self):
        pg = self.parse("<div hidden><div><p>deep</p><span>deeper</span></div></div><p>after</p>")
        self.assertIn("deeper", pg.hid)
        self.assertIn("after", pg.vis)
        self.assertNotIn("deep", pg.vis)

    def test_void_elements_inside_hidden(self):
        pg = self.parse('<div hidden>one<br>two<img src="x.png"><input type="text">three</div><p>visible</p>')
        self.assertIn("three", pg.hid)
        self.assertEqual(pg.vis, "visible")

    def test_unclosed_tags_do_not_leak_hidden(self):
        pg = self.parse("<div><div hidden><p>secret<p>more secret</div><p>visible again</div>")
        self.assertIn("visible again", pg.vis)
        self.assertNotIn("secret", pg.vis)

    def test_ignored_tags(self):
        pg = self.parse("<script>var x=1</script><style>p{}</style><noscript>nojs</noscript>"
                        "<template>tpl</template><svg><text>icon</text></svg><p>real</p>")
        self.assertEqual(pg.vis, "real")

    def test_page_facts(self):
        pg = sc.parse_page('<html><head><title>T</title><link rel="canonical" href="/x/"><meta name="description" content="D">'
                           '<meta property="og:url" content="https://a.example/x/"></head><body><h1>Main <b>title</b></h1>'
                           '<h1>Second</h1><time datetime="2026-01-02">x</time><div hidden><time datetime="2026-02-03">y</time></div></body></html>', URL)
        self.assertEqual((pg.title, pg.h1, pg.canonical, pg.meta_description), ("T", "Main title", "/x/", "D"))
        self.assertEqual(pg.times, {datetime.date(2026, 1, 2)})

    def test_ld_json_type_variants(self):
        html = ('<script type="Application/LD+JSON; charset=utf-8">{"@type":"Thing"}</script>'
                '<script type="application/json">{"@type":"No"}</script>')
        pg = sc.parse_page("<html><body>%s</body></html>" % html, URL)
        self.assertEqual(pg.blocks, 1)
        self.assertEqual(pg.nodes[0].types, ["Thing"])

    def test_graph_and_type_list(self):
        data = {"@context": "https://schema.org", "@graph": [
            {"@type": ["Product", "ProductModel"], "name": "A", "offers": {"@type": "Offer", "price": "1"}},
            {"@type": "Organization", "name": "O"}]}
        nodes = sc.flatten(data)
        self.assertEqual([n.primary for n in nodes], ["Product", "Offer", "Organization"])
        self.assertEqual(nodes[0].types, ["Product", "ProductModel"])
        self.assertTrue(nodes[1].parent is nodes[0])
        self.assertEqual(nodes[1].chain(), "offers")

    def test_id_reference_resolution(self):
        data = {"@graph": [{"@type": "Product", "name": "A", "offers": {"@id": "#o"}},
                           {"@type": "Offer", "@id": "#o", "price": "5", "priceCurrency": "USD"}]}
        nodes = sc.flatten(data)
        self.assertEqual(nodes[0].kid_list("offers")[0].get("price"), "5")

    def test_top_level_list_and_implied_types(self):
        nodes = sc.flatten([{"@type": "Product", "name": "A", "offers": {"price": "5"}}, {"@type": "Thing"}])
        self.assertEqual(nodes[1].types, ["Offer"])
        self.assertEqual(len(nodes), 3)

    def test_schema_url_types(self):
        nodes = sc.flatten({"@type": "https://schema.org/Product", "name": "A"})
        self.assertEqual(nodes[0].types, ["Product"])


class PageChecks(unittest.TestCase):
    def test_json_invalid_trailing_comma(self):
        out = check(ld=['{"@type": "Thing", "name": "A",}'])
        self.assertEqual(ids(out), ["json_invalid"])
        self.assertIn("trailing comma", out[0]["message"])

    def test_json_invalid_other(self):
        out = check(ld=['{"@type": "Thing" "name": "A"}'])
        self.assertEqual(ids(out), ["json_invalid"])
        self.assertNotIn("trailing comma", out[0]["message"])

    def test_no_structured_data(self):
        self.assertEqual(ids(check(body="<p>hi</p>")), ["no_structured_data"])

    def test_price_ok_formats(self):
        for shown in ("$49.00", "USD 49", "49,00 USD", "Price: $49"):
            self.assertEqual(ids(check(body="<p>%s</p>" % shown, ld=product(), h1="Widget")), [], shown)

    def test_price_mismatch_reports_page_price(self):
        out = check(body="<p>$39.00</p>", ld=product(), h1="Widget")
        self.assertEqual(ids(out), ["price_mismatch"])
        self.assertEqual(out[0]["page_value_found"], "$39.00")
        self.assertIn("49.00", out[0]["message"])

    def test_price_only_hidden(self):
        out = check(body="<p>Buy it</p><div hidden>$49.00</div>", ld=product(), h1="Widget")
        self.assertEqual(ids(out), ["value_only_in_hidden_content"])

    def test_price_not_shown_at_all(self):
        self.assertEqual(ids(check(body="<p>Ask us</p>", ld=product(), h1="Widget")), ["price_mismatch"])

    def test_eu_price_matches(self):
        out = check(body="<p>1.299,00 €</p>", ld=product(price="1299.00", cur="EUR"), h1="Widget")
        self.assertEqual(ids(out), [])

    def test_currency_mismatch(self):
        out = check(body="<p>£49.00</p>", ld=product(), h1="Widget")
        self.assertEqual(ids(out), ["currency_mismatch"])
        out = check(body="<p>$49.00</p>", ld=product(cur="CAD"), h1="Widget")
        self.assertEqual(ids(out), [])

    def test_availability_both_ways(self):
        out = check(body="<p>$49.00 Sold out</p>", ld=product(), h1="Widget")
        self.assertEqual(ids(out), ["availability_mismatch"])
        out = check(body="<p>$49.00</p><button>Add to cart</button>", ld=product(avail="OutOfStock"), h1="Widget")
        self.assertEqual(ids(out), ["availability_mismatch"])
        out = check(body="<p>$49.00 Out of stock</p>", ld=product(avail="OutOfStock"), h1="Widget")
        self.assertEqual(ids(out), [])
        out = check(body="<p>$49.00 Not in stock</p>", ld=product(avail="OutOfStock"), h1="Widget")
        self.assertEqual(ids(out), [])

    def agg(self, rv="4.5", count="10", **extra):
        r = {"@type": "AggregateRating", "ratingValue": rv, "reviewCount": count}
        r.update(extra)
        return product(extra={"aggregateRating": r})

    def test_rating_ok(self):
        out = check(body="<p>$49.00</p><p>4.5 out of 5 (10 reviews)</p>", ld=self.agg(), h1="Widget")
        self.assertEqual(ids(out), [])

    def test_rating_and_count_mismatch(self):
        out = check(body="<p>$49.00</p><p>4.1 out of 5 (8 reviews)</p>", ld=self.agg(), h1="Widget")
        self.assertEqual(ids(out), ["rating_mismatch", "review_count_mismatch"])

    def test_rating_only_hidden(self):
        out = check(body="<p>$49.00</p><p>10 reviews</p><div hidden>4.5 out of 5</div>", ld=self.agg(), h1="Widget")
        self.assertEqual(ids(out), ["value_only_in_hidden_content"])

    def test_rating_out_of_range(self):
        out = check(body="<p>$49.00</p><p>7 out of 5 10 reviews</p>", ld=self.agg(rv="7"), h1="Widget")
        self.assertIn("rating_out_of_range", ids(out))
        out = check(body="<p>$49.00</p><p>7 out of 10, 10 reviews</p>", ld=self.agg(rv="7", bestRating="10"), h1="Widget")
        self.assertEqual(ids(out), [])
        out = check(body="<p>$49.00</p><p>4.5 out of 5, 10 reviews</p>", ld=self.agg(worstRating="4.8"), h1="Widget")
        self.assertIn("rating_out_of_range", ids(out))

    def faq(self, q="Do you sell tyres?", a="We sell tyres and tubes."):
        return {"@context": "https://schema.org", "@type": "FAQPage", "mainEntity": [
            {"@type": "Question", "name": q, "acceptedAnswer": {"@type": "Answer", "text": a}}]}

    def test_faq_ok_and_html_answer(self):
        out = check(body="<p>Do you sell tyres?</p><p>We sell tyres and tubes.</p>", ld=self.faq(a="<p>We sell <b>tyres</b> and tubes.</p>"))
        self.assertEqual(ids(out), [])

    def test_faq_missing_and_differs(self):
        out = check(body="<p>Unrelated words only.</p>", ld=self.faq())
        self.assertEqual(ids(out), ["faq_answer_not_visible", "faq_question_not_visible"])
        out = check(body="<p>Do you sell tyres?</p><p>We stock tubes and tyres in shops.</p>", ld=self.faq())
        self.assertEqual(ids(out), ["faq_answer_differs"])

    def test_self_serving_review(self):
        org = {"@context": "https://schema.org", "@type": "LocalBusiness", "name": "Shop",
               "aggregateRating": {"@type": "AggregateRating", "ratingValue": "4.5", "reviewCount": "10"}}
        out = check(body="<p>4.5 out of 5 10 reviews</p>", ld=org)
        self.assertEqual(ids(out), ["self_serving_review"])
        self.assertEqual(out[0]["severity"], "warning")

    def article(self, **kw):
        d = {"@context": "https://schema.org", "@type": "Article", "headline": "Fixing a flat tyre",
             "image": "https://www.example.com/i.jpg", "datePublished": "2026-03-05",
             "author": {"@type": "Person", "name": "Ana Smith"}}
        d.update(kw)
        return d

    def test_article_clean(self):
        out = check(body="<p>By Ana Smith, March 5, 2026</p>", ld=self.article(), h1="Fixing a flat tyre")
        self.assertEqual(ids(out), [])

    def test_dates(self):
        out = check(body="<p>By Ana Smith</p>", ld=self.article(), h1="Fixing a flat tyre")
        self.assertEqual(ids(out), ["date_not_visible"])
        out = check(body="<p>By Ana Smith 05/03/2026</p>", ld=self.article(), h1="Fixing a flat tyre")
        self.assertEqual(ids(out), [])
        out = check(body="<p>By Ana Smith</p><time datetime='2026-03-05'>x</time>", ld=self.article(), h1="Fixing a flat tyre")
        self.assertEqual(ids(out), [])
        out = check(body="<p>By Ana Smith</p><div hidden>March 5, 2026</div>", ld=self.article(), h1="Fixing a flat tyre")
        self.assertEqual(ids(out), ["value_only_in_hidden_content"])
        out = check(body="<p>By Ana Smith March 5, 2026</p>", ld=self.article(dateModified="2026-03-01"), h1="Fixing a flat tyre")
        self.assertEqual(ids(out), ["date_order"])
        out = check(body="<p>By Ana Smith Jan 5, 2027</p>", ld=self.article(datePublished="2027-01-05"), h1="Fixing a flat tyre")
        self.assertEqual(ids(out), ["date_in_future"])

    def test_headline(self):
        body = "<p>By Ana Smith, March 5, 2026</p>"
        out = check(body=body, ld=self.article(headline="Fixing a flat tyre on the road side"), h1="Fixing a flat tyre")
        self.assertEqual(ids(out), ["headline_mismatch"])
        self.assertEqual(out[0]["severity"], "warning")
        out = check(body=body, ld=self.article(headline="Winter drivetrain guide"), h1="Fixing a flat tyre")
        self.assertEqual(out[0]["severity"], "error")
        out = check(body=body, ld=self.article(), h1="Intro", title="Fixing a flat tyre | Shop")
        self.assertEqual(ids(out), [])

    def test_author(self):
        out = check(body="<p>March 5, 2026</p>", ld=self.article(), h1="Fixing a flat tyre")
        self.assertEqual(ids(out), ["author_not_visible"])
        out = check(body="<p>March 5, 2026</p>", ld=self.article(author="Ana Smith"), h1="Fixing a flat tyre")
        self.assertEqual(ids(out), ["author_not_visible"])

    def test_product_name(self):
        out = check(body="<p>$49.00</p>", ld=product(name="Deluxe Thing"), h1="Widget")
        self.assertEqual(ids(out), ["name_mismatch"])
        self.assertEqual(out[0]["severity"], "warning")

    def org(self, tel="+1 555 010 4400", **kw):
        d = {"@context": "https://schema.org", "@type": "LocalBusiness", "name": "Shop", "telephone": tel,
             "address": {"@type": "PostalAddress", "streetAddress": "4 Foundry Row", "postalCode": "FH1 2AB"}}
        d.update(kw)
        return d

    def test_phone_and_address(self):
        ok = "<p>Call 555-010-4400. 4 Foundry Row, Fairhaven, FH1 2AB</p>"
        self.assertEqual(ids(check(body="<p>Call +1 (555) 010-4400. 4 Foundry Row, FH1 2AB</p>", ld=self.org())), [])
        self.assertEqual(ids(check(body=ok, ld=self.org())), [])
        out = check(body="<p>4 Foundry Row, FH1 2AB</p>", ld=self.org())
        self.assertEqual(ids(out), ["phone_not_visible"])
        out = check(body="<p>Call +1 555 010 4400 at 4 Foundry Row</p>", ld=self.org())
        self.assertEqual(ids(out), ["address_not_visible"])

    def test_breadcrumbs(self):
        bc = {"@context": "https://schema.org", "@type": "BreadcrumbList", "itemListElement": [
            {"@type": "ListItem", "position": 1, "name": "Home", "item": BASE + "/"},
            {"@type": "ListItem", "position": 2, "name": "Parts", "item": "https://other.example.org/parts/"}]}
        out = check(body="<nav>Home</nav>", ld=bc)
        self.assertEqual(ids(out), ["breadcrumb_name_not_visible", "breadcrumb_offsite"])
        self.assertEqual([i["severity"] for i in sorted(out, key=lambda i: i["check_id"])], ["warning", "error"])

    def test_howto(self):
        ht = {"@context": "https://schema.org", "@type": "HowTo", "name": "Fix it",
              "step": [{"@type": "HowToStep", "text": "Remove the wheel from the frame."},
                       {"@type": "HowToStep", "text": "Patch the inner tube with glue."}]}
        out = check(body="<p>First, remove the wheel from the frame.</p>", ld=ht)
        self.assertEqual(ids(out), ["howto_step_not_visible"])

    def test_required_properties(self):
        out = check(body="<p>x</p>", ld={"@type": "Product", "image": "https://a.example/i.jpg", "description": "d"})
        self.assertEqual(ids(out), ["missing_required", "missing_required"])
        out = check(body="<p>$5</p>", ld=product(price="5.00", cur=None), h1="Widget")
        self.assertEqual(ids(out), ["missing_required"])
        self.assertEqual(out[0]["property"], "offers.priceCurrency")
        r = {"@type": "Review", "reviewBody": "Fine"}
        self.assertEqual(ids(check(ld=r)), ["missing_required", "missing_required"])
        ev = {"@type": "Event", "name": "Ride"}
        self.assertEqual(ids(check(body="<p>Ride</p>", ld=ev)), ["missing_required", "missing_required"])
        ar = {"@type": "AggregateRating", "ratingValue": "4"}
        self.assertIn("missing_required", ids(check(body="<p>4 out of 5</p>", ld=ar)))

    def test_recommended(self):
        out = check(body="<p>Ana Smith March 5, 2026</p>", ld={"@type": "BlogPosting", "headline": "Intro post",
                    "datePublished": "2026-03-05", "author": "Ana Smith"}, h1="Intro post")
        self.assertEqual(ids(out), ["missing_recommended"])
        self.assertEqual(out[0]["severity"], "info")

    def test_url_checks(self):
        out = check(body="<p>$49.00</p>", ld=product(extra={"url": BASE + "/other/"}), h1="Widget")
        self.assertEqual(ids(out), ["url_mismatch"])
        out = check(body="<p>$49.00</p>", ld=product(extra={"url": URL}), h1="Widget")
        self.assertEqual(ids(out), [])
        out = check(body="<p>$49.00</p>", ld=product(extra={"image": "/img/a.jpg"}), h1="Widget")
        self.assertEqual(ids(out), ["relative_url"])

    def test_price_valid_until(self):
        p = product()
        p["offers"]["priceValidUntil"] = "2026-06-30"
        self.assertEqual(ids(check(body="<p>$49.00</p>", ld=p, h1="Widget")), ["priceValidUntil_past"])


class SiteChecks(unittest.TestCase):
    def pages(self, *specs):
        out = []
        for i in range(len(specs)):
            out.append(sc.parse_page(page_html(ld=specs[i]), "%s/p%d/" % (BASE, i)))
        return out

    def test_org_inconsistent(self):
        a = {"@type": "Organization", "name": "Shop", "telephone": "+1 555 010 4400", "sameAs": ["https://a.example/s"]}
        b = dict(a, telephone="+1 555 010 4411")
        c = dict(a, name="Shop Ltd")
        site = sc.site_checks(self.pages(a, a, b, c))
        self.assertEqual(sorted(i["property"] for i in site), ["name", "telephone"])
        tel = [i for i in site if i["property"] == "telephone"][0]
        self.assertIn("(3 pages)", tel["message"])
        self.assertEqual(tel["check_id"], "org_inconsistent")

    def test_org_consistent_and_formatting_ignored(self):
        a = {"@type": "Organization", "name": "Shop", "telephone": "+1 555 010 4400"}
        b = dict(a, telephone="+1-555-010-4400", name="SHOP")
        self.assertEqual(sc.site_checks(self.pages(a, b)), [])

    def test_nested_publisher_is_not_compared(self):
        a = {"@type": "Organization", "name": "Shop"}
        art = {"@type": "Article", "publisher": {"@type": "Organization", "name": "Other"}}
        self.assertEqual(sc.site_checks(self.pages(a, art)), [])

    def test_faq_duplicated(self):
        faq = {"@type": "FAQPage", "mainEntity": [{"@type": "Question", "name": "Why?", "acceptedAnswer": {"@type": "Answer", "text": "Because."}}]}
        self.assertEqual(sc.site_checks(self.pages(faq, faq, faq)), [])
        site = sc.site_checks(self.pages(faq, faq, faq, faq))
        self.assertEqual([i["check_id"] for i in site], ["faq_duplicated"])
        self.assertEqual(site[0]["severity"], "info")
        self.assertEqual(sc.site_checks(self.pages(faq, faq, faq), faq_dup_max=2)[0]["check_id"], "faq_duplicated")


class SampleRun(unittest.TestCase):
    EXPECTED = {
        "/": [], "/about/": [], "/contact/": [],
        "/products/carbon-bottle-cage/": [],
        "/products/aero-saddle/": ["price_mismatch"],
        "/products/trail-pedals/": ["availability_mismatch", "priceValidUntil_past"],
        "/products/road-tyre-28c/": ["rating_mismatch", "review_count_mismatch"],
        "/products/hub-dynamo-light/": ["value_only_in_hidden_content"],
        "/products/steel-chain-tool/": ["breadcrumb_offsite", "missing_required"],
        "/faq/": ["faq_answer_differs", "faq_answer_not_visible", "faq_question_not_visible"],
        "/blog/how-to-true-a-wheel/": [],
        "/blog/winter-chain-care/": ["date_order", "headline_mismatch", "relative_url"],
        "/blog/spring-ride-prep/": ["author_not_visible", "date_in_future", "missing_recommended"],
        "/blog/gear-ratio-basics/": ["json_invalid"],
        "/shipping/": ["no_structured_data"],
    }

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        t = Path(cls.tmp.name)
        r = run(ROOT / "examples" / "make_sample.py", t)
        assert r.returncode == 0, r.stderr
        cls.site = t / "site"
        cls.out = t / "out"
        r = run(ROOT / "schema_check.py", "--folder", cls.site, "--base", BASE, "--out", cls.out, "--today", "2026-12-01")
        cls.result = r
        cls.issues = read_csv(cls.out / "issues.csv")
        cls.pages = read_csv(cls.out / "pages.csv")
        cls.summary = json.loads((cls.out / "summary.json").read_text(encoding="utf-8"))

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_cli_ok(self):
        self.assertEqual(self.result.returncode, 0, self.result.stderr)
        for f in ("report.html", "issues.csv", "pages.csv", "summary.json"):
            self.assertTrue((self.out / f).exists(), f)

    def test_exact_check_ids_per_page(self):
        got = {}
        for r in self.issues:
            if r["url"] != "(site)":
                got.setdefault(r["url"].replace(BASE, ""), []).append(r["check_id"])
        for path, want in self.EXPECTED.items():
            self.assertEqual(sorted(got.get(path, [])), want, path)
        self.assertEqual(sorted(set(got) - set(self.EXPECTED)), [])

    def test_site_level(self):
        site = [r for r in self.issues if r["url"] == "(site)"]
        self.assertEqual([(r["check_id"], r["property"]) for r in site], [("org_inconsistent", "telephone")])

    def test_pages_csv(self):
        self.assertEqual(len(self.pages), 15)
        status = {r["url"].replace(BASE, ""): r["status"] for r in self.pages}
        self.assertEqual(status["/shipping/"], "no_schema")
        self.assertEqual(status["/"], "ok")
        self.assertEqual(status["/products/aero-saddle/"], "error")
        self.assertEqual(self.pages[0]["types"], "Organization;WebSite")

    def test_summary(self):
        s = self.summary
        self.assertEqual(s["pages"], 15)
        self.assertEqual(s["issues"], {"error": 14, "warning": 4, "info": 2})
        self.assertEqual(s["score"], 40.0)
        self.assertEqual(s["pages_with_errors"], 9)
        self.assertTrue(s["sample_data"] is False)  # the temp folder path has no "examples" part
        self.assertEqual(s["today"], "2026-12-01")

    def test_csv_headers(self):
        head = (self.out / "issues.csv").read_text(encoding="utf-8").splitlines()[0]
        self.assertEqual(head, "url,type,property,schema_value,page_value_found,severity,check_id,message,fix")
        head = (self.out / "pages.csv").read_text(encoding="utf-8").splitlines()[0]
        self.assertEqual(head, "url,types,blocks,errors,warnings,status")

    def test_no_local_paths_or_em_dashes(self):
        for f in ("report.html", "issues.csv", "pages.csv", "summary.json"):
            text = (self.out / f).read_text(encoding="utf-8")
            self.assertNotIn("/Us" + "ers/", text, f)
            self.assertNotIn(self.tmp.name, text, f)
            self.assertNotIn("\u2014", text, f)

    def test_report_is_offline(self):
        text = (self.out / "report.html").read_text(encoding="utf-8")
        for bad in ("http://cdn", "https://cdn", "fonts.googleapis", "<link ", "src=\"http"):
            self.assertNotIn(bad, text)
        self.assertIn("prefers-color-scheme:dark", text)
        self.assertIn("-apple-system", text)

    def test_committed_sample_matches_generator(self):
        committed = ROOT / "examples" / "site"
        if not committed.is_dir():
            self.skipTest("no committed sample site")
        for f in sorted(self.site.rglob("index.html")):
            other = committed / f.relative_to(self.site)
            self.assertTrue(other.exists(), other)
            self.assertEqual(f.read_text(encoding="utf-8"), other.read_text(encoding="utf-8"))

    def test_deterministic(self):
        out2 = Path(self.tmp.name) / "out2"
        run(ROOT / "schema_check.py", "--folder", self.site, "--base", BASE, "--out", out2, "--today", "2026-12-01")
        for f in ("report.html", "issues.csv", "pages.csv", "summary.json"):
            self.assertEqual((self.out / f).read_text(encoding="utf-8"), (out2 / f).read_text(encoding="utf-8"), f)


class ReportAndCli(unittest.TestCase):
    def test_report_escapes_values(self):
        evil = '<script>alert(1)</script>'
        ld = json.dumps(product(price="49.00", name=evil)).replace("<", "\\u003c")
        pg = sc.parse_page(page_html(body="<p>$49.00</p>", ld=ld, h1="Widget"), BASE + "/x/<img src=x onerror=alert(1)>/")
        pages, pi, site = sc.run_checks([pg], TODAY)
        with tempfile.TemporaryDirectory() as t:
            summary = sc.write_outputs(t, pages, pi, site, "in<b>put", BASE, TODAY, False, [])
            text = (Path(t) / "report.html").read_text(encoding="utf-8")
        self.assertNotIn(evil, text)
        self.assertNotIn("<img src=x", text)
        self.assertNotIn("<b>put", text)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", text)
        self.assertEqual(text.count("<script>"), 2)  # the two scripts this report ships itself
        self.assertEqual(summary["pages"], 1)

    def test_sample_badge_only_for_examples_folder(self):
        self.assertTrue(sc.is_sample("examples/site"))
        self.assertTrue(sc.is_sample("./Examples\\site"))
        self.assertFalse(sc.is_sample("saved-pages"))
        self.assertFalse(sc.is_sample("my-examples-copy/site"))

    def test_input_label_hides_absolute_paths(self):
        self.assertEqual(sc.input_label("examples/site"), "examples/site")
        self.assertEqual(sc.input_label("/some/where/pages"), "pages")

    def test_cli_errors(self):
        self.assertEqual(run(ROOT / "schema_check.py").returncode, 2)
        self.assertEqual(run(ROOT / "schema_check.py", "--folder", "nope").returncode, 2)
        with tempfile.TemporaryDirectory() as t:
            r = run(ROOT / "schema_check.py", "--folder", t, "--base", BASE, "--out", Path(t) / "o")
            self.assertEqual(r.returncode, 2)

    def test_cli_on_committed_sample_with_relative_paths(self):
        with tempfile.TemporaryDirectory() as t:
            r = run(ROOT / "schema_check.py", "--folder", "examples/site", "--base", BASE, "--out", Path(t) / "o",
                    "--today", "2026-12-01", "--fail-on", "error")
            self.assertEqual(r.returncode, 1, r.stderr)
            text = (Path(t) / "o" / "report.html").read_text(encoding="utf-8")
            self.assertIn("SAMPLE DATA", text)
            self.assertEqual(json.loads((Path(t) / "o" / "summary.json").read_text())["input"], "examples/site")

    def test_url_for_file(self):
        self.assertEqual(sc.url_for_file(Path("index.html"), BASE + "/"), BASE + "/")
        self.assertEqual(sc.url_for_file(Path("a/b/index.html"), BASE), BASE + "/a/b/")
        self.assertEqual(sc.url_for_file(Path("a/page.html"), BASE), BASE + "/a/page.html")

    def test_folder_url_from_canonical_then_og_then_base(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            (root / "a").mkdir()
            (root / "a" / "index.html").write_text('<html><head><link rel="canonical" href="https://www.example.com/canon/"></head></html>')
            (root / "b.html").write_text('<html><head><meta property="og:url" content="https://www.example.com/og/"></head></html>')
            (root / "c.html").write_text("<html><body>x</body></html>")
            urls = sorted(p.url for p in sc.load_folder(root, BASE, log=lambda *_: None))
        self.assertEqual(urls, [BASE + "/c.html", BASE + "/canon/", BASE + "/og/"])


class FakeFetcher:
    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def get(self, url):
        self.calls.append(url)
        r = self.responses.get(url)
        if r is None:
            return {"url": url, "status": 404, "ctype": "", "text": None, "error": "HTTP 404"}
        status, ctype, text = r
        return {"url": url, "status": status, "ctype": ctype, "text": text, "error": ""}


class LiveFetching(unittest.TestCase):
    def test_sitemap_index_and_urlset(self):
        index = '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><sitemap><loc>%s/s1.xml</loc></sitemap><sitemap><loc>%s/s2.xml</loc></sitemap></sitemapindex>' % (BASE, BASE)
        s1 = '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>%s/a/</loc></url></urlset>' % BASE
        s2 = '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>%s/b/</loc></url><url><loc>%s/c/</loc></url></urlset>' % (BASE, BASE)
        f = FakeFetcher({BASE + "/sitemap.xml": (200, "application/xml", index), BASE + "/s1.xml": (200, "application/xml", s1),
                         BASE + "/s2.xml": (200, "application/xml", s2)})
        self.assertEqual(sc.read_sitemap(BASE + "/sitemap.xml", f), [BASE + "/a/", BASE + "/b/", BASE + "/c/"])

    def test_sitemap_with_entities_is_refused(self):
        bad = '<!DOCTYPE x [<!ENTITY a "b">]><urlset><url><loc>%s/a/</loc></url></urlset>' % BASE
        f = FakeFetcher({BASE + "/sitemap.xml": (200, "application/xml", bad)})
        self.assertEqual(sc.read_sitemap(BASE + "/sitemap.xml", f, log=lambda *_: None), [])

    def test_robots_non_html_other_host_and_max_pages(self):
        html_ok = "<html><body><p>hi</p></body></html>"
        f = FakeFetcher({
            BASE + "/robots.txt": (200, "text/plain", "User-agent: *\nDisallow: /private/\n"),
            BASE + "/a/": (200, "text/html; charset=utf-8", html_ok),
            BASE + "/private/x/": (200, "text/html", html_ok),
            BASE + "/file.pdf": (200, "application/pdf", "%PDF"),
            BASE + "/b/": (200, "text/html", html_ok),
            BASE + "/c/": (200, "text/html", html_ok),
        })
        urls = [BASE + "/a/", BASE + "/private/x/", BASE + "/file.pdf", "https://other.example.org/z/", BASE + "/b/", BASE + "/c/"]
        pages, skipped = sc.load_live(urls, f, max_pages=2, log=lambda *_: None)
        self.assertEqual([p.url for p in pages], [BASE + "/a/", BASE + "/b/"])
        reasons = {s["url"]: s["reason"] for s in skipped}
        self.assertEqual(reasons[BASE + "/private/x/"], "blocked by robots.txt")
        self.assertIn("not HTML", reasons[BASE + "/file.pdf"])
        self.assertEqual(reasons["https://other.example.org/z/"], "other host")
        self.assertEqual(reasons[BASE + "/c/"], "over --max-pages")
        self.assertNotIn(BASE + "/private/x/", f.calls)

    def test_fetcher_delay_user_agent_and_non_html(self):
        sleeps, seen = [], []

        class Resp:
            status = 200

            def __init__(self, ctype, body):
                self.headers = mock.Mock()
                self.headers.get = lambda k, d=None: ctype
                self.headers.get_content_charset = lambda: "utf-8"
                self._b = body

            def geturl(self):
                return "https://www.example.com/x"

            def read(self, n=-1):
                return self._b

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_open(req, timeout=None):
            seen.append(req.get_header("User-agent"))
            return Resp("application/pdf" if "pdf" in req.full_url else "text/html", b"<html></html>")

        now = [100.0]
        f = sc.Fetcher(delay=1.0, sleep=lambda s: sleeps.append(s), clock=lambda: now[0])
        with mock.patch.object(sc.urllib.request, "urlopen", fake_open):
            a = f.get("https://www.example.com/a")
            b = f.get("https://www.example.com/b.pdf")
        self.assertEqual(a["text"], "<html></html>")
        self.assertIsNone(b["text"])
        self.assertEqual(seen, ["schema-fact-checker", "schema-fact-checker"])
        self.assertEqual(len(sleeps), 1)
        self.assertAlmostEqual(sleeps[0], 1.0)


if __name__ == "__main__":
    unittest.main()
