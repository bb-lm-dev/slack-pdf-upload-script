#!/usr/bin/env python3
"""
slack_pdf_collector.py

Monthly Slack-channel PDF collector -> Google Drive.

What it does
------------
1. Connects to Slack using a Bot Token (files:read, channels:read /
   groups:read, users:read, chat:write scopes).
2. Finds every PDF file uploaded to a given channel within a given calendar
   month (YYYY-MM).
3. Streams each PDF straight from Slack into a "<MM-YYYY>" folder on Google
   Drive (created under a parent folder you specify) -- nothing is kept on
   local disk beyond a short-lived temp file used to bridge the download and
   upload.
4. Builds the list of human, non-bot channel members and diffs it against the
   set of members who uploaded at least one PDF that month.
5. Posts a Slack message in the channel (and optionally DMs each person)
   that @-mentions everyone who has NOT uploaded a PDF yet.
6. Writes a machine-readable summary.json (counts, Drive file/folder links,
   missing members) that the Jenkins pipeline reads to decide build status.

Usage
-----
python3 slack_pdf_collector.py \
    --channel C0123456789 \
    --month 2026-12 \
    --gdrive-parent-folder-id 1AbCdEfGhIjKlMnOpQrStUvWxYz \
    --notify-mode channel        # channel | dm | both | none
    --fail-on-missing            # optional: exit 2 if anyone is missing

Required environment variables
-------------------------------
SLACK_BOT_TOKEN              Slack bot token (xoxb-...). Never pass as a CLI
                              arg so it doesn't land in Jenkins console logs.
GOOGLE_APPLICATION_CREDENTIALS
                              Path to a Google service-account JSON key file
                              with access to Drive (scope
                              https://www.googleapis.com/auth/drive). Can
                              also be passed explicitly via
                              --gdrive-credentials-file.

The target Drive folder (--gdrive-parent-folder-id) must be shared with the
service account's client_email as at least "Editor" / "Content manager".

Exit codes
----------
0 - success, nobody missing (or --fail-on-missing not set)
1 - hard failure (API/auth/network error, bad arguments)
2 - success but at least one member has not uploaded a PDF, and
    --fail-on-missing was passed (lets Jenkins mark the build UNSTABLE)
"""

import argparse
import calendar
import json
import logging
import os
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import requests
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from googleapiclient.errors import HttpError

SLACK_API = "https://slack.com/api"
MAX_RETRIES = 5
RETRY_BACKOFF_BASE = 1.5
PAGE_LIMIT = 200
DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive"]
DRIVE_FOLDER_MIME = "application/vnd.google-apps.folder"

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("slack_pdf_collector")


class SlackAPIError(Exception):
    pass


class SlackClient:
    def __init__(self, token: str):
        self.session = requests.Session()
        self.session.headers.update({"Authorization": f"Bearer {token}"})

    def _call(self, method: str, http_method: str = "GET", **params):
        url = f"{SLACK_API}/{method}"
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                if http_method == "GET":
                    resp = self.session.get(url, params=params, timeout=30)
                else:
                    resp = self.session.post(url, data=params, timeout=30)
            except requests.RequestException as exc:
                if attempt == MAX_RETRIES:
                    raise SlackAPIError(f"{method}: network error: {exc}") from exc
                time.sleep(RETRY_BACKOFF_BASE ** attempt)
                continue

            if resp.status_code == 429:
                retry_after = int(resp.headers.get("Retry-After", "5"))
                log.warning("Rate limited on %s, sleeping %ss", method, retry_after)
                time.sleep(retry_after)
                continue

            data = resp.json()
            if not data.get("ok"):
                error = data.get("error", "unknown_error")
                # These are transient-ish and worth a retry
                if error in {"internal_error", "service_unavailable", "timeout"} and attempt < MAX_RETRIES:
                    time.sleep(RETRY_BACKOFF_BASE ** attempt)
                    continue
                raise SlackAPIError(f"{method} failed: {error}")
            return data

        raise SlackAPIError(f"{method}: exhausted retries")

    def paginate(self, method: str, items_key: str, http_method: str = "GET", **params):
        cursor = None
        while True:
            call_params = dict(params)
            if cursor:
                call_params["cursor"] = cursor
            data = self._call(method, http_method=http_method, **call_params)
            for item in data.get(items_key, []):
                yield item
            cursor = data.get("response_metadata", {}).get("next_cursor")
            if not cursor:
                break

    def list_pdf_files(self, channel: str, ts_from: float, ts_to: float):
        return list(
            self.paginate(
                "files.list",
                items_key="files",
                channel=channel,
                ts_from=int(ts_from),
                ts_to=int(ts_to),
                types="pdf",
                count=PAGE_LIMIT,
            )
        )

    def channel_members(self, channel: str):
        return list(
            self.paginate(
                "conversations.members",
                items_key="members",
                channel=channel,
                limit=PAGE_LIMIT,
            )
        )

    def user_info(self, user_id: str):
        return self._call("users.info", user=user_id)["user"]

    def post_message(self, channel: str, text: str):
        return self._call(
            "chat.postMessage", http_method="POST", channel=channel, text=text,
            unfurl_links=False, unfurl_media=False,
        )

    def open_dm(self, user_id: str) -> str:
        data = self._call("conversations.open", http_method="POST", users=user_id)
        return data["channel"]["id"]

    def download_file_to(self, url_private_download: str, dest: Path):
        """Stream a Slack file to a local path (used only as a transient
        bridge before uploading to Drive; the caller deletes it afterward)."""
        resp = self.session.get(url_private_download, stream=True, timeout=60)
        resp.raise_for_status()
        dest.parent.mkdir(parents=True, exist_ok=True)
        with open(dest, "wb") as f:
            for chunk in resp.iter_content(chunk_size=1 << 16):
                f.write(chunk)


class DriveClient:
    def __init__(self, credentials_file: str):
        creds = service_account.Credentials.from_service_account_file(
            credentials_file, scopes=DRIVE_SCOPES
        )
        self.service = build("drive", "v3", credentials=creds, cache_discovery=False)

    def _retry(self, request):
        last_exc = None
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                return request.execute()
            except HttpError as exc:
                last_exc = exc
                if exc.resp.status in (403, 429, 500, 502, 503) and attempt < MAX_RETRIES:
                    time.sleep(RETRY_BACKOFF_BASE ** attempt)
                    continue
                raise
        raise last_exc

    def get_or_create_folder(self, name: str, parent_id: str) -> str:
        safe_name = name.replace("'", "\\'")
        query = (
            f"name = '{safe_name}' and '{parent_id}' in parents "
            f"and mimeType = '{DRIVE_FOLDER_MIME}' and trashed = false"
        )
        results = self._retry(
            self.service.files().list(
                q=query, spaces="drive", fields="files(id, name)",
                supportsAllDrives=True, includeItemsFromAllDrives=True,
            )
        )
        existing = results.get("files", [])
        if existing:
            return existing[0]["id"]

        metadata = {"name": name, "mimeType": DRIVE_FOLDER_MIME, "parents": [parent_id]}
        folder = self._retry(
            self.service.files().create(
                body=metadata, fields="id", supportsAllDrives=True
            )
        )
        return folder["id"]

    def find_file_in_folder(self, name: str, parent_id: str):
        safe_name = name.replace("'", "\\'")
        query = f"name = '{safe_name}' and '{parent_id}' in parents and trashed = false"
        results = self._retry(
            self.service.files().list(
                q=query, spaces="drive", fields="files(id, name, webViewLink)",
                supportsAllDrives=True, includeItemsFromAllDrives=True,
            )
        )
        existing = results.get("files", [])
        return existing[0] if existing else None

    def upload_pdf(self, local_path: Path, drive_filename: str, parent_id: str) -> dict:
        media = MediaFileUpload(str(local_path), mimetype="application/pdf", resumable=True)
        metadata = {"name": drive_filename, "parents": [parent_id]}
        uploaded = self._retry(
            self.service.files().create(
                body=metadata, media_body=media,
                fields="id, name, webViewLink", supportsAllDrives=True,
            )
        )
        return uploaded


def month_bounds(month_str: str):
    """month_str = 'YYYY-MM' -> (start_epoch, end_epoch, 'MM-YYYY')"""
    dt = datetime.strptime(month_str, "%Y-%m").replace(tzinfo=timezone.utc)
    start = dt.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    last_day = calendar.monthrange(dt.year, dt.month)[1]
    end = dt.replace(day=last_day, hour=23, minute=59, second=59)
    folder_name = f"{dt.month:02d}-{dt.year}"
    return start.timestamp(), end.timestamp(), folder_name


def safe_filename(file_obj: dict) -> str:
    name = file_obj.get("name") or f"{file_obj['id']}.pdf"
    name = name.replace("/", "_").replace("\\", "_").strip()
    if not name.lower().endswith(".pdf"):
        name += ".pdf"
    # prefix with file id to guarantee uniqueness even if two people upload "report.pdf"
    return f"{file_obj['id']}_{name}"


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--channel", required=True, help="Slack channel ID (e.g. C0123456789)")
    parser.add_argument("--month", required=True, help="Target month, format YYYY-MM")
    parser.add_argument("--gdrive-parent-folder-id", required=True,
                         help="Drive folder ID under which the <MM-YYYY> folder is created")
    parser.add_argument("--gdrive-credentials-file", default=os.environ.get("GOOGLE_APPLICATION_CREDENTIALS"),
                         help="Path to the Google service-account JSON key file "
                              "(defaults to $GOOGLE_APPLICATION_CREDENTIALS)")
    parser.add_argument("--notify-mode", choices=["channel", "dm", "both", "none"], default="channel",
                         help="How to notify members who haven't uploaded a PDF")
    parser.add_argument("--summary-file", default="summary.json", help="Where to write the JSON summary")
    parser.add_argument("--fail-on-missing", action="store_true",
                         help="Exit with code 2 if any member has not uploaded a PDF")
    parser.add_argument("--exclude-users", default="", help="Comma-separated Slack user IDs to ignore (e.g. channel bots/managers)")
    parser.add_argument("--skip-existing", action="store_true", default=True,
                         help="Skip re-uploading a PDF if a file with the same name already exists "
                              "in the destination Drive folder (default: on)")
    args = parser.parse_args()

    token = os.environ.get("SLACK_BOT_TOKEN")
    if not token:
        log.error("SLACK_BOT_TOKEN environment variable is not set")
        return 1

    if not args.gdrive_credentials_file or not os.path.isfile(args.gdrive_credentials_file):
        log.error("Google service-account credentials file not found: %r "
                   "(set --gdrive-credentials-file or $GOOGLE_APPLICATION_CREDENTIALS)",
                   args.gdrive_credentials_file)
        return 1

    try:
        ts_from, ts_to, folder_name = month_bounds(args.month)
    except ValueError:
        log.error("Invalid --month value %r, expected YYYY-MM", args.month)
        return 1

    excluded = {u.strip() for u in args.exclude_users.split(",") if u.strip()}
    slack = SlackClient(token)

    try:
        drive = DriveClient(args.gdrive_credentials_file)
    except Exception as exc:  # noqa: BLE001 - surface any auth/setup problem clearly
        log.error("Failed to initialize Google Drive client: %s", exc)
        return 1

    uploaded_files = []
    try:
        log.info("Fetching PDF files for channel=%s month=%s", args.channel, args.month)
        files = slack.list_pdf_files(args.channel, ts_from, ts_to)
        log.info("Found %d PDF file(s) in Slack", len(files))

        drive_folder_id = drive.get_or_create_folder(folder_name, args.gdrive_parent_folder_id)
        log.info("Using Drive folder '%s' (id=%s)", folder_name, drive_folder_id)

        uploaders = set()
        with tempfile.TemporaryDirectory(prefix="slack_pdf_") as tmp_dir:
            for f in files:
                uploader = f.get("user")
                if uploader:
                    uploaders.add(uploader)

                url = f.get("url_private_download") or f.get("url_private")
                if not url:
                    log.warning("File %s has no download URL, skipping", f.get("id"))
                    continue

                drive_filename = safe_filename(f)

                if args.skip_existing:
                    existing = drive.find_file_in_folder(drive_filename, drive_folder_id)
                    if existing:
                        log.info("Already on Drive, skipping upload: %s", drive_filename)
                        uploaded_files.append({
                            "id": f.get("id"),
                            "name": f.get("name"),
                            "uploader": uploader,
                            "drive_file_id": existing["id"],
                            "drive_web_view_link": existing.get("webViewLink"),
                            "size": f.get("size"),
                            "timestamp": f.get("timestamp"),
                            "status": "already_present",
                        })
                        continue

                tmp_path = Path(tmp_dir) / drive_filename
                log.info("Streaming %s from Slack -> Drive folder '%s'", f.get("name"), folder_name)
                slack.download_file_to(url, tmp_path)

                try:
                    drive_file = drive.upload_pdf(tmp_path, drive_filename, drive_folder_id)
                finally:
                    tmp_path.unlink(missing_ok=True)

                uploaded_files.append({
                    "id": f.get("id"),
                    "name": f.get("name"),
                    "uploader": uploader,
                    "drive_file_id": drive_file["id"],
                    "drive_web_view_link": drive_file.get("webViewLink"),
                    "size": f.get("size"),
                    "timestamp": f.get("timestamp"),
                    "status": "uploaded",
                })

        log.info("Fetching channel members")
        member_ids = slack.channel_members(args.channel)

        members = []
        for uid in member_ids:
            if uid in excluded:
                continue
            try:
                info = slack.user_info(uid)
            except SlackAPIError as exc:
                log.warning("Could not fetch user info for %s: %s", uid, exc)
                continue
            if info.get("is_bot") or info.get("deleted") or uid == "USLACKBOT":
                continue
            members.append({
                "id": uid,
                "name": info.get("real_name") or info.get("name"),
            })

        member_ids_clean = {m["id"] for m in members}
        missing = [m for m in members if m["id"] not in uploaders]

        log.info("Channel members (human, active): %d", len(member_ids_clean))
        log.info("Members who uploaded a PDF: %d", len(uploaders & member_ids_clean))
        log.info("Members missing a PDF: %d", len(missing))

        if missing and args.notify_mode != "none":
            mentions = " ".join(f"<@{m['id']}>" for m in missing)
            month_label = datetime.strptime(args.month, "%Y-%m").strftime("%B %Y")
            text = (
                f":warning: Reminder: the following members have not uploaded their "
                f"PDF for *{month_label}* yet: {mentions}\n"
                f"Please upload it in this channel at your earliest convenience."
            )
            if args.notify_mode in ("channel", "both"):
                slack.post_message(args.channel, text)
                log.info("Posted reminder message in channel")
            if args.notify_mode in ("dm", "both"):
                for m in missing:
                    try:
                        dm_channel = slack.open_dm(m["id"])
                        slack.post_message(
                            dm_channel,
                            f":warning: You have not uploaded your PDF for *{month_label}* "
                            f"in <#{args.channel}> yet. Please upload it when you can.",
                        )
                    except SlackAPIError as exc:
                        log.warning("Could not DM %s: %s", m["id"], exc)
        elif not missing:
            log.info("Everyone has uploaded a PDF this month, no notification needed")

        summary = {
            "channel": args.channel,
            "month": args.month,
            "folder_name": folder_name,
            "drive_folder_id": drive_folder_id,
            "pdf_count": len(uploaded_files),
            "uploaded_files": uploaded_files,
            "member_count": len(member_ids_clean),
            "uploaded_count": len(uploaders & member_ids_clean),
            "missing_members": missing,
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }
        Path(args.summary_file).write_text(json.dumps(summary, indent=2))
        log.info("Summary written to %s", args.summary_file)

    except SlackAPIError as exc:
        log.error("Slack API error: %s", exc)
        return 1
    except HttpError as exc:
        log.error("Google Drive API error: %s", exc)
        return 1

    if missing and args.fail_on_missing:
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
