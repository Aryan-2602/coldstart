"""Code writes every fixed line of a first email; the LLM only supplies the subject and middle.

    Hi <first name>,                      ("Hi <Company> team," for generic inboxes)

    <opener> <middle>

    <code line>                           (by recipient kind, cited project and company tags)

    <ask>                                 (by recipient kind)

    <closing>
"""
import re
from dataclasses import dataclass

from ..style import word_count
from ..verify.checker import ROLE_PREFIXES

ASK_BY_KIND = {"engineer": "ask", "recruiter": "ask", "vc": "ask_vc", "nontech_recruiter": "ask_nontech_recruiter"}
KINDS = tuple(ASK_BY_KIND)
LINKS = {"default": "code_line_default", "nlp": "code_line_nlp", "general": "code_line_general"}
NLP_TAGS = re.compile(r"\b(nlp|natural language|fine-?tun\w*|legal|contracts?|clauses?|document ai|"
                      r"document (understanding|processing|intelligence))\b", re.I)


@dataclass
class Email:
    subject: str
    body: str
    middle: str
    link_choice: str
    fixed: dict          # name -> fixed line, for number exemption and display

    @property
    def words(self):
        return word_count(self.body)


def is_generic(email):
    return email.split("@")[0].split("+")[0].lower() in ROLE_PREFIXES


def greeting(lead):
    first = (lead["first_name"] or (lead["name"] or "").split(" ")[0]).strip()
    if is_generic(lead["email"]) or not first:
        return f"Hi {lead['company']} team,"
    return f"Hi {first},"


def cited_facts(cfg, aryan_claims):
    """Texts of the facts the middle cites (unknown ids ignored; grounding reports those)."""
    facts, out = cfg["about"]["facts"], []
    for c in aryan_claims or []:
        m = re.match(r"^F(\d+)$", str(c.get("fact_id", "")).strip())
        if m and 1 <= int(m.group(1)) <= len(facts):
            out.append(facts[int(m.group(1)) - 1])
    return out


def link_choice(cfg, lead, aryan_claims=()):
    """The link line is decided by code, never by the writer, first match wins:
      1. recipient is a VC or non-technical recruiter          -> general (portfolio)
      2. a cited fact is the NLP project (Clausewise)         -> nlp
      3. a cited fact is the inference project (Inferno)       -> default
      4. no cited project, and the company context / recipient title mentions NLP, fine-tuning, legal or
         document AI                                           -> nlp
      5. otherwise                                             -> general
    A cited project always gets its own link: the link line can never point at another project.
    Projects are matched by name (first_email.link_projects), not by fact number, so reordering
    the facts list can't silently change the link."""
    if lead["recipient_kind"] in ("vc", "nontech_recruiter"):
        return "general"
    projects = cfg["first_email"].get("link_projects") or {"nlp": ["Clausewise"], "default": ["Inferno"]}
    cited = cited_facts(cfg, aryan_claims)

    def cites(choice):
        return any(f.lower().startswith(p.lower()) for f in cited for p in projects.get(choice, []))
    if cites("nlp"):
        return "nlp"
    if cites("default"):
        return "default"
    if NLP_TAGS.search(f"{lead['company_context'] or ''} {lead['title'] or ''}"):
        return "nlp"
    return "general"


def fixed_lines(cfg, lead, choice):
    fe = cfg["first_email"]
    kind = lead["recipient_kind"] or "recruiter"
    return {"greeting": greeting(lead), "opener": fe["opener"], "code_line": fe[LINKS[choice]],
            "ask": fe[ASK_BY_KIND[kind]], "closing": fe["closing"]}


def assemble(cfg, lead, subject, middle, aryan_claims=()):
    choice = link_choice(cfg, lead, aryan_claims)
    f = fixed_lines(cfg, lead, choice)
    middle = " ".join(middle.split())
    body = (f"{f['greeting']}\n\n{f['opener']} {middle}\n\n{f['code_line']}\n\n{f['ask']}\n\n{f['closing']}")
    return Email(subject.strip(), body, middle, choice, f)


def middle_budget(cfg, lead):
    """(min, max) words the middle may use so the body lands in [body_min, body_max] whatever link."""
    fe = cfg["first_email"]
    sizes = [sum(word_count(v) for v in fixed_lines(cfg, lead, c).values()) for c in LINKS]
    return (max(1, fe["body_min_words"] - min(sizes)),
            min(fe["middle_max_words"], fe["body_max_words"] - max(sizes)))
