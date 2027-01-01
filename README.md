# IR Paperwork Bot

[![Tests](https://github.com/KellyCodex/ir-paperwork-bot/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/KellyCodex/ir-paperwork-bot/actions/workflows/tests.yml)

Responders talk in Slack. The bot does the paperwork.

Built by a former incident responder who hated the paperwork. It opens the incident channel, keeps the Jira ticket up to date, writes status reports, checks in when things go quiet, drafts the post-mortem and archives the channel.

## What it looks like

Everything below is a made-up incident.

**Open an incident.** The bot creates the channel and the Jira ticket, then pins what's known.

![Slack message for a new SEV2 incident with the lead, Jira ticket, what is known so far, and buttons for a status report and resolving](docs/open.png)

**Get a status report** that an executive can read in five seconds.

![Status card with time elapsed, containment, number impacted, data involved, deliberate or accidental, teams involved and next action](docs/status.png)

**Run the review from the post-mortem.** Security recommends, the department decides, and the page records who owns the risk.

![Confluence post-mortem with an at a glance table and a decisions table, where HR accepted one risk with a named owner and an annual check-in, and IT agreed to fix another by a set date](docs/post-mortem.png)

**Wrap up.** Only the channel manager can archive.

![Slack message thanking the team, noting three risks still need a decision, with an Archive button](docs/wrap-up.png)

This is a working prototype. It has run in a test Slack, Jira and Confluence, not on a real incident. Read [Before you use it on a real incident](#before-you-use-it-on-a-real-incident) first.

## How it works

| Step | What the bot does | What a person does |
|---|---|---|
| Open | Creates the channel and Jira ticket, invites people, pins the first summary | `/incident`, or "Start incident from this" on an alert message |
| Work | Keeps one running notes log on the ticket, updated every 5 minutes | Talks as usual |
| Report | Posts a status report every 60 minutes if there is something new | Checks and edits it before stakeholders see it |
| Nudge | Asks the lead for an update after 45 quiet minutes, then backs off | Taps "No change", "Add update" or "Snooze" |
| Resolve | Drafts the post-mortem on a Confluence page and posts the link | Edits it, shares it with the listed people, holds the review |
| Decide | Adds each decision to the page. Accepted risks get a risk register ticket and an annual audit check-in | Taps "Record a decision" for each risk |
| Archive | Checks everything is in Jira, closes the ticket, archives the channel | The channel manager taps "Archive" |

Two habits for responders: react with :pushpin:, or type it in the message, to mark a key event, and start a message with `//` to keep it out of the ticket.

## Commands

| Command | What it does |
|---|---|
| `/incident [title]` | Open an incident, from any other channel |
| `/incident status` | Write a status report now |
| `/incident lead @name` | Hand over the lead |
| `/incident resolve` | End the incident and draft the post-mortem |
| `/incident reopen` | Go back to working the incident |
| `/incident close <reason>` | Close a false positive, no post-mortem |

Run them in the main message box. Slack doesn't allow commands in threads.

## Decisions and accepted risks

Security doesn't accept risks. It raises the risk and makes the case for fixing it, and the department that owns the system decides. The post-mortem lists each open risk with security's recommendation. In the review, each one ends one of two ways:

- **The department will fix it:** the plan and a date.
- **The department accepts the risk:** what they're not doing, why, what they'll do instead (like a monthly audit), and a named department risk owner. The bot opens a ticket in `RISK_PROJECT` that keeps security's recommendation next to the department's reason, and links it to the incident.

Accepted risks get an annual audit check-in. Two weeks before it's due, the bot asks the department risk owner whether that has been happening, and whether they still accept the risk or want to fix it, and records the answer on the ticket.

With AI on, the department's reason and alternative are reworded in business terms before they're recorded. Whoever recorded the decision privately sees both versions.

The bot records what it's told. It doesn't check that the named person agreed, so confirm with them first. Check-ins need the bot running and its database kept. Set `SECURITY_TEAM` to your team's name.

## Set up

1. **Slack.** At api.slack.com/apps choose *Create New App > From a manifest* and paste `manifest.yaml`. Install it and copy the bot token (`xoxb-`). Under *Basic Information > App-Level Tokens*, create a token with `connections:write` (`xapp-`).
2. **Jira.** Create a service account that can create, comment on, attach to and transition issues in your incident project. In a JSM project it needs an agent licence. Create an API token for it. For post-mortem pages, add Confluence to the same site and give the account access to a restricted space.
3. **Settings.** Copy `.env.example` to `.env` and fill it in. If you set `STAKEHOLDER_CHANNEL`, invite the bot to that channel.
4. **Run it** with Docker or Python 3.11+.

   Docker:

   ```
   docker compose up -d --build
   ```

   `docker compose ps` shows whether it's healthy, and `docker compose down` stops it. Incident data stays in the `incident-data` volume. The container has no admin rights and can't change its own code.

   Mac or Linux:

   ```
   python3 -m venv venv && source venv/bin/activate
   pip install -r requirements.txt
   set -a; source .env; set +a
   python app.py
   ```

   Windows PowerShell:

   ```
   python -m venv venv
   venv\Scripts\python -m pip install -r requirements.txt
   Get-Content .env | Where-Object { $_ -match '^[A-Z]' } | ForEach-Object { $k,$v = $_ -split '=',2; [Environment]::SetEnvironmentVariable($k.Trim(), $v.Trim()) }
   venv\Scripts\python app.py
   ```

It connects out to Slack, so it needs no public URL. Run one copy only.

**First test:** open a SEV3 in a test Jira project, post a few messages, wait 5 minutes and check the ticket. In JSM, also open the ticket as a customer and confirm the notes are not visible.

## Before you use it on a real incident

- **AI is off by default.** With `AI_PROVIDER=none`, reports are built from templates and no notes go to a model. Once your security team approves a provider, change that one setting. If the AI fails, the bot falls back to the templates.
- **Secret redaction is best effort.** Common keys, tokens and `password=...` patterns are removed before notes are stored or sent. Phrases such as "the password is hunter2" are not caught. The original message stays in Slack.
- **Jira shows notes to anyone who can see the project.** Restrict the project if incidents are sensitive. In JSM, the ticket title and description can be visible to the requester; only comments are internal.
- **Post-mortems go to Confluence if `CONFLUENCE_SPACE` is set.** Slack only gets the link. Everyone who can view that space can see the page as soon as it is drafted, so use a restricted space. Without it, the post-mortem is a file on the Jira ticket.
- **Jira notes go in one internal comment** that the bot rewrites. To use a field instead, add a paragraph field to the project, put it on the edit screen and set `JIRA_NOTES_FIELD` to its name. In JSM, keep that field off the customer request form.
- **The database holds incident notes.** Encrypt and back up the `/data` volume.
- **Files stay in Slack.** The ticket records the file name only.
- **Only the channel manager can archive after a review.** That is the incident lead, or the people in `CHANNEL_MANAGERS` if you set it. Anyone in the channel can use the other buttons, change the lead, or run `/incident close`.
- Uses Jira Cloud (REST v3). Jira Data Center needs changes in `jira.py`.

Nothing is deleted automatically. Decide how long to keep it, and check with legal before you delete anything from a real incident.

## Tests

`pip install pytest && python -m pytest tests`

## License

[MIT](LICENSE). To report a security problem, see [SECURITY.md](SECURITY.md).
