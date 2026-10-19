# Daily Report Bot

Automated daily standup posted to your Slack DM, generated from your GitHub activity.

Every weekday at **16:50 local time**, this script:

1. Reads today's GitHub activity for the configured user (PRs merged, PRs opened, issues, comments, commits) through the GitHub REST API. Optionally restricted to one or more GitHub orgs via `github_org`.
2. Enriches each item via the `gh` CLI with full bodies, labels, change stats, and the bodies of any issues those PRs reference.
3. Optionally pulls your Slack messages from today via `search.messages` (requires a User OAuth Token) so the report can also cover non-coding work — decisions, discussions, async reviews.
4. Sends the structured activity to an LLM (`codex` CLI by default) that rewrites it as a CEO-friendly "Today:" list, translating technical work into business outcomes and tagging in-flight items with `ongoing:`. Each GitHub-derived bullet ends with a plain-text reference such as `(PR #471)`, which the script turns into a Slack link back to the PR or issue.
   `llm_backend` accepts a **list** — the backends are tried in order until one succeeds (e.g. `["codex", "gemini"]`), so a backend outage does not cost you the report.
5. Posts the result to your Slack DM via an incoming webhook.

If the LLM step is unavailable, the script falls back to a mechanical formatter that lists each PR / issue / commit verbatim with Markdown links.

---

## Prerequisites

These must already be installed and configured on your Mac:

- **Python 3.10+** — `/usr/bin/python3` is fine.
- **`gh` CLI** — must be authenticated (`gh auth status` should succeed).
- **`codex` CLI** — must be logged in (`codex login`). Optional: if missing, set `"llm_backend": "anthropic"` or `"gemini"` and provide the matching API key instead, or set `"llm_backend": "none"` to use the mechanical formatter.
  The Codex desktop app ships its CLI at `/Applications/Codex.app/Contents/Resources`; that path is already on the plist's `PATH` and in the script's own lookup list.
- **A Slack incoming webhook URL** — created in your workspace, scoped to post into your DM (channel ID like `D...`).
- **A GitHub Personal Access Token** — `repo`, `read:user`, `read:org` scopes. Stored in `config.json`.

---

## File layout

After cloning the repo (referred to below as `$REPO`):

```
$REPO/
├── daily_report.py              # Main script
├── config.example.json          # Template — copy to config.json and fill in
├── config.json                  # Your secrets (gitignored, chmod 600)
├── com.<your-handle>.daily-report.plist  # launchd schedule (gitignored — see below)
├── setup.sh                     # One-time installer for the launchd job
├── .gitignore
├── README.md                    # This file
├── daily_report.log             # Append-only run log (gitignored)
├── launchd.out.log              # launchd stdout (gitignored)
└── launchd.err.log              # launchd stderr (gitignored)
```

`config.json` and the personal launchd plist are gitignored because they contain machine-specific paths or secrets.

---

## Configuration

1. Copy the template:
   ```bash
   cp config.example.json config.json
   chmod 600 config.json
   ```
2. Edit `config.json`:
   ```json
   {
     "github_token":      "ghp_xxxxxxxxxxxxxxxxxxxx",
     "github_user":       "your-github-login",
     "github_org":        "your-org-name",
     "slack_webhook_url": "https://hooks.slack.com/services/T.../B.../...",
     "slack_channel":     "Dxxxxxxxxx",
     "llm_backend":       ["codex", "gemini"],
     "gemini_api_key":    "AIza..."
   }
   ```

Keys:

| Key | Required | Notes |
|---|---|---|
| `github_token` | yes | GitHub PAT (`ghp_...`). Used to fetch your activity from the GitHub REST API. |
| `github_user`  | yes | Your GitHub login. |
| `github_org`   | no  | Restrict activity to repos owned by this org. String or list (`["org-a", "org-b"]`). Omit to include every repo you touched, including personal ones. |
| `slack_webhook_url` | yes | Incoming webhook URL. |
| `slack_channel` | yes | Channel/DM ID the webhook should post to. For DMs use the `D...` ID. |
| `slack_user_token` | no | User OAuth Token (`xoxp-...`) with scopes `search:read` and `users:read`. When set, today's own Slack messages are added to the LLM context. See "Optional: include your Slack messages" below. |
| `sources` | no | Which activity sources to pull. Array of `"github"` and/or `"slack"`. Defaults to `["github", "slack"]` (both). Set to e.g. `["github"]` to disable Slack messages permanently. |
| `llm_backend`  | no  | `"codex"`, `"anthropic"`, `"gemini"`, `"none"`, or a **list** of them tried in order as a fallback chain (e.g. `["codex", "gemini"]`). Default: `"codex"` if the CLI is installed, else whichever API key is set, else `"none"`. |
| `anthropic_api_key` | conditional | Required only if the chain includes `"anthropic"`. |
| `gemini_api_key` | conditional | Required only if the chain includes `"gemini"`. Uses `gemini-2.5-flash`. |

The file should be `chmod 600` (`setup.sh` enforces this).

---

## Optional: include your Slack messages

By default the report covers GitHub activity only. You can additionally pull today's own Slack messages — useful for capturing decisions, design discussions, async reviews, and any other non-coding work that lives in Slack but never shows up in a PR.

This requires a Slack **User OAuth Token** (a token that acts on your behalf, not a bot token), with the scopes `search:read` and `users:read`. Set up:

1. Go to https://api.slack.com/apps and sign in to the same workspace as your DM destination.
2. Click **Create New App** → **From scratch**. Name it e.g. `Daily Report Reader`, pick your workspace, click **Create App**.
   - If you already have a Slack app for your incoming webhook, you can reuse it instead of creating a new one.
3. In the left sidebar click **OAuth & Permissions**.
4. Scroll down to the **Scopes** section. Below the *Bot Token Scopes* you will find a separate *User Token Scopes* section.
5. Under **User Token Scopes** click **Add an OAuth Scope** and add:
   - `search:read`
   - `users:read`
6. Scroll back to the top of the **OAuth & Permissions** page and click the green **Install to Workspace** button (or **Reinstall to Workspace** if you reused an existing app). Approve the consent screen.
7. After install, a new **User OAuth Token** appears at the top of the page, starting with `xoxp-`. Copy it.
8. Add it to `config.json`:
   ```json
   {
     ...
     "slack_user_token": "xoxp-...",
     "sources": ["github", "slack"]
   }
   ```
9. Run `python3 daily_report.py --dry-run` to verify. The log should show `Slack: fetched N messages for YYYY-MM-DD`.

### Limiting which sources are used

- `"sources": ["github", "slack"]` (or omit the key entirely) — use both. **Default.**
- `"sources": ["github"]` — GitHub only. Slack messages are never fetched even if a token is set.
- `"sources": ["slack"]` — Slack only. GitHub fetch is skipped entirely.

You can also override per run from the CLI:

```bash
# Skip Slack just for this run
python3 daily_report.py --no-slack --dry-run

# Skip GitHub just for this run
python3 daily_report.py --no-github --dry-run
```

The CLI flags subtract from whatever `sources` resolves to in config; they never re-enable a source the config disabled.

### Security notes for the Slack token

The User OAuth Token (`xoxp-...`) acts on your behalf and can read everything you can read in Slack. Treat it like a password.

- Keep it only in `config.json` (already gitignored, already `chmod 600`).
- To rotate: revisit your Slack app → **OAuth & Permissions** → **Reinstall to Workspace**. The previous token is then invalidated; paste the new one into `config.json`.
- To stop using Slack as a source: set `"sources": ["github"]` and remove the token from `config.json`.

---

## Creating your personal launchd plist

The plist contains your `$HOME` and the absolute path to `$REPO`, so the live copy is gitignored. The repo ships a template called `com.daily-report.plist.example`. Generate your local copy from it once:

```bash
cp com.daily-report.plist.example com.daily-report.plist
sed -i '' "s|__HOME__|$HOME|g; s|__REPO__|$(pwd)|g" com.daily-report.plist
```

This produces a working plist with your real paths substituted into the two `__HOME__` / `__REPO__` placeholders.

If you want a more identifying label (e.g. `com.<your-handle>.daily-report`):

1. Rename the file: `mv com.daily-report.plist com.<your-handle>.daily-report.plist`
2. Edit the `<Label>` value inside the file to match the new filename (minus `.plist`).
3. `setup.sh` auto-detects any single `com.*.daily-report.plist` in the repo, so no further config is needed.

---

## First-time setup

From your Mac terminal, inside the repo:

```bash
# 1. Verify the config has been edited with your real values.
cat config.json

# 2. Make sure your personal plist exists (see section above).
ls com.*.daily-report.plist

# 3. Lock down permissions and install the launchd job.
bash setup.sh
```

`setup.sh`:

- Chmods `config.json` to `600` and `daily_report.py` to `755`.
- Copies the plist to `~/Library/LaunchAgents/`.
- Calls `launchctl unload` then `launchctl load` to register the schedule.

After running it, the job is live. The next post will go out at the next 16:50 Mon–Fri.

> Note: `setup.sh` looks for a plist file named after the `LABEL` variable at the top of the script. Edit that variable to match whatever filename you used (e.g. `com.daily-report` or `com.<your-handle>.daily-report`).

---

## Operating commands

Run these from inside the repo directory (`$REPO`):

```bash
# Preview today's report without posting (uses LLM if configured)
/usr/bin/python3 ./daily_report.py --dry-run

# Preview using the mechanical formatter only (no LLM)
/usr/bin/python3 ./daily_report.py --dry-run --no-llm

# Preview using only one source for this run
/usr/bin/python3 ./daily_report.py --dry-run --no-slack
/usr/bin/python3 ./daily_report.py --dry-run --no-github

# Send a real post right now (e.g. for testing the Slack integration end-to-end)
/usr/bin/python3 ./daily_report.py

# Send a real post tagged [TEST]
/usr/bin/python3 ./daily_report.py --test

# Pause the automatic daily run
launchctl unload ~/Library/LaunchAgents/com.daily-report.plist

# Resume the automatic daily run
launchctl load ~/Library/LaunchAgents/com.daily-report.plist

# Confirm the job is currently loaded
launchctl list | grep daily-report

# Follow the script's log live
tail -f ./daily_report.log

# Check launchd's own stdout/stderr (helpful when troubleshooting a failed run)
tail -n 100 ./launchd.out.log
tail -n 100 ./launchd.err.log
```

(Adjust `com.daily-report.plist` to whatever filename you chose.)

---

## Changing the schedule

The job fires at exactly **16:50 local time, Monday–Friday**.

To change it, edit your local plist file. Each `<dict>` inside `StartCalendarInterval` is one trigger time. `Weekday` is `1`–`7` (Monday=1), `Hour` is `0`–`23` (24-hour), `Minute` is `0`–`59`.

After editing the plist:

```bash
launchctl unload ~/Library/LaunchAgents/com.daily-report.plist
cp ./com.daily-report.plist ~/Library/LaunchAgents/
launchctl load ~/Library/LaunchAgents/com.daily-report.plist
```

---

## Changing the output format / tone

The wording of the bullets is controlled by the system prompt at the top of `daily_report.py`:

```python
LLM_SYSTEM_PROMPT = """You convert today's GitHub activity into a daily report...
```

Edit this string and the next run picks it up immediately. No reinstall needed.

The mechanical fallback (used when `llm_backend = "none"` or **every** backend in the chain fails) is produced by `build_bullets()` further down in the same file.

Source references (`PR #471`, `Issue #440`) are emitted as plain text by the LLM, then rewritten into Slack links by `linkify_refs()`. A number that matches two different repos from today is deliberately left unlinked rather than risk pointing at the wrong item.

---

## Rotating credentials

1. Generate a new GitHub PAT at https://github.com/settings/tokens with scopes `repo`, `read:user`, `read:org`.
2. Replace the `github_token` value in `config.json`.
3. Done — the script reads the file on every run, so the next execution picks up the new token.

The same pattern applies to rotating the Slack webhook URL, the Anthropic API key, or the Gemini API key.

---

## Disabling for a while

To stop the daily post (e.g. while on vacation):

```bash
launchctl unload ~/Library/LaunchAgents/com.daily-report.plist
```

To re-enable:

```bash
launchctl load ~/Library/LaunchAgents/com.daily-report.plist
```

To uninstall completely:

```bash
launchctl unload ~/Library/LaunchAgents/com.daily-report.plist
rm ~/Library/LaunchAgents/com.daily-report.plist
```

The script directory itself can stay; the launchd job is the only "installed" piece.

---

## Troubleshooting

**"`gh` CLI not available — skipping enrichment"**
The script falls back to the basic GitHub REST API data. Posts still go out, just with less context for the LLM. Run `gh auth status` to verify your local install.

**"LLM backend codex failed: ..."**
One backend died; the script moves on to the next one in the `llm_backend` chain and logs which one actually produced the post (`posting to Slack channel ... (backend=gemini)`). Only if *all* of them fail does it fall back to the mechanical formatter. Run `codex exec "test"` interactively to verify codex itself.

**"The 'gpt-5.x' model is not supported when using Codex with a ChatGPT account"**
The `codex` CLI defaults to a model your plan cannot reach. Either pin a supported model in your codex config, or rely on the fallback chain (`"llm_backend": ["codex", "gemini"]`).

**Report covers repos from another org**
Set `github_org` in `config.json`. GitHub's search API ANDs multiple `org:` qualifiers together, so the script issues one query per org and merges the results — a list works as expected.

**"GitHub fetch failed"**
The script posts a `:warning: GitHub fetch failed: ...` message to Slack so you know something broke. Most common cause: the PAT has expired — rotate it.

**Post lands in Slack but says "[TEST]"**
You ran with `--test`. Remove the flag for a normal post.

**Run-time looks fine but nothing in Slack**
Check `daily_report.log` for the final `posted: ...` line. If it's there, the webhook accepted the message — open Slack and search for "Today:". If it's missing, look at the log entries above it for the error.

**launchd run produced no log file**
The job may not be loaded. Run `launchctl list | grep daily-report`. If it returns nothing, run `launchctl load ~/Library/LaunchAgents/com.daily-report.plist`.

---

## Manual rerun for a specific date

The script always reports on TODAY based on the local clock. To regenerate a past day's report you'd need to temporarily edit `fetch_today_activity()` to anchor on a different date. There is no CLI flag for that — backfilling is not the use case this script was built for.

---

## Security notes

- `config.json` contains your GitHub PAT, Slack webhook URL, and (optionally) a Slack User OAuth Token. It is `chmod 600` and gitignored. Never commit it.
- The Slack User OAuth Token (`xoxp-...`) acts on your behalf and can read everything you can read in Slack. Treat it like a password. Rotate via the Slack app dashboard → Reinstall to Workspace.
- The launchd plist contains your `$HOME` path and is gitignored by default. Generate it locally per the instructions above.
- The Anthropic API key, if used, is only read on each script run; rotating it is just an edit to `config.json`.
