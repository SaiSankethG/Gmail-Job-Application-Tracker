from __future__ import annotations

import argparse
import logging
import sys
from dataclasses import dataclass, field
from pathlib import Path

from googleapiclient.errors import HttpError

from .config import TrackerConfig, load_config
from .excel_store import ExcelApplicationStore, ensure_workbook_exists
from .gmail_client import build_gmail_service, fetch_message, search_messages
from .parser import enrich_single_link, parse_email
from .state_store import ProcessedMessageStore


@dataclass
class RunReport:
    added: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    rejected: list[str] = field(default_factory=list)
    skipped: int = 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Update job application Excel tracker from Gmail.")
    parser.add_argument("--config", default="config.json", help="Path to config JSON file.")
    parser.add_argument("--dry-run", action="store_true", help="Parse emails without writing Excel/state.")
    parser.add_argument("--enrich-existing", action="store_true", help="Enrich blank Excel fields from existing Job Link values, then exit.")
    parser.add_argument("--max-enrich-rows", type=int, default=None, help="Limit rows checked by --enrich-existing.")
    args = parser.parse_args()

    config = load_config(args.config)
    logger = configure_logging(config.log_file)
    logger.info("Starting Gmail job application tracker.")

    try:
        if args.enrich_existing:
            enrich_existing(config, logger=logger, max_rows=args.max_enrich_rows)
        else:
            run(config, dry_run=args.dry_run, logger=logger)
    except FileNotFoundError as exc:
        logger.error("%s", exc)
        sys.exit(2)
    except ValueError as exc:
        logger.error("%s", exc)
        sys.exit(2)
    except Exception:
        logger.exception("Job application tracker failed.")
        raise


def enrich_existing(config: TrackerConfig, logger: logging.Logger, max_rows: int | None) -> None:
    ensure_workbook_exists(config.excel_path, config.sheet_name, logger)
    excel_store = ExcelApplicationStore(config.excel_path, config.sheet_name, logger)
    checked, updated = excel_store.enrich_existing_rows(
        enrich_single_link,
        timeout_seconds=config.link_fetch_timeout_seconds,
        max_rows=max_rows,
    )
    logger.info("Existing row enrichment finished. checked=%d updated=%d", checked, updated)
    print("\nExisting row enrichment")
    print("-----------------------")
    print(f"Rows checked: {checked}")
    print(f"Rows updated: {updated}")


def run(config: TrackerConfig, dry_run: bool, logger: logging.Logger) -> None:
    ensure_workbook_exists(config.excel_path, config.sheet_name, logger)
    state = ProcessedMessageStore(config.processed_state_path)
    service = build_gmail_service(config.credentials_path, config.token_path, logger)
    excel_store = ExcelApplicationStore(config.excel_path, config.sheet_name, logger)

    query = build_gmail_query(config)
    logger.info("Gmail query: %s", query)
    message_ids = search_messages(service, query, config.max_messages, logger)
    logger.info("Found %d candidate message(s).", len(message_ids))

    inserted = 0
    updated = 0
    skipped = 0
    report = RunReport()

    for message_id in message_ids:
        if state.contains(message_id):
            skipped += 1
            report.skipped += 1
            continue

        try:
            message = fetch_message(service, message_id)
            parsed = parse_email(
                message,
                confirmation_keywords=config.confirmation_keywords,
                rejection_keywords=config.rejection_keywords,
                enable_link_enrichment=config.enable_link_enrichment,
                link_timeout_seconds=config.link_fetch_timeout_seconds,
                max_links_to_fetch=config.max_links_to_fetch_per_email,
                logger=logger,
            )
        except HttpError as exc:
            logger.warning("Skipping Gmail message %s after API error: %s", message_id, exc)
            continue
        except Exception as exc:
            logger.warning("Skipping Gmail message %s after parse error: %s", message_id, exc)
            continue

        if not parsed:
            skipped += 1
            report.skipped += 1
            state.add(message_id)
            continue

        if not parsed.company_name and not parsed.job_id:
            logger.warning(
                "Skipping %s because neither company name nor job ID could be extracted.",
                message_id,
            )
            skipped += 1
            report.skipped += 1
            state.add(message_id)
            continue

        logger.info(
            "Parsed %s: type=%s company=%s job_id=%s position=%s",
            message_id,
            parsed.email_type,
            parsed.company_name,
            parsed.job_id,
            parsed.position,
        )

        if not dry_run:
            result = excel_store.upsert_application(parsed)
            if result.inserted:
                inserted += 1
                report.added.append(_format_report_item(parsed.company_name, parsed.job_id, parsed.position))
            if result.updated:
                updated += 1
                report.updated.append(_format_report_item(parsed.company_name, parsed.job_id, parsed.position))
            if result.skipped:
                skipped += 1
                report.skipped += 1
                logger.info(
                    "Skipped %s because %s emails only update existing rows.",
                    message_id,
                    parsed.email_type,
                )
            if parsed.email_type.lower() == "rejected":
                report.rejected.append(_format_report_item(parsed.company_name, parsed.job_id, parsed.position))
            state.add(message_id)
        else:
            logger.info("Dry run: would update Excel for message %s", message_id)
            report.updated.append(_format_report_item(parsed.company_name, parsed.job_id, parsed.position))
            if parsed.email_type.lower() == "rejected":
                report.rejected.append(_format_report_item(parsed.company_name, parsed.job_id, parsed.position))

    if not dry_run:
        state.save()

    logger.info(
        "Finished. inserted=%d updated=%d skipped=%d dry_run=%s",
        inserted,
        updated,
        skipped,
        dry_run,
    )
    _print_report(report, dry_run)


def build_gmail_query(config: TrackerConfig) -> str:
    keyword_terms = config.confirmation_keywords + config.rejection_keywords
    keyword_query = " OR ".join(f'"{keyword}"' for keyword in keyword_terms if keyword)
    parts = [f"newer_than:{config.lookback_days}d"]

    if keyword_query:
        parts.append(f"({keyword_query})")

    if config.sender_filters:
        sender_query = " OR ".join(f"from:{sender}" for sender in config.sender_filters)
        parts.append(f"({sender_query})")

    return " ".join(parts)


def _format_report_item(company: str | None, job_id: str | None, position: str | None) -> str:
    parts = [company or "Unknown company"]
    if job_id:
        parts.append(f"Job ID: {job_id}")
    if position:
        parts.append(position)
    return " | ".join(parts)


def _print_report(report: RunReport, dry_run: bool) -> None:
    mode = "DRY RUN" if dry_run else "COMPLETED"
    print(f"\nRun report ({mode})")
    print("----------------------")
    _print_report_list("Added to Excel", report.added)
    _print_report_list("Updated in Excel", report.updated)
    _print_report_list("Rejected", report.rejected)
    print(f"Skipped/already processed: {report.skipped}")


def _print_report_list(title: str, items: list[str]) -> None:
    print(f"{title}:")
    if not items:
        print("  - None")
        return
    for item in items:
        print(f"  - {item}")


def configure_logging(log_file: Path) -> logging.Logger:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("job_tracker")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s [%(name)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)
    logger.addHandler(stream_handler)

    file_handler = logging.FileHandler(log_file, encoding="utf-8")
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    return logger
