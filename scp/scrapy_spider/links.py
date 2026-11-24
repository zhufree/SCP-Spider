# -*- coding: utf-8 -*-
"""URL helpers shared by spiders and the pipeline."""
import re
from urllib.parse import urlsplit
from lxml import html as lxml_html

PERCENT_ESCAPE = re.compile(r"%[0-9a-f]{2}")

SITE_HOST = "scp-wiki-cn.wikidot.com"

SERIES_LINK = re.compile(r"^/scp-(\d+)$")
LOST_SERIES_LINK = re.compile(r"^/scp-l(\d+)$")
CN_SERIES_LINK = re.compile(r"^/scp-cn-(\d+)$")
PAGE_SUFFIX = re.compile(r"/p/\d+$")
PAGER_TOTAL = re.compile(r"\bpage\s+\d+\s+of\s+(\d+)\b", re.I)
PAGE_NUMBER = re.compile(r"/(?:p|[a-z]+_p)/(\d+)$")
HREF_RE = re.compile(r"""href=["']([^"'#]+)["']""", re.I)

# Safety cap so a broken pager cannot enqueue the whole wiki.
MAX_EXTRA_PAGES = 100


def canonical_link(link):
    """Return a site path (``/scp-173``) or an empty string when it is not ours."""
    if not link:
        return ""
    link = link.strip()
    if link.startswith("//") or "\\" in link or any(ord(char) < 32 for char in link):
        return ""
    try:
        parts = urlsplit(link)
    except ValueError:
        return ""
    if (parts.scheme or parts.netloc) and (
        parts.scheme not in ("http", "https") or parts.netloc.lower() != SITE_HOST
    ):
        return ""
    path = parts.path.rstrip("/")
    if not path.startswith("/") or path.startswith("//") or len(path) <= 1:
        return ""
    return PERCENT_ESCAPE.sub(lambda match: match[0].upper(), path.lower())


normalize_link = canonical_link


def series_index(link, scp_type):
    if scp_type == 2:
        match = CN_SERIES_LINK.fullmatch(link)
        return int(match[1]) if match else None
    match = SERIES_LINK.fullmatch(link)
    if match:
        return int(match[1])
    match = LOST_SERIES_LINK.fullmatch(link)
    return 100000 + int(match[1]) if match else None


def page_number(url):
    match = PAGE_NUMBER.search(canonical_link(url))
    if not match:
        return 1
    return int(match.group(1))


def strip_page_suffix(url):
    return PAGE_SUFFIX.sub("", canonical_link(url))


def pager_total(url, html):
    document = lxml_html.fromstring(html or '<div/>')
    totals = document_pager_totals(url, document)
    return None if totals is None else totals.get(strip_page_suffix(url) + '/p', 0)


def document_pager_totals(url, document):
    path = canonical_link(url)
    base = PAGE_NUMBER.sub("", path)
    totals = {}
    for pager in document.cssselect('.pager, .pager-no'):
        if 'pager' in (pager.get('class') or '').split():
            labels = pager.cssselect('.pager-no') or [pager]
        elif pager.xpath('ancestor::*[contains(concat(" ", normalize-space(@class), " "), " pager ")]'):
            continue
        else:
            labels = [pager]
        numbers = [int(total) for label in labels for total in PAGER_TOTAL.findall(label.text_content())]
        prefixes = set()
        for anchor in pager.cssselect('a[href]'):
            link = canonical_link(anchor.get('href'))
            if link.startswith(path + '/'):
                link = base + link[len(path):]
            match = re.fullmatch(re.escape(base) + r"/(p|[a-z]+_p)/(\d+)", link)
            if match:
                prefixes.add(f"{base}/{match[1]}")
                numbers.append(int(match[2]))
        if len(prefixes) > 1 or not numbers:
            return None
        prefix = next(iter(prefixes), base + '/p')
        total = max(numbers)
        if not 1 <= total <= MAX_EXTRA_PAGES:
            return None
        totals[prefix] = max(total, totals.get(prefix, 0))
    return totals


def extra_page_urls(url, html):
    """Other ``/p/N`` URLs for a list page. Only the first page fans out."""
    if PAGE_SUFFIX.search(canonical_link(url)):
        return []
    last = pager_total(url, html) or 1
    base = strip_page_suffix(url)
    parts = urlsplit(url)
    prefix = f"{parts.scheme}://{SITE_HOST}" if parts.scheme and base else ""
    return ["%s%s/p/%s" % (prefix, base, number) for number in range(2, last + 1)] if base else []


def parent_slug(link):
    path = canonical_link(link)
    path = path.split("/offset/")[0]
    return path.strip("/")


def child_links(parent_link, html):
    """Offset and fragment URLs that belong to this article, in document order."""
    slug = parent_slug(parent_link)
    if not slug or not html:
        return []
    found = []
    seen = set()
    prefix = "/" + slug + "/offset/"
    for raw in HREF_RE.findall(html):
        path = canonical_link(raw)
        if not path or path in seen:
            continue
        if path.startswith(prefix):
            seen.add(path)
            found.append(path)
            continue
        if path.startswith("/fragment:"):
            name = path.split(":", 1)[-1]
            if name == slug or name.startswith(slug + "-"):
                seen.add(path)
                found.append(path)
    return found
