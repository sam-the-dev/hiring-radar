"""Where leads live: a Google Sheet (if configured) or a local CSV. The store is also the MEMORY:
a company whose Key is already stored is never added again, today or any later day.

Both stores give the same 4 operations, so the rest of the code doesn't care which one is used:
  keys()             -> Keys already stored, in Leads OR Skipped   (dedupe)
  append(rows)       -> add new lead rows                    (stage 1)
  skip(rows)         -> remember rejected companies so we never pay to re-check them
  rows_to_enrich()   -> rows with "Find email" ticked and no email yet   (stage 2)
  update(ref, data)  -> write email results back into a row  (stage 2)
"""

from __future__ import annotations

import csv
import logging
import os
import time

log = logging.getLogger(__name__)

COLUMNS = [
    "Key", "First seen", "Score", "Intent", "Fit", "Reach", "Company", "Company LinkedIn", "Website",
    "Size", "What they do", "Signal", "Newest post", "Job links", "Why they fit",
    "Primary name", "Primary title", "Primary LinkedIn", "Backup name", "Backup title", "Backup LinkedIn",
    "Job poster name", "Job poster title", "Job poster LinkedIn",
    "Opener", "Find email", "Email", "Email for", "Email source", "Email confidence", "Status",
]
SKIPPED_COLUMNS = ["Key", "Date", "Company", "Score", "Reason"]   # low-score / staffing companies
TICKED = {"true", "x", "yes", "y", "1"}


def is_ticked(value) -> bool:
    return str(value).strip().lower() in TICKED


class CsvStore:
    def __init__(self, path: str) -> None:
        self.path = path
        self.skipped_path = os.path.join(os.path.dirname(path) or ".", "skipped.csv")
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)

    def _read(self) -> list[dict]:
        if not os.path.exists(self.path):
            return []
        with open(self.path, newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))

    def _write(self, rows: list[dict]) -> None:
        with open(self.path, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=COLUMNS, extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)

    def _write_after_last(self, ws, values: list[list], input_option: str) -> None:
        """Write rows right under the last filled row of column A.
        We don't use Google's 'append': the tick-box column counts as 'filled' down to row 5000,
        so 'append' would put new leads at the very bottom of the sheet."""
        start = len(_retry(ws.col_values, 1)) + 1
        end = start + len(values) - 1
        if end > ws.row_count:
            _retry(ws.add_rows, end - ws.row_count + 500)
        _retry(ws.update, values, f"A{start}", value_input_option=input_option)

    def keys(self) -> set[str]:
        skipped = set()
        if os.path.exists(self.skipped_path):
            with open(self.skipped_path, newline="", encoding="utf-8") as f:
                skipped = {r["Key"] for r in csv.DictReader(f)}
        return {r["Key"] for r in self._read()} | skipped

    def append(self, rows: list[dict]) -> None:
        self._write(self._read() + rows)

    def skip(self, rows: list[dict]) -> None:
        new_file = not os.path.exists(self.skipped_path)
        with open(self.skipped_path, "a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=SKIPPED_COLUMNS, extrasaction="ignore")
            if new_file:
                w.writeheader()
            w.writerows(rows)

    def rows_to_enrich(self) -> list[tuple[int, dict]]:
        return [(i, r) for i, r in enumerate(self._read()) if is_ticked(r.get("Find email")) and not r.get("Email")]

    def update(self, ref: int, data: dict) -> None:
        rows = self._read()
        rows[ref].update(data)
        self._write(rows)


def _retry(fn, *args, **kwargs):
    """Google closes connections that sit idle (e.g. while Apify runs for minutes).
    The first call after that fails with 'connection aborted'. Trying again opens a fresh
    connection and works, so we retry a few times instead of crashing the run."""
    import requests

    for attempt in range(4):
        try:
            return fn(*args, **kwargs)
        except (requests.exceptions.ConnectionError, ConnectionError) as exc:
            if attempt == 3:
                raise
            log.warning("Google Sheet connection dropped (%s). Retrying...", type(exc).__name__)
            time.sleep(2 * (attempt + 1))


class SheetStore:
    TAB = "Leads"

    def __init__(self, sheet_id: str, creds_file: str) -> None:
        import gspread

        self._gspread = gspread
        self.book = gspread.service_account(filename=creds_file).open_by_key(sheet_id)
        try:
            self.ws = self.book.worksheet(self.TAB)
        except gspread.WorksheetNotFound:
            self.ws = self.book.add_worksheet(self.TAB, rows=5000, cols=len(COLUMNS))
            self.ws.append_row(COLUMNS)
            self._add_checkbox_column()
        try:
            self.skipped_ws = self.book.worksheet("Skipped")
        except gspread.WorksheetNotFound:
            self.skipped_ws = self.book.add_worksheet("Skipped", rows=5000, cols=len(SKIPPED_COLUMNS))
            self.skipped_ws.append_row(SKIPPED_COLUMNS)

    def _add_checkbox_column(self) -> None:
        """Turns the 'Find email' column into real tick-boxes."""
        col = COLUMNS.index("Find email")
        self.book.batch_update({"requests": [{"setDataValidation": {
            "range": {"sheetId": self.ws.id, "startRowIndex": 1, "endRowIndex": 5000,
                      "startColumnIndex": col, "endColumnIndex": col + 1},
            "rule": {"condition": {"type": "BOOLEAN"}, "strict": True},
        }}]})

    def _write_after_last(self, ws, values: list[list], input_option: str) -> None:
        """Write rows right under the last filled row of column A.
        We don't use Google's 'append': the tick-box column counts as 'filled' down to row 5000,
        so 'append' would put new leads at the very bottom of the sheet."""
        start = len(_retry(ws.col_values, 1)) + 1
        end = start + len(values) - 1
        if end > ws.row_count:
            _retry(ws.add_rows, end - ws.row_count + 500)
        _retry(ws.update, values, f"A{start}", value_input_option=input_option)

    def keys(self) -> set[str]:
        return set(_retry(self.ws.col_values, 1)[1:]) | set(_retry(self.skipped_ws.col_values, 1)[1:])

    def append(self, rows: list[dict]) -> None:
        if rows:
            self._write_after_last(self.ws, [[r.get(c, "") for c in COLUMNS] for r in rows], "USER_ENTERED")

    def skip(self, rows: list[dict]) -> None:
        if rows:
            self._write_after_last(self.skipped_ws, [[r.get(c, "") for c in SKIPPED_COLUMNS] for r in rows], "RAW")

    def rows_to_enrich(self) -> list[tuple[int, dict]]:
        records = _retry(self.ws.get_all_records, expected_headers=COLUMNS)
        return [(i + 2, r) for i, r in enumerate(records)          # +2: header row + 1-based rows
                if is_ticked(r.get("Find email")) and not r.get("Email")]

    def update(self, ref: int, data: dict) -> None:
        cells = []
        for col_name, value in data.items():
            cells.append(self._gspread.Cell(ref, COLUMNS.index(col_name) + 1, value))
        _retry(self.ws.update_cells, cells, value_input_option="USER_ENTERED")


def open_store(settings):
    if settings.sheet_id and os.path.exists(settings.google_creds):
        try:
            store = SheetStore(settings.sheet_id, settings.google_creds)
            log.info("Using Google Sheet as the store")
            return store
        except Exception as exc:  # noqa: BLE001 - fall back to CSV rather than lose a run
            log.error("Google Sheet unavailable (%s). Falling back to CSV.", exc)
    log.info("Using CSV store: %s", settings.csv_path)
    return CsvStore(settings.csv_path)
