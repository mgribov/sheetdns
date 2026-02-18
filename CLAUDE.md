# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Running the Server

```bash
# Install dependencies
pip install -r requirements.txt
# Or selectively:
pip install dnslib PyYAML                                 # core only
pip install google-api-python-client google-auth          # + Sheets backend
pip install psycopg2-binary                               # + Postgres backend

# Run (port 53 requires root)
sudo python3 server.py
python3 server.py /path/to/config.yaml   # custom config

# High-port testing without root (set port: 5053 in config.yaml)
python3 server.py

# One-time backend setup (creates DB tables, etc.)
python3 server.py --setup
python3 server.py --setup /path/to/config.yaml
```

## Testing Queries

There are no automated tests — functionality is verified with `dig`:

```bash
dig @127.0.0.1 -p 5053 www.example.com A
dig @127.0.0.1 -p 5053 example.com MX
dig @127.0.0.1 -p 5053 nonexistent.example.com A    # expect NXDOMAIN
dig @127.0.0.1 -p 5053 google.com A                 # expect REFUSED
dig @127.0.0.1 -p 5053 example.com ANY +tcp
```

## Architecture

The server keeps all zone data in memory — the backend is **never on the hot path**.

**Data flow:**
1. On startup, `DNSServer` calls `backend.load_all_zones()` → populates `ZoneCache` (a `dict` keyed by `(fqdn, record_type)`)
2. A background thread re-syncs from the backend every `refresh_interval` seconds; each reload increments `ZoneCache.serial`
3. Inbound UDP queries are handled by 64 worker threads sharing one socket (kernel-demultiplexed)
4. `DNSResolver.resolve()` checks an LRU response cache first (`LRUCache`, keyed by `(qname_lower, qtype)`). Cache hit: patch 2-byte query ID into stored packet and return. Cache miss: build full response, cache it
5. On zone reload, `DNSResolver` detects the serial change and clears the response cache
6. TCP queries are handled by `TCPListener` + per-connection `TCPConnection` threads (RFC 1035 length-prefixed framing)

**Key classes in `server.py`:**
- `LRUCache` — thread-safe LRU of pre-serialized DNS response packets
- `ZoneCache` — in-memory zone store; `lookup()` does exact match → CNAME → wildcard suffix stripping; `get_soa()` / `get_ns()` walk up the label hierarchy
- `DNSResolver` — query resolution; builds `dnslib.RR` objects via `build_rr()`; adds SOA to authority section for NXDOMAIN/NODATA
- `UDPWorker` / `TCPListener` / `TCPConnection` — network I/O
- `DNSServer` — orchestrator; reads `config.yaml`, wires up all components, runs the refresh loop

## Backend System

Backends live in `backends/`. `backends/__init__.py` exports:
- `BaseBackend` — abstract base class; subclasses must implement `load_all_zones() -> dict[str, list[dict]]`
- `load_backend(config)` — factory that resolves short names (`sheets`, `postgres`) or dotted import paths (`my_pkg.mod.MyClass`) to a `BaseBackend` subclass
- `VALID_RECORD_TYPES` — set of supported record type strings
- `BaseBackend.normalize_name(name, zone)` — converts `@`/relative names to FQDNs; **always use this in custom backends**

**Record dict shape** (returned by `load_all_zones`):
```python
{
    "name":  "www.example.com",  # FQDN, lowercase, no trailing dot
    "type":  "A",                # uppercase
    "value": "93.184.216.34",
    "ttl":   "300",              # string
    "zone":  "example.com",     # lowercase, no trailing dot
    # Optional for MX/SRV:
    "priority": "10",
    "weight":   "60",
    "port":     "5060",
}
```

**Built-in backends:**
- `backends/sheets.py` — `SheetsBackend`: one worksheet tab = one zone; uses `spreadsheets.values.batchGet` to load all sheets in one API call
- `backends/postgres.py` — `PostgresBackend`: single `JOIN` query across `zones` + `records` tables; supports both individual connection params and a `dsn` string

## Configuration

All configuration is in `config.yaml`. The `backend.type` key selects the backend; all other keys in the `backend:` section are passed to the backend constructor. Custom backends are referenced as `"my_package.module.ClassName"`.

Key tuning knobs:
- `server.udp_workers` — set to ~2× CPU cores
- `cache.max_entries` — ~512 bytes/entry; 100k entries ≈ 50 MB
- `backend.refresh_interval` — Sheets: keep ≥30s (API quota); Postgres: can go as low as 5s

## Zone Transfers (AXFR / IXFR)

Zone transfers are TCP-only and gated by an IP allowlist in `config.yaml`:

```yaml
axfr:
  allow:
    - 192.168.1.100       # specific secondary nameserver IP
    - 10.0.0.0/8          # CIDR subnet
```

Omitting the `axfr:` section (the default) disables all zone transfers.

**AXFR** (full transfer, RFC 5936): the server sends SOA → all zone RRs → SOA, split across multiple 60 KB TCP messages if the zone is large. Wildcards (e.g. `*.example.com`) are transferred as literal owner names, not synthesised responses.

**IXFR** (incremental transfer, RFC 1995): the server reads the secondary's current SOA serial from the query's authority section. If the serial matches ours, a single SOA is returned (up to date). If it differs, a full AXFR-style transfer is sent (no incremental delta — we don't track history).

Unauthorized or unknown-zone requests get `REFUSED`. Startup logs "Zone transfers enabled for N entr(y|ies)" when the allow list is non-empty.

**Key implementation paths** (all in `server.py`):
- `ZoneCache.get_zone_all_records(zone)` — collects all records for a zone from `_records`, keyed by the `zone` field on each record dict; returns `[SOA, ...others..., SOA]` or `None` if not hosted
- `_is_transfer_allowed(ip, allow_list)` — checks against IP/CIDR entries using `ipaddress`
- `TCPConnection._dispatch()` — routes AXFR/IXFR (qtypes 252/251) away from the normal `DNSResolver` path
- `TCPConnection._handle_zone_transfer()` — auth check, IXFR serial optimisation, delegates to `_build_axfr_messages()`
- `TCPConnection._build_axfr_messages()` — packs RRs into ≤ 60 KB messages; uses `build_rr(_ensure_dot(rec["name"]), rec)` so wildcard owner names are preserved

**Testing with dig:**
```bash
dig @127.0.0.1 -p 5053 example.com AXFR +tcp
dig @127.0.0.1 -p 5053 example.com IXFR=2024010101 +tcp
```

## DNS Semantics

- `REFUSED` — zone not hosted here
- `NXDOMAIN` — name not found in any authoritative zone (SOA in authority)
- `NODATA` — name exists, wrong type (`NOERROR` with empty answer, SOA in authority)
- Wildcard matches return the queried name in the answer (RFC 4592), not `*.zone`
- CAA records are constructed via raw wire-format `RD` (dnslib has no native CAA class)
