# Slack Monthly PDF Collector — Jenkins Pipeline

Collects every PDF uploaded to a Slack channel during a calendar month,
reminds (`@mentions`) members who haven't uploaded theirs yet, and uploads
each PDF **directly to Google Drive**, into a folder named `<MM-YYYY>` under
a parent folder you choose. PDFs are streamed from Slack straight into Drive
via a short-lived temp file — nothing is kept on local disk or any
intermediate server.

## Files

| File | Purpose |
|---|---|
| `Jenkinsfile` | Declarative pipeline: orchestration, scheduling, notifications |
| `scripts/slack_pdf_collector.py` | Talks to Slack + Google Drive: find PDFs, upload to Drive, diff channel members vs. uploaders, notify |
| `scripts/requirements.txt` | Pinned Python dependencies (`requests`, `google-api-python-client`, `google-auth`) |

## 1. Create the Slack App / Bot

1. Go to <https://api.slack.com/apps> → **Create New App** → From scratch.
2. Under **OAuth & Permissions**, add these **Bot Token Scopes**:
   - `channels:read` (or `groups:read` for private channels)
   - `channels:history` (or `groups:history` for private channels)
   - `files:read`
   - `users:read`
   - `chat:write`
   - `im:write` (only needed if you use `--notify-mode dm` or `both`)
3. **Install App to Workspace**, copy the **Bot User OAuth Token** (`xoxb-...`).
4. Invite the bot to the target channel: `/invite @your-bot-name`.
5. Get the channel ID: right-click the channel name in Slack → **View channel details** → copy the ID at the bottom (e.g. `C0123456789`).

## 2. Create the Google Drive Service Account

1. In [Google Cloud Console](https://console.cloud.google.com/), pick/create a project, then
   enable the **Google Drive API** (APIs & Services → Library → search "Google Drive API" → Enable).
2. Go to **APIs & Services → Credentials → Create Credentials → Service account**.
   Give it a name (e.g. `jenkins-pdf-uploader`), no roles are needed at the project level.
3. Open the new service account → **Keys** tab → **Add Key → Create new key → JSON**.
   This downloads a `.json` key file — treat it like a password.
4. In Google Drive, create (or pick) the parent folder that will hold all the
   `<MM-YYYY>` subfolders, open it, and **share it** with the service account's
   email address (looks like `jenkins-pdf-uploader@<project>.iam.gserviceaccount.com`),
   giving it **Editor** / "Content manager" access.
5. Get that parent folder's ID from its URL:
   `https://drive.google.com/drive/folders/<THIS-PART-IS-THE-ID>`.

## 3. Jenkins Credentials

In **Manage Jenkins → Credentials**, add:

| Credential ID | Type | Value |
|---|---|---|
| `SLACK_BOT_TOKEN_CRED` | Secret text | the `xoxb-...` bot token |
| `GDRIVE_SERVICE_ACCOUNT_CRED` | Secret file | the service-account `.json` key file from step 2.3 above |

The pipeline binds `GDRIVE_SERVICE_ACCOUNT_CRED` to a temporary file path at
runtime and passes it to the script via `--gdrive-credentials-file`; the key
material never appears in console logs.

## 4. Jenkins Job

1. Create a **Multibranch Pipeline** (or a **Pipeline** job) pointing at the repo containing this `Jenkinsfile`.
2. Ensure the build agent (label `linux`) has `python3` (>= 3.9) available.
3. Required plugins: Pipeline, Git, **Credentials Binding**, Timestamper, AnsiColor, Pipeline Utility Steps (for `readJSON`).
4. Set the job parameters' defaults (`CHANNEL_ID`, `GDRIVE_PARENT_FOLDER_ID`, `BUILD_STATUS_CHANNEL`) to your real values, or leave them as placeholders and override per-run.
5. The pipeline is already scheduled via `cron('H 3 1 * *')` — it runs automatically on the 1st of each month at ~03:00 and processes **the previous month** by default (leave `TARGET_MONTH` blank). You can also trigger it manually with "Build with Parameters" and a specific `TARGET_MONTH` (e.g. `2026-11`) for backfills.

## 5. Behavior notes

- **Nothing touches local disk persistently**: each PDF is streamed from Slack to a temp file and immediately uploaded to Drive, then the temp file is deleted — even on the Jenkins agent, only the small `summary.json` is archived.
- **Skips duplicates**: before uploading, the script checks whether a file with the same generated name (`<slackFileId>_<originalName>.pdf`) already exists in that month's Drive folder, and skips re-uploading it if so (`--skip-existing`, on by default). Safe to re-run a month.
- **Bots & deactivated users** are automatically excluded from the "missing" list.
- Use `--exclude-users U111,U222` (wired through as an extra pipeline param if you need it) to permanently ignore specific accounts (e.g. a channel-management bot that isn't a real contributor).
- `FAIL_ON_MISSING` only ever marks the build **UNSTABLE**, never **FAILED** — a human not having uploaded a file yet isn't a pipeline bug.
- The final Slack status message (build result + counts + Jenkins build link) is posted to `BUILD_STATUS_CHANNEL` on every run, regardless of outcome.
- `summary.json` records each file's `drive_file_id` and `drive_web_view_link` so you (or another job) can link directly to what was uploaded.

## 6. Run it locally (for testing, outside Jenkins)

`--channel` takes the Slack **channel ID** (not the channel name) — the
`C...` string you copied in [step 1.5](#1-create-the-slack-app--bot) via
**View channel details** in Slack. `--gdrive-parent-folder-id` is the Drive
folder ID from [step 2.5](#2-create-the-google-drive-service-account). Both
values below are placeholders; replace them with your real IDs.

```bash
export SLACK_BOT_TOKEN=xoxb-...
export GOOGLE_APPLICATION_CREDENTIALS=/path/to/service-account.json
python3 -m venv .venv && source .venv/bin/activate
pip install -r scripts/requirements.txt

python3 scripts/slack_pdf_collector.py \
    --channel C0123456789 \
    --month 2026-11 \
    --gdrive-parent-folder-id 1AbCdEfGhIjKlMnOpQrStUvWxYz \
    --notify-mode channel \
    --summary-file ./summary.json
```

Inspect `summary.json` to see exactly what was uploaded/notified before
wiring it into Jenkins.