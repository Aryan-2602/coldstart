"""The shape every source normalizes to."""
import html
import re
from dataclasses import asdict, dataclass, field
from html.parser import HTMLParser


@dataclass
class Role:
    company: str
    title: str
    source: str                    # hn | ats
    url: str = ""                  # the posting (HN comment URL or the ATS job URL)
    location: str = ""
    remote: bool = False
    description: str = ""          # verbatim posting text (becomes company_context)
    posted_at: str = ""            # ISO date
    domain: str = ""
    visa_note: str = ""
    posted_email: str = ""         # an address published in the posting itself
    apply_url: str = ""
    ats: str = ""
    quotes: dict = field(default_factory=dict)
    startup: bool = None           # None = unknown
    employees: int = None

    def as_dict(self):
        return asdict(self)


class _Text(HTMLParser):
    BLOCK = {"p", "br", "li", "div", "h1", "h2", "h3", "h4", "ul", "ol", "tr"}
    SKIP = {"script", "style", "noscript", "svg"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.links, self.mailtos, self._skip = [], [], [], 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self._skip += 1
        if tag in self.BLOCK:
            self.parts.append("\n")
        if tag == "a":
            href = dict(attrs).get("href") or ""
            self.links.append(href)
            if href.lower().startswith("mailto:"):
                self.mailtos.append(href[7:].split("?")[0])

    def handle_endtag(self, tag):
        if tag in self.SKIP and self._skip:
            self._skip -= 1

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def html_to_text(markup):
    """Visible text of an HTML fragment (entities decoded, block tags -> newlines)."""
    p = _Text()
    p.feed(html.unescape(markup or "") if "&lt;" in (markup or "") else (markup or ""))
    text = "".join(p.parts)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n", text).strip()


def page_parts(markup):
    """(text, links, mailto addresses) of a page."""
    p = _Text()
    p.feed(markup or "")
    text = re.sub(r"\s+", " ", "".join(p.parts)).strip()
    return text, p.links, p.mailtos
