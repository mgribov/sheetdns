"""
PostgreSQL backend for sheetdns DNS.

Schema
------
Two tables — ``zones`` and ``records`` — store all zone data.  Run
``python server.py --setup`` to create them automatically, or execute the
SQL in ``PostgresBackend.SCHEMA`` manually.

Record names use the same conventions as the Google Sheets backend:
``@`` for the zone apex, ``www`` for a subdomain, ``*.dev`` for a wildcard, etc.
"""

import logging

from backends import BaseBackend, VALID_RECORD_TYPES

logger = logging.getLogger("dns.postgres")


class PostgresBackend(BaseBackend):
    """
    Loads DNS zone data from a PostgreSQL database.

    Config keys
    -----------
    dsn      : str – full connection string (``postgresql://user:pass@host/db``).
                     If provided, the individual keys below are ignored.
    host     : str – database host (default ``localhost``).
    port     : int – database port (default ``5432``).
    database : str – database name (default ``dns``).
    user     : str – database user (default ``dns``).
    password : str – database password.
    """

    SCHEMA = """\
CREATE TABLE IF NOT EXISTS zones (
    id       SERIAL PRIMARY KEY,
    name     VARCHAR(255) NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS records (
    id       SERIAL PRIMARY KEY,
    zone_id  INTEGER      NOT NULL REFERENCES zones(id) ON DELETE CASCADE,
    name     VARCHAR(255) NOT NULL,
    type     VARCHAR(10)  NOT NULL,
    value    TEXT         NOT NULL,
    ttl      INTEGER      NOT NULL DEFAULT 300,
    priority INTEGER,
    weight   INTEGER,
    port     INTEGER
);

CREATE INDEX IF NOT EXISTS idx_records_zone_id
    ON records(zone_id);
CREATE INDEX IF NOT EXISTS idx_records_lookup
    ON records(zone_id, name, type);
"""

    def __init__(self, config: dict):
        super().__init__(config)
        # Import eagerly so a missing psycopg2 fails at startup, not at
        # the first refresh tick.
        import psycopg2  # noqa: F401
        self._psycopg2 = psycopg2

    # -- BaseBackend -------------------------------------------------------

    def load_all_zones(self) -> dict[str, list[dict]]:
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT z.name, r.name, r.type, r.value, r.ttl, "
                    "       r.priority, r.weight, r.port "
                    "FROM records r "
                    "JOIN zones z ON r.zone_id = z.id "
                    "ORDER BY z.name"
                )

                zone_records: dict[str, list[dict]] = {}

                for (zone_name, name, rtype, value, ttl,
                     priority, weight, port) in cur:
                    rtype_upper = rtype.upper().strip()
                    if rtype_upper not in VALID_RECORD_TYPES:
                        logger.warning(
                            "Zone '%s': unknown record type '%s', skipping",
                            zone_name, rtype,
                        )
                        continue

                    rec: dict = {
                        "name": self.normalize_name(name, zone_name),
                        "type": rtype_upper,
                        "value": value.strip(),
                        "ttl":  str(ttl or 300),
                        "zone": zone_name.lower().rstrip("."),
                    }
                    if priority is not None:
                        rec["priority"] = str(priority)
                    if weight is not None:
                        rec["weight"] = str(weight)
                    if port is not None:
                        rec["port"] = str(port)

                    zone_records.setdefault(zone_name, []).append(rec)

                total = sum(len(v) for v in zone_records.values())
                logger.info(
                    "Loaded %d records across %d zone(s) from PostgreSQL",
                    total, len(zone_records),
                )
                return zone_records
        finally:
            conn.close()

    def setup(self):
        """Create the ``zones`` and ``records`` tables if they don't exist."""
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                cur.execute(self.SCHEMA)
            conn.commit()
            logger.info("PostgreSQL schema created successfully")
        finally:
            conn.close()

    # -- internal ----------------------------------------------------------

    def _connect(self):
        dsn = self.config.get("dsn")
        if dsn:
            return self._psycopg2.connect(dsn)
        return self._psycopg2.connect(
            host=self.config.get("host", "localhost"),
            port=self.config.get("port", 5432),
            dbname=self.config.get("database", "dns"),
            user=self.config.get("user", "dns"),
            password=self.config.get("password", ""),
        )
