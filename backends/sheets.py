"""
Google Sheets backend for sheetdns DNS.

Each worksheet in the configured spreadsheet represents one DNS zone.
The worksheet title is the zone name (e.g. ``example.com``).
"""

import logging

from backends import BaseBackend, VALID_RECORD_TYPES

logger = logging.getLogger("dns.sheets")

SCOPES = ["https://www.googleapis.com/auth/spreadsheets.readonly"]

# Maps common header label variations to canonical field names.
HEADER_MAP = {
    "name": "name",
    "hostname": "name",
    "host": "name",
    "record": "name",
    "type": "type",
    "record type": "type",
    "rtype": "type",
    "value": "value",
    "data": "value",
    "rdata": "value",
    "address": "value",
    "target": "value",
    "content": "value",
    "ttl": "ttl",
    "priority": "priority",
    "prio": "priority",
    "preference": "priority",
    "weight": "weight",
    "port": "port",
}


class SheetsBackend(BaseBackend):
    """
    Loads DNS zone data from a Google Sheets spreadsheet.

    Config keys
    -----------
    spreadsheet_id   : str – the spreadsheet ID from the Sheets URL.
    credentials_file : str – path to a GCP service-account JSON key file.
    """

    def __init__(self, config: dict):
        super().__init__(config)

        from google.oauth2 import service_account
        from googleapiclient.discovery import build

        creds = service_account.Credentials.from_service_account_file(
            config["credentials_file"], scopes=SCOPES,
        )
        service = build(
            "sheets", "v4", credentials=creds, cache_discovery=False,
        )
        self.spreadsheet_id = config["spreadsheet_id"]
        self.sheets_api = service.spreadsheets()

    # -- BaseBackend -------------------------------------------------------

    def load_all_zones(self) -> dict[str, list[dict]]:
        meta = self.sheets_api.get(
            spreadsheetId=self.spreadsheet_id,
            fields="sheets.properties.title",
        ).execute()

        sheet_names = [
            s["properties"]["title"] for s in meta.get("sheets", [])
        ]
        if not sheet_names:
            logger.warning("Spreadsheet contains no worksheets")
            return {}

        # Batch-read all sheets in a single API call.
        ranges = [f"'{name}'!A:G" for name in sheet_names]
        result = self.sheets_api.values().batchGet(
            spreadsheetId=self.spreadsheet_id,
            ranges=ranges,
        ).execute()

        zone_records: dict[str, list[dict]] = {}

        for value_range in result.get("valueRanges", []):
            range_str = value_range.get("range", "")
            zone_name = range_str.split("!")[0].strip("'")

            rows = value_range.get("values", [])
            if len(rows) < 2:
                logger.warning("Sheet '%s' has no data rows, skipping", zone_name)
                continue

            records = self._parse_sheet(zone_name, rows)
            if records:
                zone_records[zone_name] = records
                logger.info(
                    "Loaded %d records for zone '%s'", len(records), zone_name,
                )

        return zone_records

    # -- internal ----------------------------------------------------------

    def _parse_sheet(
        self, zone_name: str, rows: list[list[str]],
    ) -> list[dict]:
        raw_headers = [h.strip().lower() for h in rows[0]]
        headers = [HEADER_MAP.get(h, h) for h in raw_headers]

        required = {"name", "type", "value"}
        if not required.issubset(headers):
            logger.warning(
                "Sheet '%s' missing required columns %s (found: %s)",
                zone_name, required - set(headers), raw_headers,
            )
            return []

        zone_lower = zone_name.lower().rstrip(".")
        records: list[dict] = []

        for row_idx, row in enumerate(rows[1:], start=2):
            if not row or all(c.strip() == "" for c in row):
                continue

            while len(row) < len(headers):
                row.append("")

            rec = {h: row[i].strip() for i, h in enumerate(headers)}

            if not rec.get("name") or not rec.get("type") or not rec.get("value"):
                logger.warning(
                    "Sheet '%s' row %d: missing name/type/value, skipping",
                    zone_name, row_idx,
                )
                continue

            rec["type"] = rec["type"].upper().strip()
            if rec["type"] not in VALID_RECORD_TYPES:
                logger.warning(
                    "Sheet '%s' row %d: unknown record type '%s', skipping",
                    zone_name, row_idx, rec["type"],
                )
                continue

            rec["name"] = self.normalize_name(rec["name"], zone_name)
            rec["zone"] = zone_lower

            if not rec.get("ttl"):
                rec["ttl"] = "300"

            records.append(rec)

        return records
