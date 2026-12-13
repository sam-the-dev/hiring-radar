"""Where leads live: a Google Sheet (if configured) or local CSV files. The store is also the MEMORY:
a company whose Key is already stored is never added again, today or any later day.

Both stores give the same operations, so the rest of the code doesn't care which one is used:
  keys()             -> Keys already stored, in Leads OR Skipped   (company dedupe)
  append(rows)       -> add new lead rows, right under the last one   (stage 1)
  skip(rows)         -> remember rejected companies so we never pay to re-check them
  seen_jobs() / add_seen_jobs(d)   -> every job id ever fetched   (job dedupe, Apify + free mode)
  pending() / set_pending(list)    -> companies waiting for the AI (free daily limit reached)
  rows_to_enrich()   -> rows with "Find email" ticked and no email yet   (stage 2)
  update(ref, data)  -> write email results back into a row  (stage 2)

Keeping the job memory and waiting list in the Sheet (hidden tabs) means your laptop and the daily
GitHub run share ONE memory.
"""

from __future__ import annotations

import csv
import json
import logging
import os
import time
from datetime import date, timedelta

log = logging.getLogger(__name__)

# Column order = what you read left to right. Key stays in column A (hidden in the Sheet): it's the memory.
COLUMNS = [
    "Key", "First seen", "Status", "Score", "GTM fit", "Company", "Website", "Company LinkedIn", "Size",
    "Source", "Category", "What they do", "Sells to", "Where I can help", "Signal", "Posted", "Newest post", "Job links",
    "Primary name", "Primary title", "Primary LinkedIn", "Backup name", "Backup title", "Backup LinkedIn",
    "Job poster name", "Job poster title", "Job poster LinkedIn",
    "Opener", "Find email", "Email", "Email for", "Email source", "Email confidence",
    "Intent", "Fit", "Reach", "Why they fit",
]
# "Posted" = how long ago the newest job went up ("3 days ago"). In the Sheet it's a formula, so it
# stays correct every day. It finds the "Newest post" cell of its own row by the header name,
# so it keeps working even if columns move.
POSTED_FORMULA = (
    '=LET(d,INDIRECT(ADDRESS(ROW(),MATCH("Newest post",$1:$1,0))),IF(d="","",'
    'LET(n,INT(TODAY()-IFERROR(DATEVALUE(d),d)),'
    'IF(n<=0,"today",IF(n=1,"1 day ago",IF(n<30,n&" days ago",IF(n<60,"1 month ago",'
    'IF(n<365,INT(n/30)&" months ago",IF(n<730,"1 year ago",INT(n/365)&" years ago")))))))))'
)


def posted_ago(newest: str, today: date | None = None) -> str:
    """Same as the Sheet formula, for the CSV file: '2026-12-10' -> '2 days ago'."""
    try:
        n = ((today or date.today()) - date.fromisoformat(str(newest)[:10])).days
    except ValueError:
        return ""
    if n <= 0:
        return "today"
    if n == 1:
        return "1 day ago"
    if n < 30:
        return f"{n} days ago"
    if n < 60:
        return "1 month ago"
    if n < 365:
        return f"{n // 30} months ago"
    return "1 year ago" if n < 730 else f"{n // 365} years ago"


SKIPPED_COLUMNS = ["Key", "Date", "Company", "Score", "Reason"]   # low-score / staffing companies
SEEN_KEEP_DAYS = 60          # forget job ids older than this (they're off LinkedIn by then)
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
            w.writerows({**r, "Posted": posted_ago(r.get("Newest post", ""))} for r in rows)

    # ---- job memory + waiting list (files next to leads.csv) ----
    def _side(self, name: str) -> str:
        return os.path.join(os.path.dirname(self.path) or ".", name)

    def seen_jobs(self) -> dict[str, str]:
        try:
            with open(self._side("seen_jobs.json"), encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def add_seen_jobs(self, new: dict[str, str]) -> None:
        if not new:
            return
        cutoff = (date.today() - timedelta(days=SEEN_KEEP_DAYS)).isoformat()
        merged = {k: v for k, v in {**self.seen_jobs(), **new}.items() if v >= cutoff}
        with open(self._side("seen_jobs.json"), "w", encoding="utf-8") as f:
            json.dump(merged, f)

    def pending(self) -> list[dict]:
        try:
            with open(self._side("pending.json"), encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, list) else []
        except (OSError, ValueError):
            return []

    def set_pending(self, items: list[dict]) -> None:
        path = self._side("pending.json")
        if not items and not os.path.exists(path):
            return
        with open(path, "w", encoding="utf-8") as f:
            json.dump(items, f, ensure_ascii=False)

    def keys(self) -> set[str]:
        skipped = set()
        if os.path.exists(self.skipped_path):
            with open(self.skipped_path, newline="", encoding="utf-8") as f:
                skipped = {r["Key"] for r in csv.DictReader(f)}
        return {r["Key"] for r in self._read()} | skipped

    def append(self, rows: list[dict]) -> None:
        if rows:
            self._write(self._read() + rows)      # old files with fewer columns get the new ones (blank)

    def skip(self, rows: list[dict]) -> None:
        new_file = not os.path.exists(self.skipped_path)
        with open(self.skipped_path, "a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=SKIPPED_COLUMNS, extrasaction="ignore")
            if new_file:
                w.writeheader()
            w.writerows(rows)

    def all_leads(self) -> list[dict]:
        return self._read()

    def replace_leads(self, rows: list[dict]) -> None:
        self._write(rows)

    def all_skipped(self) -> list[dict]:
        if not os.path.exists(self.skipped_path):
            return []
        with open(self.skipped_path, newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))

    def remove_skipped(self, keys: set[str]) -> None:
        keep = [r for r in self.all_skipped() if r.get("Key") not in keys]
        with open(self.skipped_path, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=SKIPPED_COLUMNS, extrasaction="ignore")
            w.writeheader()
            w.writerows(keep)

    def rows_to_enrich(self) -> list[tuple[int, dict]]:
        return [(i, r) for i, r in enumerate(self._read()) if is_ticked(r.get("Find email")) and not r.get("Email")]

    def update(self, ref: int, data: dict) -> None:
        rows = self._read()
        rows[ref].update(data)
        self._write(rows)


def _a1(row: int, col: int) -> str:
    """(1, 28) -> 'AB1'"""
    letters = ""
    while col:
        col, rem = divmod(col - 1, 26)
        letters = chr(65 + rem) + letters
    return f"{letters}{row}"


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
    SKIPPED_TAB = "Skipped"
    SEEN_TAB = "_seen_jobs"      # hidden: job id | first seen
    WAITING_TAB = "_waiting"     # hidden: one company per row, as JSON

    def __init__(self, sheet_id: str, creds_file: str) -> None:
        import gspread

        self._gspread = gspread
        self.book = _retry(gspread.service_account(filename=creds_file).open_by_key, sheet_id)
        self.head: dict[int, list[str]] = {}          # worksheet id -> its header, in YOUR column order
        self.ws = self._tab(self.TAB, COLUMNS)
        self.skipped_ws = self._tab(self.SKIPPED_TAB, SKIPPED_COLUMNS)
        self.seen_ws = self._tab(self.SEEN_TAB, ["Job id", "First seen"], hidden=True)
        self.waiting_ws = self._tab(self.WAITING_TAB, ["Company JSON"], hidden=True)

    # ---------- setup ----------
    def _tab(self, title: str, header: list[str], hidden: bool = False):
        """Open a tab, creating it if missing.
        YOUR LAYOUT IS NEVER TOUCHED: column order, widths, sorting, filters, colours stay as you set them.
        Rows are written by matching column NAMES, so you can move columns around freely.
        If the code needs a column the sheet doesn't have yet, it's added at the far right. Nothing is deleted."""
        try:
            ws = _retry(self.book.worksheet, title)
        except self._gspread.WorksheetNotFound:
            ws = _retry(self.book.add_worksheet, title, rows=1000, cols=max(len(header), 5))
            _retry(ws.update, [header], "A1")
            self.head[ws.id] = list(header)
            if hidden:
                _retry(self.book.batch_update, {"requests": [{"updateSheetProperties": {
                    "properties": {"sheetId": ws.id, "hidden": True}, "fields": "hidden"}}]})
            if title == self.TAB:
                self._style_new_leads_tab(ws)                # only once, when the tab is first made
            return ws
        current = [str(c).strip() for c in _retry(ws.row_values, 1)]
        while current and not current[-1]:
            current.pop()
        missing = [c for c in header if c not in current]
        if missing:
            log.info("Adding new column(s) to the right of '%s': %s", title, ", ".join(missing))
            start = len(current) + 1
            if ws.col_count < start - 1 + len(missing):
                _retry(ws.add_cols, start - 1 + len(missing) - ws.col_count)
            _retry(ws.update, [missing], _a1(1, start))
            current += missing
            if "Posted" in missing:                         # fill the "3 days ago" formula on existing rows
                n = len(_retry(ws.col_values, current.index("Key") + 1)) if "Key" in current else 0
                if n > 1:
                    col = current.index("Posted") + 1
                    _retry(ws.update, [[POSTED_FORMULA]] * (n - 1), _a1(2, col), value_input_option="USER_ENTERED")
        self.head[ws.id] = current
        return ws

    def _style_new_leads_tab(self, ws) -> None:
        """Bold frozen header, hidden Key column, a filter. Runs ONCE for a brand-new tab, never again."""
        sid = ws.id
        requests_ = [
            {"updateSheetProperties": {"properties": {"sheetId": sid, "gridProperties": {"frozenRowCount": 1}},
                                       "fields": "gridProperties.frozenRowCount"}},
            {"repeatCell": {"range": {"sheetId": sid, "startRowIndex": 0, "endRowIndex": 1},
                            "cell": {"userEnteredFormat": {"textFormat": {"bold": True},
                                                           "backgroundColor": {"red": 0.91, "green": 0.94, "blue": 0.99}}},
                            "fields": "userEnteredFormat(textFormat,backgroundColor)"}},
            {"updateDimensionProperties": {"range": {"sheetId": sid, "dimension": "COLUMNS",
                                                     "startIndex": 0, "endIndex": 1},
                                           "properties": {"hiddenByUser": True}, "fields": "hiddenByUser"}},
            {"setBasicFilter": {"filter": {"range": {"sheetId": sid, "startRowIndex": 0,
                                                     "startColumnIndex": 0, "endColumnIndex": len(COLUMNS)}}}},
        ]
        try:
            _retry(self.book.batch_update, {"requests": requests_})
        except Exception as exc:  # noqa: BLE001 - looks only; never stop a run over formatting
            log.warning("Could not style the new sheet: %s", exc)

    # ---------- helpers that follow YOUR column order ----------
    def _header(self, ws) -> list[str]:
        return self.head.get(ws.id) or COLUMNS

    def _col(self, ws, name: str) -> int:
        """1-based column number of a header name in the sheet as it is now."""
        return self._header(ws).index(name) + 1

    def _as_row(self, ws, r: dict, formulas: bool = False) -> list:
        return [POSTED_FORMULA if (formulas and c == "Posted") else r.get(c, "") for c in self._header(ws)]

    def _last_row(self, ws) -> int:
        """Last filled row, counted on the Key column (wherever you moved it)."""
        head = self._header(ws)
        col = head.index("Key") + 1 if "Key" in head else 1
        return len(_retry(ws.col_values, col))

    def _checkbox_request(self, first_row: int, last_row: int) -> dict:
        col = self._col(self.ws, "Find email") - 1
        return {"setDataValidation": {
            "range": {"sheetId": self.ws.id, "startRowIndex": first_row, "endRowIndex": last_row,
                      "startColumnIndex": col, "endColumnIndex": col + 1},
            "rule": {"condition": {"type": "BOOLEAN"}, "strict": True}}}

    def _write_after_last(self, ws, values: list[list], input_option: str) -> int:
        """Write rows right under the last filled row. Returns the first row number written."""
        start = self._last_row(ws) + 1
        end = start + len(values) - 1
        if end > ws.row_count:
            _retry(ws.add_rows, end - ws.row_count + 500)
        _retry(ws.update, values, f"A{start}", value_input_option=input_option)
        return start

    # ---------- leads + skipped ----------
    def keys(self) -> set[str]:
        return (set(_retry(self.ws.col_values, self._col(self.ws, "Key"))[1:])
                | set(_retry(self.skipped_ws.col_values, self._col(self.skipped_ws, "Key"))[1:]))

    def append(self, rows: list[dict]) -> None:
        if not rows:
            return
        start = self._write_after_last(self.ws, [self._as_row(self.ws, r, formulas=True) for r in rows],
                                       "USER_ENTERED")
        try:   # tick-boxes on the new rows only
            _retry(self.book.batch_update, {"requests": [self._checkbox_request(start - 1, start - 1 + len(rows))]})
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not add tick-boxes: %s", exc)

    def skip(self, rows: list[dict]) -> None:
        if rows:
            self._write_after_last(self.skipped_ws, [self._as_row(self.skipped_ws, r) for r in rows], "RAW")

    # ---------- job memory ----------
    def seen_jobs(self) -> dict[str, str]:
        values = _retry(self.seen_ws.get_all_values)[1:]
        return {r[0]: (r[1] if len(r) > 1 else "") for r in values if r and r[0]}

    def add_seen_jobs(self, new: dict[str, str]) -> None:
        if not new:
            return
        self._write_after_last(self.seen_ws, [[k, v] for k, v in new.items()], "RAW")
        if self.seen_ws.row_count > 40000:               # tidy up now and then: forget very old jobs
            cutoff = (date.today() - timedelta(days=SEEN_KEEP_DAYS)).isoformat()
            keep = [[k, v] for k, v in self.seen_jobs().items() if v >= cutoff]
            _retry(self.seen_ws.batch_clear, ["A2:B"])
            if keep:
                _retry(self.seen_ws.update, keep, "A2", value_input_option="RAW")

    # ---------- waiting list ----------
    def pending(self) -> list[dict]:
        out = []
        for r in _retry(self.waiting_ws.get_all_values)[1:]:
            try:
                out.append(json.loads(r[0]))
            except (IndexError, ValueError):
                continue
        return out

    def set_pending(self, items: list[dict]) -> None:
        _retry(self.waiting_ws.batch_clear, ["A2:A"])
        if items:
            self._write_after_last(self.waiting_ws, [[json.dumps(i, ensure_ascii=False)[:49000]] for i in items], "RAW")

    # ---------- recheck (rewrite the Leads tab in place) ----------
    def all_leads(self) -> list[dict]:
        values = _retry(self.ws.get_all_values)
        if not values:
            return []
        head = values[0]
        return [dict(zip(head, r)) for r in values[1:] if any(str(c).strip() for c in r)]

    def replace_leads(self, rows: list[dict]) -> None:
        """Overwrite every lead row (header stays). Used by recheck.py after it removed bad leads."""
        _retry(self.ws.batch_clear, ["A2:ZZ"])
        if rows:
            values = [self._as_row(self.ws, r, formulas=True) for r in rows]
            _retry(self.ws.update, values, "A2", value_input_option="USER_ENTERED")
        col = self._col(self.ws, "Find email") - 1
        try:   # tick-boxes on the kept rows, none on the now-empty rows below
            _retry(self.book.batch_update, {"requests": [
                {"setDataValidation": {"range": {"sheetId": self.ws.id, "startRowIndex": len(rows) + 1,
                                                 "startColumnIndex": col, "endColumnIndex": col + 1}}},
                self._checkbox_request(1, len(rows) + 1)]})
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not reset tick-boxes: %s", exc)

    def all_skipped(self) -> list[dict]:
        values = _retry(self.skipped_ws.get_all_values)
        if not values:
            return []
        return [dict(zip(values[0], r)) for r in values[1:] if any(str(c).strip() for c in r)]

    def remove_skipped(self, keys: set[str]) -> None:
        """Take companies OUT of the Skipped tab (so they can be checked again)."""
        if not keys:
            return
        keep = [r for r in self.all_skipped() if r.get("Key") not in keys]
        _retry(self.skipped_ws.batch_clear, ["A2:ZZ"])
        if keep:
            _retry(self.skipped_ws.update, [self._as_row(self.skipped_ws, r) for r in keep], "A2",
                   value_input_option="RAW")

    # ---------- stage 2 ----------
    def rows_to_enrich(self) -> list[tuple[int, dict]]:
        records = _retry(self.ws.get_all_records, expected_headers=COLUMNS)
        return [(i + 2, r) for i, r in enumerate(records)          # +2: header row + 1-based rows
                if is_ticked(r.get("Find email")) and not r.get("Email")]

    def update(self, ref: int, data: dict) -> None:
        cells = []
        for col_name, value in data.items():
            cells.append(self._gspread.Cell(ref, self._col(self.ws, col_name), value))
        _retry(self.ws.update_cells, cells, value_input_option="USER_ENTERED")


def open_store(settings):
    if settings.sheet_id and os.path.exists(settings.google_creds):
        try:
            store = SheetStore(settings.sheet_id, settings.google_creds)
            log.info("Using Google Sheet as the store")
            return store
        except Exception as exc:  # noqa: BLE001 - fall back to CSV rather than lose a run
            if os.getenv("REQUIRE_SHEET"):            # GitHub runs: a CSV there would be thrown away, so stop
                raise SystemExit(f"Google Sheet unavailable: {exc}")
            log.error("Google Sheet unavailable (%s). Falling back to CSV.", exc)
    if os.getenv("REQUIRE_SHEET"):
        raise SystemExit("GOOGLE_SHEET_ID / credentials missing. On GitHub add the GOOGLE_SHEET_ID and "
                         "GOOGLE_CREDENTIALS_JSON secrets (repo Settings > Secrets and variables > Actions).")
    log.info("Using CSV store: %s", settings.csv_path)
    return CsvStore(settings.csv_path)
