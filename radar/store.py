"""Where leads live: a Google Sheet. The Sheet is also the MEMORY: a company whose Key is already in the
Leads tab, the Skipped tab or the hidden _known tab is never added again, today or on any later day.

  keys()          -> every Key we have ever seen (Leads + Skipped + _known), used for company dedupe
  append(rows)    -> add new lead rows right under the last one (also remembers their Keys in _known, so
                     deleting a row in Leads never brings the company back)
  skip(rows)      -> remember rejected companies so we never pay to re-check them

Rows are written by matching column NAMES, so you can move, hide or add your own columns freely.
"""

from __future__ import annotations

import logging
import os
import time

log = logging.getLogger(__name__)

# Column order for a brand-new sheet. Key stays in column A (hidden): it's the memory.
COLUMNS = [
    "Key", "First seen", "Status", "Score", "GTM fit", "Company", "Website", "Company LinkedIn", "Size",
    "Source", "Category", "What they do", "Sells to", "Where I can help", "Signal", "Posted", "Newest post", "Job links",
    "Primary name", "Primary title", "Primary LinkedIn", "Backup name", "Backup title", "Backup LinkedIn",
    "Job poster name", "Job poster title", "Job poster LinkedIn",
    "Opener", "Intent", "Fit", "Reach", "Why they fit",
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


SKIPPED_COLUMNS = ["Key", "Date", "Company", "Score", "Reason"]   # low-score / staffing companies
KNOWN_COLUMNS = ["Key"]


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
    KNOWN_TAB = "_known"         # hidden: every Key ever saved to Leads, so deleting a Leads row can't bring it back

    def __init__(self, sheet_id: str, creds_file: str) -> None:
        import gspread

        self._gspread = gspread
        self.book = _retry(gspread.service_account(filename=creds_file).open_by_key, sheet_id)
        self.head: dict[int, list[str]] = {}          # worksheet id -> its header, in YOUR column order
        self._created: set[str] = set()
        self.ws = self._tab(self.TAB, COLUMNS)
        self.skipped_ws = self._tab(self.SKIPPED_TAB, SKIPPED_COLUMNS)
        self.known_ws = self._tab(self.KNOWN_TAB, KNOWN_COLUMNS, hidden=True)
        if self.KNOWN_TAB in self._created:            # first run with this feature: protect every lead already there
            self._remember(self._column(self.ws, "Key"))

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
            self._created.add(title)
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

    def _write_after_last(self, ws, values: list[list], input_option: str) -> int:
        """Write rows right under the last filled row. Returns the first row number written."""
        start = self._last_row(ws) + 1
        end = start + len(values) - 1
        if end > ws.row_count:
            _retry(ws.add_rows, end - ws.row_count + 500)
        _retry(ws.update, values, f"A{start}", value_input_option=input_option)
        return start

    # ---------- leads + skipped ----------
    def _column(self, ws, name: str) -> list[str]:
        """All values under a header name, without the header."""
        return [v for v in _retry(ws.col_values, self._col(ws, name))[1:] if v]

    def _remember(self, keys: list[str]) -> None:
        keys = [k for k in dict.fromkeys(keys) if k]
        if keys:
            self._write_after_last(self.known_ws, [[k] for k in keys], "RAW")

    def keys(self) -> set[str]:
        """Every company we have ever handled: still in Leads, in Skipped, or once saved (_known)."""
        return (set(self._column(self.ws, "Key")) | set(self._column(self.skipped_ws, "Key"))
                | set(self._column(self.known_ws, "Key")))

    def append(self, rows: list[dict]) -> None:
        if not rows:
            return
        self._write_after_last(self.ws, [self._as_row(self.ws, r, formulas=True) for r in rows], "USER_ENTERED")
        self._remember([r["Key"] for r in rows])

    def skip(self, rows: list[dict]) -> None:
        if rows:
            self._write_after_last(self.skipped_ws, [self._as_row(self.skipped_ws, r) for r in rows], "RAW")


def open_store(settings):
    """Open the Google Sheet. The Sheet is the tool's memory, so there is no fallback: stop with a clear message."""
    if not settings.sheet_id:
        raise SystemExit("GOOGLE_SHEET_ID is missing. See 'Set up the Google Sheet' in README.md.")
    if not os.path.exists(settings.google_creds):
        raise SystemExit(f"{settings.google_creds} not found. See 'Set up the Google Sheet' in README.md.")
    try:
        store = SheetStore(settings.sheet_id, settings.google_creds)
    except Exception as exc:  # noqa: BLE001 - any Google error: say it plainly and stop
        raise SystemExit(f"Google Sheet unavailable: {exc}")
    log.info("Using Google Sheet as the store")
    return store
