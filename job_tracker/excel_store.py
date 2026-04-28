from __future__ import annotations

import logging
import re
from copy import copy
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

from openpyxl import Workbook, load_workbook
from openpyxl.utils import get_column_letter, range_boundaries
from openpyxl.worksheet.table import Table, TableStyleInfo
from openpyxl.worksheet.worksheet import Worksheet

from .parser import ParsedApplication


REQUIRED_COLUMNS = {
    "company": "Company Name",
    "position": "Position / Role",
    "job_id": "Job ID",
    "job_link": "Job Link",
    "date_applied": "Date Applied",
    "status": "Application Status",
    "notes": "Notes / Remarks",
}

DEFAULT_COLUMNS = [
    "Company Name",
    "Position / Role",
    "Job ID",
    "Job Link",
    "Location",
    "Work Type",
    "Salary / CTC Range",
    "Date Applied",
    "Application Status",
    "Recruiter Name",
    "Recruiter Contact",
    "Referral",
    "Source",
    "Next Follow-up Date",
    "Interview Rounds",
    "Notes / Remarks",
]



def ensure_workbook_exists(
    excel_path: Path,
    sheet_name: str,
    logger: logging.Logger,
    columns: list[str] | None = None,
) -> None:
    if excel_path.exists():
        return

    selected_columns = _normalize_columns(columns or prompt_for_columns())
    excel_path.parent.mkdir(parents=True, exist_ok=True)

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = sheet_name
    sheet.append(selected_columns)

    for column_number, column_name in enumerate(selected_columns, start=1):
        cell = sheet.cell(row=1, column=column_number)
        font = copy(cell.font)
        font.bold = True
        cell.font = font
        sheet.column_dimensions[get_column_letter(column_number)].width = max(14, min(34, len(column_name) + 4))

    end_column = get_column_letter(len(selected_columns))
    table = Table(displayName="JobApplications", ref=f"A1:{end_column}2")
    style = TableStyleInfo(
        name="TableStyleMedium2",
        showFirstColumn=False,
        showLastColumn=False,
        showRowStripes=True,
        showColumnStripes=False,
    )
    table.tableStyleInfo = style
    sheet.add_table(table)
    sheet.freeze_panes = "A2"

    workbook.save(excel_path)
    logger.info("Created missing Excel tracker at %s", excel_path)


def prompt_for_columns() -> list[str]:
    print("\nExcel tracker file was not found.")
    print("Provide comma-separated column names, or press Enter to use the sample fields below.\n")
    print("Sample fields:")
    for column in DEFAULT_COLUMNS:
        print(f"  - {column}")

    try:
        raw = input("\nColumn names: ").strip()
    except EOFError:
        raw = ""

    if not raw:
        return DEFAULT_COLUMNS
    return [item.strip() for item in raw.split(",") if item.strip()]


def _normalize_columns(columns: list[str]) -> list[str]:
    normalized_seen: set[str] = set()
    selected: list[str] = []

    for column in columns:
        normalized = _normalize_header(column)
        if normalized and normalized not in normalized_seen:
            normalized_seen.add(normalized)
            selected.append(column)

    for required in REQUIRED_COLUMNS.values():
        normalized = _normalize_header(required)
        if normalized not in normalized_seen:
            normalized_seen.add(normalized)
            selected.append(required)

    return selected or DEFAULT_COLUMNS


@dataclass(frozen=True)
class ExcelUpdateResult:
    inserted: bool
    updated: bool
    skipped: bool
    row_number: int


class ExcelApplicationStore:
    def __init__(self, excel_path: Path, sheet_name: str, logger: logging.Logger):
        self.excel_path = excel_path
        self.sheet_name = sheet_name
        self.logger = logger

    def upsert_application(self, app: ParsedApplication) -> ExcelUpdateResult:
        workbook = load_workbook(self.excel_path)
        if self.sheet_name not in workbook.sheetnames:
            raise ValueError(f"Sheet '{self.sheet_name}' not found in {self.excel_path}")

        sheet = workbook[self.sheet_name]
        headers = self._header_map(sheet)
        self._validate_headers(headers)

        row_number = self._find_existing_row(sheet, headers, app)
        today = date.today()

        if row_number:
            self._update_row(sheet, headers, row_number, app, today)
            result = ExcelUpdateResult(inserted=False, updated=True, skipped=False, row_number=row_number)
        elif not app.insert_allowed:
            result = ExcelUpdateResult(inserted=False, updated=False, skipped=True, row_number=0)
        else:
            row_number = self._next_insert_row(sheet, headers)
            self._prepare_insert_row(sheet, row_number)
            self._insert_row(sheet, headers, row_number, app, today)
            self._expand_tables_to_row(sheet, row_number)
            result = ExcelUpdateResult(inserted=True, updated=False, skipped=False, row_number=row_number)

        if not result.skipped:
            workbook.save(self.excel_path)
        return result

    def enrich_existing_rows(
        self,
        enrich_link,
        timeout_seconds: int,
        max_rows: int | None = None,
    ) -> tuple[int, int]:
        workbook = load_workbook(self.excel_path)
        if self.sheet_name not in workbook.sheetnames:
            raise ValueError(f"Sheet '{self.sheet_name}' not found in {self.excel_path}")

        sheet = workbook[self.sheet_name]
        headers = self._header_map(sheet)
        self._validate_headers(headers)

        checked = 0
        updated = 0
        last_row = self._last_application_data_row(sheet, headers)
        for row_number in range(2, last_row + 1):
            if max_rows is not None and checked >= max_rows:
                break
            link = self._cell_value(sheet, headers, row_number, "Job Link")
            if not link:
                continue
            if not self._row_needs_optional_enrichment(sheet, headers, row_number):
                continue

            checked += 1
            enriched = enrich_link(str(link), timeout_seconds, self.logger)
            if not enriched:
                continue

            changed = False
            for column_name, field_name in (
                ("Company Name", "company_name"),
                ("Position / Role", "position"),
                ("Job ID", "job_id"),
                ("Location", "location"),
                ("Work Type", "work_type"),
                ("Salary / CTC Range", "salary"),
            ):
                before = self._cell_value(sheet, headers, row_number, column_name)
                self._fill_blank_optional(sheet, headers, row_number, column_name, enriched.get(field_name))
                after = self._cell_value(sheet, headers, row_number, column_name)
                changed = changed or before != after

            if changed:
                updated += 1

        if updated:
            workbook.save(self.excel_path)
        return checked, updated

    def _row_needs_optional_enrichment(
        self,
        sheet: Worksheet,
        headers: dict[str, int],
        row_number: int,
    ) -> bool:
        for column_name in ("Location", "Work Type", "Salary / CTC Range"):
            column = headers.get(_normalize_header(column_name))
            if not column:
                continue
            value = sheet.cell(row=row_number, column=column).value
            if value in (None, "", "not-disclosed", "not disclosed"):
                return True
        return False

    def _cell_value(
        self,
        sheet: Worksheet,
        headers: dict[str, int],
        row_number: int,
        column_name: str,
    ) -> Any:
        column = headers.get(_normalize_header(column_name))
        if not column:
            return None
        return sheet.cell(row=row_number, column=column).value

    def _last_application_data_row(self, sheet: Worksheet, headers: dict[str, int]) -> int:
        last_data_row = 1
        for row_number in range(2, sheet.max_row + 1):
            if self._row_has_application_data(sheet, headers, row_number):
                last_data_row = row_number
        return last_data_row

    def _header_map(self, sheet: Worksheet) -> dict[str, int]:
        headers: dict[str, int] = {}
        for cell in sheet[1]:
            if cell.value:
                headers[_normalize_header(str(cell.value))] = cell.column
        return headers

    def _validate_headers(self, headers: dict[str, int]) -> None:
        missing = [
            display for display in REQUIRED_COLUMNS.values()
            if _normalize_header(display) not in headers
        ]
        if missing:
            raise ValueError(f"Workbook is missing required columns: {missing}")

    def _find_existing_row(
        self,
        sheet: Worksheet,
        headers: dict[str, int],
        app: ParsedApplication,
    ) -> int | None:
        target_job_id = _normalize_match(app.job_id)
        target_company = _normalize_match(app.company_name)

        best_company_only_row: int | None = None
        for row_number in range(2, sheet.max_row + 1):
            existing_job_id = _normalize_match(
                sheet.cell(row=row_number, column=headers[_normalize_header("Job ID")]).value
            )
            existing_company = _normalize_match(
                sheet.cell(row=row_number, column=headers[_normalize_header("Company Name")]).value
            )

            if target_job_id and existing_job_id == target_job_id:
                if not target_company or not existing_company or existing_company == target_company:
                    return row_number

            if target_job_id and target_company and existing_job_id == target_job_id:
                return row_number

            if not target_job_id and target_company and existing_company == target_company:
                best_company_only_row = row_number

        return best_company_only_row

    def _insert_row(
        self,
        sheet: Worksheet,
        headers: dict[str, int],
        row_number: int,
        app: ParsedApplication,
        today: date,
    ) -> None:
        self._set_if_present(sheet, headers, row_number, "Company Name", app.company_name)
        self._set_if_present(sheet, headers, row_number, "Position / Role", app.position)
        self._set_if_present(sheet, headers, row_number, "Job ID", app.job_id)
        self._set_if_present(sheet, headers, row_number, "Job Link", app.job_link)
        self._set_optional(sheet, headers, row_number, "Location", app.location)
        self._set_optional(sheet, headers, row_number, "Work Type", app.work_type or "not-disclosed")
        self._set_optional(sheet, headers, row_number, "Salary / CTC Range", app.salary or "not disclosed")
        self._set_if_present(sheet, headers, row_number, "Date Applied", _as_excel_date(app.email_date) or today)
        self._set_if_present(sheet, headers, row_number, "Application Status", app.email_type)
        self._set_if_present(sheet, headers, row_number, "Notes / Remarks", app.notes)
        self._set_optional(sheet, headers, row_number, "Last Updated", today)

    def _update_row(
        self,
        sheet: Worksheet,
        headers: dict[str, int],
        row_number: int,
        app: ParsedApplication,
        today: date,
    ) -> None:
        if app.email_type:
            self._set_if_present(sheet, headers, row_number, "Application Status", app.email_type)

        self._fill_blank(sheet, headers, row_number, "Company Name", app.company_name)
        self._fill_blank(sheet, headers, row_number, "Position / Role", app.position)
        self._fill_blank(sheet, headers, row_number, "Job ID", app.job_id)
        self._fill_blank(sheet, headers, row_number, "Job Link", app.job_link)
        self._fill_blank_optional(sheet, headers, row_number, "Location", app.location)
        self._fill_blank_optional(sheet, headers, row_number, "Work Type", app.work_type)
        self._fill_blank_optional(sheet, headers, row_number, "Salary / CTC Range", app.salary)
        self._fill_blank(sheet, headers, row_number, "Date Applied", _as_excel_date(app.email_date))
        self._set_optional(sheet, headers, row_number, "Last Updated", today)
        self._append_note(sheet, headers, row_number, app.notes, today)

    def _next_insert_row(self, sheet: Worksheet, headers: dict[str, int]) -> int:
        return self._last_application_data_row(sheet, headers) + 1

    def _row_has_application_data(
        self,
        sheet: Worksheet,
        headers: dict[str, int],
        row_number: int,
    ) -> bool:
        key_columns = [
            "Company Name",
            "Position / Role",
            "Job ID",
            "Job Link",
            "Date Applied",
            "Application Status",
        ]
        for column_name in key_columns:
            column = headers.get(_normalize_header(column_name))
            if column and sheet.cell(row=row_number, column=column).value not in (None, ""):
                return True
        return False

    def _prepare_insert_row(self, sheet: Worksheet, row_number: int) -> None:
        if self._row_has_existing_format(sheet, row_number):
            return

        template_row = row_number - 1 if row_number > 2 else 2
        for column in range(1, sheet.max_column + 1):
            source = sheet.cell(row=template_row, column=column)
            target = sheet.cell(row=row_number, column=column)
            if target.value not in (None, ""):
                continue
            if source.has_style:
                target._style = copy(source._style)
            if source.number_format:
                target.number_format = source.number_format
            if source.alignment:
                target.alignment = copy(source.alignment)
            if source.font:
                target.font = copy(source.font)
            if source.fill:
                target.fill = copy(source.fill)
            if source.border:
                target.border = copy(source.border)

    def _row_has_existing_format(self, sheet: Worksheet, row_number: int) -> bool:
        return any(
            sheet.cell(row=row_number, column=column).has_style
            for column in range(1, sheet.max_column + 1)
        )

    def _expand_tables_to_row(self, sheet: Worksheet, row_number: int) -> None:
        for table in sheet.tables.values():
            min_col, min_row, max_col, max_row = range_boundaries(table.ref)
            if min_row <= row_number and row_number > max_row:
                table.ref = (
                    f"{get_column_letter(min_col)}{min_row}:"
                    f"{get_column_letter(max_col)}{row_number}"
                )

    def _set_if_present(
        self,
        sheet: Worksheet,
        headers: dict[str, int],
        row_number: int,
        column_name: str,
        value: Any,
    ) -> None:
        if value is None:
            return
        sheet.cell(row=row_number, column=headers[_normalize_header(column_name)]).value = value

    def _fill_blank(
        self,
        sheet: Worksheet,
        headers: dict[str, int],
        row_number: int,
        column_name: str,
        value: Any,
    ) -> None:
        if value is None:
            return
        cell = sheet.cell(row=row_number, column=headers[_normalize_header(column_name)])
        if cell.value in (None, ""):
            cell.value = value

    def _set_optional(
        self,
        sheet: Worksheet,
        headers: dict[str, int],
        row_number: int,
        column_name: str,
        value: Any,
    ) -> None:
        if value is None:
            return
        column = headers.get(_normalize_header(column_name))
        if column:
            sheet.cell(row=row_number, column=column).value = value

    def _fill_blank_optional(
        self,
        sheet: Worksheet,
        headers: dict[str, int],
        row_number: int,
        column_name: str,
        value: Any,
    ) -> None:
        if value is None:
            return
        column = headers.get(_normalize_header(column_name))
        if not column:
            return
        cell = sheet.cell(row=row_number, column=column)
        if cell.value in (None, "", "not-disclosed", "not disclosed"):
            cell.value = value

    def _append_note(
        self,
        sheet: Worksheet,
        headers: dict[str, int],
        row_number: int,
        note: str,
        today: date,
    ) -> None:
        col = headers[_normalize_header("Notes / Remarks")]
        cell = sheet.cell(row=row_number, column=col)
        stamped_note = f"{today.isoformat()}: {note}"
        if not cell.value:
            cell.value = stamped_note
            return
        if note not in str(cell.value):
            cell.value = f"{cell.value}\n{stamped_note}"


def _normalize_header(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def _normalize_match(value: Any) -> str:
    if value is None:
        return ""
    return re.sub(r"[^a-z0-9]+", "", str(value).lower())


def _as_excel_date(value: Any) -> date | Any:
    if not isinstance(value, str):
        return value
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        return value
