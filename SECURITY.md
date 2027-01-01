# Security

## Report a problem

Please don't open a public issue for a security problem. On this repo's **Security** tab, choose **Report a vulnerability**. Include what you did, what happened and which file is involved.

These count as security problems:

- Incident notes, a report or a post-mortem reached someone who shouldn't see it
- A common type of key or token got past redaction into Jira or the AI
- A report was shared without a person tapping Share

Never include real incident notes, names, keys or ticket links in a report. A made-up example works.

## What it can reach

- **Slack:** it can create channels, and read and post in the ones it's in.
- **Jira and Confluence:** whatever its service account can. Limit that account to your incident project and one restricted space.
- **AI:** nothing, until you choose a provider. It can only write drafts, and has no tools.
- Keys are kept in `.env` as plain text. Incident notes are kept in its database, which isn't encrypted by the bot.

## If a key leaks

Replace it at the service first: Slack, Atlassian or your AI provider. Then update `.env` and restart the bot. Removing it from a file or from GitHub isn't enough, because someone may already have a copy.

"Before you use it on a real incident" in the README covers the known limits.
