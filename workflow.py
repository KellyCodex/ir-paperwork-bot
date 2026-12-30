"""The incident lifecycle: open -> notes, status, nudges -> review -> archived."""
import hashlib
import json
import logging
import re
import threading
import time
from datetime import date, timedelta

from slack_sdk.errors import SlackApiError

import page
from ai import STATUS_LABELS
from jira import JiraError
from text import clean, clip, duration, esc, redact, slug, stamp, take_pin

log = logging.getLogger("ir-paperwork-bot")
MENTION = re.compile(r"<@([UW][A-Z0-9]+)")
PM_RECIPIENTS = 5
HUMAN_SUBTYPES = (None, "file_share", "thread_broadcast")


def button(text, action, value, style=None, confirm=None):
    b = {"type": "button", "text": {"type": "plain_text", "text": text}, "action_id": action, "value": str(value)}
    if style:
        b["style"] = style
    if confirm:
        b["confirm"] = {"title": {"type": "plain_text", "text": "Are you sure?"},
                        "text": {"type": "plain_text", "text": confirm},
                        "confirm": {"type": "plain_text", "text": "Yes"}, "deny": {"type": "plain_text", "text": "Cancel"}}
    return b


def section(text):
    return {"type": "section", "text": {"type": "mrkdwn", "text": text[:3000]}}


def status_card(text):
    """Bold the labels and add a colored dot for containment."""
    out = esc(text)
    for label in STATUS_LABELS:
        out = re.sub(rf"(?m)^{label}:", f"*{label}:*", out)
    for state, dot in (("Not contained", "red"), ("Partly contained", "yellow"), ("Contained", "green")):
        out = re.sub(rf"(?mi)^(\*Containment:\*) ({state})\b",
                     rf"\1 :large_{dot}_circle: \2" if dot != "red" else r"\1 :red_circle: \2", out)
    return out


class Workflow:
    def __init__(self, cfg, slack, jira, writer, store, clock=time.time):
        self.cfg, self.slack, self.jira, self.writer, self.store, self.now = cfg, slack, jira, writer, store, clock
        self.names = {}
        self.sync_lock = threading.RLock()
        self.field_broken = False

    # ---- helpers
    def name(self, uid):
        if uid not in self.names:
            try:
                u = self.slack.users_info(user=uid)["user"]
                self.names[uid] = u.get("profile", {}).get("display_name") or u.get("real_name") or uid
            except SlackApiError:
                return uid
        return self.names[uid]

    def say(self, inc, text, blocks=None):
        return self.slack.chat_postMessage(channel=inc["channel"], text=text[:3000], blocks=blocks,
                                           unfurl_links=False, unfurl_media=False)

    def tidy(self, raw):
        return redact(clean(raw, self.name))

    def jira_ref(self, inc):
        return f"<{self.jira.link(inc['jira_key'])}|{inc['jira_key']}>" if inc["jira_key"] else "not created yet, retrying"

    # ---- open
    def open(self, title, severity, summary, lead, opener, invite=(), source=None):
        title, summary = self.tidy(title), self.tidy(summary)
        if source:
            try:
                summary += "\nSource message: " + self.slack.chat_getPermalink(
                    channel=source[0], message_ts=source[1])["permalink"]
            except SlackApiError:
                pass
        t = self.now()
        iid = self.store.run(
            "INSERT INTO incidents(title,severity,summary,lead,opener,created,last_activity,last_sync,last_status) "
            "VALUES(?,?,?,?,?,?,?,?,?)", title, severity, summary, lead, opener, t, t, t, t).lastrowid
        try:  # ticket first, so the channel can carry the same number
            self.store.set(iid, jira_key=self.jira.create(title, severity, self.ticket_text(summary, lead)))
        except JiraError as e:
            log.error("Incident %s: %s", iid, e)  # create_ticket() below retries and tells the channel
        key = self.store.get(iid)["jira_key"]
        base = f"sir-{key.split('-')[-1] if key else f'pending-{iid}'}-{slug(title)}"
        try:
            try:
                ch = self.slack.conversations_create(name=base, is_private=self.cfg.private)
            except SlackApiError as e:
                if e.response["error"] != "name_taken":
                    raise
                ch = self.slack.conversations_create(name=f"{base}-{int(t) % 100000}", is_private=self.cfg.private)
        except SlackApiError as e:
            self.store.set(iid, state="failed")
            self.slack.chat_postMessage(channel=opener, text=f"I couldn't create the incident channel: {e.response['error']}")
            return None
        channel = ch["channel"]["id"]
        self.store.set(iid, channel=channel, state="open")
        for uid in dict.fromkeys([opener, lead, *invite, *self.cfg.always_invite]):
            try:  # one at a time, so one bad ID does not block the rest
                self.slack.conversations_invite(channel=channel, users=uid)
            except SlackApiError as e:
                if e.response["error"] not in ("already_in_channel", "cant_invite_self"):
                    log.warning("Could not invite %s: %s", uid, e.response["error"])
        self.create_ticket(iid)
        inc = self.store.get(iid)
        self.set_topic(inc)
        msg = self.say(inc, f"{severity} incident: {esc(title)}", [
            section(f"*{severity}: {esc(title)}*\n*Lead:* <@{lead}>   *Jira:* {self.jira_ref(inc)}   *Opened:* {stamp(t)}"),
            section("*What we know so far*\n" + esc(clip(summary, 2800))),
            section("Just talk here. Your messages go to the ticket as internal notes.\n"
                    ":pushpin: a message, or type it in one, to mark a key event. Start a message with `//` to keep it out of the ticket."),
            {"type": "actions", "elements": [button("Status report", "status_now", iid),
                                             button("Resolve", "resolve", iid, "primary", "I'll draft the post-mortem.")]}])
        try:
            self.slack.pins_add(channel=channel, timestamp=msg["ts"])
        except SlackApiError as e:
            log.warning("Could not pin: %s", e.response["error"])
        self.slack.chat_postMessage(channel=opener, text=f"Your incident channel is ready: <#{channel}>")
        return iid

    def ticket_text(self, summary, lead):
        return f"## Known at the start\n{summary}\n## Lead\n{self.name(lead)}"

    def set_topic(self, inc):
        try:
            self.slack.conversations_setTopic(
                channel=inc["channel"],
                topic=f"{inc['severity']} | Lead: {self.name(inc['lead'])} | {inc['jira_key'] or 'Jira pending'}")
        except SlackApiError as e:
            log.warning("Could not set topic: %s", e.response["error"])

    def create_ticket(self, iid):
        with self.sync_lock:
            inc = self.store.get(iid)
            if inc["jira_key"]:
                return True
            try:
                key = self.jira.create(inc["title"], inc["severity"],
                                       self.ticket_text(inc["summary"], inc["lead"]))
            except JiraError as e:
                self.warn_jira(inc, e)
                return False
            self.store.set(iid, jira_key=key)
            if inc["jira_warned"]:
                self.store.set(iid, jira_warned=0)
                inc = self.store.get(iid)
                self.say(inc, f"Jira is back. The ticket is {self.jira_ref(inc)}.")
                self.set_topic(inc)
            return True

    def warn_jira(self, inc, err):
        log.error("Incident %s: %s", inc["id"], err)
        if not self.store.get(inc["id"])["jira_warned"]:
            self.store.set(inc["id"], jira_warned=1)
            self.say(inc, f":warning: I can't write to Jira right now. Your notes are saved and I'll keep retrying.\n{esc(str(err))[:300]}")

    # ---- notes
    def on_message(self, ev):
        inc = self.store.by_channel(ev.get("channel"))
        if not inc or inc["state"] not in ("open", "review"):
            return
        sub = ev.get("subtype")
        if sub == "message_changed":
            return self._edited(inc, ev)
        if sub == "message_deleted":
            return self._deleted(inc, ev)
        if sub not in HUMAN_SUBTYPES or ev.get("bot_id") or not ev.get("user"):
            return
        self.touch(inc["id"], float(ev["ts"]))
        raw = ev.get("text") or ""
        if raw.lstrip().startswith("//"):
            return
        text, pinned = take_pin(self.tidy(raw))
        for f in ev.get("files", []):
            text += f"\n(file shared in Slack: {f.get('name') or 'unnamed'})"
        if text.strip():
            self.store.add_note(inc["id"], ev["ts"], self.name(ev["user"]), text.strip(), key=int(pinned))
            self.store.set_people(inc["id"], ev["ts"], ev["user"], MENTION.findall(raw))

    def touch(self, iid, t):
        self.store.run("UPDATE incidents SET last_activity=MAX(last_activity,?), nudges=0 WHERE id=? AND last_activity<=?", t, iid, t)

    def _find(self, inc, ts):
        rows = self.store.q("SELECT * FROM notes WHERE incident=? AND ts=? AND kind='note'", inc["id"], ts)
        return rows[0] if rows else None

    def _edited(self, inc, ev):
        m = ev["message"]
        if m.get("bot_id") or m.get("text") == ev.get("previous_message", {}).get("text"):
            return  # link previews also arrive as edits
        if (m.get("text") or "").lstrip().startswith("//"):
            return self._deleted(inc, {"deleted_ts": m["ts"], "ts": ev["ts"]})
        with self.sync_lock:
            old = self._find(inc, m["ts"])
            if not old:
                return
            text, pinned = take_pin(self.tidy(m.get("text", "")))
            self.store.run("UPDATE notes SET text=?, key=MAX(key,?) WHERE incident=? AND ts=? AND kind='note'",
                           text, int(pinned), inc["id"], m["ts"])
            self.store.set_people(inc["id"], m["ts"], m.get("user"), MENTION.findall(m.get("text", "")))
            if old["synced"]:
                self.store.add_note(inc["id"], ev["ts"], old["author"],
                                    f"(corrects the note from {stamp(m['ts'])}) {text}", "correction")

    def _deleted(self, inc, ev):
        with self.sync_lock:
            old = self._find(inc, ev["deleted_ts"])
            if not old:
                return
            self.store.run("DELETE FROM notes WHERE incident=? AND ts=? AND kind='note'", inc["id"], ev["deleted_ts"])
            self.store.set_people(inc["id"], ev["deleted_ts"], None, [])
            if old["synced"]:
                self.store.add_note(inc["id"], ev["ts"], old["author"],
                                    f"(withdrew the note from {stamp(ev['deleted_ts'])})", "correction")

    def on_pin(self, ev, on):
        item = ev.get("item", {})
        inc = self.store.by_channel(item.get("channel"))
        if inc and ev.get("reaction") == "pushpin":
            self.store.run("UPDATE notes SET key=? WHERE incident=? AND ts=?", int(on), inc["id"], item["ts"])

    def write_comment(self, inc, part, text):
        """Each part is one comment that the bot rewrites, so the ticket does not fill up."""
        digest = hashlib.sha256(text.encode()).hexdigest()
        old = self.store.q("SELECT * FROM jira_log WHERE incident=? AND part=?", inc["id"], part)
        if old and old[0]["digest"] == digest:
            return
        cid = self.jira.comment(inc["jira_key"], text, old[0]["comment"] if old else None)
        self.store.run("INSERT OR REPLACE INTO jira_log VALUES(?,?,?,?)", inc["id"], part, cid, digest)

    def notes_log(self, notes):
        """The whole running log, split only where Jira's size limit forces it."""
        parts, day = [""], None
        for n in notes:
            line = f"**{stamp(n['ts'], '%H:%M')} {n['author']}:** " + ("\U0001F4CC " if n["key"] else "") + n["text"]
            if stamp(n["ts"], "%Y-%m-%d") != day:
                day = stamp(n["ts"], "%Y-%m-%d")
                line = f"## {day} (UTC)\n{line}"
            for i in range(0, len(line), 25000):
                piece = line[i:i + 25000]
                if parts[-1] and len(parts[-1]) + len(piece) > 27000:
                    parts.append("")
                parts[-1] += ("\n" if parts[-1] else "") + piece
        return parts

    def sync(self, iid):
        """Bring the ticket's notes up to date. A note is marked sent only after Jira accepts it."""
        with self.sync_lock:
            if not self.create_ticket(iid):
                return False
            inc = self.store.get(iid)
            notes = self.store.q("SELECT * FROM notes WHERE incident=? ORDER BY CAST(ts AS REAL)", iid)
            try:
                if notes:
                    parts = self.notes_log(notes)
                    if self.cfg.jira_notes_field and not self.field_broken:
                        self.write_field(inc, parts)
                    if not self.cfg.jira_notes_field or self.field_broken:
                        for i, text in enumerate(parts, 1):
                            self.write_comment(inc, f"notes{i}", f"## Incident notes{f', part {i}' if i > 1 else ''}\n{text}")
            except JiraError as e:
                self.warn_jira(inc, e)
                return False
            for n in (n for n in notes if not n["synced"]):
                self.store.run("UPDATE notes SET synced=1 WHERE incident=? AND ts=? AND kind=?", iid, n["ts"], n["kind"])
            self.store.set(iid, last_sync=self.now())
            if inc["jira_warned"]:
                self.store.set(iid, jira_warned=0)
                self.say(inc, "Jira is back. All saved notes are in the ticket.")
            return True

    def write_field(self, inc, parts):
        """Newest notes go in the custom field. Anything over its size limit goes in comments."""
        for i, text in enumerate(parts[:-1], 1):
            self.write_comment(inc, f"notes{i}", f"## Incident notes, part {i}\n{text}")
        text = ("Earlier notes are in the comments.\n" if len(parts) > 1 else "") + parts[-1]
        digest = hashlib.sha256(text.encode()).hexdigest()
        if self.store.q("SELECT 1 FROM jira_log WHERE incident=? AND part='field' AND digest=?", inc["id"], digest):
            return
        try:
            self.jira.write_field(inc["jira_key"], self.cfg.jira_notes_field, text)
        except JiraError as e:
            if e.status != 400:
                raise
            self.field_broken = True
            self.say(inc, f":warning: I can't write to the Jira field '{esc(self.cfg.jira_notes_field)}', so notes are going in one comment instead. "
                          f"Check that the field is a paragraph field on this project's edit screen, then restart me.\n{esc(str(e))[:300]}")
            return
        self.store.run("INSERT OR REPLACE INTO jira_log VALUES(?,?,?,?)", inc["id"], "field", "", digest)

    def backfill(self):
        """Pick up messages posted while the bot was down."""
        for inc in self.store.active():
            try:
                cursor = None
                seen = {n["ts"] for n in self.store.notes(inc["id"])}  # already saved, so no need to write them again
                catch_up = lambda m: m["ts"] in seen or self.on_message({**m, "channel": inc["channel"]})
                while True:
                    page = self.slack.conversations_history(channel=inc["channel"], limit=200, cursor=cursor)
                    for m in page["messages"]:
                        catch_up(m)
                        if float(m.get("latest_reply", 0)) > inc["last_activity"]:
                            c2 = None
                            while True:
                                th = self.slack.conversations_replies(channel=inc["channel"], ts=m["ts"], limit=200, cursor=c2)
                                for r in th["messages"]:
                                    catch_up(r)
                                c2 = (th.get("response_metadata") or {}).get("next_cursor")
                                if not c2:
                                    break
                    cursor = (page.get("response_metadata") or {}).get("next_cursor")
                    if not cursor:
                        break
            except SlackApiError as e:
                self.slack_failed(inc, e)

    # ---- status reports
    def status(self, iid):
        inc = self.store.get(iid)
        if not inc or inc["state"] != "open":
            return
        t = self.now()
        previous = self.store.q("SELECT text FROM statuses WHERE incident=? ORDER BY id DESC LIMIT 1", iid)
        since = inc["last_status"] if previous else 0
        self.store.set(iid, last_status=t)
        text = self.writer.status(inc, self.name(inc["lead"]), self.store.notes(iid), self.store.notes(iid, since),
                                  previous[0]["text"] if previous else "", t)
        sid = self.store.run("INSERT INTO statuses(incident,text) VALUES(?,?)", iid, text).lastrowid
        els = [button("Review and share", "share_status", sid)] if self.cfg.stakeholder_channel else []
        self.say(inc, "Status report", [section(f"*{inc['severity']} status: {esc(inc['title'])}*"), section(status_card(text))]
                 + ([{"type": "actions", "elements": els}] if els else []))
        if inc["jira_key"]:
            try:
                with self.sync_lock:
                    self.write_comment(inc, "status", f"## Latest status report, {stamp(t)}\n{text}")
            except JiraError as e:
                self.warn_jira(inc, e)

    def share_status(self, sid, text, uid):
        inc = self.store.get(self.store.q("SELECT incident FROM statuses WHERE id=?", sid)[0]["incident"])
        try:
            self.slack.chat_postMessage(
                channel=self.cfg.stakeholder_channel, unfurl_links=False, text=f"{inc['severity']} update",
                blocks=[section(f"*{inc['severity']} update: {esc(inc['title'])}*"), section(status_card(redact(text)))])
        except SlackApiError as e:
            return self.say(inc, f":warning: Not shared. I couldn't post to the stakeholder channel: {e.response['error']}. Invite me there and try again.")
        self.store.add_share(inc["id"], "status", uid, self.now())
        self.say(inc, f"<@{uid}> shared this status with stakeholders.")

    # ---- nudges
    def nudge(self, inc):
        self.store.set(inc["id"], last_nudge=self.now(), nudges=inc["nudges"] + 1)
        iid = inc["id"]
        quiet = duration(self.now() - inc["last_activity"])
        self.say(inc, "Quick check-in", [
            section(f"<@{inc['lead']}> quiet for {quiet}. Anything new? One tap is enough."),
            {"type": "actions", "elements": [
                button("No change", "no_change", iid), button("Add update", "add_update", iid, "primary"),
                button("Snooze 1h", "snooze_1", iid), button("Snooze 8h", "snooze_8", iid),
                button("Resolve", "resolve", iid, None, "I'll draft the post-mortem.")]}])

    def update(self, iid, uid, text):
        inc = self.store.get(iid)
        if not inc or inc["state"] not in ("open", "review"):
            return
        named = MENTION.findall(text)
        text, pinned = take_pin(self.tidy(text))
        msg = self.say(inc, f"Update from <@{uid}>: {esc(text)}")
        self.store.add_note(iid, msg["ts"], self.name(uid), text, key=int(pinned))
        self.store.set_people(iid, msg["ts"], uid, named)
        self.touch(iid, self.now())

    def snooze(self, iid, hours, uid):
        self.store.set(iid, snooze_until=self.now() + hours * 3600, nudges=0)
        self.say(self.store.get(iid), f"<@{uid}> snoozed check-ins for {hours}h.")

    def set_lead(self, iid, uid):
        self.store.set(iid, lead=uid)
        inc = self.store.get(iid)
        try:
            self.slack.conversations_invite(channel=inc["channel"], users=uid)
        except SlackApiError:
            pass
        self.set_topic(inc)
        self.update(iid, uid, f"{self.name(uid)} is now the incident lead.")
        self.status(iid)

    # ---- resolve, review, archive
    def resolve(self, iid, uid):
        if not self.store.move(iid, "open", "review"):
            return
        t = self.now()
        self.store.set(iid, resolved=t, last_nudge=t, pm=None, pm_shared=0, pm_dirty=1)
        inc = self.store.get(iid)
        self.say(inc, f"<@{uid}> marked this resolved after {duration(t - inc['created'])}. Drafting the post-mortem.")
        self.sync(iid)
        self.draft_pm(iid)

    def draft_pm(self, iid):
        inc = self.store.get(iid)
        pm, used_ai = self.writer.postmortem(inc, self.name(inc["lead"]), self.store.notes(iid),
                                             "\n".join(f"- {self.name(p['uid'])}" for p in self.store.people(iid)))
        # Decisions made before a reopen keep their numbers; new gaps are numbered after them.
        pm["gap_start"] = max([d["gap"] for d in self.store.decisions(iid)], default=0) + 1
        self.store.set(iid, pm=json.dumps(pm))
        self.publish(iid)
        self.show_pm(iid, "AI-written draft. Check it against the notes before you share it." if used_ai
                     else "Draft built from your notes. Some sections are waiting for you.")

    def reopen(self, iid, uid):
        if self.store.move(iid, "review", "open"):
            self.store.set(iid, last_activity=self.now(), nudges=0)
            self.say(self.store.get(iid), f"<@{uid}> reopened this incident.")

    def pm_recipients(self, inc):
        """The lead plus the most mentioned people, but only those who worked the incident.
        Someone who is only talked about could be the subject of the investigation."""
        ranked = [p["uid"] for p in self.store.people(inc["id"]) if p["wrote"]]
        return list(dict.fromkeys([inc["lead"], *ranked]))[:PM_RECIPIENTS]

    def page_title(self, inc, draft):
        return f"{'DRAFT ' if draft else ''}{inc['jira_key'] or 'Incident'} {stamp(inc['created'], '%Y-%m-%d')}: {inc['title']}"[:250]

    def publish(self, iid):
        """Put the draft on a Confluence page. If that fails, it stays in Slack and goes to Jira as a file."""
        inc = self.store.get(iid)
        if not self.cfg.confluence_space:
            return
        body = page.storage(inc, json.loads(inc["pm"]), self.store.decisions(iid), self.name(inc["lead"]), self.jira.link, self.cfg.security_team)
        try:
            if inc["pm_page"]:  # resolved again after a reopen; the old text stays in the page history
                self.jira.update_page(inc["pm_page"], self.page_title(inc, True), lambda old: body)
            else:
                pid, url = self.jira.create_page(self.page_title(inc, True), body)
                self.store.set(iid, pm_page=pid, pm_url=url)
        except JiraError as e:
            log.error("Incident %s: %s", iid, e)
            self.say(inc, f":warning: I couldn't write the Confluence page, so I'm using Jira instead.\n{esc(str(e))[:300]}")
            self.store.set(iid, pm_page=None, pm_url=None)

    def show_pm(self, iid, intro):
        """Short on purpose. The post-mortem itself is behind the link or the button."""
        inc = self.store.get(iid)
        if inc["pm_url"]:
            text = f":page_facing_up: *<{inc['pm_url']}|{'Post-mortem' if inc['pm_shared'] else 'Post-mortem draft'}>*\n{intro}"
            els = [{**button("Open and edit", "open_page", iid), "url": inc["pm_url"]}]
        else:
            text = f":page_facing_up: *{'Post-mortem' if inc['pm_shared'] else 'Post-mortem draft'}*\n{intro}"
            els = [button("Read and edit", "edit_pm", iid)]
        els.append(button("Record a decision", "decide", iid))
        els.append(button("Share again" if inc["pm_shared"] else "Share with stakeholders", "share_pm", iid,
                          None if inc["pm_shared"] else "primary",
                          "This sends the link to the people listed" +
                          (" and to the stakeholder channel." if self.cfg.stakeholder_channel else ".")))
        self.say(inc, "Post-mortem", [
            section(text + "\nSharing sends the link by DM to: *" + esc(", ".join(map(self.name, self.pm_recipients(inc)))) + "*"),
            {"type": "actions", "elements": els}])

    def save_pm(self, iid, pm, uid):
        inc = self.store.get(iid)
        if inc["pm_url"]:
            return self.say(inc, f"<@{uid}> that edit wasn't saved. This post-mortem lives on <{inc['pm_url']}|its page> now, so please edit it there.")
        merged = {**json.loads(inc["pm"]), **{k: redact(v or "") for k, v in pm.items()}}
        self.store.set(iid, pm=json.dumps(merged), pm_dirty=1)
        self.show_pm(iid, f"Updated by <@{uid}>.")

    def attach_pm(self, iid):
        """Record the post-mortem on the ticket: a link to the page, or the file itself."""
        inc = self.store.get(iid)
        if not inc["pm_dirty"]:
            return True
        if not self.create_ticket(iid):
            return False
        inc = self.store.get(iid)
        try:
            if inc["pm_url"]:
                with self.sync_lock:
                    self.write_comment(inc, "postmortem", f"## Post-mortem\n{inc['pm_url']}")
            else:
                self.jira.attach(inc["jira_key"], f"post-mortem-{inc['jira_key']}.md", page.markdown(inc, json.loads(inc["pm"]), self.store.decisions(iid), self.name(inc["lead"]), self.cfg.security_team))
        except JiraError as e:
            self.warn_jira(inc, e)
            return False
        self.store.set(iid, pm_dirty=0)
        return True

    def share_pm(self, iid, uid):
        inc = self.store.get(iid)
        if inc["state"] != "review" or not inc["pm"]:
            return
        if not inc["pm_url"]:
            self.publish(iid)
        in_jira = self.attach_pm(iid)
        inc = self.store.get(iid)
        if inc["pm_url"]:
            url = inc["pm_url"]
            try:
                self.jira.update_page(inc["pm_page"], self.page_title(inc, False))
            except JiraError as e:
                log.error("Incident %s: %s", iid, e)
                self.say(inc, ":warning: The page title still says DRAFT. You can change it by hand.")
        elif in_jira:
            url = self.jira.link(inc["jira_key"])
        else:
            return self.say(inc, ":warning: Not shared. The post-mortem hasn't reached Jira yet, so there's no link to send. Try again when Jira is back.")
        head = f"*Post-mortem: {esc(inc['title'])}* ({inc['severity']})"
        link = f"<{url}|{'Read the post-mortem' if inc['pm_url'] else 'Read it on the Jira ticket, under attachments'}>"
        if self.cfg.stakeholder_channel:
            try:
                self.slack.chat_postMessage(channel=self.cfg.stakeholder_channel, text=f"Post-mortem: {inc['title']}",
                                            unfurl_links=False, blocks=[section(f"{head}\n{link}")])
            except SlackApiError as e:
                return self.say(inc, f":warning: I couldn't post to the stakeholder channel: {e.response['error']}. Invite me there and try again.")
        sent = 0
        for person in self.pm_recipients(inc):
            try:
                self.slack.chat_postMessage(channel=person, text=f"Post-mortem: {inc['title']}", unfurl_links=False,
                                            blocks=[section(f"{head}\nYou're getting this because you worked on it.\n{link}")])
                sent += 1
            except SlackApiError as e:
                self.say(inc, f":warning: I couldn't DM {esc(self.name(person))}: {e.response['error']}")
        self.store.add_share(iid, "post-mortem", uid, self.now())
        self.store.set(iid, pm_shared=1, last_nudge=self.now())
        who = [f"{sent} {'person' if sent == 1 else 'people'} by DM"] if sent else []
        who += ["the stakeholder channel"] if self.cfg.stakeholder_channel else []
        self.show_pm(iid, f"<@{uid}> shared this with {' and '.join(who) or 'nobody yet'}. You can still edit it after the review.")
        self.wrap_up(iid)

    # ---- decisions and accepted risks
    def gaps(self, inc):
        return page.decision_rows(json.loads(inc["pm"] or "{}"), self.store.decisions(inc["id"]))

    def gaps_left(self, inc):
        n = sum(state == "open" for state, _ in self.gaps(inc).values())
        return f"*{n} {'risk is' if n == 1 else 'risks are'} waiting on a department's decision.*\n" if n else ""

    def decide(self, iid, gap, risk, advice, decision, detail, instead, owner, dept, owner_uid, review, uid):
        inc = self.store.get(iid)
        if not inc or inc["state"] != "review" or not inc["pm"]:
            return
        known = self.gaps(inc)
        gap = gap or max(known, default=0) + 1
        risk = redact(risk) if risk else known[gap][1][1]
        advice = redact(advice) if advice else known[gap][1][2] if gap in known else ""
        typed = (redact(detail), redact(instead) if decision == "accept" else "")
        detail, instead = self.writer.business_terms(risk, *typed)
        if (detail, instead) != typed:
            changed = [f"*You typed:* {esc(a)}\n*On the record:* {esc(b)}" for a, b in zip(typed, (detail, instead)) if a != b]
            self.slack.chat_postEphemeral(channel=inc["channel"], user=uid, text="I put this in business terms:\n\n" + "\n\n".join(changed)
                                          + f"\n\nIf that changes the meaning, record R{gap} again.")
        old = [d for d in self.store.decisions(iid) if d["gap"] == gap]
        self.store.run("INSERT OR REPLACE INTO decisions(incident,gap,risk,decision,detail,owner,dept,owner_uid,review,ticket,recorded_by,recorded,advice,instead) "
                       "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", iid, gap, risk, decision, detail, owner, dept, owner_uid, review,
                       old[0]["ticket"] if old else None, uid, self.now(), advice, instead)
        done = self.push_decision(iid, gap)
        d = [d for d in self.store.decisions(iid) if d["gap"] == gap][0]
        by = ", ".join(x for x in (d["owner"], d["dept"]) if x)
        if decision == "accept":
            ticket = f"<{self.jira.link(d['ticket'])}|{d['ticket']}>" if d["ticket"] else "will be created when Jira is back"
            text = (f"*R{gap}: {esc(d['dept'])} accepted this risk*\n{esc(risk)}\n*Not doing:* {esc(page.not_doing(d)) or 'Not recorded'}\n"
                    f"*Because:* {esc(d['detail'])}\n*Instead:* {esc(d['instead'])}\n*Department risk owner:* {esc(d['owner'])}\n*Annual audit check-in:* by {review}\n*Risk ticket:* {ticket}")
        else:
            text = f"*R{gap}: the department will fix this*\n{esc(risk)}\n*Plan:* {esc(d['detail'])}" + (f"\n*Owner:* {esc(by)}" if by else "") + (f"\n*Due:* {review}" if review else "")
        self.say(inc, "Decision recorded", [section(f"{text}\nRecorded by <@{uid}>." + ("" if done else " Not in Jira or Confluence yet. I'll keep trying."))])

    def push_decision(self, iid, gap):
        """Write a decision to the risk register and the page. Safe to repeat."""
        with self.sync_lock:
            inc = self.store.get(iid)
            d = [d for d in self.store.decisions(iid) if d["gap"] == gap][0]
            if d["pushed"] == 1:
                return True
            team = self.cfg.security_team
            try:
                if d["pushed"] == 2:
                    pass  # Jira is done, only the page is missing
                elif d["decision"] == "accept" and not d["ticket"]:
                    key = self.jira.create_risk(d["risk"], "\n".join([
                        f"{team} raised this risk and recommended fixing it. {d['dept']} chose to accept it and owns it.",
                        "## Risk", d["risk"], f"## What {team} recommended", d["advice"] or "Not recorded",
                        f"## What {d['dept']} is not doing", page.not_doing(d) or "Not recorded", "## Because", d["detail"],
                        "## What they will do instead", d["instead"] or "Not recorded", "## Department risk owner", f"{d['owner']}, {d['dept']}",
                        "## Annual audit check-in", f"By {d['review']}",
                        "## Came from", f"{inc['jira_key'] or ''} {inc['title']}", inc["pm_url"] or ""]), d["review"], inc["jira_key"])
                    self.store.run("UPDATE decisions SET ticket=? WHERE id=?", key, d["id"])
                elif d["ticket"]:
                    self.jira.comment(d["ticket"], f"## Decision changed\n{'Still accepted by the department' if d['decision'] == 'accept' else 'The department will fix this instead'}"
                                                   f"\n{page.answer(d)}\n{d['owner']}, {d['dept']}\nDate: {d['review'] or 'not set'}")
                self.store.run("UPDATE decisions SET pushed=2 WHERE id=?", d["id"])
                self.decision_to_page(inc, gap)
            except JiraError as e:
                log.error("Incident %s, R%s: %s", iid, gap, e)
                return False
            self.store.run("UPDATE decisions SET pushed=1 WHERE id=?", d["id"])
            return True

    def decision_to_page(self, inc, gap):
        if not inc["pm_page"]:
            return self.store.set(inc["id"], pm_dirty=1)  # the file on the ticket needs a new copy
        state, cells = self.gaps(inc)[gap]
        row = page.decision_row(state, cells, self.jira.link)
        try:
            self.jira.update_page(inc["pm_page"], change=lambda body: page.put_decision(body, gap, row, self.cfg.security_team))
        except JiraError as e:
            if e.status != 404:  # 404: someone deleted the page
                raise

    def remind_risks(self):
        """Two weeks before the annual audit check-in, ask each department risk owner. Works after the channel is archived."""
        soon = (date.fromtimestamp(self.now()) + timedelta(days=14)).isoformat()
        for d in self.store.q("SELECT * FROM decisions WHERE decision='accept' AND pushed=1 AND review<=? AND COALESCE(reminded,'')!=review", soon):
            self.store.run("UPDATE decisions SET reminded=review WHERE id=?", d["id"])
            team, owner = self.cfg.security_team, d["owner_uid"]
            about = (f"*Risk:* {esc(d['risk'])}\n*{esc(team)} recommended:* {esc(clip(d['advice'] or 'Not recorded', 800))}\n"
                     f"*Not done because:* {esc(clip(d['detail'], 800))}\n*Agreed to do instead:* {esc(clip(d['instead'] or 'Not recorded', 800))}\n"
                     f"*Ticket:* <{self.jira.link(d['ticket'])}|{d['ticket']}>")
            answer = [button("We'll fix it", "risk_fix", d["id"], "primary", "This records the change on the risk ticket."),
                      button("We still accept this risk", "risk_renew", d["id"], None, "This records your answer on the risk ticket.")]
            messages = {d["recorded_by"]: (f":calendar: *Annual audit check-in due by {d['review']}*\n{esc(d['owner'])}, {esc(d['dept'])}, owns this risk. "
                                           + ("I've asked them in Slack." if owner else "They have no Slack account on file, so please ask them and record their answer here."), not owner)}
            if owner:
                messages[owner] = (f":calendar: *Annual audit check-in due by {d['review']}*\nYou're the department risk owner for a risk {esc(d['dept'])} "
                                   f"accepted. Has what you agreed to do instead been happening? Do you still accept the risk, or would you like to fix it now?", True)
            for uid, (intro, asks) in messages.items():
                try:
                    self.slack.chat_postMessage(channel=uid, text="Annual audit check-in", unfurl_links=False, blocks=[
                        section(f"{intro}\n\n{about}")] + ([{"type": "actions", "elements": answer}] if asks else []))
                except SlackApiError as e:
                    log.warning("Risk %s: could not DM %s: %s", d["ticket"], uid, e.response["error"])
            try:
                self.jira.comment(d["ticket"], f"## Annual audit check-in due by {d['review']}\n{d['owner']}, {d['dept']}: do you still accept this risk?\nAgreed to do instead: {d['instead'] or 'Not recorded'}. Has it been happening?")
            except JiraError as e:
                log.error("Risk %s: %s", d["ticket"], e)

    def check_in(self, did, uid, fix):
        """The department's yearly answer: fix it now, or accept it for another year."""
        d = self.store.q("SELECT * FROM decisions WHERE id=?", did)[0]
        today = date.fromtimestamp(self.now())
        review = (today + timedelta(days=365)).isoformat()
        if d["decision"] != "accept" or (d["review"] >= review and not fix):
            return
        by = d["owner"] if uid == d["owner_uid"] else f"{d['owner']}, recorded by {self.name(uid)}"
        try:
            self.jira.comment(d["ticket"], f"## Annual audit check-in, {today}\n{d['dept']} "
                              + ("will now fix this risk." if fix else f"still accepts this risk. Next check-in by {review}.") + f"\nAnswered by {by}.")
        except JiraError as e:
            return self.slack.chat_postMessage(channel=uid, text=f":warning: Not saved, I couldn't reach the risk ticket. Please try again later. {esc(str(e))[:200]}")
        if fix:
            self.store.run("UPDATE decisions SET decision='fix', review='', detail=? WHERE id=?", f"Agreed at the annual check-in, {today}", did)
        else:
            self.store.run("UPDATE decisions SET review=? WHERE id=?", review, did)
        try:
            if not fix:
                self.jira.set_due(d["ticket"], review)
        except JiraError as e:
            log.warning("Risk %s: %s", d["ticket"], e)
        try:
            self.decision_to_page(self.store.get(d["incident"]), d["gap"])
        except JiraError as e:
            log.warning("Risk %s: %s", d["ticket"], e)
        self.slack.chat_postMessage(channel=uid, text=f"Thanks. {d['ticket']} now says {esc(d['dept'])} will fix this. Please add the plan and a date there." if fix
                                    else f"Thanks. {d['ticket']} is accepted for another year. Next check-in by {review}.")

    def managers(self, inc):
        return self.cfg.channel_managers or [inc["lead"]]

    def wrap_up(self, iid):
        """The friendly goodbye. Slack shows the button to everyone, so archive() checks who clicked."""
        inc = self.store.get(iid)
        crew = [f"<@{u}>" for u in self.pm_recipients(inc)]
        crew = " and ".join(filter(None, [", ".join(crew[:-1]), crew[-1]]))
        who = " or ".join(f"<@{u}>" for u in self.managers(inc))
        self.say(inc, "That's a wrap", [
            section(f":tada: *That's a wrap on {esc(inc['title'])}.*\n"
                    f"Thank you {crew} for seeing this through. The post-mortem is out, so take a breather. You've earned it.\n\n"
                    f"{self.gaps_left(inc)}Once the review is done, {who} can archive this channel."),
            {"type": "actions", "elements": [button("Record a decision", "decide", iid), button("Archive", "archive", iid, "primary",
                                                    "This closes the ticket and archives the channel.")]}])

    def archive(self, iid, uid):
        inc = self.store.get(iid)
        if inc["state"] != "review" or not inc["pm_shared"]:
            return
        if uid not in self.managers(inc):
            who = " or ".join(f"<@{u}>" for u in self.managers(inc))
            self.slack.chat_postEphemeral(channel=inc["channel"], user=uid,
                                          text=f"Only the channel manager can archive this one. That's {who}.")
            return
        self._finish(iid, "review", f"<@{uid}> closed the review.", attach=True)

    def close(self, iid, uid, reason):
        """Close without a post-mortem, for false positives and duplicates."""
        inc = self.store.get(iid)
        if inc["state"] != "open":
            return
        self.update(iid, uid, f"Closed without a post-mortem. Reason: {reason}")
        self._finish(iid, "open", f"<@{uid}> closed this incident.", attach=False)

    def _finish(self, iid, state, text, attach):
        inc = self.store.get(iid)
        with self.sync_lock:
            saved = all([self.push_decision(iid, d["gap"]) for d in self.store.decisions(iid)]) \
                and self.sync(iid) and (not attach or self.attach_pm(iid))
        if not saved:
            return self.say(inc, ":warning: Not archived. Some records haven't reached Jira yet. Try again when Jira is back.")
        inc = self.store.get(iid)
        if not self.store.move(iid, state, "archived"):
            return
        try:
            self.jira.finish(inc["jira_key"])
        except JiraError as e:
            self.say(inc, f":warning: I couldn't move the ticket, so close it by hand: {esc(str(e))[:300]}")
        try:
            self.say(inc, f"{text} Everything is in {self.jira_ref(inc)}. Archiving this channel.")
            self.slack.conversations_archive(channel=inc["channel"])
        except SlackApiError as e:
            if e.response["error"] not in ("already_archived", "is_archived"):
                self.store.set(iid, state=state)
                self.say(inc, f":warning: Slack wouldn't let me archive this channel: {e.response['error']}")

    # ---- timer
    def slack_failed(self, inc, e):
        if e.response["error"] in ("is_archived", "channel_not_found"):
            log.warning("Incident %s: channel was archived or deleted by hand", inc["id"])
            if self.sync_quietly(inc["id"]):
                self.store.set(inc["id"], state="archived")
        else:
            log.error("Incident %s: Slack error %s", inc["id"], e.response["error"])

    def sync_quietly(self, iid):
        self.store.set(iid, jira_warned=1)  # the channel is gone, so do not post about Jira there
        try:
            return self.sync(iid)
        except SlackApiError:
            return not self.store.q("SELECT 1 FROM notes WHERE incident=? AND synced=0", iid)

    def tick(self):
        self.store.beat(self.now())
        for row in self.store.active():
            try:
                self._tick(row["id"])
            except SlackApiError as e:
                self.slack_failed(row, e)
            except Exception:
                log.exception("Incident %s: timer failed", row["id"])
        try:
            self.remind_risks()
        except Exception:
            log.exception("Risk reminders failed")

    def _tick(self, iid):
        t, c = self.now(), self.cfg
        inc = self.store.get(iid)
        if t - inc["last_sync"] >= c.sync_minutes * 60 or inc["jira_warned"]:
            self.sync(iid)
        for d in self.store.decisions(iid):
            if d["pushed"] != 1:
                self.push_decision(iid, d["gap"])
        inc = self.store.get(iid)
        if inc["state"] == "review":
            if not inc["pm"] and t - inc["resolved"] >= 600:
                self.draft_pm(iid)  # the bot was restarted while drafting
                return
            if c.review_reminder_days and t - max(inc["last_nudge"], inc["last_activity"]) >= c.review_reminder_days * 86400 and inc["pm"]:
                self.store.set(iid, last_nudge=t)
                self.show_pm(iid, f"<@{inc['lead']}> this post-mortem is still waiting for its review.")
                if inc["pm_shared"]:
                    self.wrap_up(iid)
            return
        if inc["state"] != "open":
            return
        if c.status_minutes and t - inc["last_status"] >= c.status_minutes * 60 and self.store.notes(iid, inc["last_status"]):
            self.status(iid)
        # Quiet time only. Each unanswered nudge doubles the wait, up to 4x.
        wait = c.quiet_minutes * 60 * 2 ** min(inc["nudges"], 2)
        if c.quiet_minutes and t >= inc["snooze_until"] and t - max(inc["last_activity"], inc["last_nudge"]) >= wait:
            self.nudge(inc)
