"""Outreach config: config/outreach.toml (git-ignored), or $COLDSTART_CONFIG.
config/outreach.example.toml documents every key; missing keys fall back to DEFAULTS."""
import copy
import os
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:   # Python 3.10
    import tomli as tomllib

DEFAULT_PATH = "config/outreach.toml"
DEFAULTS = {
    "sender": {"mailbox": "personal", "resume_path": "resume/Aryan_Maheshwari_Resume.pdf", "mode": "send"},
    "schedule": {"tz": "America/Los_Angeles", "run_hours": [6, 7, 8], "run_minute": 5, "weekdays_only": True},
    "followup": {"min_days_after_first": 7, "max_followups": 1, "no_reply_after_days": 7,
                 "min_words": 25, "max_words": 50},
    "pacing": {"min_gap_seconds": 60, "max_gap_seconds": 90, "max_retries": 1},
    "exclude": {"followup_emails": [], "followup_names": [], "followup_domains": []},
    "about": {"facts": []},
    "sourcing": {
        "watchlist_file": "config/watchlist.yaml",
        "fit_order": ["llm inference/serving/infra", "agents/rag/llm apps", "ml evals/mlops/observability",
                      "document ai/ocr/legal ai", "autonomous vehicles/robotics/rl",
                      "ai for healthcare/energy/fintech/sports/recsys"],
        "startup_share": 0.75,
        "role_keywords": ["ai engineer", "ml engineer", "machine learning", "applied scientist", "llm",
                          "founding engineer", "data scientist", "software engineer, ai"],
        "exclude_if_posting_mentions": ["us citizen", "u.s. citizen", "us person", "security clearance", "itar",
                                        "green card required"],
        "seniority_max": "mid", "daily_new_prospects": 40,
        "hn_max_comments": 0,                 # 0 = every top-level comment
        "exclude_companies": [], "exclude_domains": [],
        "step_budget_seconds": 90,            # per board step (watchlist, monitor): the rest is skipped + reported
    },
    "run": {"shadow": True,                    # everything except Gmail writes, until you flip it
            "approval": "auto",                # auto | review (review pauses the graph for `coldstart approve`)
            "source": True, "source_runs": [1],  # component 7 runs in these RUNs only
            "graph_db": "data/graph.db"},
    "contacts": {"providers": ["apollo_saved", "crustdata", "public_page"], "crustdata_daily_credit_cap": 50,
                 "apollo_require_status": "verified"},
    "first_email": {
        "max_new_per_day": 30, "max_new_per_run": 10, "bounce_window_days": 3, "bounce_threshold": 2,
        "reduced_daily_cap": 10, "company_cooldown_days": 14, "cap_exempt_emails": [],
        "body_min_words": 50, "body_max_words": 90, "middle_max_words": 40,
        "opener": "", "code_line_default": "", "code_line_nlp": "", "code_line_general": "",
        "ask": "", "ask_vc": "", "ask_nontech_recruiter": "", "closing": "",
        "subject_rule": "short and specific to the company or role, no clickbait",
        # which cited project picks which link line (matched against the start of the fact text)
        "link_projects": {"nlp": ["Clausewise"], "default": ["Inferno"]},
    },
    "resume": {"tailor": False, "max_bullets_per_role": 4, "max_projects": 3,
               "skill_labels": [], "skill_merges": [], "skill_label_types": {},
               "llm_temperature": 0.0, "llm_seed": 7,          # deterministic tailoring
               "bank_path": "resume/bank.yaml", "suggestions_path": "resume/bank.suggestions.yaml",
               "skills_evidence_path": "resume/skills_evidence.yaml", "conflicts_path": "resume/conflicts.yaml",
               "out_dir": "resume/out", "template": "resume/template.typ", "github": "", "site": "",
               "renderer": "gdocs", "template_doc_id": "", "gdocs_mailbox": "personal",
               "out_folder_name": "Coldstart resumes"},
    "llm": {"provider": "gemini", "model_env": "GEMINI_MODEL", "key_env": "GEMINI_API_KEY",
            "temperature": 0.4, "max_rewrites": 2},
    "style": {"banned_chars": ["—", "!"], "max_numbers": 1, "subject_max_words": 9,
              "banned_phrases": ["I hope this finds you well", "I came across", "thrilled", "passionate",
                                 "delve", "leverage", "excited to", "resonates"]},
}


class ConfigError(Exception):
    pass


def config_path():
    return Path(os.environ.get("COLDSTART_CONFIG", DEFAULT_PATH))


def load(path=None):
    path = Path(path) if path else config_path()
    if not path.exists():
        raise ConfigError(f"no config at {path}: copy config/outreach.example.toml to {path} and fill it in")
    try:
        data = tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: {e}")
    return merge(data)


def merge(data):
    cfg = copy.deepcopy(DEFAULTS)
    for section, values in data.items():
        cfg.setdefault(section, {}).update(values)
    if cfg["sender"]["mode"] not in ("send", "draft"):
        raise ConfigError(f"sender.mode must be 'send' or 'draft', not {cfg['sender']['mode']!r}")
    if cfg["resume"]["renderer"] not in ("gdocs", "typst"):
        raise ConfigError(f"resume.renderer must be 'gdocs' or 'typst', not {cfg['resume']['renderer']!r}")
    if cfg["resume"]["gdocs_mailbox"] not in ("personal", "usc"):
        raise ConfigError("resume.gdocs_mailbox must be 'personal' or 'usc'")
    if cfg["sourcing"]["seniority_max"] not in ("junior", "mid", "senior", "any"):
        raise ConfigError("sourcing.seniority_max must be junior | mid | senior | any")
    if not 0 <= float(cfg["sourcing"]["startup_share"]) <= 1:
        raise ConfigError("sourcing.startup_share must be between 0 and 1")
    if cfg["run"]["approval"] not in ("auto", "review"):
        raise ConfigError("run.approval must be 'auto' or 'review'")
    if cfg["followup"]["max_followups"] != 1:
        raise ConfigError("only max_followups = 1 is supported")
    return cfg
