"""Jira Cloud REST v3 client. Every comment is marked internal for Jira Service Management."""
import html

import requests


class JiraError(Exception):
    pass


def adf(text):
    """Plain text with '## headings' -> Atlassian Document Format."""
    content = []
    for line in text.split("\n"):
        if not line.strip():
            continue
        if line.startswith("## "):
            content.append({"type": "heading", "attrs": {"level": 3}, "content": [{"type": "text", "text": line[3:]}]})
        else:
            content.append({"type": "paragraph", "content": [{"type": "text", "text": line}]})
    return {"type": "doc", "version": 1, "content": content or [{"type": "paragraph", "content": []}]}


def storage(sections, ticket_url=""):
    """[(heading, plain text)] -> Confluence storage format."""
    out = f'<p><a href="{html.escape(ticket_url)}">Jira ticket</a></p>' if ticket_url else ""
    for heading, text in sections:
        out += f"<h2>{html.escape(heading)}</h2>"
        bullets = []
        for line in text.split("\n") + [""]:
            line = line.strip()
            if line.startswith("- "):
                bullets.append(f"<li><p>{html.escape(line[2:])}</p></li>")
                continue
            if bullets:
                out += f"<ul>{''.join(bullets)}</ul>"
                bullets = []
            if line:
                out += f"<p>{html.escape(line)}</p>"
    return out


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
            raise JiraError(f"{app} returned {r.status_code}: {r.text[:300]}")
        return r.json() if r.content else {}

    def create(self, title, severity, description):
        return self._call("POST", "/issue", json={"fields": {
            "project": {"key": self.cfg.jira_project},
            "issuetype": {"name": self.cfg.jira_issue_type},
            "summary": f"[{severity}] {title}".replace("\n", " ")[:250],
            "description": adf(description[: self.LIMIT]),
            "labels": ["ir-paperwork-bot", severity.lower()],
        }})["key"]

    def comment(self, key, text):
        for i in range(0, len(text), self.LIMIT):
            self._call("POST", f"/issue/{key}/comment", json={
                "body": adf(text[i:i + self.LIMIT]),
                # Without this, JSM shows the comment to the customer.
                "properties": [{"key": "sd.public.comment", "value": {"internal": True}}],
            })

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

    def update_page(self, page_id, title, body=None):
        """Without a body, keeps what people wrote on the page and changes only the title."""
        page = self._wiki("GET", f"/pages/{page_id}", params={"body-format": "storage"})
        if body is None and page["title"] == title:
            return
        self._wiki("PUT", f"/pages/{page_id}", json={
            "id": page_id, "status": "current", "title": title,
            "body": {"representation": "storage", "value": page["body"]["storage"]["value"] if body is None else body},
            "version": {"number": page["version"]["number"] + 1}})
