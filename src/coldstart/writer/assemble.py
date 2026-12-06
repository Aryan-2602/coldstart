"""Code writes every fixed line of a first email; the LLM only supplies the subject and middle.

    Hi <first name>,                      ("Hi <Company> team," for generic inboxes)

    <opener> <middle>

    <code line>                           (by recipient kind + company tags, else the writer's pick)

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


def link_choice(lead, writer_choice=None):
    """Code decides when it can: non-technical recipients get the portfolio, NLP-flavoured
    companies get the NLP project. Otherwise the writer's pick stands (default if invalid)."""
    if lead["recipient_kind"] == "nontech_recruiter":
        return "general"
    if NLP_TAGS.search(lead["company_context"] or ""):
        return "nlp"
    return writer_choice if writer_choice in LINKS else "default"


def fixed_lines(cfg, lead, choice):
    fe = cfg["first_email"]
    kind = lead["recipient_kind"] or "recruiter"
    return {"greeting": greeting(lead), "opener": fe["opener"], "code_line": fe[LINKS[choice]],
            "ask": fe[ASK_BY_KIND[kind]], "closing": fe["closing"]}


def assemble(cfg, lead, subject, middle, writer_choice=None):
    choice = link_choice(lead, writer_choice)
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
