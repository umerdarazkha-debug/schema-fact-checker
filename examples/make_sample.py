#!/usr/bin/env python3
"""Writes the made-up "Spokeline" sample site: 15 small HTML pages with JSON-LD.

    python examples/make_sample.py            # writes examples/site/
    python examples/make_sample.py SOME_DIR   # writes SOME_DIR/site/

Everything here is invented. The shop, the people and the prices do not exist.
Run the checker with --today 2026-12-01 to reproduce the committed sample report.

Planted cases (tests/test_check.py asserts these exact check_ids per page):

  /                                    none (Organization + WebSite in one @graph)
  /about/                              none on the page; its phone differs from the home page,
                                       so the site level reports org_inconsistent
  /contact/                            none (BicycleStore with a visible address)
  /products/carbon-bottle-cage/        none (clean product)
  /products/aero-saddle/               price_mismatch (schema 89.00, page $79.00)
  /products/trail-pedals/              availability_mismatch (InStock, page says Sold out),
                                       priceValidUntil_past
  /products/road-tyre-28c/             rating_mismatch (4.8 vs 4.6), review_count_mismatch (212 vs 198)
  /products/hub-dynamo-light/          value_only_in_hidden_content (rating only in a hidden div)
  /products/steel-chain-tool/          missing_required (no priceCurrency), breadcrumb_offsite
  /faq/                                faq_answer_differs, faq_question_not_visible, faq_answer_not_visible
  /blog/how-to-true-a-wheel/           none (clean article)
  /blog/winter-chain-care/             headline_mismatch, date_order, relative_url
  /blog/spring-ride-prep/              date_in_future, author_not_visible, missing_recommended
  /blog/gear-ratio-basics/             json_invalid (trailing comma)
  /shipping/                           no_structured_data
"""
import html
import json
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
BASE = "https://www.example.com"
PHONE = "+1 555 010 4400"
LOGO = BASE + "/img/spokeline-logo.png"
SAME_AS = ["https://social.example.com/spokeline", "https://video.example.com/spokeline"]

NAV = [("/", "Home"), ("/products/", "Shop"), ("/blog/", "Journal"), ("/faq/", "FAQ"),
       ("/about/", "About"), ("/contact/", "Contact")]

CSS = ("body{font-family:system-ui,sans-serif;margin:0;color:#222}header,footer,main{max-width:760px;margin:0 auto;padding:16px}"
       "nav a{margin-right:14px}footer{border-top:1px solid #ddd;color:#555;font-size:14px}"
       ".crumbs ol{list-style:none;padding:0;display:flex;gap:8px;font-size:14px}.price{font-size:26px;font-weight:700}")


def ld(data):
    return '<script type="application/ld+json">\n%s\n</script>' % json.dumps(data, indent=2)


def crumbs(items):
    """items: list of (name, url or None). Returns (visible html, JSON-LD dict)."""
    lis, elems = [], []
    for pos in range(len(items)):
        name, url = items[pos]
        lis.append('<li><a href="%s">%s</a></li>' % (html.escape(url), html.escape(name)) if url else "<li>%s</li>" % html.escape(name))
        e = {"@type": "ListItem", "position": pos + 1, "name": name}
        if url:
            e["item"] = url
        elems.append(e)
    vis = '<nav class="crumbs" aria-label="Breadcrumb"><ol>%s</ol></nav>' % "".join(lis)
    return vis, {"@context": "https://schema.org", "@type": "BreadcrumbList", "itemListElement": elems}


def page(path, h1, body, blocks=(), desc="", raw_blocks=()):
    canon = BASE + path
    nav = "".join('<a href="%s">%s</a>' % (u, n) for u, n in NAV)
    scripts = "\n".join(ld(b) for b in blocks) + "\n".join(raw_blocks)
    return """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>%(title)s | Spokeline</title>
<meta name="description" content="%(desc)s">
<link rel="canonical" href="%(canon)s">
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>%(css)s</style>
%(scripts)s
</head>
<body>
<header><strong>Spokeline</strong><nav>%(nav)s</nav></header>
<main>
%(body)s
</main>
<footer>Spokeline, 4 Foundry Row, Fairhaven, FH1 2AB. Call us on %(phone)s. Made-up shop, sample data.</footer>
</body>
</html>
""" % {"title": html.escape(h1), "desc": html.escape(desc or h1), "canon": canon, "css": CSS,
       "scripts": scripts, "nav": nav, "body": body, "phone": PHONE}


def product_page(slug, name, blurb, price_text, schema, extra_html="", status_html='<p>In stock</p><button>Add to cart</button>',
                 crumb_items=None, crumb_name=None):
    path = "/products/%s/" % slug
    items = crumb_items or [("Home", BASE + "/"), ("Shop", BASE + "/products/"), (name, None)]
    vis, crumb_ld = crumbs(items)
    body = ('%s\n<h1>%s</h1>\n<p>%s</p>\n<p class="price">%s</p>\n%s\n%s\n'
            % (vis, html.escape(name), html.escape(blurb), price_text, extra_html, status_html))
    return path, page(path, name, body, [schema, crumb_ld], desc=blurb)


def offer(price, currency="USD", avail="InStock", until="2027-06-30", slug=""):
    o = {"@type": "Offer", "price": price, "availability": "https://schema.org/" + avail,
         "url": BASE + "/products/%s/" % slug}
    if currency:
        o["priceCurrency"] = currency
    if until:
        o["priceValidUntil"] = until
    return o


def product_ld(name, slug, desc, offers, rating=None):
    d = {"@context": "https://schema.org", "@type": "Product", "name": name,
         "image": BASE + "/img/%s.jpg" % slug, "description": desc, "sku": "SL-" + slug[:6].upper(),
         "offers": offers}
    if rating:
        d["aggregateRating"] = {"@type": "AggregateRating", "ratingValue": rating[0], "reviewCount": rating[1]}
    return d


def post(slug, title, author, date_text, paras, extra_top=""):
    body = '<h1>%s</h1>\n%s\n%s\n' % (html.escape(title), extra_top, "\n".join("<p>%s</p>" % html.escape(p) for p in paras))
    return body


def build():
    pages = {}

    # home: Organization + WebSite in one @graph
    home_ld = {"@context": "https://schema.org", "@graph": [
        {"@type": "Organization", "@id": BASE + "/#org", "name": "Spokeline", "url": BASE + "/", "logo": LOGO,
         "telephone": PHONE, "sameAs": SAME_AS},
        {"@type": "WebSite", "@id": BASE + "/#site", "name": "Spokeline", "url": BASE + "/",
         "publisher": {"@id": BASE + "/#org"}}]}
    pages["/"] = page("/", "Spokeline bicycle parts", (
        "<h1>Spokeline bicycle parts</h1>\n<p>We sell components for road, gravel and city bikes, and our workshop "
        "builds wheels to order. Read the journal for care guides, or browse the shop.</p>\n"
        "<p>Questions about a part? Call the shop on %s.</p>" % PHONE), [home_ld],
        desc="Bicycle parts and wheel building from a made-up shop.")

    about_ld = {"@context": "https://schema.org", "@type": "Organization", "name": "Spokeline", "url": BASE + "/about/",
                "logo": LOGO, "telephone": "+1 555 010 4411", "sameAs": SAME_AS}
    pages["/about/"] = page("/about/", "About Spokeline", (
        "<h1>About Spokeline</h1>\n<p>Spokeline started in a garage and now runs a small shop and workshop. "
        "We stock parts we have ridden ourselves.</p>\n<p>The workshop line is +1 555 010 4411.</p>"), [about_ld])

    contact_ld = {"@context": "https://schema.org", "@type": "BicycleStore", "name": "Spokeline Workshop",
                  "url": BASE + "/contact/", "image": BASE + "/img/shopfront.jpg", "telephone": PHONE,
                  "address": {"@type": "PostalAddress", "streetAddress": "4 Foundry Row", "addressLocality": "Fairhaven",
                              "postalCode": "FH1 2AB", "addressCountry": "GB"}}
    pages["/contact/"] = page("/contact/", "Contact Spokeline", (
        "<h1>Contact Spokeline</h1>\n<p>Visit the workshop at 4 Foundry Row, Fairhaven, FH1 2AB.</p>\n"
        "<p>Phone: %s</p>\n<p>Open Tuesday to Saturday.</p>" % PHONE), [contact_ld])

    # products
    def add(t):
        pages[t[0]] = t[1]
    desc1 = "A light carbon bottle cage that fits standard bottles."
    add(product_page("carbon-bottle-cage", "Carbon Bottle Cage", desc1, "$24.00",
                     product_ld("Carbon Bottle Cage", "carbon-bottle-cage", desc1, offer("24.00", slug="carbon-bottle-cage"), ("4.7", "86")),
                     extra_html="<p>4.7 out of 5 (86 reviews)</p>"))
    desc2 = "A narrow saddle with a cut-out for long rides."
    add(product_page("aero-saddle", "Aero Road Saddle", desc2, "$79.00",
                     product_ld("Aero Road Saddle", "aero-saddle", desc2, offer("89.00", slug="aero-saddle"))))
    desc3 = "Wide flat pedals with replaceable pins."
    add(product_page("trail-pedals", "Trail Flat Pedals", desc3, "$59.00",
                     product_ld("Trail Flat Pedals", "trail-pedals", desc3,
                                offer("59.00", until="2026-06-30", slug="trail-pedals")),
                     status_html="<p>Sold out</p><button>Notify me</button>"))
    desc4 = "A fast road tyre with a puncture belt."
    add(product_page("road-tyre-28c", "Road Tyre 28c", desc4, "$42.00",
                     product_ld("Road Tyre 28c", "road-tyre-28c", desc4, offer("42.00", slug="road-tyre-28c"), ("4.8", "212")),
                     extra_html="<p>4.6 out of 5 based on 198 reviews</p>"))
    desc5 = "A hub dynamo with a front and rear light set."
    add(product_page("hub-dynamo-light", "Hub Dynamo Light Set", desc5, "$65.00",
                     product_ld("Hub Dynamo Light Set", "hub-dynamo-light", desc5, offer("65.00", slug="hub-dynamo-light"), ("4.9", "64")),
                     extra_html='<p>64 reviews</p>\n<div hidden><p>4.9 out of 5</p></div>'))
    desc6 = "A steel chain tool for 9, 10 and 11 speed chains."
    add(product_page("steel-chain-tool", "Steel Chain Tool", desc6, "$18.00",
                     product_ld("Steel Chain Tool", "steel-chain-tool", desc6, offer("18.00", currency=None, slug="steel-chain-tool")),
                     crumb_items=[("Home", BASE + "/"), ("Shop", "https://bikeparts.example.org/shop/"), ("Steel Chain Tool", None)]))

    # faq
    faq = [
        ("How long does shipping take?", "Orders ship within two working days and arrive in three to five working days.",
         "Orders ship within two working days and arrive in three to five working days."),
        ("Can I return a part I have fitted?", "Unused parts can be returned within 30 days in their original packaging.",
         "Unused parts can be returned within 30 days in their original packaging."),
        ("Do you build wheels?", "Yes, we build wheels to order. A standard build takes about a week.",
         "Yes, we build wheels to order. Allow around seven days for a standard build."),
    ]
    hidden_q = ("Do you ship to Canada?", "We ship to Canada and the United States.")
    items = []
    for q, a_schema, a_page in faq:
        items.append((q, a_schema, a_page))
    faq_ld = {"@context": "https://schema.org", "@type": "FAQPage", "mainEntity": [
        {"@type": "Question", "name": q, "acceptedAnswer": {"@type": "Answer", "text": a}} for q, a, _ in faq]
        + [{"@type": "Question", "name": hidden_q[0], "acceptedAnswer": {"@type": "Answer", "text": hidden_q[1]}}]}
    faq_body = "<h1>Frequently asked questions</h1>\n" + "\n".join(
        "<details open><summary>%s</summary><p>%s</p></details>" % (html.escape(q), html.escape(a)) for q, _, a in faq)
    pages["/faq/"] = page("/faq/", "Frequently asked questions", faq_body, [faq_ld])

    # journal
    org = {"@type": "Organization", "name": "Spokeline", "logo": {"@type": "ImageObject", "url": LOGO}}

    def article(slug, headline, author, pub, mod, image):
        d = {"@context": "https://schema.org", "@type": "BlogPosting", "headline": headline,
             "datePublished": pub, "dateModified": mod, "author": {"@type": "Person", "name": author}, "publisher": org}
        if image:
            d["image"] = image
        return d
    pages["/blog/how-to-true-a-wheel/"] = page("/blog/how-to-true-a-wheel/", "How to true a wheel", post(
        "", "How to true a wheel", "", "", [
            "A wheel that wobbles from side to side is out of true. You can fix a small wobble at home with a spoke key and some patience.",
            "Spin the wheel in the frame and watch the gap at the brake pads. Tighten the spokes on the side the rim leans away from, a quarter turn at a time.",
            "Stop when the gap stays even all the way round. Check the spoke tension by plucking pairs of spokes and listening for an even note."],
        extra_top='<p>By Priya Nair. <time datetime="2026-10-14">October 14, 2026</time></p>'),
        [article("", "How to true a wheel", "Priya Nair", "2026-10-14", "2026-11-02", BASE + "/img/true-a-wheel.jpg")])
    pages["/blog/winter-chain-care/"] = page("/blog/winter-chain-care/", "Winter chain care", post(
        "", "Winter chain care", "", "", [
            "Wet roads and road salt wear a chain quickly. Wipe it down after every ride and add fresh lube once it is dry.",
            "Every few weeks, take the chain off and soak it in degreaser, then rinse and dry it before you lube it again."],
        extra_top="<p>By Marcus Webb. Published November 10, 2026</p>"),
        [article("", "The Ultimate Guide To Winter Drivetrain Maintenance For Cyclists", "Marcus Webb", "2026-11-10", "2026-11-03", "/img/winter-chain.jpg")])
    pages["/blog/spring-ride-prep/"] = page("/blog/spring-ride-prep/", "Spring ride prep", post(
        "", "Spring ride prep", "", "", [
            "Before the first long ride of the year, check your tyres, brake pads and cables. A quick look now saves a walk home later.",
            "Pump the tyres to the pressure printed on the sidewall and squeeze each brake lever to make sure it feels firm."],
        extra_top="<p>Posted December 20, 2026</p>"),
        [{"@context": "https://schema.org", "@type": "BlogPosting", "headline": "Spring ride prep",
          "datePublished": "2026-12-20", "author": {"@type": "Person", "name": "Dana Ortiz"}, "publisher": org}])
    bad = ('<script type="application/ld+json">\n{\n  "@context": "https://schema.org",\n  "@type": "BlogPosting",\n'
           '  "headline": "Gear ratios explained",\n  "author": {"@type": "Person", "name": "Priya Nair",},\n}\n</script>')
    pages["/blog/gear-ratio-basics/"] = page("/blog/gear-ratio-basics/", "Gear ratio basics", post(
        "", "Gear ratio basics", "", "", [
            "A gear ratio compares the teeth on the front chainring with the teeth on the rear sprocket. A bigger ratio is harder to turn and moves you further.",
            "Pick a low ratio for hills and a high ratio for flat roads and descents."],
        extra_top="<p>By Priya Nair</p>"), raw_blocks=[bad])
    pages["/shipping/"] = page("/shipping/", "Shipping and returns", (
        "<h1>Shipping and returns</h1>\n<p>We post parcels from the workshop on weekdays. "
        "Tracked delivery is included on every order.</p>\n<p>Returns are free for unused parts.</p>"))
    return pages


def main():
    dest = Path(sys.argv[1]) if len(sys.argv) > 1 else HERE
    site = dest / "site"
    if site.exists():
        shutil.rmtree(site)
    pages = build()
    for path in sorted(pages):
        f = site / path.strip("/") / "index.html" if path != "/" else site / "index.html"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(pages[path], encoding="utf-8")
    print("Wrote %d pages to %s" % (len(pages), site))


if __name__ == "__main__":
    main()
