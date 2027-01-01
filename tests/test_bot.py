"""Drives the real Slack handlers and the real Jira client. Only the network is faked."""
import json
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from slack_bolt import App, BoltRequest
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

import text
from ai import SECTIONS, Writer
from app import build
from config import Config
from jira import Jira
from store import Store
from workflow import Workflow


class FakeSlack(WebClient):
    def __init__(self, **kw):
        super().__init__(token="xoxb-test")
        self.calls, self.fail, self.history, self.clock = [], {}, [], None

    def api_call(self, method, **kw):
        args = {k: v for k, v in {**(kw.get("params") or {}), **(kw.get("json") or {})}.items() if v is not None}
        if method in self.fail:
            raise SlackApiError(method, {"ok": False, "error": self.fail[method]})
        self.calls.append((method, args))
        assert len(args.get("blocks") or []) <= 50
        for b in args.get("blocks") or []:
            if b["type"] == "section":
                assert 0 < len(b["text"]["text"]) <= 3000
        return {"ok": True, "ts": f"{self.clock[0] + len(self.calls) / 1e4:.6f}", "channel": {"id": "CINC"},
                "user": {"profile": {"display_name": {"U1": "Ana", "U2": "Ben"}.get(args.get("user"), "X")}},
                "permalink": "https://slack/p1", "messages": self.history, "bot_id": "B0", "user_id": "UBOT"}

    def of(self, method):
        return [a for m, a in self.calls if m == method]

    def said(self, channel="CINC"):
        return "\n".join(json.dumps(a, ensure_ascii=False) for a in self.of("chat.postMessage") if a["channel"] == channel)


class FakeHTTP:
    """A small Jira and Confluence that remembers comments, issues, fields and one page."""
    def __init__(self):
        self.calls, self.down, self.auth, self.headers = [], False, None, {}
        self.page, self.wiki_down, self.notes, self.issues, self.reject = None, False, {}, [], None

    def request(self, method, url, **kw):
        path = url.split("https://j", 1)[1]
        status = 503 if self.down or ("/wiki/" in path and self.wiki_down) else 200
        body, js = {}, kw.get("json") or {}
        if status == 200 and self.reject and self.reject in json.dumps(js):
            status, body = 400, {"errors": {self.reject: "cannot be set"}}
        if status == 200:
            self.calls.append((method, url, kw))
            if path == "/rest/api/3/issue":
                self.issues.append(js["fields"])
                body = {"key": f"{js['fields']['project']['key']}-{6 + len(self.issues)}"}
            elif "/comment" in path:
                key, cid = path.split("/")[5], path.split("/comment/")[1] if "/comment/" in path else str(len(self.notes) + 100)
                assert js["properties"] == [{"key": "sd.public.comment", "value": {"internal": True}}]
                self.notes[(key, cid)] = json.dumps(js["body"], ensure_ascii=False)
                body = {"id": cid}
            elif path.endswith("/transitions"):
                body = {"transitions": [{"id": "31", "name": "Done"}]}
            elif path.endswith("/field"):
                body = [{"id": "customfield_1", "name": "Incident Notes"}]
            elif path.endswith("/spaces"):
                body = {"results": [{"id": "9"}]}
            elif "/pages" in path:
                if method != "GET":
                    self.page = {"title": js["title"], "version": js.get("version", {"number": 1}), "body": {"storage": js["body"]}}
                body = {**self.page, "id": "55", "_links": {"webui": "/spaces/SEC/pages/55"}}
        return type("R", (), {"ok": status == 200, "status_code": status, "text": json.dumps(body) or "down", "content": b"x",
                              "json": lambda s: body})()

    def comments(self, key="SEC-7"):
        return [v for (k, _), v in self.notes.items() if k == key]

    @property
    def html(self):
        return self.page["body"]["storage"]["value"]

    @html.setter
    def html(self, v):
        self.page["body"]["storage"]["value"] = v


class Env:
    def __init__(self, model=None, **cfg):
        self.t = [1_800_000_000.0]
        self.slack = FakeSlack()
        self.slack.clock = self.t
        c = Config(jira_url="https://j", jira_email="e", jira_token="t", jira_project="SEC", jira_done_transition="Done",
                   stakeholder_channel="CSTAKE", quiet_minutes=45, status_minutes=60, sync_minutes=5,
                   review_reminder_days=3, **cfg)
        jira = Jira(c)
        self.http = jira.s = FakeHTTP()
        self.store = Store(":memory:")
        self.wf = Workflow(c, self.slack, jira, Writer(model), self.store, lambda: self.t[0])
        self.app = App(client=self.slack, token_verification_enabled=False, request_verification_enabled=False,
                       process_before_response=True, ssl_check_enabled=False,
                       authorize=lambda: __import__("slack_bolt").authorization.AuthorizeResult(
                           enterprise_id=None, team_id="T", bot_token="xoxb-test", bot_id="B0", bot_user_id="UBOT"))
        # Bolt makes a new client per request; keep ours so calls are recorded
        @self.app.middleware
        def use_fake(context, next):
            context["client"] = self.slack
            return next()

        build(self.app, self.wf)

    def send(self, body):
        r = self.app.dispatch(BoltRequest(body=body, mode="socket_mode"))
        assert r.status == 200, r.body

    def cmd(self, words, channel="CINC", user="U1"):
        self.send({"command": "/incident", "text": words, "channel_id": channel, "user_id": user, "team_id": "T",
                   "trigger_id": "t", "response_url": "https://127.0.0.1:1/x"})

    def click(self, action, value=1, user="U1"):
        self.send({"type": "block_actions", "user": {"id": user}, "team": {"id": "T"}, "trigger_id": "t",
                   "channel": {"id": "CINC"}, "message": {"ts": "1.1"},
                   "actions": [{"type": "button", "action_id": action, "block_id": "b", "value": str(value)}]})

    def submit(self, callback, values, meta=""):
        self.send({"type": "view_submission", "user": {"id": "U1"}, "team": {"id": "T"},
                   "view": {"type": "modal", "callback_id": callback, "private_metadata": str(meta),
                            "state": {"values": {k: {"v": v} for k, v in values.items()}}}})

    def event(self, **ev):
        self.send({"type": "event_callback", "team_id": "T", "event": {"type": "message", "channel": "CINC", **ev}})

    def say(self, msg, user="U2", dt=1, **kw):
        self.t[0] += dt
        ts = f"{self.t[0]:.6f}"
        self.event(user=user, text=msg, ts=ts, **kw)
        return ts

    def later(self, minutes):
        self.t[0] += minutes * 60
        self.wf.tick()

    def start(self):
        self.submit("open_modal", {
            "title": {"value": "Phishing <!channel> wave"}, "severity": {"selected_option": {"value": "SEV2"}},
            "known": {"value": "12 users clicked"}, "lead": {"selected_user": "U1"}, "invite": {"selected_users": ["U2"]}})
        return self

    @property
    def inc(self):
        return self.store.get(1)

    def nudges(self):
        return sum(a["text"] == "Quick check-in" for a in self.slack.of("chat.postMessage"))


@pytest.fixture
def e():
    return Env().start()


def test_full_lifecycle(e):
    assert e.inc["state"] == "open" and e.inc["jira_key"] == "SEC-7"
    assert e.slack.of("conversations.create")[0]["name"] == "sir-7-phishing-channel-wave"
    assert len(e.slack.of("conversations.invite")) == 2 and e.slack.of("pins.add")
    assert "12 users clicked" in e.slack.said() and "<!channel>" not in e.slack.said()
    ts = e.say("Isolated host <@U1> password=hunter2 AKIAABCDEFGHIJKLMNOP")
    e.say("// off the record")
    e.event(type="reaction_added", reaction="pushpin", user="U1", item={"type": "message", "channel": "CINC", "ts": ts})
    e.later(6)
    c = e.http.comments()
    assert len(c) == 1 and "Ben:" in c[0] and "Isolated host @Ana" in c[0]
    assert "hunter2" not in c[0] and "AKIA" not in c[0] and "off the record" not in c[0]
    e.later(55)
    assert "SEV2 status" in e.slack.said() and e.slack.said("CSTAKE") == ""  # nothing leaves without a person
    e.click("share_status")
    e.submit("status_modal", {"text": {"value": "Edited status"}}, 1)
    assert "Edited status" in e.slack.said("CSTAKE")
    e.click("resolve"); e.click("resolve")
    assert e.inc["state"] == "review" and e.slack.said().count("Drafting the post-mortem") == 1
    e.click("archive")
    assert e.inc["state"] == "review"  # must be shared first
    e.click("edit_pm")
    assert len(e.slack.of("views.open")[-1]["view"]["blocks"]) == 8
    e.submit("pm_modal", {k: {"value": f"final {k}"} for k, _ in SECTIONS}, 1)
    e.click("share_pm")
    assert "https://j/browse/SEC-7" in e.slack.said("CSTAKE") and "final whys" not in e.slack.said()
    sent = [k for _, u, k in e.http.calls if u.endswith("/attachments")]
    assert b"final whys" in sent[0]["files"]["file"][1]
    e.click("archive")
    assert e.inc["state"] == "archived" and len(e.slack.of("conversations.archive")) == 1
    assert e.http.calls[-1][2]["json"] == {"transition": {"id": "31"}}


def test_ticket_stays_short(e):
    """The fake Jira rejects any comment that is not internal."""
    for i in range(4):
        e.say(f"note {i} :pushpin:"); e.later(6); e.cmd("status")
    e.cmd("resolve")
    log, status = e.http.comments()
    assert all(f"note {i}" in log for i in range(4)) and ":pushpin:" not in log and "\U0001F4CC" in log
    assert "Latest status report" in status
    assert all(n["key"] for n in e.store.notes(1))


def test_nudge_only_when_quiet_and_backs_off(e):
    for _ in range(5):
        e.say("busy", dt=1200); e.wf.tick()
    assert e.nudges() == 0
    e.later(44); assert e.nudges() == 0
    e.later(1); assert e.nudges() == 1
    e.later(45); assert e.nudges() == 1
    e.later(45); assert e.nudges() == 2
    e.click("no_change")
    assert e.inc["nudges"] == 0 and "still working" in e.store.notes(1)[-1]["text"]
    e.click("snooze_1"); e.later(50); assert e.nudges() == 2
    e.later(11); assert e.nudges() == 3


def test_bot_messages_do_not_reset_quiet_timer(e):
    before = e.inc["last_activity"]
    e.say("alert", bot_id="B9")
    assert e.inc["last_activity"] == before and not e.store.notes(1)


def test_jira_down_keeps_notes_and_blocks_archive():
    e = Env(); e.http.down = True; e.start()
    assert e.inc["state"] == "open" and e.inc["jira_key"] is None
    e.say("important"); e.later(6); e.later(6)
    assert e.slack.said().count("can't write to Jira") == 1
    e.cmd("close false positive")
    assert e.inc["state"] == "open" and not e.slack.of("conversations.archive")
    e.http.down = False; e.later(1)
    assert e.inc["jira_key"] == "SEC-7" and "important" in e.http.comments()[0]
    e.cmd("close false positive")
    assert e.inc["state"] == "archived"


def test_edits_and_deletes(e):
    a = e.say("host A"); b = e.say("oops")
    def edit(ts, old, new):
        e.t[0] += 1
        e.event(subtype="message_changed", ts=f"{e.t[0]:.6f}", message={"ts": ts, "user": "U2", "text": new}, previous_message={"text": old})
    edit(a, "host A", "host B")
    e.event(subtype="message_deleted", ts="1", deleted_ts=b)
    e.later(6)
    assert "host B" in e.http.comments()[0] and "host A" not in e.http.comments()[0] and "oops" not in e.http.comments()[0]
    edit(a, "host B", "host B")  # link preview
    e.later(6); assert len(e.http.comments()) == 1
    edit(a, "host B", "host C"); e.later(6)
    assert len(e.http.comments()) == 1 and "corrects the note" in e.http.comments()[0]


def test_backfill_after_downtime(e):
    ts = f"{e.t[0] + 5:.6f}"
    e.slack.history = [{"type": "message", "user": "U2", "text": "missed", "ts": ts}]
    e.wf.backfill(); e.wf.backfill()
    assert [n["text"] for n in e.store.notes(1)] == ["missed"]


def test_channel_archived_by_hand(e):
    e.say("last words"); e.slack.fail["chat.postMessage"] = "is_archived"
    e.later(60)
    assert e.inc["state"] == "archived" and "last words" in e.http.comments()[0]


def test_ai_used_and_fallback():
    good = json.dumps({k: f"ai {k} <!channel>" for k, _ in SECTIONS})
    e = Env(model=lambda s, p: f"```json\n{good}\n```").start()
    e.say("x"); e.cmd("resolve")
    assert "ai whys" in e.inc["pm"] and "AI-written draft" in e.slack.said()
    def broken(s, p): raise RuntimeError
    e = Env(model=broken).start()
    e.say("x"); e.cmd("status"); e.cmd("resolve")
    assert e.inc["state"] == "review" and "To be completed in the review" in e.inc["pm"]


def test_long_content(e):
    for _ in range(5):
        e.say("&" * 12000)
    e.later(6); e.cmd("status"); e.cmd("resolve"); e.click("share_pm")
    assert e.inc["pm_shared"] == 1
    assert sum(c.count("&") for c in e.http.comments()[:3]) >= 60000 - 100


def test_lead_reopen_and_shortcut(e):
    e.cmd("lead <@U2|ben>"); assert e.inc["lead"] == "U2"
    e.cmd("resolve"); e.cmd("reopen"); assert e.inc["state"] == "open"
    e.send({"type": "message_action", "callback_id": "incident_from_message", "trigger_id": "t", "user": {"id": "U1"},
            "team": {"id": "T"}, "channel": {"id": "C9"}, "message": {"ts": "5.5", "text": "EDR alert", "attachments": [{"text": "host-1"}]}})
    assert "host-1" in json.dumps(e.slack.of("views.open")[-1])
    e.cmd("Ransomware on fs1", channel="COTHER")
    assert "Ransomware on fs1" in json.dumps(e.slack.of("views.open")[-1])


def test_redaction_keeps_indicators():
    ioc = "sha256 " + "a1" * 32 + " from 10.0.0.5 and hxxp://evil[.]com"
    assert text.redact(ioc) == ioc
    for s in ("api_key: abc123", '"password": "a b c"', "DB_PASSWORD=zzz", "ghp_" + "a" * 36,
              "-----BEGIN RSA PRIVATE KEY-----\nMII\n-----END RSA PRIVATE KEY-----"):
        assert "[REDACTED]" in text.redact(s)
        assert "a b c" not in text.redact(s) and "zzz" not in text.redact(s)


def test_share_failure_is_reported(e):
    e.say("x"); e.cmd("status")
    real = e.slack.api_call
    def call(method, **kw):
        if (kw.get("json") or kw.get("params") or {}).get("channel") == "CSTAKE":
            raise SlackApiError("x", {"ok": False, "error": "not_in_channel"})
        return real(method, **kw)
    e.slack.api_call = call
    e.submit("status_modal", {"text": {"value": "s"}}, 1)
    assert "Not shared" in e.slack.said() and "shared this status" not in e.slack.said()


def test_restart_while_drafting(e):
    e.store.move(1, "open", "review"); e.store.set(1, resolved=e.t[0])
    e.later(11)
    assert e.inc["pm"] and "Post-mortem draft" in e.slack.said()


def test_status_card():
    seen = []
    def model(system, prompt):
        seen.append(prompt)
        return json.dumps({"containment": "Partly contained, agent is off", "impacted": "212 confirmed, 38 possible",
                           "data": "Names <!channel>", "intent": "Deliberate, hidden text in 4 tickets",
                           "teams": ["Security", "Legal"], "next": "Confirm\nthe 38 records"})
    e = Env(model=model).start()
    e.say("first"); e.cmd("status"); e.say("reply in thread", dt=7200, thread_ts="1.1"); e.cmd("status")
    assert "first" in seen[1] and "reply in thread" in seen[1]  # the card covers the whole incident
    card = e.slack.of("chat.postMessage")[-1]["blocks"][1]["text"]["text"]
    print(card)
    assert card.split("\n") == [
        "*Time elapsed:* 2h", "*Containment:* :large_yellow_circle: Partly contained, agent is off",
        "*Number impacted:* 212 confirmed, 38 possible", "*Data involved:* Names &lt;!channel&gt;",
        "*Deliberate or accidental:* Deliberate, hidden text in 4 tickets", "*Teams involved:* Security, Legal",
        "*Next action:* Confirm the 38 records"]
    e.click("share_status", 2)
    e.submit("status_modal", {"text": {"value": "Containment: Not contained, x"}}, 2)
    assert ":red_circle: Not contained" in e.slack.said("CSTAKE")


def test_postmortem_goes_to_people_who_worked_it(e):
    e.say("Disabled <@U9>, asked <@U2> to check logs", user="U1")
    e.say("Logs pulled"); e.say("<@U9> logged in from two places"); e.say("// secret chat", user="U4")
    e.cmd("resolve")
    assert "Sharing sends the link by DM to: *Ana, Ben*" in e.slack.said()
    assert e.slack.said("U2") == ""
    e.click("share_pm")
    assert "Post-mortem" in e.slack.said("U1") and "Post-mortem" in e.slack.said("U2")
    assert e.slack.said("U9") == "" and e.slack.said("U4") == ""  # only talked about, or off the record
    assert "shared this with 2 people by DM and the stakeholder channel" in e.slack.said()


def test_old_draft_without_people_section(e):
    e.cmd("resolve")
    pm = json.loads(e.inc["pm"]); del pm["people"]; e.store.set(1, pm=json.dumps(pm))
    e.click("edit_pm"); e.click("share_pm")
    assert e.inc["pm_shared"] == 1


def test_only_channel_manager_archives(e):
    e.say("x"); e.cmd("resolve")
    assert "That's a wrap" not in e.slack.said()
    e.click("share_pm")
    assert "Thank you <@U1> and <@U2> for" in e.slack.said()
    e.click("archive", user="U2")
    assert e.inc["state"] == "review" and "Only the channel manager" in e.slack.of("chat.postEphemeral")[0]["text"]
    e.wf.cfg.channel_managers = ["U2"]
    e.click("archive", user="U1"); assert e.inc["state"] == "review"
    e.click("archive", user="U2"); assert e.inc["state"] == "archived"


def test_lead_handover_during_review(e):
    e.cmd("resolve"); e.click("share_pm"); e.cmd("lead <@U2|ben>")
    e.click("archive", user="U2"); assert e.inc["state"] == "archived"


def test_confluence_page():
    e = Env(confluence_space="SEC").start()
    e.say("x &lt;script&gt; &amp; y"); e.cmd("resolve")
    assert e.http.page["title"].startswith("DRAFT SEC-7 ") and "&lt;script&gt; &amp; y" in e.http.html
    assert __import__("xml.dom.minidom").dom.minidom.parseString(f"<r xmlns:ac='a'>{e.http.html}</r>")
    assert "https://j/wiki/spaces/SEC/pages/55" in e.slack.said() and "Why did this happen" not in e.slack.said()
    e.http.html = "<p>edited by a person</p>"
    e.submit("pm_modal", {k: {"value": "stale"} for k, _ in SECTIONS}, 1)
    assert "wasn't saved" in e.slack.said()
    e.click("open_page"); e.click("share_pm")
    assert e.http.page["title"].startswith("SEC-7 ") and e.http.page["version"]["number"] == 2
    assert e.http.html == "<p>edited by a person</p>"
    assert "pages/55" in e.slack.said("CSTAKE") and "pages/55" in e.slack.said("U1") and "pages/55" in e.http.comments()[-1]
    e.click("archive"); assert e.inc["state"] == "archived"


def test_confluence_failure_falls_back_to_jira():
    e = Env(confluence_space="SEC"); e.http.wiki_down = True; e.start()
    e.say("x"); e.cmd("resolve"); e.click("share_pm")
    assert "using Jira instead" in e.slack.said() and "browse/SEC-7" in e.slack.said("U1") and e.inc["pm_shared"] == 1


def test_no_link_no_share(e):
    e.cmd("resolve"); e.http.down = True; e.click("share_pm")
    assert "Not shared" in e.slack.said() and e.slack.said("CSTAKE") == "" and not e.inc["pm_shared"]


def test_old_database_is_upgraded(tmp_path):
    import sqlite3
    from store import SCHEMA
    db = sqlite3.connect(tmp_path / "a.db"); db.executescript(SCHEMA); db.execute("INSERT INTO incidents(title) VALUES('old')"); db.commit(); db.close()
    s = Store(str(tmp_path / "a.db")); s = Store(str(tmp_path / "a.db"))
    assert s.get(1)["title"] == "old" and s.get(1)["pm_url"] is None


def test_resolve_twice_shows_the_postmortem():
    e = Env().start(); e.cmd("resolve")
    e.wf.cfg.confluence_space = "SEC"  # turned on after the incident was resolved
    e.cmd("resolve")
    assert "already resolved" in e.slack.said() and "pages/55" in e.slack.said()
    e.http.html = "edited"; e.cmd("resolve")
    assert e.http.html == "edited"


def pm_model(system, prompt):
    if "status card" in prompt:
        return "{}"
    if "risk records" in system:
        return pm_model.reworded
    return json.dumps({"summary": "It leaked. It stopped.", "impacted": "212 customers", "data": "Names",
        "contained_at": text.stamp(1_800_000_000 + 180, "%Y-%m-%d %H:%M"),
        "impact": [["Confirmed", "212 records"]], "whys": [["What let it read | everything?", "To discuss"]],
        "gaps": [["Agent reads the whole CRM", "One bad ticket exposes everyone", "Limit it"], ["Key is in <config>", "It can leak", "Use a vault"]],
        "actions": [["Strip text", "ENG", ""]], "went_well": [["DLP caught it"]],
        "timeline": [["01-15 08:00", "Detect", "Alert"]], "people": [["Legal", "Notices"]]})


pm_model.reworded = "{}"


def decide(e, gap="1", decision="accept", **kw):
    v = {"gap": {"selected_option": {"value": gap}}, "risk": {"value": None}, "advice": {"value": None}, "decision": {"selected_option": {"value": decision}},
         "detail": {"value": "Read access is needed until Q3"}, "instead": {"value": "Monthly audit"}, "owner": {"value": "Dana Lee"}, "dept": {"value": "Customer Support"},
         "slack": {"selected_user": "U2"}, "review": {"selected_date": None}, **kw}
    e.submit("decision_modal", v, 1)


def reviewing(**cfg):
    e = Env(model=pm_model, confluence_space="SEC", risk_project="RISK", security_team="EIS", **cfg).start()
    e.say("x", dt=600); e.cmd("resolve")
    return e


def parses(xml):
    __import__("xml.dom.minidom").dom.minidom.parseString(f"<r xmlns:ac='a'>{xml}</r>")


def test_page_layout():
    e = reviewing(); h = e.http.html; parses(h)
    assert h.count("WAITING") == 2 and "<p>3m</p>" in h and ">SEC-7</a>" in h
    assert 'ac:name="title">Full timeline (1 events)' in h and "Key is in &lt;config&gt;" in h
    assert h.index("At a glance") < h.index("Decisions") < h.index("Why did this happen") < h.index("Full timeline")


def test_accept_risk():
    e = reviewing()
    e.click("decide"); view = e.slack.of("views.open")[-1]["view"]
    assert [o["value"] for o in view["blocks"][0]["element"]["options"]] == ["1", "2", "new"]
    e.http.html = e.http.html.replace("<h2>Decisions</h2>", '<h2 local-id="q">Decisions</h2><p>typed by a person</p>').replace("<td><p><strong>R1", '<td data-x="1"><p local-id="z"><strong>R1')
    decide(e); h = e.http.html; parses(h)
    risk = e.http.issues[1]
    for kept in ("Limit it", "One bad ticket exposes everyone", "Read access is needed until Q3", "Monthly audit"):
        assert kept in h and kept in json.dumps(risk)  # the recommendation stays next to the reason
    assert "<strong>Not doing:</strong> Limit it</p>" in h and "*Instead:* Monthly audit" in e.slack.said()
    assert "EIS recommends" in h and "EIS raised this risk and recommended fixing it. Customer Support chose to accept it" in json.dumps(risk)
    assert risk["project"]["key"] == "RISK" and risk["duedate"] == "2028-01-15" and "Dana Lee, Customer Support" in json.dumps(risk)
    assert any(u.endswith("/issueLink") and k["json"]["outwardIssue"] == {"key": "RISK-8"} for _, u, k in e.http.calls)
    assert "typed by a person" in h and h.count("RISK ACCEPTED") == 1 and h.count("WAITING") == 1 and "RISK-8" in h
    decide(e, gap="2", decision="fix", owner={"value": None}, dept={"value": None})
    assert len(e.http.issues) == 2 and "WILL FIX" in e.http.html
    decide(e, gap="new", risk={"value": "Vendor access"}, advice={"value": "Remove it"}); assert ">R3<" in e.http.html
    decide(e, decision="fix")  # changed their mind
    assert "The department will fix this instead" in e.http.comments("RISK-8")[-1] and len(e.http.issues) == 3
    e.cmd("reopen"); e.cmd("resolve"); h = e.http.html
    assert "Vendor access" in h and ">R4<" in h and h.count(">R1<") == 1


def test_accept_needs_a_name_and_a_date_within_a_year():
    e = reviewing()
    for bad in ({"instead": {"value": ""}}, {"owner": {"value": " "}}, {"dept": {"value": None}}, {"review": {"selected_date": "2031-01-01"}},
                {"review": {"selected_date": "2020-01-01"}}, {"gap": "new"}):
        decide(e, **bad)
    assert len(e.http.issues) == 1 and not e.store.decisions(1)


def test_risk_survives_outages_and_missing_due_date():
    e = reviewing(); e.http.down = True; decide(e)
    assert "I'll keep trying" in e.slack.said()
    e.http.down, e.http.wiki_down = False, True; e.later(1); e.later(1)
    assert len(e.http.issues) == 2 and e.store.decisions(1)[0]["pushed"] == 2  # not created twice
    e.click("share_pm"); e.click("archive"); assert e.inc["state"] == "review"
    e.http.wiki_down = False; e.click("archive")
    assert e.inc["state"] == "archived" and "RISK-8" in e.http.html and not e.http.comments("RISK-8")
    e = reviewing(); e.http.reject = "duedate"; decide(e)
    assert "duedate" not in e.http.issues[1] and "2028-01-15" in json.dumps(e.http.issues[1])


def test_annual_check_in():
    e = reviewing(); decide(e); e.click("share_pm"); e.click("archive"); assert e.inc["state"] == "archived"
    e.later(60 * 24 * 340); assert "check-in due" not in e.slack.said("U2")
    e.later(60 * 24 * 15); e.later(1)
    owner, recorder = e.slack.said("U2"), e.slack.said("U1")
    assert owner.count("*Annual audit check-in due") == 1 and "risk_renew" in owner and "Limit it" in owner and "Agreed to do instead:* Monthly audit" in owner
    assert "I've asked them in Slack" in recorder and "risk_renew" not in recorder  # security does not answer for them
    e.click("risk_renew", user="U2"); e.click("risk_renew", user="U2")
    assert e.slack.said("U2").count("another year") == 1 and e.store.decisions(1)[0]["review"] == "2029-01-04" and "2029-01-04" in e.http.html
    assert "still accepts this risk" in e.http.comments("RISK-8")[-1] and "Answered by Dana Lee." in e.http.comments("RISK-8")[-1]
    e.later(60 * 24 * 355); e.click("risk_fix", user="U2")
    assert "will now fix" in e.http.comments("RISK-8")[-1] and "WILL FIX" in e.http.html
    e.later(60 * 24 * 400); assert e.slack.said("U2").count("*Annual audit check-in due") == 2


def test_check_in_without_owner_on_slack():
    e = reviewing(); decide(e, slack={"selected_user": None}); e.later(60 * 24 * 355)
    assert "please ask them" in e.slack.said("U1") and "risk_renew" in e.slack.said("U1")
    e.click("risk_renew", user="U1")
    assert "Answered by Dana Lee, recorded by Ana." in e.http.comments("RISK-8")[-1]


def test_notes_field():
    e = Env(jira_notes_field="incident notes").start()
    e.say("hello"); e.later(6)
    put = [k["json"] for m, u, k in e.http.calls if m == "PUT" and u.endswith("/issue/SEC-7")]
    assert "hello" in json.dumps(put[0]["fields"]["customfield_1"]) and not e.http.comments()
    for _ in range(4):
        e.say("&" * 12000)
    e.later(6); assert len(e.http.comments()) == 1  # over the field's limit
    e = Env(jira_notes_field="nope").start(); e.say("hello"); e.later(6); e.later(6)
    assert "hello" in e.http.comments()[0] and e.slack.said().count("can't write to the Jira field") == 1


def test_draft_as_file_has_decisions(e):
    e.cmd("resolve"); decide(e, gap="new", risk={"value": "Old VPN"}, advice={"value": "Retire it"}); e.click("share_pm")
    md = [k for _, u, k in e.http.calls if u.endswith("/attachments")][-1]["files"]["file"][1].decode()
    assert "| R1 | Old VPN | Retire it | RISK ACCEPTED. Not doing: Retire it. Because: Read access is needed until Q3. Instead: Monthly audit |" in md and "Dana Lee" in md


def test_business_terms(monkeypatch):
    blunt = {"detail": {"value": "takes too much time"}, "instead": {"value": "audit 50 emails a month"}}
    monkeypatch.setattr(pm_model, "reworded", json.dumps({"reason": "The overhead on the team is too great at this time.",
                                                          "instead": "Audit 500 emails each month."}))
    e = reviewing(); decide(e, **blunt)
    d = e.store.decisions(1)[0]
    assert d["detail"].startswith("The overhead") and d["instead"] == "audit 50 emails a month"  # a changed number is refused
    assert "takes too much time" not in e.http.html and "takes too much time" not in json.dumps(e.http.issues) + e.slack.said()
    assert "*You typed:* takes too much time" in e.slack.of("chat.postEphemeral")[0]["text"]
    monkeypatch.setattr(pm_model, "reworded", "broken")
    e = reviewing(); decide(e, **blunt)
    assert e.store.decisions(1)[0]["detail"] == "takes too much time" and not e.slack.of("chat.postEphemeral")


def test_buttons_never_fail_silently():
    e = reviewing(); e.store.set(1, pm=None); e.click("decide")
    assert "still writing" in e.slack.of("chat.postEphemeral")[-1]["text"]
    e = reviewing(); e.cmd("reopen"); e.click("decide")
    assert "open again" in e.slack.of("chat.postEphemeral")[-1]["text"] and not e.slack.of("views.open")
    decide(e); assert "wasn't saved" in e.slack.said("U1") and not e.store.decisions(1)
    e = reviewing(); e.slack.fail["views.open"] = "invalid_arguments"
    e.app.dispatch(BoltRequest(mode="socket_mode", body={"type": "block_actions", "user": {"id": "U1"}, "team": {"id": "T"}, "trigger_id": "t",
        "channel": {"id": "CINC"}, "message": {"ts": "1.1"}, "actions": [{"type": "button", "action_id": "decide", "block_id": "b", "value": "1"}]}))
    assert "didn't work (invalid_arguments)" in e.slack.said("U1")


def test_late_click_gets_a_new_button():
    e = reviewing(); e.slack.fail["views.open"] = "expired_trigger_id"; e.click("decide")
    again = e.slack.of("chat.postEphemeral")[-1]["blocks"][1]["elements"][0]
    assert (again["action_id"], again["value"]) == ("decide", "1")
    del e.slack.fail["views.open"]; e.click(again["action_id"], again["value"])
    assert e.slack.of("views.open")[-1]["view"]["callback_id"] == "decision_modal"


def test_catching_up_does_not_rewrite_saved_notes(e):
    for i in range(20):
        e.say(f"n{i}")
    e.slack.history = [{"type": "message", "user": "U2", "text": n["text"], "ts": n["ts"]} for n in e.store.notes(1)]
    e.wf.sync(1); writes = []
    real = e.store.run
    e.store.run = lambda sql, *a: (writes.append(sql), real(sql, *a))[1]
    e.wf.backfill(); e.wf.sync(1)
    assert len(writes) <= 2


def test_only_one_copy(monkeypatch):
    import app
    monkeypatch.setenv("LOCK_PORT", "47699")
    first = app.only_copy()
    with pytest.raises(SystemExit, match="already running"):
        app.only_copy()
    first.close(); app.only_copy().close()


def test_table_widths_match_columns():
    import re
    e = reviewing()
    for tb in re.findall(r"<table.*?</table>", e.http.html, re.S):
        assert tb.count("<col ") == len(re.findall(r"<t[hd]>", re.search(r"<tr.*?</tr>", tb, re.S)[0]))
    decide(e, gap="2", decision="fix", review={"selected_date": "2027-02-01"})
    assert "<p>Fix by 2027-02-01</p>" in e.http.html
    decide(e, advice={"value": "Limit it\n\nWhy: exposure"})
    assert "<p></p><p><strong>Why" not in e.http.html
    assert "<p>Annual check-in 2028-01-15</p>" in e.http.html


def test_reports_in_with_no_incident_open():
    e = Env()
    e.wf.tick(); e.t[0] += 30; e.wf.tick()
    row = e.store.q("SELECT * FROM heartbeat")[0]
    assert (row["since"], row["at"]) == (e.t[0] - 30, e.t[0])


def test_remembers_who_shared(e):
    e.cmd("resolve"); e.click("share_pm", user="U2")
    assert [(r["kind"], r["uid"]) for r in e.store.q("SELECT * FROM shares")] == [("post-mortem", "U2")]


def test_health_check(tmp_path):
    import health
    from store import Store
    path = str(tmp_path / "x.db")
    assert not health.check(path)[0]  # never started
    store = Store(path)
    assert not health.check(path)[0]  # started, but hasn't checked in
    store.beat(1000)
    assert health.check(path, 1060)[0]
    assert not health.check(path, 2000)[0]  # stuck
