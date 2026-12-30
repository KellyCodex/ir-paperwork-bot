"""Lays out the post-mortem, as a Confluence page or as Markdown.

Sections are stored as plain text. Table sections hold one row per line, cells split by " | ".
"""
import html
import re

from ai import COLUMNS, SECTIONS
from text import duration, stamp

DECISIONS = {"open": ("WAITING", "Yellow"), "fix": ("WILL FIX", "Blue"), "accept": ("RISK ACCEPTED", "Red")}
# Column widths in pixels. Without them, Confluence makes every column the same width.
WIDTHS = {"log": [50, 180, 240, 270, 130, 130, 100], "facts": [130, 250, 130, 250], "whys": [250, 290, 220], "impact": [130, 630],
          "actions": [460, 170, 130], "timeline": [110, 120, 530], "people": [200, 560]}
IMPACT = {"confirmed": "Red", "possible": "Yellow", "unknown": "Grey", "ruled out": "Green"}


def log_head(team):
    return ["#", "Risk", f"{team} recommends", "Department's decision", "Department risk owner", "Next date", "Risk ticket"]


HINTS = {
    "whys": "Ask what allowed this to happen, not who did it. Everyone did what made sense with what they knew then.",
}


def rows(text, width):
    out = []
    for line in (text or "").split("\n"):
        line = re.sub(r"^[-*]\s+", "", line.strip())
        if line:
            cells = [c.strip() for c in line.split("|", width - 1)]
            out.append(cells + [""] * (width - len(cells)))
    return out


def not_doing(d):
    """The recommendation the department turned down, without the reasoning under it."""
    return (d["advice"] or "").split("\n")[0]


def answer(d):
    """The department's decision in plain terms. An accepted risk says what will not happen."""
    if d["decision"] != "accept":
        return f"Plan: {d['detail']}" if d["detail"] else ""
    return "\n".join(f"{k}: {v}" for k, v in (("Not doing", not_doing(d)), ("Because", d["detail"]), ("Instead", d["instead"])) if v)


def next_date(d):
    return f"{'Annual check-in' if d['decision'] == 'accept' else 'Fix by'} {d['review']}" if d["review"] else ""


def decision_rows(pm, decisions):
    """Risks from the draft, overlaid with what each department decided. Returns {number: (state, cells)}.
    Cells: number, risk, recommendation, reason or plan, owner, date, ticket."""
    out = {}
    for i, (risk, why, fix) in enumerate(rows(pm.get("gaps"), 3), pm.get("gap_start", 1)):
        out[i] = ("open", [f"R{i}", risk, "\n".join(x for x in (fix, f"Why: {why}" if why else "") if x), "", "", "", ""])
    for d in decisions:
        out[d["gap"]] = (d["decision"], [f"R{d['gap']}", d["risk"], d["advice"] or "", answer(d),
                                         ", ".join(x for x in (d["owner"], d["dept"]) if x), next_date(d), d["ticket"] or ""])
    return dict(sorted(out.items()))


def facts(inc, pm, lead, ticket):
    took = inc["resolved"] - inc["created"]
    return [("Severity", inc["severity"]), ("Impacted", pm.get("impacted") or "Unknown"),
            ("Data involved", pm.get("data") or "Unknown"), ("Time to contain", pm.get("contained") or "Not established"),
            ("Time to resolve", duration(took)), ("Opened", stamp(inc["created"])),
            ("Incident lead", lead), ("Ticket", ticket or "Not created yet")]


# ---- Confluence storage format
def e(s):
    return html.escape(str(s))


def macro(name, body, **params):
    p = "".join(f'<ac:parameter ac:name="{k}">{e(v)}</ac:parameter>' for k, v in params.items())
    b = f"<ac:rich-text-body>{body}</ac:rich-text-body>" if body is not None else ""
    return f'<ac:structured-macro ac:name="{name}">{p}{b}</ac:structured-macro>'


def lozenge(title, colour):
    return macro("status", None, title=title, colour=colour)


def cell(content, tag="td"):
    return f"<{tag}><p>{content}</p></{tag}>"


def table(head, body_rows, widths):
    top = f"<tr>{''.join(cell(f'<strong>{e(h)}</strong>', 'th') for h in head)}</tr>" if head else ""
    cols = "".join(f'<col style="width: {w}.0px;" />' for w in widths)
    return f'<table data-table-width="{sum(widths)}" data-layout="center"><colgroup>{cols}</colgroup><tbody>{top}{"".join(body_rows)}</tbody></table>'


def decision_row(state, cells, link):
    num, risk, advice, detail, owner, due, ticket = cells
    split = lambda s: "</p><p>".join(re.sub(r"^(Why|Plan|Not doing|Because|Instead):", r"<strong>\1:</strong>", e(x)) for x in s.split("\n") if x.strip())
    ticket = f'<a href="{e(link(ticket))}">{e(ticket)}</a>' if ticket else ""
    return "<tr>" + "".join(map(cell, (f"<strong>{e(num)}</strong>", e(risk), split(advice),
                                       lozenge(*DECISIONS[state]) + (f"</p><p>{split(detail)}" if detail else ""), e(owner), e(due), ticket))) + "</tr>"


def paragraphs(text):
    return "".join(f"<p>{e(x)}</p>" for x in (text or "").split("\n") if x.strip()) or "<p>Not filled in yet.</p>"


def section_body(key, pm):
    head = COLUMNS.get(key)
    if not head:
        return paragraphs(pm.get(key))
    data = rows(pm.get(key), len(head))
    if len(head) == 1:
        return "<ul>" + "".join(f"<li><p>{e(r[0])}</p></li>" for r in data) + "</ul>" if data else "<p>Not filled in yet.</p>"
    body = []
    for r in data or [["Not filled in yet."] + [""] * (len(head) - 1)]:
        first = e(r[0])
        if key == "impact" and r[0].lower() in IMPACT:
            first = lozenge(r[0].upper(), IMPACT[r[0].lower()])
        body.append("<tr>" + cell(first) + "".join(cell(e(c)) for c in r[1:])
                    + (cell("") if key == "whys" else "") + "</tr>")
    return table(head + (["What we agreed in the review"] if key == "whys" else []), body, WIDTHS[key])


def storage(inc, pm, decisions, lead, link, team):
    names = dict(SECTIONS)
    ticket = f'<a href="{e(link(inc["jira_key"]))}">{e(inc["jira_key"])}</a>' if inc["jira_key"] else ""
    f = [(k, ticket if k == "Ticket" and ticket else e(v)) for k, v in facts(inc, pm, lead, inc["jira_key"])]
    out = macro("info", paragraphs(pm.get("summary")))
    out += "<h2>At a glance</h2>" + table(None, [
        "<tr>" + "".join(cell(f"<strong>{e(k)}</strong>", "th") + cell(v) for k, v in f[i:i + 2]) + "</tr>" for i in range(0, len(f), 2)], WIDTHS["facts"])
    log = decision_rows(pm, decisions)
    out += f"<h2>{e(names['gaps'])}</h2>"
    out += table(log_head(team), [decision_row(s, c, link) for s, c in log.values()], WIDTHS["log"])
    out += f"<h2>{e(names['whys'])}</h2><p><em>{e(HINTS['whys'])}</em></p>" + section_body("whys", pm)
    for k in ("impact", "actions", "went_well"):
        out += f"<h2>{e(names[k])}</h2>" + section_body(k, pm)
    out += "<h2>Details</h2>"
    n = len(rows(pm.get("timeline"), 3))
    out += macro("expand", section_body("timeline", pm), title=f"{names['timeline']} ({n} events)")
    out += macro("expand", section_body("people", pm), title=names["people"])
    return out


def put_decision(body, number, row, team):
    """Swap in one decision row and leave everything people typed on the page alone."""
    heading = re.search(rf"<h2[^>]*>(?:(?!</h2>).)*{re.escape(e(dict(SECTIONS)['gaps']))}.*?</h2>", body, re.S)
    end = body.find("</tbody>", heading.end()) if heading else -1
    if end < 0:  # someone removed the table
        return body + f"<h2>{e(dict(SECTIONS)['gaps'])}</h2>" + table(log_head(team), [row], WIDTHS["log"])
    start = heading.end()
    log = body[start:end]
    for m in re.finditer(r"<tr\b.*?</tr>", log, re.S):
        if re.search(rf">\s*R{number}\s*<", m[0]):
            return body[:start] + log[:m.start()] + row + log[m.end():] + body[end:]
    return body[:end] + row + body[end:]


# ---- Markdown, for the file on the Jira ticket
def markdown(inc, pm, decisions, lead, team):
    def md(head, data):
        line = lambda r: "| " + " | ".join(str(c).replace("|", "/").replace("\n", " ") for c in r) + " |"
        return "\n".join([line(head), "|" + "---|" * len(head), *map(line, data)])
    names = dict(SECTIONS)
    out = [f"# Post-mortem: {inc['title']}", pm.get("summary") or "", "## At a glance",
           md(["", ""], facts(inc, pm, lead, inc["jira_key"])), f"## {names['gaps']}",
           md(log_head(team), [[*c[:3], f"{DECISIONS[s][0]}. {c[3]}".replace("\n", ". "), *c[4:]] for s, c in decision_rows(pm, decisions).values()])]
    for k in ("whys", "impact", "actions", "went_well", "timeline", "people"):
        head = COLUMNS[k]
        data = rows(pm.get(k), len(head))
        out += [f"## {names[k]}", "\n".join(f"- {r[0]}" for r in data) if len(head) == 1 else md(head, data)]
    return "\n\n".join(out) + "\n"
