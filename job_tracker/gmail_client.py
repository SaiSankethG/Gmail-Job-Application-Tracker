from __future__ import annotations

import base64
import json
import logging
import os
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import Resource, build
from googleapiclient.errors import HttpError
from oauthlib.oauth2.rfc6749.errors import AccessDeniedError, OAuth2Error


SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]


@dataclass(frozen=True)
class EmailMessage:
    message_id: str
    thread_id: str
    subject: str
    sender: str
    date_iso: str | None
    snippet: str
    plain_text: str
    html_text: str


def build_gmail_service(
    credentials_path: Path,
    token_path: Path,
    logger: logging.Logger | None = None,
) -> Resource:
    credentials_path = _resolve_credentials_path(credentials_path)
    if logger:
        logger.info("Using Gmail OAuth credentials: %s", credentials_path)

    creds = None
    if token_path.exists():
        creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not credentials_path.exists():
                raise FileNotFoundError(_missing_credentials_message(credentials_path))
            _validate_oauth_credentials(credentials_path)
            flow = InstalledAppFlow.from_client_secrets_file(str(credentials_path), SCOPES)
            try:
                creds = flow.run_local_server(port=0)
            except AccessDeniedError as exc:
                raise ValueError(_access_denied_message()) from exc
            except OAuth2Error as exc:
                raise ValueError(_oauth_error_message(exc)) from exc
        token_path.write_text(creds.to_json(), encoding="utf-8")

    return build("gmail", "v1", credentials=creds)


def _resolve_credentials_path(configured_path: Path) -> Path:
    env_path = os.environ.get("GMAIL_CREDENTIALS_PATH")
    if env_path:
        return Path(env_path).expanduser().resolve()
    if configured_path.exists():
        return configured_path

    candidates = sorted(configured_path.parent.glob("client_secret*.json"))
    if len(candidates) == 1:
        return candidates[0]
    return configured_path


def _validate_oauth_credentials(credentials_path: Path) -> None:
    try:
        payload = json.loads(credentials_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"{credentials_path} is not valid JSON. Download the OAuth client JSON again."
        ) from exc

    if not any(key in payload for key in ("installed", "web")):
        raise ValueError(
            f"{credentials_path} does not look like a Gmail OAuth client-secret file. "
            "Create an OAuth Client ID for a Desktop app and download that JSON."
        )

    if "web" in payload and "installed" not in payload:
        redirect_uris = payload["web"].get("redirect_uris", [])
        has_localhost_redirect = any(
            uri.startswith("http://localhost") or uri.startswith("http://127.0.0.1")
            for uri in redirect_uris
        )
        if not has_localhost_redirect:
            raise ValueError(
                f"{credentials_path} is a Web application OAuth client, not a Desktop app "
                "client. For this local script, create OAuth Client ID credentials with "
                "Application type = Desktop app, download that JSON, and place it in this "
                "folder. A Desktop app JSON usually contains an 'installed' section."
            )


def _missing_credentials_message(credentials_path: Path) -> str:
    return (
        f"Missing Gmail OAuth credentials file: {credentials_path}\n\n"
        "Fix:\n"
        "1. Open Google Cloud Console and enable the Gmail API.\n"
        "2. Create OAuth Client ID credentials with Application type = Desktop app.\n"
        "3. Download the JSON file.\n"
        f"4. Save or rename it to: {credentials_path}\n\n"
        "Tip: the script also auto-detects a single client_secret*.json file in the same "
        "folder as config.json.\n\n"
        "Alternative: set GMAIL_CREDENTIALS_PATH to the downloaded JSON path, "
        "or update credentials_path in config.json."
    )


def _access_denied_message() -> str:
    return (
        "Google OAuth returned access_denied.\n\n"
        "This is usually an OAuth consent screen setup issue, not a code issue.\n\n"
        "Fix in Google Cloud Console:\n"
        "1. Go to APIs & Services / OAuth consent screen or Google Auth Platform.\n"
        "2. Open Audience or Test users.\n"
        "3. If the app is in Testing, add the exact Gmail account you are signing in with "
        "as a test user.\n"
        "4. Confirm the Gmail API is enabled in the same Google Cloud project as this "
        "OAuth client.\n"
        "5. Run the script again and choose that same test-user Gmail account in the "
        "browser consent flow."
    )


def _oauth_error_message(exc: OAuth2Error) -> str:
    return (
        f"Google OAuth authorization failed: {exc}\n\n"
        "Check that Gmail API is enabled in the same Google Cloud project as the OAuth "
        "client, the OAuth consent screen is configured, and the account you select in "
        "the browser is allowed to use this app while it is in Testing."
    )


def search_messages(
    service: Resource,
    query: str,
    max_messages: int,
    logger: logging.Logger,
) -> list[str]:
    message_ids: list[str] = []
    page_token: str | None = None

    try:
        while len(message_ids) < max_messages:
            response = (
                service.users()
                .messages()
                .list(
                    userId="me",
                    q=query,
                    maxResults=min(500, max_messages - len(message_ids)),
                    pageToken=page_token,
                )
                .execute()
            )
            message_ids.extend(msg["id"] for msg in response.get("messages", []))
            page_token = response.get("nextPageToken")
            if not page_token:
                break
    except HttpError as exc:
        logger.exception("Gmail message search failed: %s", exc)
        raise

    return message_ids


def fetch_message(service: Resource, message_id: str) -> EmailMessage:
    raw = (
        service.users()
        .messages()
        .get(userId="me", id=message_id, format="full")
        .execute()
    )

    payload = raw.get("payload", {})
    headers = _headers_to_dict(payload.get("headers", []))
    plain_parts: list[str] = []
    html_parts: list[str] = []
    _collect_body_parts(payload, plain_parts, html_parts)

    date_iso = None
    if headers.get("date"):
        try:
            date_iso = parsedate_to_datetime(headers["date"]).date().isoformat()
        except (TypeError, ValueError):
            date_iso = None

    return EmailMessage(
        message_id=raw["id"],
        thread_id=raw.get("threadId", ""),
        subject=headers.get("subject", ""),
        sender=headers.get("from", ""),
        date_iso=date_iso,
        snippet=raw.get("snippet", ""),
        plain_text="\n".join(plain_parts),
        html_text="\n".join(html_parts),
    )


def _headers_to_dict(headers: list[dict[str, str]]) -> dict[str, str]:
    return {item["name"].lower(): item.get("value", "") for item in headers}


def _collect_body_parts(
    payload: dict[str, Any],
    plain_parts: list[str],
    html_parts: list[str],
) -> None:
    mime_type = payload.get("mimeType", "")
    body_data = payload.get("body", {}).get("data")

    if body_data:
        decoded = _decode_base64url(body_data)
        if mime_type == "text/plain":
            plain_parts.append(decoded)
        elif mime_type == "text/html":
            html_parts.append(decoded)

    for part in payload.get("parts", []) or []:
        _collect_body_parts(part, plain_parts, html_parts)


def _decode_base64url(value: str) -> str:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding).decode("utf-8", errors="replace")
