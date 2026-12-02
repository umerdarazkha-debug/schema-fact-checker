#!/usr/bin/env python3
"""Schema fact checker.

Reads the JSON-LD structured data on every page and checks it against what the page
actually shows a visitor: price, currency, stock, rating, review count, FAQ text, dates,
author, headline, phone, address, breadcrumbs and more. Syntax validators only check that
the markup is well formed. This tool checks that the facts in it match the visible page.

    python schema_check.py --folder saved-pages --base https://www.example.com
    python schema_check.py --urls urls.txt
    python schema_check.py --sitemap https://www.example.com/sitemap.xml

Standard library only. Python 3.9+.
"""
import argparse
import csv
import datetime
import gzip
import html
import json
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.request
import urllib.robotparser
import xml.etree.ElementTree as ET
from collections import Counter, OrderedDict, defaultdict
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit

VERSION = "1.0.0"
USER_AGENT = "schema-fact-checker"

VOID = {"br", "img", "meta", "link", "input", "hr", "area", "base", "col", "embed", "source",
        "track", "wbr", "param", "keygen", "command"}
IGNORED = {"script", "style", "noscript", "template", "svg", "head", "title"}
INLINE = {"a", "abbr", "b", "bdi", "bdo", "cite", "code", "data", "dfn", "em", "i", "kbd", "mark",
          "q", "s", "samp", "small", "span", "strong", "sub", "sup", "time", "u", "var", "label"}
AUTOCLOSE = {"p", "li", "dt", "dd", "tr", "td", "th", "option"}
HIDDEN_STYLE_RE = re.compile(r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\b", re.I)

SEVERITIES = ("error", "warning", "info")
SEV_RANK = {"error": 0, "warning": 1, "info": 2}


# ---------------------------------------------------------------- normalisation

_QUOTES = {0x2018: "'", 0x2019: "'", 0x201A: "'", 0x201B: "'", 0x201C: '"', 0x201D: '"',
           0x201E: '"', 0x2013: "-", 0x2014: "-", 0x2212: "-", 0x00A0: " ", 0x202F: " "}
STOP = set("""a an and are as at be but by for from has have if in into is it its of on or our
that the their there these this those to was we were will with you your not no so than then
about after all also any can do does each how i me my more most only other out over such
up us what when where which who why would yes""".split())


def collapse(s):
    """Collapses whitespace but keeps non-breaking spaces (they matter in prices)."""
    return re.sub(r"[ \t\r\n\f\v]+", " ", s).strip()


def norm(s):
    """Lower-case, entity-free, NFKC, plain quotes, single spaces."""
    s = html.unescape(str(s))
    s = unicodedata.normalize("NFKC", s)
    s = s.translate(_QUOTES)
    return re.sub(r"\s+", " ", s).strip().casefold()


def strip_tags(s):
    return re.sub(r"<[^>]*>", " ", str(s))


def tokens(s):
    return re.findall(r"[^\W_]+(?:'[^\W_]+)?", norm(s))


def content_tokens(s):
    return [t for t in tokens(s) if t not in STOP and len(t) > 1]


def token_ratio(value, text_tokens):
    """Share of the value's content tokens that appear in the text token set."""
    want = content_tokens(value)
    if not want:
        return 1.0
    got = sum(1 for t in want if t in text_tokens)
    return got / float(len(want))


def match_level(value, text_norm, text_tokens):
    """Returns (level, ratio). level: exact, close (>=0.85), partial (0.6-0.85), missing."""
    v = norm(strip_tags(value))
    if not v:
        return "exact", 1.0
    if v in text_norm:
        return "exact", 1.0
    r = token_ratio(v, text_tokens)
    if r >= 0.85:
        return "close", r
    if r >= 0.6:
        return "partial", r
    return "missing", r


# ---------------------------------------------------------------- prices

CUR_SYMBOLS = {
    "$": {"USD", "CAD", "AUD", "NZD", "SGD", "HKD", "MXN"}, "us$": {"USD"}, "ca$": {"CAD"},
    "a$": {"AUD"}, "nz$": {"NZD"}, "£": {"GBP"}, "€": {"EUR"}, "₹": {"INR"},
    "rs": {"PKR", "INR", "LKR", "NPR"}, "rs.": {"PKR", "INR", "LKR", "NPR"},
    "¥": {"JPY", "CNY"}, "kr": {"SEK", "NOK", "DKK"}, "chf": {"CHF"},
}
for _c in ("USD", "CAD", "AUD", "NZD", "SGD", "GBP", "EUR", "INR", "PKR", "JPY", "CNY", "CHF",
           "AED", "SEK", "NOK", "DKK", "HKD", "MXN", "BRL", "ZAR"):
    CUR_SYMBOLS[_c.lower()] = {_c}

_CUR_ALT = (r"US\$|CA\$|A\$|NZ\$|\$|£|€|₹|¥|Rs\.?|PKR|USD|CAD|AUD|NZD|SGD|GBP|EUR|INR|JPY|CNY|CHF|"
            r"AED|SEK|NOK|DKK|HKD|MXN|BRL|ZAR")
_NUM = r"\d{1,3}(?:[.,  ]\d{3})+(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?"
PRICE_RE = re.compile(
    r"(?<![A-Za-z])(?P<c1>" + _CUR_ALT + r")\s?(?P<n1>" + _NUM + r")(?![\d])"
    r"|(?<![\d.,])(?P<n2>" + _NUM + r")\s?(?P<c2>" + _CUR_ALT + r")(?![A-Za-z$])", re.I)
BARE_NUM_RE = re.compile(r"(?<![\d.,])(" + _NUM + r")(?![\d])")


def amount_candidates(s):
    """All plausible Decimal readings of a number written in US or European style."""
    s = str(s).strip().replace(" ", "").replace(" ", "").replace(" ", "")
    s = re.sub(r"[^\d.,]", "", s)
    if not s:
        return set()
    out = set()
    try:
        if "." in s and "," in s:
            if s.rfind(".") > s.rfind(","):
                out.add(Decimal(s.replace(",", "")))
            else:
                out.add(Decimal(s.replace(".", "").replace(",", ".")))
        elif "," in s or "." in s:
            sep = "," if "," in s else "."
            parts = s.split(sep)
            if len(parts) > 2:
                out.add(Decimal("".join(parts)))
            else:
                a, b = parts
                if len(b) == 3 and a and not a.startswith("0"):
                    out.add(Decimal(a + b))
                    out.add(Decimal(a + "." + b))
                else:
                    out.add(Decimal((a or "0") + "." + b))
        else:
            out.add(Decimal(s))
    except InvalidOperation:
        return set()
    return out


def parse_schema_number(v):
    """A schema price or rating as one Decimal, or None."""
    if v is None or isinstance(v, bool):
        return None
    s = str(v).strip()
    if re.fullmatch(r"-?\d+(\.\d+)?", s):
        return Decimal(s)
    c = amount_candidates(s)
    return max(c) if c else None


def fmt_dec(d):
    s = format(d, "f")
    return s


def find_prices(text):
    """Currency-marked prices in text: list of dicts(raw, amounts, codes)."""
    out = []
    for m in PRICE_RE.finditer(text):
        cur = m.group("c1") or m.group("c2")
        num = m.group("n1") or m.group("n2")
        codes = CUR_SYMBOLS.get(cur.lower().rstrip("."), None) or CUR_SYMBOLS.get(cur.lower(), set())
        out.append({"raw": collapse(m.group(0)), "amounts": amount_candidates(num), "codes": set(codes)})
    return out


def find_bare_numbers(text):
    out = set()
    for m in BARE_NUM_RE.finditer(text):
        out |= amount_candidates(m.group(1))
    return out


# ---------------------------------------------------------------- ratings and counts

NUM_PAT = r"(\d+(?:[.,]\d+)?)"
RATING_PATTERNS = [
    re.compile(NUM_PAT + r"\s*(?:/|out of|of)\s*\d+(?:[.,]\d+)?\b", re.I),
    re.compile(NUM_PAT + r"\s*(?:stars?\b|★)", re.I),
    re.compile(r"★\s*" + NUM_PAT),
    re.compile(r"\b(?:rated|rating|score|average(?: rating)?)\b[^\d\n]{0,15}" + NUM_PAT, re.I),
]
COUNT_PATTERNS = [
    re.compile(r"(\d[\d.,  ]*)\s*(?:verified\s+)?(?:customer\s+)?(?:reviews?|ratings?|votes?)\b", re.I),
    re.compile(r"\b(?:reviews?|ratings?)\b\s*[:(]\s*(\d[\d.,  ]*)", re.I),
]


def find_ratings(text):
    out = []
    for pat in RATING_PATTERNS:
        for m in pat.finditer(text):
            s = m.group(1).replace(",", ".")
            try:
                out.append((Decimal(s), collapse(m.group(0))))
            except InvalidOperation:
                pass
    return out


def count_value(s):
    d = re.sub(r"[.,  \s]", "", s)
    return int(d) if d.isdigit() else None


def find_counts(text):
    out = []
    for pat in COUNT_PATTERNS:
        for m in pat.finditer(text):
            v = count_value(m.group(1))
            if v is not None:
                out.append((v, collapse(m.group(0))))
    return out


# ---------------------------------------------------------------- dates

MONTHS = {"january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6, "july": 7,
          "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
          "jan": 1, "feb": 2, "mar": 3, "apr": 4, "jun": 6, "jul": 7, "aug": 8, "sep": 9,
          "sept": 9, "oct": 10, "nov": 11, "dec": 12}
_MON = r"(january|february|march|april|may|june|july|august|september|october|november|december|jan|feb|mar|apr|jun|jul|aug|sept|sep|oct|nov|dec)\.?"
DATE_PATTERNS = [
    ("iso", re.compile(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)")),
    ("mdy", re.compile(r"\b" + _MON + r"\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b", re.I)),
    ("dmy", re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?(?:\s+of)?\s+" + _MON + r",?\s+(\d{4})\b", re.I)),
    ("num", re.compile(r"(?<![\d/.\-])(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{4})(?![\d])")),
]


def _mk(y, m, d):
    try:
        return datetime.date(int(y), int(m), int(d))
    except ValueError:
        return None


def find_dates(text):
    """Set of dates written in the text. Ambiguous 05/03/2026 gives both readings."""
    out = set()
    for kind, pat in DATE_PATTERNS:
        for m in pat.finditer(text):
            g = m.groups()
            if kind == "iso":
                d = _mk(g[0], g[1], g[2])
                if d:
                    out.add(d)
            elif kind == "mdy":
                d = _mk(g[2], MONTHS[g[0].lower()], g[1])
                if d:
                    out.add(d)
            elif kind == "dmy":
                d = _mk(g[2], MONTHS[g[1].lower()], g[0])
                if d:
                    out.add(d)
            else:
                for a, b in ((g[0], g[1]), (g[1], g[0])):
                    d = _mk(g[2], b, a)
                    if d:
                        out.add(d)
    return out


def parse_schema_date(v):
    if v is None:
        return None
    m = re.match(r"\s*(\d{4})-(\d{2})-(\d{2})", str(v))
    if not m:
        return None
    return _mk(*m.groups())


def parse_ymd(s):
    return parse_schema_date(s)


# ---------------------------------------------------------------- page parsing

class PageParser(HTMLParser):
    """Collects JSON-LD blocks, visible text, hidden text and a few page facts."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.blocks = []            # (raw json text, line number)
        self.visible = []
        self.hidden = []
        self.title = ""
        self.h1 = ""
        self.canonical = ""
        self.og_url = ""
        self.meta_description = ""
        self.times = []             # datetime values of visible <time> elements
        self._stack = []            # list of [tag, hidden]
        self._hidden_depth = 0
        self._ignored_depth = 0
        self._ld = None             # [start line, chunks]
        self._in_title = False
        self._h1_open = False
        self._h1_done = False
        self._h1_parts = []

    # -- helpers
    def _is_hidden(self, attrs):
        d = dict(attrs)
        if "hidden" in d and (d["hidden"] or "").lower() != "false":
            return True
        if (d.get("aria-hidden") or "").strip().lower() == "true":
            return True
        return bool(HIDDEN_STYLE_RE.search(d.get("style") or ""))

    def _push(self, tag, hidden, ignored):
        self._stack.append([tag, hidden, ignored])
        if hidden:
            self._hidden_depth += 1
        if ignored:
            self._ignored_depth += 1

    def _pop_to(self, tag):
        idx = None
        for i in range(len(self._stack) - 1, -1, -1):
            if self._stack[i][0] == tag:
                idx = i
                break
        if idx is None:
            return
        while len(self._stack) > idx:
            t, hid, ign = self._stack.pop()
            if hid:
                self._hidden_depth -= 1
            if ign:
                self._ignored_depth -= 1
            if t == "h1" and self._h1_open:
                self._close_h1()

    def _close_h1(self):
        self._h1_open = False
        self._h1_done = True
        self.h1 = collapse(" ".join(self._h1_parts))

    def _space(self, tag):
        if tag not in INLINE:
            (self.hidden if self._hidden_depth else self.visible).append(" ")

    # -- parser hooks
    def handle_starttag(self, tag, attrs):
        d = dict(attrs)
        if tag == "meta":
            name = (d.get("name") or "").lower()
            prop = (d.get("property") or "").lower()
            if name == "description" and not self.meta_description:
                self.meta_description = collapse(d.get("content") or "")
            if prop == "og:url" and not self.og_url:
                self.og_url = (d.get("content") or "").strip()
        elif tag == "link":
            rel = (d.get("rel") or "").lower().split()
            if "canonical" in rel and not self.canonical:
                self.canonical = (d.get("href") or "").strip()
        if tag == "body":
            self._pop_to("head")
        if tag in VOID:
            if tag in ("br", "hr"):
                self._space(tag)
            return
        if tag in AUTOCLOSE and self._stack and self._stack[-1][0] == tag:
            self._pop_to(tag)
        if tag == "script":
            typ = (d.get("type") or "").split(";")[0].strip().lower()
            if typ == "application/ld+json":
                self._ld = [self.getpos()[0], []]
        if tag == "title":
            self._in_title = True
        hidden = self._is_hidden(attrs)
        ignored = tag in IGNORED
        self._push(tag, hidden, ignored)
        if tag == "h1" and not self._h1_done and not self._hidden_depth and not self._ignored_depth:
            self._h1_open = True
            self._h1_parts = []
        if tag == "time" and not self._hidden_depth and not self._ignored_depth and d.get("datetime"):
            self.times.append(d["datetime"].strip())
        self._space(tag)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self._pop_to(tag)

    def handle_endtag(self, tag):
        if tag in VOID:
            return
        if tag == "script" and self._ld is not None:
            self.blocks.append(("".join(self._ld[1]), self._ld[0]))
            self._ld = None
        if tag == "title":
            self._in_title = False
        self._pop_to(tag)
        self._space(tag)

    def handle_data(self, data):
        if self._ld is not None:
            self._ld[1].append(data)
            return
        if self._in_title:
            self.title += data
            return
        if self._ignored_depth:
            return
        if self._hidden_depth:
            self.hidden.append(data)
            return
        self.visible.append(data)
        if self._h1_open:
            self._h1_parts.append(data)

    def close(self):
        super().close()
        self.title = collapse(self.title)
        if self._h1_open:
            self._close_h1()


class Page:
    """One parsed page: facts, normalised text and its JSON-LD nodes."""

    def __init__(self, url, source=""):
        self.url = url
        self.source = source
        self.blocks = 0
        self.errors_json = []
        self.nodes = []
        self.title = self.h1 = self.canonical = self.meta_description = ""
        self.vis_raw = self.hid_raw = ""
        self.vis = self.hid = ""
        self.vis_tokens = set()
        self.hid_tokens = set()
        self.times = set()
        self.hidden_times = set()
        self.title_norm = self.h1_norm = ""


def parse_page(html_text, url, source=""):
    """Parses HTML into a Page with visible/hidden text and flattened JSON-LD nodes."""
    pp = PageParser()
    try:
        pp.feed(html_text)
        pp.close()
    except Exception:  # html.parser is forgiving; never let one odd page stop a run
        pass
    pg = Page(url, source)
    pg.title, pg.h1 = pp.title, pp.h1
    pg.canonical, pg.og_url, pg.meta_description = pp.canonical, pp.og_url, pp.meta_description
    pg.vis_raw = collapse("".join(pp.visible))
    pg.hid_raw = collapse("".join(pp.hidden))
    pg.vis, pg.hid = norm(pg.vis_raw), norm(pg.hid_raw)
    pg.vis_tokens, pg.hid_tokens = set(tokens(pg.vis)), set(tokens(pg.hid))
    pg.title_norm, pg.h1_norm = norm(pg.title), norm(pg.h1)
    for t in pp.times:
        d = parse_schema_date(t)
        if d:
            pg.times.add(d)
    pg.blocks = len(pp.blocks)
    all_nodes = []
    for i in range(len(pp.blocks)):
        raw, line = pp.blocks[i]
        try:
            data = json.loads(raw)
        except ValueError as e:
            msg = getattr(e, "msg", None) or str(e)
            ln = getattr(e, "lineno", None)
            pg.errors_json.append({"message": msg, "line": line + (ln - 1 if ln else 0),
                                   "trailing_comma": bool(re.search(r",\s*[}\]]", raw))})
            continue
        all_nodes.extend(flatten(data, i))
    pg.nodes = all_nodes
    return pg


# ---------------------------------------------------------------- JSON-LD nodes

TYPE_PARENT = {
    "BlogPosting": "Article", "NewsArticle": "Article", "TechArticle": "Article",
    "ScholarlyArticle": "Article", "Report": "Article", "SocialMediaPosting": "Article",
    "LiveBlogPosting": "Article", "AnalysisNewsArticle": "NewsArticle",
    "LocalBusiness": "Organization", "Corporation": "Organization", "NGO": "Organization",
    "OnlineBusiness": "Organization", "OnlineStore": "OnlineBusiness",
    "Store": "LocalBusiness", "BicycleStore": "Store", "HardwareStore": "Store",
    "ClothingStore": "Store", "Restaurant": "LocalBusiness", "FoodEstablishment": "LocalBusiness",
    "ProfessionalService": "LocalBusiness", "AutoRepair": "LocalBusiness",
    "HealthAndBeautyBusiness": "LocalBusiness", "HomeAndConstructionBusiness": "LocalBusiness",
    "ProductModel": "Product", "IndividualProduct": "Product", "Hotel": "LocalBusiness",
    "UnitPriceSpecification": "PriceSpecification", "ImageObject": "MediaObject",
    "HowToSection": "HowToStep",
}
IMPLIED = {
    "offers": "Offer", "aggregateRating": "AggregateRating", "review": "Review",
    "reviewRating": "Rating", "address": "PostalAddress", "publisher": "Organization",
    "acceptedAnswer": "Answer", "suggestedAnswer": "Answer", "step": "HowToStep",
    "location": "Place", "image": "ImageObject", "logo": "ImageObject",
    "priceSpecification": "PriceSpecification",
}
ORG_TYPES = ("Organization",)
ARTICLE = "Article"
URL_FIELDS = ("url", "image", "logo", "thumbnailUrl", "contentUrl")


def clean_type(t):
    t = str(t).strip()
    for pre in ("https://schema.org/", "http://schema.org/", "schema:"):
        if t.startswith(pre):
            t = t[len(pre):]
    return t


def get_types(d):
    t = d.get("@type")
    if isinstance(t, list):
        return [clean_type(x) for x in t if isinstance(x, str)]
    if isinstance(t, str):
        return [clean_type(t)]
    return []


def present(v):
    return v is not None and v != "" and v != [] and v != {}


class Node:
    def __init__(self, d, parent, prop, block):
        self.d = d
        self.parent = parent
        self.prop = prop
        self.block = block
        self.types = get_types(d)
        if not self.types and prop in IMPLIED:
            self.types = [IMPLIED[prop]]
        if not self.types and parent is not None:
            if prop == "mainEntity" and parent.has_type("FAQPage"):
                self.types = ["Question"]
            elif prop == "itemListElement" and parent.has_type("BreadcrumbList"):
                self.types = ["ListItem"]
        self.kids = {}

    def lineage(self, t):
        seen = []
        while t and t not in seen:
            seen.append(t)
            t = TYPE_PARENT.get(t)
        return seen

    def has_type(self, name):
        return any(name in self.lineage(t) for t in self.types)

    @property
    def primary(self):
        return self.types[0] if self.types else "(untyped)"

    def chain(self):
        parts, n = [], self
        while n is not None and n.parent is not None:
            if n.prop:
                parts.append(n.prop)
            n = n.parent
        return ".".join(reversed(parts))

    def label(self, field):
        c = self.chain()
        return (c + "." + field) if c else field

    def get(self, key, default=None):
        return self.d.get(key, default)

    def values(self, key):
        v = self.d.get(key)
        if v is None:
            return []
        return v if isinstance(v, list) else [v]

    def strings(self, key):
        return [str(v) for v in self.values(key) if isinstance(v, (str, int, float)) and not isinstance(v, bool)]

    def kid_list(self, key):
        return self.kids.get(key, [])

    def has(self, key):
        return present(self.d.get(key)) or bool(self.kids.get(key))


def flatten(data, block=0):
    """Flattens JSON-LD (list, @graph, nested objects) into Node objects.
    A reference such as {"@id": "..."} is resolved to the object with that @id on the same page."""
    if isinstance(data, dict) and "@graph" in data:
        g = data["@graph"]
        items = g if isinstance(g, list) else [g]
    elif isinstance(data, list):
        items = data
    else:
        items = [data]
    nodes, by_id, pending = [], {}, []

    def make(d, parent, prop):
        node = Node(d, parent, prop, block)
        nodes.append(node)
        if isinstance(d.get("@id"), str) and len(d) > 1:
            by_id.setdefault(d["@id"], node)
        for k in list(d.keys()):
            if k.startswith("@"):
                continue
            v = d[k]
            for item in (v if isinstance(v, list) else [v]):
                if not isinstance(item, dict):
                    continue
                if set(item.keys()) == {"@id"}:
                    pending.append((node, k, item["@id"]))
                else:
                    node.kids.setdefault(k, []).append(make(item, node, k))
        return node

    for it in items:
        if isinstance(it, dict) and set(it.keys()) != {"@id"}:
            make(it, None, "")
    for node, k, rid in pending:
        target = by_id.get(rid)
        if target is not None and target is not node:
            node.kids.setdefault(k, []).append(target)
    return nodes


# ---------------------------------------------------------------- the checks

AVAIL_IN = {"instock", "limitedavailability", "onlineonly", "instoreonly"}
AVAIL_OUT = {"outofstock", "soldout", "discontinued"}
OUT_PHRASES = ["out of stock", "sold out", "currently unavailable", "temporarily unavailable",
               "no longer available", "not in stock", "unavailable"]
IN_PHRASES = ["in stock", "add to cart", "add to basket", "add to bag", "buy now"]

# A small subset of Google's structured data documentation, kept as a table on purpose.
# Tuples inside a list mean "at least one of these".
REQUIRED = OrderedDict([
    ("Product", [("name",), ("offers", "review", "aggregateRating")]),
    ("Offer", [("price", "priceSpecification"), ("priceCurrency",)]),
    ("AggregateOffer", [("lowPrice",), ("priceCurrency",)]),
    ("AggregateRating", [("ratingValue",), ("ratingCount", "reviewCount")]),
    ("FAQPage", [("mainEntity",)]),
    ("Question", [("name",), ("acceptedAnswer",)]),
    ("Answer", [("text",)]),
    ("BreadcrumbList", [("itemListElement",)]),
    ("ListItem", [("position",), ("name", "item")]),
    ("Review", [("author",), ("reviewRating",)]),
    ("Event", [("name",), ("startDate",), ("location",)]),
])
RECOMMENDED = OrderedDict([
    ("Article", ["headline", "image", "datePublished", "author"]),
    ("Product", ["image", "description"]),
])


def rank(level):
    return {"exact": 3, "close": 2, "partial": 1, "missing": 0}[level]


def host_of(url):
    h = urlsplit(url).netloc.lower().split("@")[-1].split(":")[0]
    return h[4:] if h.startswith("www.") else h


def norm_url(u, base):
    p = urlsplit(urljoin(base, u.strip()))
    path = p.path.rstrip("/") or "/"
    return "%s://%s%s%s" % (p.scheme.lower(), p.netloc.lower(), path, ("?" + p.query) if p.query else "")


def digits(s):
    return re.sub(r"\D", "", str(s))


PHONE_RE = re.compile(r"\+?\d[\d\s().\-]{5,}\d")


class Checker:
    def __init__(self, page, today):
        self.p = page
        self.today = today
        self.issues = []
        self._price_cache = None

    # -- recording
    def add(self, node, prop, schema_value, page_value, sev, cid, msg, fix):
        self.issues.append({
            "url": self.p.url, "type": node.primary if node is not None else "",
            "property": prop, "schema_value": str(schema_value) if schema_value is not None else "",
            "page_value_found": page_value or "", "severity": sev, "check_id": cid,
            "message": msg, "fix": fix})

    def hidden_issue(self, node, prop, value, what):
        self.add(node, prop, value, "only in hidden content", "error", "value_only_in_hidden_content",
                 "The %s %s is only in content that visitors cannot see (hidden, aria-hidden or display:none)."
                 % (what, value),
                 "Show the %s to visitors on the page, or remove it from the structured data." % what)

    # -- text lookups
    def text_state(self, value, exclude=None):
        """visible, hidden, partial or missing for a text value.
        exclude: text to cut out of the page first (an FAQ answer must not be matched by its own question)."""
        vis, vis_tokens = self.p.vis, self.p.vis_tokens
        if exclude and norm(exclude) and norm(exclude) in vis:
            vis = vis.replace(norm(exclude), " ", 1)
            vis_tokens = set(tokens(vis))
        lv, _ = match_level(value, vis, vis_tokens)
        if lv in ("exact", "close"):
            return "visible"
        if self.p.hid:
            lh, _ = match_level(value, self.p.hid, self.p.hid_tokens)
            if lh in ("exact", "close"):
                return "hidden"
        return "partial" if lv == "partial" else "missing"

    # -- run everything
    def run(self):
        p = self.p
        if p.blocks == 0:
            self.add(None, "", "", "", "info", "no_structured_data",
                     "No JSON-LD structured data found on this page.",
                     "Add JSON-LD if this page type can use it, or ignore this if it needs none.")
        for e in p.errors_json:
            loc = " (near line %s of the page)" % e["line"] if e["line"] else ""
            extra = (" It looks like there is a trailing comma, which JSON does not allow, and "
                     "tools that read structured data may skip the whole block.") if e["trailing_comma"] else ""
            self.issues.append({
                "url": p.url, "type": "", "property": "", "schema_value": "", "page_value_found": "",
                "severity": "error", "check_id": "json_invalid",
                "message": "The JSON-LD block is not valid JSON: %s%s.%s" % (e["message"], loc, extra),
                "fix": "Fix the JSON syntax (commas, quotes, brackets) and test the block in a JSON validator."})
        for n in p.nodes:
            self.check_required(n)
            self.check_urls(n)
            if n.has_type("Offer") or n.has_type("AggregateOffer"):
                self.check_offer(n)
            if n.has_type("PriceSpecification"):
                self.check_price_spec(n)
            if n.has_type("AggregateRating"):
                self.check_aggregate_rating(n)
            if n.has_type("Rating"):
                self.check_range(n)
            if n.has_type(ARTICLE):
                self.check_article(n)
            else:
                self.check_dates_basic(n)
            if n.has_type("Product"):
                self.check_product(n)
            if n.has_type("FAQPage"):
                self.check_faq(n)
            if n.has_type("Organization"):
                self.check_org(n)
            if n.has_type("BreadcrumbList"):
                self.check_breadcrumb(n)
            if n.has_type("HowTo"):
                self.check_howto(n)
            if n.parent is None:
                self.check_page_url(n)
        seen, out = set(), []
        for i in self.issues:
            k = (i["check_id"], i["property"], i["schema_value"], i["message"])
            if k not in seen:
                seen.add(k)
                out.append(i)
        return out

    # -- required and recommended properties
    def check_required(self, n):
        done = set()
        for t in n.types:
            for anc in n.lineage(t):
                if anc in REQUIRED and anc not in done:
                    done.add(anc)
                    if anc == "Offer" and "AggregateOffer" in n.types:
                        continue
                    for group in REQUIRED[anc]:
                        if any(n.has(k) for k in group):
                            continue
                        if anc == "Offer" and group == ("priceCurrency",):
                            specs = n.kid_list("priceSpecification")
                            if any(s.has("priceCurrency") for s in specs):
                                continue
                        if anc == "Answer" and (n.parent is None):
                            continue
                        prop = n.label(group[0]) if len(group) == 1 else n.label(" or ".join(group))
                        want = group[0] if len(group) == 1 else " or ".join(group)
                        self.add(n, prop, "", "", "error", "missing_required",
                                 "%s is missing %s, which Google's structured data documentation requires."
                                 % (anc, want), self.required_fix(anc, group))
        for anc, props in RECOMMENDED.items():
            if n.has_type(anc):
                for k in props:
                    if not n.has(k):
                        self.add(n, n.label(k), "", "", "info", "missing_recommended",
                                 "%s has no %s. Google lists it as recommended." % (n.primary, k),
                                 "Add %s if it applies to this page, and make sure it is visible on the page." % k)

    @staticmethod
    def required_fix(anc, group):
        if group == ("priceCurrency",):
            return 'Add priceCurrency with an ISO 4217 code, for example "USD".'
        if group == ("price", "priceSpecification"):
            return "Add the price as a plain number, for example \"49.00\", and make it match the page."
        return "Add %s to the %s markup, with a value that is also visible on the page." % (" or ".join(group), anc)

    def check_urls(self, n):
        for k in URL_FIELDS:
            for v in n.strings(k):
                v = v.strip()
                if not v or v.startswith("#") or re.match(r"^[a-zA-Z][a-zA-Z0-9+.\-]*:", v):
                    continue
                self.add(n, n.label(k), v, "", "warning", "relative_url",
                         "%s is a relative URL. Structured data should use full absolute URLs." % k,
                         "Use the full URL, starting with https://.")

    def check_page_url(self, n):
        skip = {"WebSite", "Person", "BreadcrumbList", "ItemList", "ImageObject", "SearchAction"}
        if n.has_type("Organization") or (set(n.types) & skip):
            return
        v = n.get("url")
        if not isinstance(v, str) or not v.strip():
            return
        page_url = self.p.canonical and urljoin(self.p.url, self.p.canonical) or self.p.url
        if norm_url(v, self.p.url) != norm_url(page_url, self.p.url):
            self.add(n, "url", v, page_url, "warning", "url_mismatch",
                     "The url in the markup is not the page's own URL (%s)." % page_url,
                     "Set url to the page's canonical URL, or remove it if the entity is another page.")

    # -- offers and prices
    def prices(self):
        if self._price_cache is None:
            p = self.p
            self._price_cache = (find_prices(p.vis_raw), find_prices(p.hid_raw),
                                 find_bare_numbers(p.vis_raw), find_bare_numbers(p.hid_raw))
        return self._price_cache

    def check_offer(self, n):
        cur = n.get("priceCurrency")
        if not cur:
            for s in n.kid_list("priceSpecification"):
                if s.get("priceCurrency"):
                    cur = s.get("priceCurrency")
        for field in ("price", "lowPrice", "highPrice"):
            if n.has(field):
                self.check_price(n, field, n.get(field), cur)
        until = n.get("priceValidUntil")
        d = parse_schema_date(until)
        if d and d < self.today:
            self.add(n, n.label("priceValidUntil"), until, "", "warning", "priceValidUntil_past",
                     "priceValidUntil (%s) is before today (%s), so the offer is described as expired."
                     % (until, self.today.isoformat()),
                     "Update priceValidUntil to a future date, or remove it if the price has no end date.")
        av = n.get("availability")
        if isinstance(av, str):
            self.check_availability(n, av)

    def check_price_spec(self, n):
        if not n.has("price"):
            return
        cur = n.get("priceCurrency")
        if not cur and n.parent is not None:
            cur = n.parent.get("priceCurrency")
        if n.parent is not None and (n.parent.has_type("Offer") or n.parent.has_type("AggregateOffer")):
            self.check_price(n, "price", n.get("price"), cur)

    def check_price(self, n, field, value, currency):
        P = parse_schema_number(value)
        if P is None or P == 0:
            return
        vis, hid, bare_v, bare_h = self.prices()
        prop = n.label(field)
        matched = [c for c in vis if P in c["amounts"]]
        if matched:
            if currency:
                want = str(currency).strip().upper()
                marked = [c for c in matched if c["codes"]]
                if marked and not any(want in c["codes"] for c in marked):
                    self.add(n, n.label("priceCurrency"), want, marked[0]["raw"], "error", "currency_mismatch",
                             "The markup says the currency is %s, but the page shows %s." % (want, marked[0]["raw"]),
                             "Use the currency the page shows, or change the page. %s needs the matching ISO code." % marked[0]["raw"])
            return
        if any(P in c["amounts"] for c in hid) or (not vis and P in bare_h):
            self.hidden_issue(n, prop, fmt_dec(P) if not isinstance(value, str) else value, "price")
            return
        if not vis and P in bare_v:
            return
        shown = []
        for c in vis:
            if c["raw"] not in shown:
                shown.append(c["raw"])
        found = ", ".join(shown[:3])
        if found:
            msg = "The markup says the %s is %s, but the page shows %s." % (field, value, found)
        else:
            msg = "The markup says the %s is %s, but no price like that is visible on the page." % (field, value)
        self.add(n, prop, value, found, "error", "price_mismatch", msg,
                 "Make the structured data price the same as the price visitors see, or change the page.")

    def check_availability(self, n, av):
        shown_name = clean_type(av).rstrip("/").split("/")[-1]
        name = shown_name.lower()
        text = self.p.vis
        out_hits = [ph for ph in OUT_PHRASES if ph in text]
        stripped = text
        for ph in OUT_PHRASES:
            stripped = stripped.replace(ph, " ")
        in_hits = [ph for ph in IN_PHRASES if ph in stripped]
        if name in AVAIL_IN and out_hits and not in_hits:
            self.add(n, n.label("availability"), av, out_hits[0], "error", "availability_mismatch",
                     "The markup says the item is available (%s), but the page says \"%s\"." % (shown_name, out_hits[0]),
                     "Set availability to OutOfStock, or fix the page so both say the same thing.")
        elif name in AVAIL_OUT and in_hits and not out_hits:
            self.add(n, n.label("availability"), av, in_hits[0], "error", "availability_mismatch",
                     "The markup says the item is not available (%s), but the page shows \"%s\"." % (shown_name, in_hits[0]),
                     "Set availability to InStock, or fix the page so both say the same thing.")

    # -- ratings
    def check_range(self, n):
        R = parse_schema_number(n.get("ratingValue"))
        if R is None:
            return
        best = parse_schema_number(n.get("bestRating")) or Decimal(5)
        worst = parse_schema_number(n.get("worstRating"))
        worst = Decimal(1) if worst is None else worst
        if R < worst or R > best:
            self.add(n, n.label("ratingValue"), n.get("ratingValue"), "", "error", "rating_out_of_range",
                     "ratingValue %s is outside the range %s to %s." % (n.get("ratingValue"), fmt_dec(worst), fmt_dec(best)),
                     "Use a value inside worstRating and bestRating, and set bestRating if the scale is not 5.")

    def check_aggregate_rating(self, n):
        self.check_range(n)
        p = self.p
        raw = n.get("ratingValue")
        R = parse_schema_number(raw)
        if R is not None:
            vis = find_ratings(p.vis_raw)
            prop = n.label("ratingValue")
            if not any(r == R for r, _ in vis):
                hid = find_ratings(p.hid_raw)
                bare_h = find_bare_numbers(p.hid_raw)
                bare_v = find_bare_numbers(p.vis_raw)
                if any(r == R for r, _ in hid) or (not vis and R in bare_h and R not in bare_v):
                    self.hidden_issue(n, prop, raw, "rating")
                elif not vis and R in bare_v:
                    pass
                else:
                    shown = []
                    for _, s in vis:
                        if s not in shown:
                            shown.append(s)
                    found = ", ".join(shown[:3])
                    msg = ("The markup says the rating is %s, but the page shows %s." % (raw, found)) if found else \
                        ("The markup says the rating is %s, but no rating is visible on the page." % raw)
                    self.add(n, prop, raw, found, "error", "rating_mismatch", msg,
                             "Use the rating visitors can see on the page, or show the rating you mark up.")
        for key in ("reviewCount", "ratingCount"):
            if not n.has(key):
                continue
            raw = n.get(key)
            C = parse_schema_number(raw)
            if C is None:
                continue
            vis = find_counts(p.vis_raw)
            prop = n.label(key)
            if any(Decimal(c) == C for c, _ in vis):
                continue
            hid = find_counts(p.hid_raw)
            bare_v = find_bare_numbers(p.vis_raw)
            bare_h = find_bare_numbers(p.hid_raw)
            if any(Decimal(c) == C for c, _ in hid) or (not vis and C in bare_h and C not in bare_v):
                self.hidden_issue(n, prop, raw, "review count")
            elif not vis and C in bare_v:
                continue
            else:
                shown = []
                for _, s in vis:
                    if s not in shown:
                        shown.append(s)
                found = ", ".join(shown[:3])
                msg = ("The markup says the %s is %s, but the page shows %s." % (key, raw, found)) if found else \
                    ("The markup says the %s is %s, but no review count is visible on the page." % (key, raw))
                self.add(n, prop, raw, found, "error", "review_count_mismatch", msg,
                         "Use the review count visitors can see, or show the count you mark up.")

    # -- dates
    def check_dates_basic(self, n):
        pub = parse_schema_date(n.get("datePublished"))
        mod = parse_schema_date(n.get("dateModified"))
        for key, d in (("datePublished", pub), ("dateModified", mod)):
            if d and d > self.today:
                self.add(n, n.label(key), n.get(key), "", "error", "date_in_future",
                         "%s (%s) is after today (%s)." % (key, n.get(key), self.today.isoformat()),
                         "Use the real date. A date in the future is not a published or modified date yet.")
        if pub and mod and mod < pub:
            self.add(n, n.label("dateModified"), n.get("dateModified"), n.get("datePublished"), "error", "date_order",
                     "dateModified (%s) is before datePublished (%s)." % (n.get("dateModified"), n.get("datePublished")),
                     "dateModified must not be earlier than datePublished. Fix one of the two dates.")

    def check_article(self, n):
        self.check_dates_basic(n)
        p = self.p
        pub = parse_schema_date(n.get("datePublished"))
        if pub:
            if pub not in find_dates(p.vis_raw) | p.times:
                if pub in find_dates(p.hid_raw):
                    self.hidden_issue(n, n.label("datePublished"), n.get("datePublished"), "publish date")
                else:
                    self.add(n, n.label("datePublished"), n.get("datePublished"), "", "warning", "date_not_visible",
                             "datePublished (%s) is not shown on the page." % n.get("datePublished"),
                             "Show the publish date to visitors, in any normal date format.")
        head = n.get("headline")
        if isinstance(head, str) and head.strip():
            cands = []
            if p.h1_norm:
                cands.append(match_level(head, p.h1_norm, set(tokens(p.h1_norm))))
            if p.title_norm:
                cands.append(match_level(head, p.title_norm, set(tokens(p.title_norm))))
            if not cands:
                cands.append(match_level(head, p.vis, p.vis_tokens))
            best = max(cands, key=lambda c: (rank(c[0]), c[1]))
            where = "the h1 or title" if p.h1_norm or p.title_norm else "the page text"
            shown = p.h1 or p.title
            if best[0] == "missing":
                self.add(n, n.label("headline"), head, shown, "error", "headline_mismatch",
                         "The headline in the markup does not match %s (page shows \"%s\")." % (where, shown),
                         "Use the same headline as the visible page heading.")
            elif best[0] == "partial":
                self.add(n, n.label("headline"), head, shown, "warning", "headline_mismatch",
                         "The headline in the markup only partly matches %s (page shows \"%s\")." % (where, shown),
                         "Use the same headline as the visible page heading.")
        for name in self.author_names(n):
            st = self.text_state(name)
            if st == "visible":
                continue
            if st == "hidden":
                self.hidden_issue(n, n.label("author"), name, "author name")
            else:
                self.add(n, n.label("author"), name, "", "error", "author_not_visible",
                         "The author \"%s\" is in the markup but is not shown on the page." % name,
                         "Show the author name on the page (a byline), or remove it from the markup.")

    @staticmethod
    def author_names(n):
        names = list(n.strings("author"))
        for k in n.kid_list("author"):
            nm = k.get("name")
            if isinstance(nm, str) and nm.strip():
                names.append(nm)
        return [x for x in names if x.strip()]

    # -- products, faq, organizations, breadcrumbs, how-to
    def check_product(self, n):
        name = n.get("name")
        if isinstance(name, str) and name.strip():
            p = self.p
            cands = []
            if p.h1_norm:
                cands.append(match_level(name, p.h1_norm, set(tokens(p.h1_norm))))
            if p.title_norm:
                cands.append(match_level(name, p.title_norm, set(tokens(p.title_norm))))
            if cands:
                best = max(cands, key=lambda c: (rank(c[0]), c[1]))
                if best[0] in ("partial", "missing"):
                    shown = p.h1 or p.title
                    self.add(n, n.label("name"), name, shown, "warning", "name_mismatch",
                             "The product name in the markup is different from the page heading (\"%s\")." % shown,
                             "Use the same product name in the markup and in the heading.")

    def faq_questions(self, n):
        out = []
        for q in n.kid_list("mainEntity"):
            if q.has_type("Question"):
                out.append(q)
        return out

    def check_faq(self, n):
        for q in self.faq_questions(n):
            name = q.get("name")
            if not isinstance(name, str) or not name.strip():
                continue
            qs = self.text_state(name)
            if qs == "hidden":
                self.hidden_issue(q, q.label("name"), name, "question")
            elif qs == "partial":
                self.add(q, q.label("name"), name, "", "warning", "faq_question_not_visible",
                         "The question \"%s\" only partly matches text on the page." % name,
                         "Use the question exactly as it is written on the page.")
            elif qs == "missing":
                self.add(q, q.label("name"), name, "", "error", "faq_question_not_visible",
                         "The question \"%s\" is not on the page." % name,
                         "Show the question on the page, or remove it from the FAQ markup.")
            for a in q.kid_list("acceptedAnswer") + q.kid_list("suggestedAnswer"):
                text = a.get("text")
                if not isinstance(text, str) or not text.strip():
                    continue
                st = self.text_state(text, exclude=name)
                prop = a.label("text")
                if st == "hidden":
                    self.hidden_issue(a, prop, text, "answer")
                elif st == "partial":
                    self.add(a, prop, text, "", "warning", "faq_answer_differs",
                             "The answer for \"%s\" is worded differently on the page." % name,
                             "Use the same answer text in the markup as on the page.")
                elif st == "missing":
                    self.add(a, prop, text, "", "error", "faq_answer_not_visible",
                             "The answer for \"%s\" is not on the page." % name,
                             "Show the answer on the page, or remove it from the FAQ markup.")

    def check_org(self, n):
        p = self.p
        if n.parent is None and (n.has("aggregateRating") or n.has("review")):
            key = "aggregateRating" if n.has("aggregateRating") else "review"
            self.add(n, key, "", "", "warning", "self_serving_review",
                     "%s has %s about itself on its own website. Google can ignore these self-serving reviews, "
                     "so rich results are unlikely to show for them." % (n.primary, key),
                     "Remove the review markup from the organization, or put it on the product or service it is about.")
        tel = n.get("telephone")
        if isinstance(tel, str) and tel.strip():
            want = digits(tel)

            def phones(text):
                out = []
                for m in PHONE_RE.finditer(text):
                    for part in re.split(r"\.\s", m.group(0)):
                        out.append(digits(part))
                return out

            def same(d):
                return d == want or (min(len(d), len(want)) >= 7 and (want in d or d in want))
            if not any(same(d) for d in phones(p.vis_raw)):
                if any(same(d) for d in phones(p.hid_raw)):
                    self.hidden_issue(n, n.label("telephone"), tel, "phone number")
                else:
                    self.add(n, n.label("telephone"), tel, "", "error", "phone_not_visible",
                             "The phone number %s is in the markup but not on the page." % tel,
                             "Show the same phone number on the page, or remove it from the markup.")
        self.check_address(n)

    def check_address(self, n):
        addrs = n.kid_list("address")
        raw = n.get("address")
        parts = []
        if addrs:
            for a in addrs:
                if a.get("streetAddress"):
                    parts.append(("street", str(a.get("streetAddress"))))
                if a.get("postalCode"):
                    parts.append(("postal", str(a.get("postalCode"))))
        elif isinstance(raw, str) and raw.strip():
            parts.append(("street", raw))
        if not parts:
            return
        bad, hid = [], []
        for kind, v in parts:
            if kind == "postal":
                nv = re.sub(r"\s+", "", norm(v))
                if nv in re.sub(r"\s+", "", self.p.vis):
                    continue
                (hid if nv in re.sub(r"\s+", "", self.p.hid) else bad).append(v)
            else:
                st = self.text_state(v)
                if st == "visible":
                    continue
                (hid if st == "hidden" else bad).append(v)
        shown = ", ".join(v for _, v in parts)
        if bad:
            self.add(n, n.label("address"), shown, "", "error", "address_not_visible",
                     "The address in the markup (%s) is not fully shown on the page. Missing: %s." % (shown, ", ".join(bad)),
                     "Show the same street address and postal code on the page, or fix the markup.")
        elif hid:
            self.hidden_issue(n, n.label("address"), shown, "address")

    def check_breadcrumb(self, n):
        base = self.p.url
        for li in n.kid_list("itemListElement"):
            item_nodes = li.kid_list("item")
            name = li.get("name")
            if not name and item_nodes:
                name = item_nodes[0].get("name")
            url = li.get("item") if isinstance(li.get("item"), str) else None
            if not url and item_nodes:
                url = item_nodes[0].get("@id") or item_nodes[0].get("url")
            if isinstance(name, str) and name.strip():
                st = self.text_state(name)
                if st != "visible":
                    self.add(li, li.label("name"), name, "", "warning", "breadcrumb_name_not_visible",
                             "The breadcrumb name \"%s\" is not shown on the page." % name,
                             "Show the same breadcrumb trail on the page, or change the markup.")
            if isinstance(url, str) and url.strip():
                full = urljoin(base, url.strip())
                if host_of(full) != host_of(base):
                    self.add(li, li.label("item"), url, "", "error", "breadcrumb_offsite",
                             "The breadcrumb link points to another site (%s)." % host_of(full),
                             "Breadcrumb items should be pages on this site. Use the page's own URL.")

    def check_howto(self, n):
        def steps(node):
            for s in node.kid_list("step") + node.kid_list("itemListElement"):
                if s.kid_list("itemListElement"):
                    for x in steps(s):
                        yield x
                else:
                    yield s
        for s in steps(n):
            text = s.get("text") or s.get("name")
            if isinstance(text, str) and text.strip():
                st = self.text_state(text)
                if st == "hidden":
                    self.hidden_issue(s, s.label("text"), text, "step")
                elif st == "missing":
                    self.add(s, s.label("text"), text, "", "error", "howto_step_not_visible",
                             "A how-to step is in the markup but not on the page: \"%s\"." % text[:80],
                             "Show every step on the page, or remove it from the markup.")


def check_page(page, today):
    return Checker(page, today).run()


# ---------------------------------------------------------------- site level

def site_checks(pages, faq_dup_max=3):
    """Cross-page checks. Returns issue dicts with url '(site)' and a 'variants' or 'pages' list."""
    out = []
    props = OrderedDict([("name", {}), ("logo", {}), ("telephone", {}), ("sameAs", {})])
    for pg in pages:
        for n in pg.nodes:
            if n.parent is not None or "Organization" not in n.types:
                continue
            vals = {}
            if isinstance(n.get("name"), str):
                vals["name"] = (n.get("name"), norm(n.get("name")))
            logo = None
            if isinstance(n.get("logo"), str):
                logo = n.get("logo")
            else:
                for k in n.kid_list("logo"):
                    logo = k.get("url") or k.get("contentUrl") or logo
            if logo:
                vals["logo"] = (logo, logo.strip())
            if isinstance(n.get("telephone"), str) and digits(n.get("telephone")):
                vals["telephone"] = (n.get("telephone"), digits(n.get("telephone")))
            sa = sorted(set(n.strings("sameAs")))
            if sa:
                vals["sameAs"] = (", ".join(sa), tuple(sa))
            for k, (shown, key) in vals.items():
                v = props[k].setdefault(key, {"value": shown, "pages": []})
                if pg.url not in v["pages"]:
                    v["pages"].append(pg.url)
    for k, variants in props.items():
        if len(variants) > 1:
            lst = sorted(variants.values(), key=lambda v: (-len(v["pages"]), v["value"]))
            summary = "; ".join("%s (%d page%s)" % (v["value"], len(v["pages"]), "" if len(v["pages"]) == 1 else "s") for v in lst)
            out.append({
                "url": "(site)", "type": "Organization", "property": k,
                "schema_value": " | ".join(v["value"] for v in lst), "page_value_found": "",
                "severity": "warning", "check_id": "org_inconsistent",
                "message": "The Organization %s is not the same on every page: %s." % (k, summary),
                "fix": "Use one value for the Organization %s on every page, ideally from one shared template." % k,
                "variants": [{"value": v["value"], "pages": sorted(v["pages"])} for v in lst]})
    faq = {}
    for pg in pages:
        for n in pg.nodes:
            if n.has_type("FAQPage"):
                qs = frozenset(norm(q.get("name")) for q in n.kid_list("mainEntity") if isinstance(q.get("name"), str))
                if qs:
                    faq.setdefault(qs, [])
                    if pg.url not in faq[qs]:
                        faq[qs].append(pg.url)
    for qs, urls in sorted(faq.items(), key=lambda kv: sorted(kv[0])):
        if len(urls) > faq_dup_max:
            out.append({
                "url": "(site)", "type": "FAQPage", "property": "mainEntity",
                "schema_value": "%d questions" % len(qs), "page_value_found": "", "severity": "info",
                "check_id": "faq_duplicated",
                "message": "The same set of %d FAQ questions is marked up on %d pages (limit %d)."
                           % (len(qs), len(urls), faq_dup_max),
                "fix": "Mark up an FAQ once, on the page where it belongs, and leave the markup off the other pages.",
                "pages": sorted(urls)})
    return out


# ---------------------------------------------------------------- getting pages

def url_for_file(rel, base):
    parts = list(Path(rel).parts)
    base = base.rstrip("/")
    if parts and parts[-1].lower() in ("index.html", "index.htm"):
        parts = parts[:-1]
        return base + "/" + "/".join(parts) + ("/" if parts else "")
    return base + "/" + "/".join(parts)


def clean_url(url):
    p = urlsplit(url)
    return urlunsplit((p.scheme, p.netloc, p.path or "/", p.query, ""))


def load_folder(folder, base, log=print):
    root = Path(folder)
    if not root.is_dir():
        raise SystemExit("Folder not found: %s" % folder)
    pages, seen = [], set()
    files = sorted(list(root.rglob("*.html")) + list(root.rglob("*.htm")))
    for f in files:
        rel = f.relative_to(root)
        raw = f.read_bytes()
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = raw.decode("latin-1")
        fallback = url_for_file(rel, base)
        pp = PageParser()
        try:
            pp.feed(text)
        except Exception:
            pass
        url = fallback
        for cand in (pp.canonical, pp.og_url):
            if cand:
                url = clean_url(urljoin(fallback, cand))
                break
        if url in seen:
            log("skipped duplicate URL %s (%s)" % (url, rel.as_posix()))
            continue
        seen.add(url)
        pages.append(parse_page(text, url, rel.as_posix()))
    return pages


class Fetcher:
    """Polite fetcher: one request at a time, a pause between requests, plain User-Agent."""

    def __init__(self, delay=1.0, timeout=20, sleep=time.sleep, clock=time.monotonic, max_bytes=8000000):
        self.delay, self.timeout = delay, timeout
        self.sleep, self.clock = sleep, clock
        self.max_bytes = max_bytes
        self._last = None

    def get(self, url):
        """Returns dict(url, status, ctype, text, error). text is None for non-text content."""
        if self._last is not None:
            wait = self.delay - (self.clock() - self._last)
            if wait > 0:
                self.sleep(wait)
        self._last = self.clock()
        req = urllib.request.Request(url, headers={
            "User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml,application/xml,text/plain"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                ctype = r.headers.get("Content-Type", "") or ""
                status = getattr(r, "status", 200)
                final = r.geturl()
                raw = r.read(self.max_bytes + 1)
                charset = r.headers.get_content_charset() or "utf-8"
        except urllib.error.HTTPError as e:
            return {"url": url, "status": e.code, "ctype": "", "text": None, "error": "HTTP %s" % e.code}
        except Exception as e:  # network errors, timeouts, bad URLs
            return {"url": url, "status": 0, "ctype": "", "text": None, "error": str(e)[:120]}
        if raw[:2] == b"\x1f\x8b":
            try:
                raw = gzip.decompress(raw)
            except Exception:
                pass
        low = ctype.lower()
        if not ("html" in low or "xml" in low or low.startswith("text/") or low == ""):
            return {"url": final, "status": status, "ctype": ctype, "text": None, "error": ""}
        return {"url": final, "status": status, "ctype": ctype,
                "text": raw[:self.max_bytes].decode(charset, "replace"), "error": ""}


def load_robots(fetcher, any_url):
    p = urlsplit(any_url)
    robots_url = "%s://%s/robots.txt" % (p.scheme, p.netloc)
    rp = urllib.robotparser.RobotFileParser()
    res = fetcher.get(robots_url)
    if res["status"] == 200 and res["text"] is not None:
        rp.parse(res["text"].splitlines())
    elif res["status"] >= 500:
        rp.disallow_all = True
    else:
        rp.parse([])
    return rp


def read_sitemap(url, fetcher, log=print, depth=0, seen=None):
    """URLs listed in a sitemap or sitemap index (up to 3 levels deep)."""
    seen = seen if seen is not None else set()
    if url in seen or depth > 3 or len(seen) > 50:
        return []
    seen.add(url)
    res = fetcher.get(url)
    if not res["text"]:
        log("could not read sitemap %s (%s)" % (url, res["error"] or res["status"]))
        return []
    text = res["text"]
    if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
        log("skipped sitemap with a DOCTYPE or entity declaration: %s" % url)
        return []
    try:
        root = ET.fromstring(text.encode("utf-8"))
    except ET.ParseError as e:
        log("sitemap is not valid XML: %s (%s)" % (url, e))
        return []
    tag = root.tag.split("}")[-1]
    locs = [(el.text or "").strip() for el in root.iter() if el.tag.split("}")[-1] == "loc"]
    locs = [x for x in locs if x]
    if tag == "sitemapindex":
        out = []
        for loc in locs:
            out.extend(read_sitemap(loc, fetcher, log, depth + 1, seen))
        return out
    return locs


def load_live(urls, fetcher, max_pages=500, log=print):
    """Fetches pages one host at a time, obeying robots.txt. Returns (pages, skipped list)."""
    clean, seen = [], set()
    for u in urls:
        u = clean_url(u.strip())
        if u and u not in seen and u.startswith(("http://", "https://")):
            seen.add(u)
            clean.append(u)
    if not clean:
        return [], []
    host = host_of(clean[0])
    robots = load_robots(fetcher, clean[0])
    pages, skipped = [], []
    for u in clean:
        if len(pages) >= max_pages:
            skipped.append({"url": u, "reason": "over --max-pages"})
            continue
        if host_of(u) != host:
            skipped.append({"url": u, "reason": "other host"})
            continue
        if not robots.can_fetch(USER_AGENT, u):
            skipped.append({"url": u, "reason": "blocked by robots.txt"})
            continue
        res = fetcher.get(u)
        if res["text"] is None or res["status"] != 200:
            skipped.append({"url": u, "reason": res["error"] or ("not HTML (%s)" % res["ctype"] or "no content")})
            continue
        ctype = res["ctype"].lower()
        if ctype and "html" not in ctype:
            skipped.append({"url": u, "reason": "not HTML (%s)" % res["ctype"]})
            continue
        pages.append(parse_page(res["text"], clean_url(res["url"])))
        log("fetched %s" % u)
    return pages, skipped


# ---------------------------------------------------------------- run and outputs

def type_list(pg):
    seen = []
    for n in pg.nodes:
        if n.parent is None:
            for t in n.types:
                if t not in seen:
                    seen.append(t)
    return sorted(seen)


def run_checks(pages, today, faq_dup_max=3):
    pages = sorted(pages, key=lambda p: p.url)
    page_issues = OrderedDict()
    for pg in pages:
        page_issues[pg.url] = check_page(pg, today)
    return pages, page_issues, site_checks(pages, faq_dup_max)


def sort_issues(issues):
    return sorted(issues, key=lambda i: (i["url"] == "(site)", i["url"], SEV_RANK[i["severity"]],
                                         i["check_id"], i["property"], i["schema_value"]))


def page_rows(pages, page_issues):
    rows = []
    for pg in pages:
        iss = page_issues[pg.url]
        e = sum(1 for i in iss if i["severity"] == "error")
        w = sum(1 for i in iss if i["severity"] == "warning")
        inf = sum(1 for i in iss if i["severity"] == "info")
        if pg.blocks == 0:
            status = "no_schema"
        elif e:
            status = "error"
        elif w:
            status = "warning"
        else:
            status = "ok"
        rows.append({"url": pg.url, "types": ";".join(type_list(pg)), "blocks": pg.blocks,
                     "errors": e, "warnings": w, "infos": inf, "status": status})
    return rows


def make_summary(rows, issues, site, label, base, today, sample, skipped):
    allissues = list(issues) + list(site)
    sev = Counter(i["severity"] for i in allissues)
    by_check = Counter(i["check_id"] for i in allissues)
    total = len(rows)
    clean = sum(1 for r in rows if r["errors"] == 0)
    return OrderedDict([
        ("tool", "schema-fact-checker"), ("version", VERSION), ("input", label), ("base", base or ""),
        ("today", today.isoformat()), ("sample_data", bool(sample)),
        ("pages", total), ("pages_with_schema", sum(1 for r in rows if r["blocks"])),
        ("pages_with_errors", total - clean),
        ("pages_with_warnings", sum(1 for r in rows if r["warnings"])),
        ("pages_without_errors", clean),
        ("score", round(100.0 * clean / total, 1) if total else 0.0),
        ("issues", OrderedDict((s, sev.get(s, 0)) for s in SEVERITIES)),
        ("site_issues", len(site)),
        ("by_check", OrderedDict(sorted(by_check.items(), key=lambda kv: (-kv[1], kv[0])))),
        ("skipped", skipped),
    ])


ISSUE_COLS = ["url", "type", "property", "schema_value", "page_value_found", "severity", "check_id", "message", "fix"]
PAGE_COLS = ["url", "types", "blocks", "errors", "warnings", "status"]


def write_outputs(out_dir, pages, page_issues, site, label, base, today, sample, skipped):
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    issues = []
    for url in page_issues:
        issues.extend(page_issues[url])
    issues = sort_issues(issues)
    site_sorted = sort_issues(site)
    rows = page_rows(pages, page_issues)
    summary = make_summary(rows, issues, site_sorted, label, base, today, sample, skipped)
    with open(out / "issues.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=ISSUE_COLS, extrasaction="ignore", lineterminator="\n")
        w.writeheader()
        for i in issues + site_sorted:
            w.writerow(i)
    with open(out / "pages.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=PAGE_COLS, extrasaction="ignore", lineterminator="\n")
        w.writeheader()
        for r in rows:
            w.writerow(r)
    with open(out / "summary.json", "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2, ensure_ascii=False)
        f.write("\n")
    with open(out / "report.html", "w", encoding="utf-8") as f:
        f.write(render_report(summary, rows, issues, site_sorted, pages))
    return summary


# ---------------------------------------------------------------- report

CSS = """
:root{--bg:#f5f6f8;--card:#ffffff;--text:#1b1f24;--muted:#5d6877;--line:#e1e4e9;--accent:#2563eb;
--accent-soft:#e8f0fe;--err:#b42318;--err-bg:#fdecea;--warn:#8a5300;--warn-bg:#fff2d6;--info:#4b5563;
--info-bg:#eceff3;--ok:#1d6b3b;--ok-bg:#e3f4ea;--code:#f0f2f5}
@media (prefers-color-scheme:dark){:root{--bg:#101318;--card:#171b21;--text:#e7eaee;--muted:#9aa4b2;
--line:#2a3039;--accent:#7aa8ff;--accent-soft:#1b2a48;--err:#ff9087;--err-bg:#3a1f1d;--warn:#ffc16b;
--warn-bg:#3a2d12;--info:#b0b9c6;--info-bg:#262c35;--ok:#74d49a;--ok-bg:#16301f;--code:#222831}}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--text);font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
font-feature-settings:"tnum"}
a{color:var(--accent)}
.wrap{max-width:1240px;margin:0 auto;padding:20px 16px 48px}
header h1{font-size:22px;margin:0 0 4px;letter-spacing:-.01em}
header .meta{color:var(--muted);margin:0;font-size:13px;word-break:break-word}
.badge{display:inline-block;background:var(--warn-bg);color:var(--warn);border:1px solid var(--warn);border-radius:6px;
font-size:11px;font-weight:700;letter-spacing:.06em;padding:2px 8px;vertical-align:middle;margin-left:8px}
.tabs{display:flex;gap:4px;margin:18px 0 16px;border-bottom:1px solid var(--line);overflow-x:auto}
.tabs a{padding:9px 14px;text-decoration:none;color:var(--muted);font-weight:600;border-bottom:2px solid transparent;
white-space:nowrap}
.tabs a.on{color:var(--accent);border-bottom-color:var(--accent)}
.js .tab{display:none}.js .tab.on{display:block}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-bottom:18px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px}
.card .n{font-size:34px;font-weight:700;line-height:1.1;letter-spacing:-.02em}
.card .l{color:var(--muted);font-size:12px;text-transform:uppercase;letter-spacing:.05em;margin-top:4px}
.n.err{color:var(--err)}.n.warn{color:var(--warn)}.n.info{color:var(--info)}.n.acc{color:var(--accent)}
.panel{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px;margin-bottom:16px}
.panel h2{font-size:15px;margin:0 0 10px}
.panel p{margin:0 0 8px;color:var(--muted)}
.bar{display:flex;height:14px;border-radius:7px;overflow:hidden;background:var(--line);margin:8px 0}
.bar span{display:block;height:100%}
.legend{display:flex;flex-wrap:wrap;gap:6px 16px;font-size:13px;color:var(--muted)}
.dot{display:inline-block;width:9px;height:9px;border-radius:50%;margin-right:5px}
.c-ok{background:#2e9d5b}.c-warning{background:#d98a00}.c-error{background:#d23b2f}.c-no_schema{background:#8a94a3}
.pill{display:inline-block;border-radius:999px;padding:1px 9px;font-size:12px;font-weight:700}
.pill.error{background:var(--err-bg);color:var(--err)}.pill.warning{background:var(--warn-bg);color:var(--warn)}
.pill.info,.pill.no_schema{background:var(--info-bg);color:var(--info)}.pill.ok{background:var(--ok-bg);color:var(--ok)}
table{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--line);border-radius:10px;overflow:hidden}
th,td{text-align:left;padding:9px 12px;border-bottom:1px solid var(--line);vertical-align:top;font-size:14px}
th{background:var(--code);font-size:12px;text-transform:uppercase;letter-spacing:.04em;color:var(--muted)}
tr:last-child td{border-bottom:0}
td.num,th.num{text-align:right}
.url{overflow-wrap:anywhere;font-weight:600}
.sub{color:var(--muted);font-size:12px;display:block;margin-top:2px}
.say,.show{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12.5px;word-break:break-word;
background:var(--code);border-radius:6px;padding:4px 7px;display:inline-block;max-width:100%}
.show.none{font-family:inherit;font-style:italic;color:var(--muted);background:transparent;padding-left:0}
.fix{color:var(--muted);font-size:13px;display:block;margin-top:4px}
.chip{display:inline-block;background:var(--accent-soft);color:var(--accent);border-radius:5px;font-size:11.5px;
font-weight:600;padding:1px 7px;margin-top:5px;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
.controls{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:12px}
.controls select,.controls input{font:inherit;font-size:14px;padding:7px 10px;border:1px solid var(--line);
border-radius:8px;background:var(--card);color:var(--text);min-width:0}
.controls input{flex:1 1 220px}
.count{color:var(--muted);font-size:13px;margin:0 0 8px}
.topbar{display:grid;grid-template-columns:minmax(220px,330px) 1fr 44px;gap:10px;align-items:center;padding:6px 0;
border-bottom:1px solid var(--line);font-size:14px}
.topbar:last-child{border-bottom:0}
.topbar .track{background:var(--line);height:10px;border-radius:5px;overflow:hidden}
.topbar .fill{display:block;height:100%;background:var(--accent)}
.topbar b{text-align:right}
.mono{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:13px;word-break:break-all}
details{margin:6px 0}summary{cursor:pointer;color:var(--accent)}
ul.plain{margin:6px 0 0;padding-left:18px}
button.lnk{background:none;border:0;color:var(--accent);cursor:pointer;font:inherit;font-size:13px;padding:0}
.empty{color:var(--muted);padding:14px 4px}
footer{color:var(--muted);font-size:12px;margin-top:24px}
@media (max-width:760px){
 table,thead,tbody,tr,td{display:block;width:100%}
 thead{display:none}
 tr{border-bottom:1px solid var(--line);padding:8px 0}
 td{border:0;padding:4px 12px}
 td[data-label]::before{content:attr(data-label);display:block;color:var(--muted);font-size:11px;
 text-transform:uppercase;letter-spacing:.05em}
 td.num{text-align:left}
 .card .n{font-size:28px}
 .topbar{grid-template-columns:1fr 44px}
 .topbar .track{grid-column:1 / span 2;grid-row:2}
}
"""

JS = """
(function(){
var tabs=['overview','issues','pages','site'];
function show(name){
 if(tabs.indexOf(name)<0)name='overview';
 for(var i=0;i<tabs.length;i++){
  var s=document.getElementById('tab-'+tabs[i]);var a=document.querySelector('.tabs a[data-tab="'+tabs[i]+'"]');
  if(s)s.className='tab'+(tabs[i]===name?' on':'');
  if(a)a.className=tabs[i]===name?'on':'';
 }
}
function fromHash(){show((location.hash||'#overview').slice(1));}
document.addEventListener('click',function(e){
 var t=e.target;
 var a=t.closest?t.closest('.tabs a'):null;
 if(a){e.preventDefault();var n=a.getAttribute('data-tab');show(n);
  try{history.replaceState(null,'','#'+n);}catch(x){} window.scrollTo(0,0);return;}
 var b=t.closest?t.closest('button[data-url]'):null;
 if(b){var q=document.getElementById('q');q.value=b.getAttribute('data-url');
  show('issues');try{history.replaceState(null,'','#issues');}catch(x){}filter();window.scrollTo(0,0);}
});
window.addEventListener('hashchange',fromHash);
function filter(){
 var sev=document.getElementById('f-sev').value,chk=document.getElementById('f-check').value,
 typ=document.getElementById('f-type').value,q=document.getElementById('q').value.toLowerCase();
 var rows=document.querySelectorAll('#issue-rows tr'),shown=0;
 for(var i=0;i<rows.length;i++){
  var r=rows[i];
  var ok=(!sev||r.getAttribute('data-sev')===sev)&&(!chk||r.getAttribute('data-check')===chk)&&
   (!typ||r.getAttribute('data-type')===typ)&&(!q||r.getAttribute('data-q').indexOf(q)>=0);
  r.style.display=ok?'':'none';if(ok)shown++;
 }
 document.getElementById('shown').textContent=shown;
}
['f-sev','f-check','f-type'].forEach(function(id){var el=document.getElementById(id);if(el)el.addEventListener('change',filter);});
var q=document.getElementById('q');if(q)q.addEventListener('input',filter);
fromHash();filter();
})();
"""


def esc(s):
    return html.escape(str(s), quote=True)


def short_url(u):
    """Path and query only. The host is already in the header and the full URL is in the CSV."""
    if u.startswith("http://") or u.startswith("https://"):
        p = urlsplit(u)
        return (p.path or "/") + (("?" + p.query) if p.query else "")
    return u


def pill(sev, text=None):
    return '<span class="pill %s">%s</span>' % (esc(sev), esc(text or sev))


def render_report(summary, rows, issues, site, pages):
    h = []
    A = h.append
    A('<!doctype html><html lang="en"><head><meta charset="utf-8">')
    A('<meta name="viewport" content="width=device-width,initial-scale=1">')
    A('<meta name="color-scheme" content="light dark">')
    A("<title>Schema fact checker report</title>")
    A("<script>document.documentElement.className='js'</script>")
    A("<style>" + CSS + "</style></head><body><div class=\"wrap\">")
    A("<header><h1>Schema fact checker report%s</h1>" % (' <span class="badge">SAMPLE DATA</span>' if summary["sample_data"] else ""))
    meta = "Input: %s" % esc(summary["input"])
    if summary["base"]:
        meta += " &middot; Base: %s" % esc(summary["base"])
    meta += " &middot; Date used for date checks: %s &middot; %d pages" % (esc(summary["today"]), summary["pages"])
    A('<p class="meta">%s</p></header>' % meta)
    A('<nav class="tabs"><a href="#tab-overview" data-tab="overview" class="on">Overview</a>'
      '<a href="#tab-issues" data-tab="issues">Issues (%d)</a><a href="#tab-pages" data-tab="pages">Pages (%d)</a>'
      '<a href="#tab-site" data-tab="site">Site (%d)</a></nav>' % (len(issues), len(rows), len(site)))

    # overview
    sev = summary["issues"]
    A('<section id="tab-overview" class="tab on">')
    A('<div class="cards">')
    A('<div class="card"><div class="n acc">%s%%</div><div class="l">Pages with no errors</div></div>' % esc(summary["score"]))
    A('<div class="card"><div class="n">%d</div><div class="l">Pages checked</div></div>' % summary["pages"])
    A('<div class="card"><div class="n err">%d</div><div class="l">Errors</div></div>' % sev["error"])
    A('<div class="card"><div class="n warn">%d</div><div class="l">Warnings</div></div>' % sev["warning"])
    A('<div class="card"><div class="n info">%d</div><div class="l">Info</div></div>' % sev["info"])
    A("</div>")
    counts = Counter(r["status"] for r in rows)
    total = max(1, len(rows))
    A('<div class="panel"><h2>Pages by status</h2><div class="bar">')
    labels = [("ok", "No errors or warnings"), ("warning", "Warnings only"), ("error", "Has errors"),
              ("no_schema", "No structured data")]
    for k, _ in labels:
        if counts.get(k):
            A('<span class="c-%s" style="width:%.2f%%"></span>' % (k, 100.0 * counts[k] / total))
    A('</div><div class="legend">')
    for k, name in labels:
        A('<span><i class="dot c-%s"></i>%s: %d</span>' % (k, esc(name), counts.get(k, 0)))
    A("</div></div>")
    A('<div class="panel"><h2>Most common checks</h2>')
    allc = Counter(i["check_id"] for i in issues + site)
    sev_of = {i["check_id"]: i["severity"] for i in issues + site}
    top = sorted(allc.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
    if top:
        mx = top[0][1]
        for cid, cnt in top:
            A('<div class="topbar"><span>%s %s</span><span class="track"><span class="fill" style="width:%.1f%%"></span></span><b>%d</b></div>'
              % (pill(sev_of[cid]), '<span class="mono">%s</span>' % esc(cid), 100.0 * cnt / mx, cnt))
    else:
        A('<p class="empty">No issues found.</p>')
    A("</div>")
    A('<div class="panel"><h2>How to read this</h2>'
      "<p>Each page's JSON-LD is compared with the text a visitor can see. An error means a fact in the markup "
      "is missing from the visible page, or the page shows something different. Google's structured data "
      "guidelines say markup should describe content that is visible on the page, and mismatches can cost a page "
      "its rich results or lead to a manual action.</p>"
      "<p>The score is the share of pages with zero errors. Pages with no structured data count as having no errors. "
      "Only JSON-LD is read, not microdata or RDFa. This report does not replace Google's Rich Results Test: use both.</p></div>")
    A("</section>")

    # issues
    A('<section id="tab-issues" class="tab">')
    checks = sorted(set(i["check_id"] for i in issues))
    types = sorted(set(i["type"] for i in issues if i["type"]))
    A('<div class="controls"><select id="f-sev" aria-label="Severity"><option value="">All severities</option>')
    for s in SEVERITIES:
        A('<option value="%s">%s</option>' % (s, s.capitalize()))
    A('</select><select id="f-check" aria-label="Check"><option value="">All checks</option>')
    for c in checks:
        A('<option value="%s">%s</option>' % (esc(c), esc(c)))
    A('</select><select id="f-type" aria-label="Type"><option value="">All types</option>')
    for t in types:
        A('<option value="%s">%s</option>' % (esc(t), esc(t)))
    A('</select><input id="q" type="search" placeholder="Search URL, property or text" aria-label="Search"></div>')
    A('<p class="count">Showing <b id="shown">%d</b> of %d issues</p>' % (len(issues), len(issues)))
    if issues:
        A("<table><thead><tr><th>Severity</th><th>Page</th><th>Schema says</th><th>Page shows</th><th>What is wrong and how to fix it</th></tr></thead>")
        A('<tbody id="issue-rows">')
        ordered = sorted(issues, key=lambda i: (SEV_RANK[i["severity"]], i["check_id"], i["url"], i["property"]))
        for i in ordered:
            q = " ".join([i["url"], i["type"], i["property"], i["schema_value"], i["page_value_found"],
                          i["check_id"], i["message"]]).lower()
            A('<tr data-sev="%s" data-check="%s" data-type="%s" data-q="%s">' % (esc(i["severity"]), esc(i["check_id"]), esc(i["type"]), esc(q)))
            A('<td data-label="Severity">%s</td>' % pill(i["severity"]))
            sub = (i["type"] + ": " if i["type"] else "") + i["property"]
            A('<td data-label="Page"><span class="url">%s</span><span class="sub">%s</span></td>' % (esc(short_url(i["url"])).join(['<span title="%s">' % esc(i["url"]), "</span>"]), esc(sub)))
            A('<td data-label="Schema says">%s</td>' % (('<span class="say">%s</span>' % esc(i["schema_value"])) if i["schema_value"] else '<span class="show none">(not set)</span>'))
            if i["page_value_found"]:
                A('<td data-label="Page shows"><span class="show">%s</span></td>' % esc(i["page_value_found"]))
            else:
                A('<td data-label="Page shows"><span class="show none">(nothing found)</span></td>')
            A('<td data-label="What is wrong">%s<span class="fix">Fix: %s</span><span class="chip">%s</span></td>'
              % (esc(i["message"]), esc(i["fix"]), esc(i["check_id"])))
            A("</tr>")
        A("</tbody></table>")
    else:
        A('<p class="empty">No page-level issues found.</p><div id="issue-rows" hidden></div>')
    A("</section>")

    # pages
    A('<section id="tab-pages" class="tab"><table><thead><tr><th>Page</th><th>Types found</th><th class="num">Blocks</th>'
      '<th class="num">Errors</th><th class="num">Warnings</th><th>Status</th><th></th></tr></thead><tbody>')
    names = {"ok": "ok", "warning": "warnings", "error": "errors", "no_schema": "no structured data"}
    for r in rows:
        A('<tr><td data-label="Page"><span class="url" title="%s">%s</span></td><td data-label="Types">%s</td>'
          '<td class="num" data-label="Blocks">%d</td><td class="num" data-label="Errors">%d</td>'
          '<td class="num" data-label="Warnings">%d</td><td data-label="Status">%s</td>'
          '<td><button class="lnk" type="button" data-url="%s">See issues</button></td></tr>'
          % (esc(r["url"]), esc(short_url(r["url"])), esc(r["types"].replace(";", ", ")) or '<span class="sub">none</span>', r["blocks"],
             r["errors"], r["warnings"], pill(r["status"], names[r["status"]]), esc(r["url"])))
    A("</tbody></table></section>")

    # site
    A('<section id="tab-site" class="tab">')
    if site:
        for i in site:
            A('<div class="panel"><h2>%s %s</h2><p>%s</p><p>Fix: %s</p>' % (pill(i["severity"]), esc(i["check_id"]), esc(i["message"]), esc(i["fix"])))
            for v in i.get("variants", []):
                A('<details><summary>%s (%d page%s)</summary><ul class="plain">'
                  % (esc(v["value"]), len(v["pages"]), "" if len(v["pages"]) == 1 else "s"))
                for u in v["pages"]:
                    A('<li class="mono">%s</li>' % esc(u))
                A("</ul></details>")
            if i.get("pages"):
                A('<details><summary>%d pages</summary><ul class="plain">' % len(i["pages"]))
                for u in i["pages"]:
                    A('<li class="mono">%s</li>' % esc(u))
                A("</ul></details>")
            A("</div>")
    else:
        A('<div class="panel"><p class="empty">No cross-page problems found.</p></div>')
    none = [r["url"] for r in rows if r["status"] == "no_schema"]
    if none:
        A('<div class="panel"><h2>Pages with no structured data (%d)</h2><ul class="plain">' % len(none))
        for u in none:
            A('<li class="mono">%s</li>' % esc(u))
        A("</ul></div>")
    A("</section>")
    A("<footer>schema-fact-checker %s. Checks JSON-LD only. Offline file: no scripts or fonts are loaded from the web.</footer>" % esc(VERSION))
    A("</div><script>" + JS + "</script></body></html>")
    return "".join(h)


# ---------------------------------------------------------------- command line

def input_label(typed):
    """Relative paths stay as typed. Absolute paths keep only the last part, so reports hold no local paths."""
    if not typed:
        return ""
    p = Path(typed)
    return p.name if p.is_absolute() else p.as_posix()


def is_sample(typed):
    return "examples" in [x.lower() for x in re.split(r"[\\/]", typed or "")]


def main(argv=None):
    ap = argparse.ArgumentParser(description="Check JSON-LD structured data against what each page shows.")
    ap.add_argument("--folder", help="folder of saved HTML files (needs --base)")
    ap.add_argument("--base", help="site root for saved files, for example https://www.example.com")
    ap.add_argument("--urls", help="text file with one URL per line, fetched live")
    ap.add_argument("--sitemap", help="sitemap or sitemap index URL, pages are fetched live")
    ap.add_argument("--out", default="schema-report", help="output folder (default schema-report)")
    ap.add_argument("--today", help="date used for date checks, YYYY-MM-DD (default: today)")
    ap.add_argument("--delay", type=float, default=1.0, help="seconds between live requests (default 1)")
    ap.add_argument("--max-pages", type=int, default=500, help="most pages to fetch live (default 500)")
    ap.add_argument("--faq-dup-max", type=int, default=3, help="pages sharing one FAQ before it is flagged (default 3)")
    ap.add_argument("--fail-on", choices=["error", "warning"], help="exit with code 1 if issues of this level are found")
    args = ap.parse_args(argv)

    modes = [bool(args.folder), bool(args.urls), bool(args.sitemap)]
    if sum(modes) != 1:
        ap.error("use exactly one of --folder (with --base), --urls or --sitemap")
    if args.folder and not args.base:
        ap.error("--folder needs --base, for example --base https://www.example.com")
    try:
        today = datetime.date.fromisoformat(args.today) if args.today else datetime.date.today()
    except ValueError:
        ap.error("--today must look like 2026-12-01")

    skipped = []
    if args.folder:
        pages = load_folder(args.folder, args.base)
        typed = args.folder
    else:
        fetcher = Fetcher(delay=args.delay)
        if args.urls:
            try:
                lines = Path(args.urls).read_text(encoding="utf-8").splitlines()
            except OSError as e:
                print("Cannot read %s: %s" % (args.urls, e), file=sys.stderr)
                return 2
            urls = [x.strip() for x in lines if x.strip() and not x.strip().startswith("#")]
            typed = args.urls
        else:
            urls = read_sitemap(args.sitemap, fetcher)
            typed = args.sitemap
        pages, skipped = load_live(urls, fetcher, args.max_pages)
    if not pages:
        print("No pages found to check.", file=sys.stderr)
        return 2
    pages, page_issues, site = run_checks(pages, today, args.faq_dup_max)
    label = typed if args.sitemap else input_label(typed)
    summary = write_outputs(args.out, pages, page_issues, site, label, args.base or "", today, is_sample(typed), skipped)
    sev = summary["issues"]
    print("Checked %d pages: %d errors, %d warnings, %d info. Score %s%%. Report: %s"
          % (summary["pages"], sev["error"], sev["warning"], sev["info"], summary["score"], Path(args.out) / "report.html"))
    if args.fail_on == "error" and sev["error"]:
        return 1
    if args.fail_on == "warning" and (sev["error"] or sev["warning"]):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
