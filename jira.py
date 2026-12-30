"""Jira Cloud REST v3 client. Every comment is marked internal for Jira Service Management."""
import re

import requests


class JiraError(Exception):
    def __init__(self, message, status=0):
        super().__init__(message)
        self.status = status


def adf(text):
    """Plain text with '## headings' -> Atlassian Document Format."""
    content = []
    for line in text.split("\n"):
        if not line.strip():
            continue
        if line.startswith("## "):
            content.append({"type": "heading", "attrs": {"level": 3}, "content": [{"type": "text", "text": line[3:]}]})
        else:
            bold = re.match(r"\*\*(.+?)\*\* ?(.*)", line)
            parts = [{"type": "text", "text": bold[1] + " ", "marks": [{"type": "strong"}]}] if bold else []
            rest = bold[2] if bold else line
            content.append({"type": "paragraph", "content": parts + ([{"type": "text", "text": rest}] if rest else [])})
    return {"type": "doc", "version": 1, "content": content or [{"type": "paragraph", "content": []}]}


class Jira:
    LIMIT = 30000  # Jira rejects comments over 32,767 characters

    def __init__(self, cfg):
        self.cfg = cfg
        self.s = requests.Session()
        self.s.auth = (cfg.jira_email, cfg.jira_token)
        self.s.headers["Accept"] = "application/json"

    def _call(self, method, path, app="Jira", **kw):
        base = "/rest/api/3" if app == "Jira" else "/wiki/api/v2"
        try:
            r = self.s.request(method, f"{self.cfg.jira_url}{base}{path}", timeout=20, **kw)
        except requests.RequestException as e:
            raise JiraError(f"cannot reach {app} ({type(e).__name__})") from e
        if not r.ok:
            raise JiraError(f"{app} returned {r.status_code}: {r.text[:300]}", r.status_code)
        return r.json() if r.content else {}

    def create(self, title, severity, description):
        return self._call("POST", "/issue", json={"fields": {
            "project": {"key": self.cfg.jira_project},
            "issuetype": {"name": self.cfg.jira_issue_type},
            "summary": f"[{severity}] {title}".replace("\n", " ")[:250],
            "description": adf(description[: self.LIMIT]),
            "labels": ["ir-paperwork-bot", severity.lower()],
        }})["key"]

    def comment(self, key, text, comment_id=None):
        """Add a comment, or rewrite one the bot already owns. Returns its ID."""
        payload = {"body": adf(text[: self.LIMIT]),
                   # Without this, JSM shows the comment to the customer.
                   "properties": [{"key": "sd.public.comment", "value": {"internal": True}}]}
        if comment_id:
            try:
                self._call("PUT", f"/issue/{key}/comment/{comment_id}", json=payload)
                return comment_id
            except JiraError as e:
                if e.status != 404:  # 404: someone deleted it, so write a new one
                    raise
        return str(self._call("POST", f"/issue/{key}/comment", json=payload)["id"])

    def write_field(self, key, name, text):
        for f in self._call("GET", "/field"):
            if name.lower() in (f["id"].lower(), f["name"].lower()):
                self._call("PUT", f"/issue/{key}", json={"fields": {f["id"]: adf(text[: self.LIMIT])}})
                return
        raise JiraError(f"there is no field called '{name}'", 400)

    def create_risk(self, title, description, due, incident_key):
        """A risk register ticket, linked to the incident. Returns its key."""
        fields = {"project": {"key": self.cfg.risk_project or self.cfg.jira_project},
                  "issuetype": {"name": self.cfg.risk_issue_type}, "summary": f"[Accepted risk] {title}".replace("\n", " ")[:250],
                  "description": adf(description), "labels": ["ir-paperwork-bot", "accepted-risk"], "duedate": due}
        try:
            key = self._call("POST", "/issue", json={"fields": fields})["key"]
        except JiraError as e:
            if e.status != 400 or "duedate" not in str(e):
                raise
            del fields["duedate"]  # not on this project's form; the date is in the description too
            key = self._call("POST", "/issue", json={"fields": fields})["key"]
        if incident_key:
            try:
                self._call("POST", "/issueLink", json={"type": {"name": "Relates"}, "inwardIssue": {"key": incident_key},
                                                       "outwardIssue": {"key": key}})
            except JiraError:
                pass  # linking can be turned off; the description names the incident
        return key

    def set_due(self, key, due):
        self._call("PUT", f"/issue/{key}", json={"fields": {"duedate": due}})

    def attach(self, key, filename, text):
        self._call("POST", f"/issue/{key}/attachments", headers={"X-Atlassian-Token": "no-check"},
                   files={"file": (filename, text.encode(), "text/markdown")})

    def finish(self, key):
        want = self.cfg.jira_done_transition
        if not want:
            return
        options = self._call("GET", f"/issue/{key}/transitions")["transitions"]
        for t in options:
            if t["name"].lower() == want.lower():
                self._call("POST", f"/issue/{key}/transitions", json={"transition": {"id": t["id"]}})
                return
        raise JiraError(f"no transition named '{want}' (available: {', '.join(t['name'] for t in options)})")

    def link(self, key):
        return f"{self.cfg.jira_url}/browse/{key}"

    # ---- Confluence, same site and login
    def _wiki(self, method, path, **kw):
        return self._call(method, path, app="Confluence", **kw)

    def create_page(self, title, body):
        """Returns (page id, link)."""
        spaces = self._wiki("GET", "/spaces", params={"keys": self.cfg.confluence_space})["results"]
        if not spaces:
            raise JiraError(f"no Confluence space with the key '{self.cfg.confluence_space}'")
        page = self._wiki("POST", "/pages", json={
            "spaceId": spaces[0]["id"], "status": "current", "title": title,
            "body": {"representation": "storage", "value": body}})
        return str(page["id"]), f"{self.cfg.jira_url}/wiki{page['_links']['webui']}"

    def update_page(self, page_id, title=None, change=None):
        """change(old body) -> new body. Without it, only the title changes and people's edits stay."""
        for attempt in (1, 2):
            page = self._wiki("GET", f"/pages/{page_id}", params={"body-format": "storage"})
            old = page["body"]["storage"]["value"]
            body, title = change(old) if change else old, title or page["title"]
            if body == old and page["title"] == title:
                return
            try:
                return self._wiki("PUT", f"/pages/{page_id}", json={
                    "id": page_id, "status": "current", "title": title, "body": {"representation": "storage", "value": body},
                    "version": {"number": page["version"]["number"] + 1}})
            except JiraError as e:
                if e.status != 409 or attempt == 2:  # 409: someone saved at the same moment
                    raise
