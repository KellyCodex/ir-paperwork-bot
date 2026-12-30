"""Settings, all from environment variables. See .env.example."""
import os
from dataclasses import dataclass, field


def _list(name):
    return [x.strip() for x in os.getenv(name, "").split(",") if x.strip()]


def _bool(name, default):
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Config:
    jira_url: str = field(default_factory=lambda: os.getenv("JIRA_URL", "").rstrip("/"))
    jira_email: str = field(default_factory=lambda: os.getenv("JIRA_EMAIL", ""))
    jira_token: str = field(default_factory=lambda: os.getenv("JIRA_API_TOKEN", ""))
    jira_project: str = field(default_factory=lambda: os.getenv("JIRA_PROJECT", ""))
    jira_issue_type: str = field(default_factory=lambda: os.getenv("JIRA_ISSUE_TYPE", "Task"))
    jira_done_transition: str = field(default_factory=lambda: os.getenv("JIRA_DONE_TRANSITION", ""))
    private: bool = field(default_factory=lambda: _bool("PRIVATE_CHANNELS", "true"))
    always_invite: list = field(default_factory=lambda: _list("ALWAYS_INVITE"))
    jira_notes_field: str = field(default_factory=lambda: os.getenv("JIRA_NOTES_FIELD", "").strip())
    security_team: str = field(default_factory=lambda: os.getenv("SECURITY_TEAM", "").strip() or "Security")
    risk_project: str = field(default_factory=lambda: os.getenv("RISK_PROJECT", "").strip())
    risk_issue_type: str = field(default_factory=lambda: os.getenv("RISK_ISSUE_TYPE", "Task").strip())
    confluence_space: str = field(default_factory=lambda: os.getenv("CONFLUENCE_SPACE", "").strip())
    channel_managers: list = field(default_factory=lambda: _list("CHANNEL_MANAGERS"))
    stakeholder_channel: str = field(default_factory=lambda: os.getenv("STAKEHOLDER_CHANNEL", ""))
    quiet_minutes: float = field(default_factory=lambda: float(os.getenv("QUIET_MINUTES", "45")))
    status_minutes: float = field(default_factory=lambda: float(os.getenv("STATUS_MINUTES", "60")))
    sync_minutes: float = field(default_factory=lambda: float(os.getenv("SYNC_MINUTES", "5")))
    review_reminder_days: float = field(default_factory=lambda: float(os.getenv("REVIEW_REMINDER_DAYS", "3")))
    db_path: str = field(default_factory=lambda: os.getenv("DB_PATH", "incidents.db"))
