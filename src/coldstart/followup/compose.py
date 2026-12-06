"""Deterministic follow-up text: greeting + one of three rotating middles + a fixed close.

No LLM. Every variant must pass the style linter; compose() refuses to return text that doesn't.
Each middle has at most one number, so no part of the text is exempt from max_numbers.
"""
from dataclasses import dataclass

from ..style import lint, word_count

MIDDLES = (
    "Just bumping this in case it got buried. I can start full-time or part-time on OPT in January, "
    "without immediate sponsorship. Would you be open to a quick 15-minute chat?",

    "Following up on my earlier note. I'm available from Jan 10 on OPT, full-time or part-time, "
    "and don't need immediate sponsorship. Is there someone on the team I could talk to briefly?",

    "Quick follow-up on my earlier email. I'm open to full-time or part-time roles starting in January, "
    "on OPT with no immediate sponsorship needed. Would a short call this week or next work for you?",
)
CLOSE = "Resume attached again.\n\nThanks,\nAryan"


class ComposeError(Exception):
    def __init__(self, violations, text):
        super().__init__("; ".join(map(str, violations)))
        self.violations, self.text = violations, text


@dataclass
class Composed:
    text: str
    variant: int
    words: int


def greeting_name(lead):
    name = (lead["name"] or "").strip()
    return name.split()[0] if name else f"{lead['company']} team"


def render(lead, variant):
    return f"Hi {greeting_name(lead)},\n\n{MIDDLES[variant]}\n\n{CLOSE}"


def compose(lead, cfg, variant=None):
    """Rotate by lead id, so a lead always gets the same variant (dry run == real run)."""
    v = lead["id"] % len(MIDDLES) if variant is None else variant
    text = render(lead, v)
    problems = lint(text, cfg)
    if problems:
        raise ComposeError(problems, text)
    return Composed(text, v, word_count(text))
