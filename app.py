"""Slack wiring. Run with: python app.py"""
import json
import logging
import os
import re
import threading
import time
from datetime import date, timedelta

from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler
from slack_sdk.http_retry.builtin_handlers import RateLimitErrorRetryHandler

from ai import COLUMNS, SECTIONS, Writer, make_model
from config import Config
from jira import Jira
from store import Store
from text import clean
from workflow import Workflow

log = logging.getLogger("ir-paperwork-bot")
HELP = """*In an incident channel*
`/incident status`  write a status report now
`/incident lead @name`  hand over the lead
`/incident resolve`  end the incident and draft the post-mortem
`/incident reopen`  go back to working the incident
`/incident close <reason>`  close a false positive, no post-mortem
*Anywhere else*
`/incident [title]`  open a new incident"""


def plain(s):
    return {"type": "plain_text", "text": s}


def field(block, label, element, optional=False, hint=None):
    f = {"type": "input", "block_id": block, "label": plain(label), "optional": optional,
         "element": {**element, "action_id": "v"}}
    return {**f, "hint": plain(hint)} if hint else f


def option(text, value):
    return {"text": plain(text if len(text) <= 75 else text[:72] + "..."), "value": str(value)}


def decision_view(gaps, iid, team):
    """gaps: {number: (state, cells)} from Workflow.gaps()."""
    opts = [option(f"{c[0]}: {c[1]}", n) for n, (state, c) in gaps.items()][:99] + [option("Something else", "new")]
    first = next((o for o, (state, _) in zip(opts, gaps.values()) if state == "open"), opts[-1])
    return modal("decision_modal", "Record a decision", "Save", [
        field("gap", "Which risk?", {"type": "static_select", "options": opts, "initial_option": first}),
        field("risk", "If it's something else, what is the risk?", text_input("", False, 200), True),
        field("advice", f"What does {team} recommend, and why?", text_input("", True, 1000), True,
              "Leave blank to keep the recommendation already on the page."),
        field("decision", "What did the department decide?", {"type": "radio_buttons", "options": [
            option("Fix it", "fix"), option("Accept the risk and turn down the recommendation", "accept")]}),
        field("detail", "Their plan to fix it, or why they're turning it down", text_input("", True, 1500)),
        field("instead", "If they're accepting it, what will they do instead?", text_input("", True, 1000), True,
              'For example, "Monthly audit of outbound email". If nothing, write "Nothing".'),
        field("owner", "Department risk owner", text_input("", False, 80), True,
              "The person in the department who made this call. Required to accept a risk. Confirm with them first."),
        field("dept", "Department", text_input("", False, 80), True),
        field("slack", "Their Slack account", {"type": "users_select"}, True, "They get the annual audit check-in."),
        field("review", "Fix by, or annual audit check-in", {"type": "datepicker"}, True,
              "For an accepted risk, leave blank for a year from today.")], str(iid))


def modal(callback, title, submit, blocks, meta=""):
    return {"type": "modal", "callback_id": callback, "title": plain(title), "submit": plain(submit),
            "close": plain("Cancel"), "private_metadata": meta, "blocks": blocks}


def text_input(initial="", multiline=True, limit=3000):
    e = {"type": "plain_text_input", "multiline": multiline, "max_length": limit}
    return {**e, "initial_value": initial[:limit]} if initial else e


def open_view(user, title="", known="", meta=""):
    sev = [{"text": plain(t), "value": v} for v, t in
           (("SEV1", "SEV1: critical"), ("SEV2", "SEV2: major"), ("SEV3", "SEV3: minor"))]
    return modal("open_modal", "New incident", "Open", [
        field("title", "What's happening?", text_input(title, False, 150)),
        field("severity", "Severity", {"type": "static_select", "options": sev, "initial_option": sev[1]}),
        field("known", "What do you know so far?", text_input(known), True),
        field("lead", "Lead", {"type": "users_select", "initial_user": user}),
        field("invite", "Who else should join?", {"type": "multi_users_select"}, True)], meta)


def build(app, wf):
    store = wf.store

    @app.command("/incident")
    def command(ack, body, client, respond):
        ack()
        inc = store.by_channel(body["channel_id"])
        word, _, rest = body.get("text", "").strip().partition(" ")
        uid = body["user_id"]
        if not inc:
            if word == "help":
                return respond(HELP)
            return client.views_open(trigger_id=body["trigger_id"], view=open_view(uid, clean(body.get("text", ""), wf.name)))
        iid, word, rest = inc["id"], word.lower(), rest.strip()
        lead = re.match(r"<@([UW][A-Z0-9]+)", rest)
        if word == "status" and inc["state"] == "open":
            wf.status(iid)
        elif word == "lead" and lead:
            wf.set_lead(iid, lead[1])
        elif word == "resolve" and inc["state"] == "review":
            if not inc["pm"]:
                return respond("This incident is already resolved. I'm still writing the post-mortem.")
            if not inc["pm_url"]:
                wf.publish(iid)
            wf.show_pm(iid, "This incident is already resolved. Here's its post-mortem.")
        elif word == "resolve":
            wf.resolve(iid, uid)
        elif word == "reopen":
            wf.reopen(iid, uid)
        elif word == "close" and rest and inc["state"] == "open":
            wf.close(iid, uid, rest)
        else:
            respond(HELP)

    @app.shortcut("incident_from_message")
    def from_message(ack, body, client):
        ack()
        m = body["message"]
        parts = [m.get("text", "")] + [a.get("text") or a.get("fallback", "") for a in m.get("attachments", [])]
        client.views_open(trigger_id=body["trigger_id"], view=open_view(
            body["user"]["id"], known=wf.tidy("\n".join(p for p in parts if p)),
            meta=json.dumps([body["channel"]["id"], m["ts"]])))

    @app.view("open_modal")
    def opened(ack, body, view):
        ack()
        v = {k: x["v"] for k, x in view["state"]["values"].items()}
        wf.open(v["title"]["value"], v["severity"]["selected_option"]["value"], v["known"].get("value") or "Nothing yet.",
                v["lead"].get("selected_user") or body["user"]["id"], body["user"]["id"], v["invite"].get("selected_users") or [],
                json.loads(view["private_metadata"]) if view.get("private_metadata") else None)

    @app.event("message")
    def message(event):
        wf.on_message(event)

    @app.event("reaction_added")
    def pinned(event):
        wf.on_pin(event, True)

    @app.event("reaction_removed")
    def unpinned(event):
        wf.on_pin(event, False)

    def on(action, fn):
        @app.action(action)
        def handler(ack, body):
            ack()
            fn(int(body["actions"][0]["value"]), body["user"]["id"])

    def answer_nudge(action, fn):
        """Like on(), and removes the buttons so nobody answers twice."""
        @app.action(action)
        def handler(ack, body, client):
            ack()
            client.chat_update(channel=body["channel"]["id"], ts=body["message"]["ts"], text="Check-in answered.", blocks=[])
            fn(int(body["actions"][0]["value"]), body["user"]["id"])

    on("status_now", lambda i, u: wf.status(i))
    on("resolve", wf.resolve)
    on("share_pm", wf.share_pm)
    on("archive", wf.archive)
    answer_nudge("no_change", lambda i, u: wf.update(i, u, "No change, still working on it."))
    answer_nudge("snooze_1", lambda i, u: wf.snooze(i, 1, u))
    answer_nudge("snooze_8", lambda i, u: wf.snooze(i, 8, u))

    answer_nudge("risk_renew", lambda d, u: wf.check_in(d, u, False))
    answer_nudge("risk_fix", lambda d, u: wf.check_in(d, u, True))

    @app.action("add_update")
    def add_update(ack, body, client):
        ack()
        client.views_open(trigger_id=body["trigger_id"], view=modal(
            "update_modal", "Quick update", "Post", [field("text", "What's new?", text_input())], body["actions"][0]["value"]))

    @app.view("update_modal")
    def updated(ack, body, view):
        ack()
        wf.update(int(view["private_metadata"]), body["user"]["id"], view["state"]["values"]["text"]["v"]["value"])

    @app.action("share_status")
    def share_status(ack, body, client):
        ack()
        sid = body["actions"][0]["value"]
        text = store.q("SELECT text FROM statuses WHERE id=?", sid)[0]["text"]
        client.views_open(trigger_id=body["trigger_id"], view=modal(
            "status_modal", "Share status", "Share", [field("text", "Stakeholders will see this", text_input(text))], sid))

    @app.view("status_modal")
    def status_shared(ack, body, view):
        ack()
        wf.share_status(int(view["private_metadata"]), view["state"]["values"]["text"]["v"]["value"], body["user"]["id"])

    @app.action("decide")
    def decide(ack, body, client):
        ack()
        inc = store.get(int(body["actions"][0]["value"]))
        if inc["pm"]:
            client.views_open(trigger_id=body["trigger_id"], view=decision_view(wf.gaps(inc), inc["id"], wf.cfg.security_team))

    @app.view("decision_modal")
    def decided(ack, body, view):
        v = {k: x["v"] for k, x in view["state"]["values"].items()}
        txt = lambda k: (v[k].get("value") or "").strip()
        gap, decision = v["gap"]["selected_option"]["value"], v["decision"]["selected_option"]["value"]
        today, review, errors = date.fromtimestamp(wf.now()), v["review"].get("selected_date"), {}
        if gap == "new" and not txt("risk"):
            errors["risk"] = "Describe the risk, or pick one from the list."
        if gap == "new" and not txt("advice"):
            errors["advice"] = "Say what you recommend, so it's on record."
        if decision == "accept":
            if not txt("instead"):
                errors["instead"] = 'Say what they will do instead. If nothing, write "Nothing".'
            review = review or (today + timedelta(days=365)).isoformat()
            if not txt("owner"):
                errors["owner"] = "Accepting a risk needs a department risk owner."
            if not txt("dept"):
                errors["dept"] = "Which department owns this risk?"
            if review > (today + timedelta(days=366)).isoformat():
                errors["review"] = "The check-in has to be within a year."
        if review and review < today.isoformat():
            errors["review"] = "Pick a date in the future."
        if errors:
            return ack(response_action="errors", errors=errors)
        ack()
        wf.decide(int(view["private_metadata"]), None if gap == "new" else int(gap), txt("risk") if gap == "new" else None,
                  txt("advice"), decision, txt("detail"), txt("instead"), txt("owner"), txt("dept"), v["slack"].get("selected_user"), review, body["user"]["id"])

    @app.action("open_page")
    def open_page(ack):
        ack()  # the button is a link, so Slack opens the page itself

    @app.action("edit_pm")
    def edit_pm(ack, body, client):
        ack()
        iid = body["actions"][0]["value"]
        pm = json.loads(store.get(int(iid))["pm"])
        client.views_open(trigger_id=body["trigger_id"], view=modal(
            "pm_modal", "Edit post-mortem", "Save", [field(k, n, text_input(pm.get(k, "")), True,
                                                       f"One per line: {' | '.join(COLUMNS[k])}" if k in COLUMNS else None)
                                                 for k, n in SECTIONS], iid))

    @app.view("pm_modal")
    def pm_saved(ack, body, view):
        ack()
        vals = view["state"]["values"]
        wf.save_pm(int(view["private_metadata"]), {k: vals[k]["v"].get("value") or "" for k, _ in SECTIONS}, body["user"]["id"])


def main():
    logging.basicConfig(level=logging.INFO)
    needed = ["SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "JIRA_URL", "JIRA_EMAIL", "JIRA_API_TOKEN", "JIRA_PROJECT"]
    missing = [n for n in needed if not os.getenv(n)]
    if missing:
        raise SystemExit("Missing settings: " + ", ".join(missing))
    cfg = Config()
    app = App(token=os.environ["SLACK_BOT_TOKEN"])
    app.client.retry_handlers.append(RateLimitErrorRetryHandler(max_retry_count=3))
    wf = Workflow(cfg, app.client, Jira(cfg), Writer(make_model()), Store(cfg.db_path))
    build(app, wf)

    def timer():
        try:
            wf.backfill()
        except Exception:
            log.exception("Backfill failed")
        while True:
            wf.tick()
            time.sleep(30)

    handler = SocketModeHandler(app, os.environ["SLACK_APP_TOKEN"])
    handler.connect()  # connect first, so nothing is missed between backfill and live events
    threading.Thread(target=timer, daemon=True).start()
    log.info("IR Paperwork Bot is running")
    try:
        while True: time.sleep(1)
    except KeyboardInterrupt:
        print("Stopped."); os._exit(0)


if __name__ == "__main__":
    main()
