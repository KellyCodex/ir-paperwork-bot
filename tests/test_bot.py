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
    def __init__(self):
        self.calls, self.down, self.auth, self.headers = [], False, None, {}
        self.page, self.wiki_down = None, False

    def request(self, method, url, **kw):
        ok = not self.down
        if ok:
            self.calls.append((method, url, kw))
        if "/wiki/" in url and self.wiki_down:
            ok = False
        if ok and method in ("POST", "PUT") and "/pages" in url:
            self.page = {**kw["json"], "version": kw["json"].get("version", {"number": 1})}
        body = {"key": "SEC-7", "transitions": [{"id": "31", "name": "Done"}], "results": [{"id": "9"}], "id": "55",
                "_links": {"webui": "/spaces/SEC/pages/55"}}
        if self.page:
            body.update(title=self.page["title"], version=self.page["version"], body={"storage": self.page["body"]})
        return type("R", (), {"ok": ok, "status_code": 200 if ok else 503, "text": "down", "content": b"x",
                              "json": lambda s: body})()

    def comments(self):
        return [json.dumps(k["json"], ensure_ascii=False) for m, u, k in self.calls if u.endswith("/comment")]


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
    assert e.slack.of("conversations.create")[0]["name"] == "sir-1-phishing-channel-wave"
    assert len(e.slack.of("conversations.invite")) == 2 and e.slack.of("pins.add")
    assert "12 users clicked" in e.slack.said() and "<!channel>" not in e.slack.said()
    ts = e.say("Isolated host <@U1> password=hunter2 AKIAABCDEFGHIJKLMNOP")
    e.say("// off the record")
    e.event(type="reaction_added", reaction="pushpin", user="U1", item={"type": "message", "channel": "CINC", "ts": ts})
    e.later(6)
    c = e.http.comments()
    assert len(c) == 1 and "Ben: Isolated host @Ana" in c[0]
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
    assert "https://j/browse/SEC-7" in e.slack.said("CSTAKE") and "final root_cause" not in e.slack.said()
    sent = [k for _, u, k in e.http.calls if u.endswith("/attachments")]
    assert b"final root_cause" in sent[0]["files"]["file"][1]
    e.click("archive")
    assert e.inc["state"] == "archived" and len(e.slack.of("conversations.archive")) == 1
    assert e.http.calls[-1][2]["json"] == {"transition": {"id": "31"}}


def test_every_jira_comment_is_internal(e):
    e.say("a"); e.later(6); e.cmd("status"); e.cmd("resolve")
    assert len(e.http.comments()) >= 2
    assert all('"sd.public.comment", "value": {"internal": true}' in c for c in e.http.comments())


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
    assert "corrects the note" in e.http.comments()[1]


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
    assert "ai root_cause" in e.inc["pm"] and "AI-written draft" in e.slack.said()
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
    assert e.http.page["title"].startswith("DRAFT SIR-1 ") and "&lt;script&gt; &amp; y" in e.http.page["body"]["value"]
    assert __import__("xml.dom.minidom").dom.minidom.parseString(f"<r>{e.http.page['body']['value']}</r>")
    assert "https://j/wiki/spaces/SEC/pages/55" in e.slack.said() and "Root cause" not in e.slack.said()
    e.http.page["body"]["value"] = "<p>edited by a person</p>"
    e.submit("pm_modal", {k: {"value": "stale"} for k, _ in SECTIONS}, 1)
    assert "wasn't saved" in e.slack.said()
    e.click("open_page"); e.click("share_pm")
    assert e.http.page["title"].startswith("SIR-1 ") and e.http.page["version"]["number"] == 2
    assert e.http.page["body"]["value"] == "<p>edited by a person</p>"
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
    e.http.page["body"]["value"] = "edited"; e.cmd("resolve")
    assert e.http.page["body"]["value"] == "edited"
