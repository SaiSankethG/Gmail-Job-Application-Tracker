from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class TrackerConfig:
    excel_path: Path
    sheet_name: str
    credentials_path: Path
    token_path: Path
    processed_state_path: Path
    log_file: Path
    lookback_days: int
    max_messages: int
    confirmation_keywords: list[str]
    rejection_keywords: list[str]
    sender_filters: list[str]
    enable_link_enrichment: bool
    link_fetch_timeout_seconds: int
    max_links_to_fetch_per_email: int


def _resolve_path(raw: str, base_dir: Path) -> Path:
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = base_dir / path
    return path


def load_config(config_path: str | Path) -> TrackerConfig:
    path = Path(config_path).expanduser().resolve()
    with path.open("r", encoding="utf-8") as fh:
        data: dict[str, Any] = json.load(fh)

    base_dir = path.parent
    return TrackerConfig(
        excel_path=_resolve_path(data["excel_path"], base_dir),
        sheet_name=data.get("sheet_name", "Applications"),
        credentials_path=_resolve_path(data.get("credentials_path", "credentials.json"), base_dir),
        token_path=_resolve_path(data.get("token_path", "token.json"), base_dir),
        processed_state_path=_resolve_path(
            data.get("processed_state_path", "processed_messages.json"), base_dir
        ),
        log_file=_resolve_path(data.get("log_file", "logs/job_application_tracker.log"), base_dir),
        lookback_days=int(data.get("lookback_days", 30)),
        max_messages=int(data.get("max_messages", 100)),
        confirmation_keywords=list(data.get("confirmation_keywords", ["Thank you for applying"])),
        rejection_keywords=list(data.get("rejection_keywords", [])),
        sender_filters=list(data.get("sender_filters", [])),
        enable_link_enrichment=bool(data.get("enable_link_enrichment", True)),
        link_fetch_timeout_seconds=int(data.get("link_fetch_timeout_seconds", 8)),
        max_links_to_fetch_per_email=int(data.get("max_links_to_fetch_per_email", 3)),
    )

