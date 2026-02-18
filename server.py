#!/usr/bin/env python3
"""
High-performance authoritative DNS server with pluggable backends.

Usage:
    python server.py [config.yaml]
    python server.py --setup [config.yaml]   # one-time backend setup

Architecture
------------
* Zone data is loaded from a configurable backend (Google Sheets, PostgreSQL,
  or any custom ``BaseBackend`` subclass) into an in-memory ZoneCache
  (dict-keyed by (fqdn, record_type) for O(1) lookups with wildcard fallback).
* A background thread re-syncs from the backend every ``refresh_interval``
  seconds.
* A packed-response LRU cache sits in front of the resolver so repeated
  queries for the same (qname, qtype) are answered by patching a two-byte
  query-ID into an already-serialised DNS packet — no parsing or RR
  construction on the hot path.
* Multiple UDP worker threads call recvfrom on a single shared socket
  (kernel-serialised, standard pattern for high-throughput UDP servers).
* A TCP listener with per-connection threads handles TCP fallback.
"""

import logging
import os
import signal
import socket
import struct
import sys
import threading
import time
from collections import OrderedDict

import yaml
from dnslib import (
    A,
    AAAA,
    CNAME,
    MX,
    NS,
    PTR,
    SOA,
    SRV,
    TXT,
    DNSRecord,
    QTYPE,
    RCODE,
    RR,
)

logger = logging.getLogger("dns")


# ---------------------------------------------------------------------------
# LRU response cache
# ---------------------------------------------------------------------------

class LRUCache:
    """Thread-safe LRU cache mapping (qname, qtype) -> packed DNS bytes."""

    def __init__(self, maxsize: int = 100_000):
        self.maxsize = maxsize
        self._cache: OrderedDict = OrderedDict()
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0

    def get(self, key):
        with self._lock:
            if key in self._cache:
                self._cache.move_to_end(key)
                self.hits += 1
                return self._cache[key]
            self.misses += 1
            return None

    def put(self, key, value: bytes):
        with self._lock:
            if key in self._cache:
                self._cache.move_to_end(key)
                self._cache[key] = value
            else:
                self._cache[key] = value
                if len(self._cache) > self.maxsize:
                    self._cache.popitem(last=False)

    def clear(self):
        with self._lock:
            self._cache.clear()

    @property
    def stats(self) -> dict:
        return {
            "hits": self.hits,
            "misses": self.misses,
            "size": len(self._cache),
        }


# ---------------------------------------------------------------------------
# Zone cache
# ---------------------------------------------------------------------------

class ZoneCache:
    """
    In-memory DNS zone data with O(1) exact lookups and wildcard fallback.

    All names are stored as lowercase FQDNs *without* trailing dots.
    """

    def __init__(self):
        self._records: dict[tuple[str, str], list[dict]] = {}
        self._names: set[str] = set()        # names that own at least one RR
        self._zones: set[str] = set()        # zone apexes
        self._lock = threading.RLock()
        self._serial = 0

    @property
    def serial(self) -> int:
        return self._serial

    # -- bulk load --------------------------------------------------------

    def load(self, zone_records: dict[str, list[dict]]):
        """Atomically replace all cached data."""
        new_records: dict[tuple[str, str], list[dict]] = {}
        new_names: set[str] = set()
        new_zones: set[str] = set()

        for zone, records in zone_records.items():
            new_zones.add(zone.lower().rstrip("."))
            for rec in records:
                fqdn = rec["name"]
                rtype = rec["type"]
                new_records.setdefault((fqdn, rtype), []).append(rec)
                new_names.add(fqdn)

        with self._lock:
            self._records = new_records
            self._names = new_names
            self._zones = new_zones
            self._serial += 1

        total_rr = sum(len(v) for v in new_records.values())
        logger.info(
            "Zone cache updated: %d zone(s), %d unique keys, %d total RRs",
            len(new_zones), len(new_records), total_rr,
        )

    # -- query ------------------------------------------------------------

    def lookup(self, qname: str, qtype_str: str):
        """
        Look up records for *qname* (trailing-dot FQDN from dnslib) of
        type *qtype_str* (e.g. ``"A"``).

        Returns ``(records, rcode)`` where *rcode* is one of
        ``RCODE.NOERROR``, ``RCODE.NXDOMAIN``, or ``RCODE.REFUSED``.

        NOERROR with an empty *records* list means NODATA.
        """
        name = qname.lower().rstrip(".")

        with self._lock:
            if not self._is_authoritative(name):
                return [], RCODE.REFUSED

            # --- exact match ---
            records = self._records.get((name, qtype_str))
            if records:
                return list(records), RCODE.NOERROR

            # --- CNAME at this name (implicit for non-CNAME queries) ---
            if qtype_str not in ("CNAME", "ANY"):
                cname = self._records.get((name, "CNAME"))
                if cname:
                    return list(cname), RCODE.NOERROR

            # --- ANY query: gather every type for this name ---
            if qtype_str == "ANY":
                result = []
                for (n, _t), recs in self._records.items():
                    if n == name:
                        result.extend(recs)
                if result:
                    return result, RCODE.NOERROR

            # --- wildcard matching ---
            parts = name.split(".")
            for i in range(1, len(parts)):
                wildcard = "*." + ".".join(parts[i:])

                records = self._records.get((wildcard, qtype_str))
                if records:
                    return list(records), RCODE.NOERROR

                if qtype_str not in ("CNAME", "ANY"):
                    cname = self._records.get((wildcard, "CNAME"))
                    if cname:
                        return list(cname), RCODE.NOERROR

            # --- no match: NXDOMAIN vs NODATA ---
            if name in self._names:
                return [], RCODE.NOERROR   # NODATA
            return [], RCODE.NXDOMAIN

    def get_soa(self, qname: str):
        """
        Return the SOA record dict and zone name for the zone covering
        *qname*, or ``(None, None)`` if not found.
        """
        name = qname.lower().rstrip(".")
        parts = name.split(".")

        with self._lock:
            for i in range(len(parts)):
                zone = ".".join(parts[i:])
                if zone in self._zones:
                    soa_list = self._records.get((zone, "SOA"))
                    if soa_list:
                        return soa_list[0], zone
        return None, None

    def get_ns(self, qname: str):
        """Return NS record dicts for the zone covering *qname*."""
        name = qname.lower().rstrip(".")
        parts = name.split(".")

        with self._lock:
            for i in range(len(parts)):
                zone = ".".join(parts[i:])
                if zone in self._zones:
                    return list(self._records.get((zone, "NS"), []))
        return []

    # -- helpers ----------------------------------------------------------

    def _is_authoritative(self, name: str) -> bool:
        parts = name.split(".")
        for i in range(len(parts)):
            if ".".join(parts[i:]) in self._zones:
                return True
        return False


# ---------------------------------------------------------------------------
# RR builder
# ---------------------------------------------------------------------------

def _ensure_dot(name: str) -> str:
    """Append a trailing dot if missing (for dnslib label args)."""
    return name if name.endswith(".") else name + "."


def build_rr(qname: str, rec: dict) -> RR | None:
    """
    Convert a record dict to a ``dnslib.RR``.

    *qname* is the queried FQDN (with trailing dot) — used for wildcard
    synthesis so the answer carries the queried name, not ``*.zone``.
    """
    rtype = rec["type"]
    ttl = int(rec.get("ttl") or 300)
    value = rec["value"]

    # Wildcard: answer with the queried name, not the wildcard pattern.
    if rec["name"].startswith("*."):
        rr_name = qname
    else:
        rr_name = _ensure_dot(rec["name"])

    try:
        if rtype == "A":
            return RR(rr_name, QTYPE.A, rdata=A(value), ttl=ttl)

        if rtype == "AAAA":
            return RR(rr_name, QTYPE.AAAA, rdata=AAAA(value), ttl=ttl)

        if rtype == "CNAME":
            return RR(rr_name, QTYPE.CNAME, rdata=CNAME(_ensure_dot(value)), ttl=ttl)

        if rtype == "MX":
            prio = int(rec.get("priority") or 10)
            return RR(
                rr_name, QTYPE.MX,
                rdata=MX(label=_ensure_dot(value), preference=prio),
                ttl=ttl,
            )

        if rtype == "NS":
            return RR(rr_name, QTYPE.NS, rdata=NS(_ensure_dot(value)), ttl=ttl)

        if rtype == "TXT":
            txt = value.strip('"').strip("'")
            return RR(rr_name, QTYPE.TXT, rdata=TXT(txt), ttl=ttl)

        if rtype == "SOA":
            parts = value.split()
            return RR(
                rr_name, QTYPE.SOA,
                rdata=SOA(
                    mname=_ensure_dot(parts[0]),
                    rname=_ensure_dot(parts[1]),
                    times=tuple(int(p) for p in parts[2:7]),
                ),
                ttl=ttl,
            )

        if rtype == "SRV":
            prio = int(rec.get("priority") or 0)
            weight = int(rec.get("weight") or 0)
            port = int(rec.get("port") or 0)
            return RR(
                rr_name, QTYPE.SRV,
                rdata=SRV(prio, weight, port, _ensure_dot(value)),
                ttl=ttl,
            )

        if rtype == "PTR":
            return RR(rr_name, QTYPE.PTR, rdata=PTR(_ensure_dot(value)), ttl=ttl)

        if rtype == "CAA":
            # value format: "0 issue letsencrypt.org"
            from dnslib import RD
            parts = value.split(None, 2)
            flags = int(parts[0])
            tag = parts[1]
            caa_value = parts[2] if len(parts) > 2 else ""
            # Build a CAA record via raw rdata
            tag_bytes = tag.encode()
            val_bytes = caa_value.encode()
            rdata_bytes = struct.pack("!BB", flags, len(tag_bytes)) + tag_bytes + val_bytes
            rd = RD.fromWire(rdata_bytes, 0, len(rdata_bytes))
            return RR(rr_name, getattr(QTYPE, "CAA", 257), rdata=rd, ttl=ttl)

    except Exception as exc:
        logger.error("Failed to build RR %s %s %s: %s", rr_name, rtype, value, exc)

    return None


# ---------------------------------------------------------------------------
# DNS resolver
# ---------------------------------------------------------------------------

class DNSResolver:
    """Resolves inbound DNS queries against the zone cache."""

    def __init__(self, zone_cache: ZoneCache, response_cache: LRUCache):
        self.zone_cache = zone_cache
        self.response_cache = response_cache
        self._cache_serial = -1

    def resolve(self, data: bytes) -> bytes | None:
        """Parse a raw DNS query and return a raw DNS response."""
        try:
            request = DNSRecord.parse(data)
        except Exception:
            logger.debug("Unparseable DNS packet (%d bytes)", len(data))
            return None

        qname = str(request.q.qname)      # trailing dot FQDN
        qtype_int = request.q.qtype
        qtype = QTYPE[qtype_int]
        query_id = request.header.id

        # Invalidate response cache when zone data changes.
        serial = self.zone_cache.serial
        if serial != self._cache_serial:
            self.response_cache.clear()
            self._cache_serial = serial

        # Fast path: response cache hit — patch query ID and return.
        cache_key = (qname.lower(), qtype)
        cached = self.response_cache.get(cache_key)
        if cached is not None:
            return struct.pack("!H", query_id) + cached[2:]

        # Slow path: build the response.
        reply = request.reply()
        reply.header.ra = 0  # we do not offer recursion

        records, rcode = self.zone_cache.lookup(qname, qtype)
        reply.header.rcode = rcode

        if rcode == RCODE.REFUSED:
            reply.header.aa = 0
            packed = reply.pack()
            return packed

        reply.header.aa = 1  # authoritative

        if records:
            for rec in records:
                rr = build_rr(qname, rec)
                if rr:
                    reply.add_answer(rr)

        # Authority section: SOA for NXDOMAIN and NODATA.
        if not records:
            soa_rec, zone = self.zone_cache.get_soa(qname)
            if soa_rec:
                rr = build_rr(_ensure_dot(zone), soa_rec)
                if rr:
                    reply.add_auth(rr)

        packed = reply.pack()
        self.response_cache.put(cache_key, packed)
        return packed


# ---------------------------------------------------------------------------
# Network I/O
# ---------------------------------------------------------------------------

class UDPWorker(threading.Thread):
    """
    Worker thread that loops on recvfrom for a shared UDP socket.

    On Linux the kernel safely demultiplexes datagrams across threads
    blocked in recvfrom on the same socket.
    """

    def __init__(self, sock: socket.socket, resolver: DNSResolver):
        super().__init__(daemon=True)
        self.sock = sock
        self.resolver = resolver

    def run(self):
        while True:
            try:
                data, addr = self.sock.recvfrom(4096)
                response = self.resolver.resolve(data)
                if response:
                    self.sock.sendto(response, addr)
            except OSError:
                break
            except Exception:
                logger.exception("UDP worker error")


class TCPConnection(threading.Thread):
    """Handles one TCP DNS connection (RFC 1035 §4.2.2 length-prefixed)."""

    def __init__(
        self,
        conn: socket.socket,
        addr: tuple,
        resolver: DNSResolver,
        timeout: float,
    ):
        super().__init__(daemon=True)
        self.conn = conn
        self.addr = addr
        self.resolver = resolver
        self.timeout = timeout

    def run(self):
        try:
            self.conn.settimeout(self.timeout)
            while True:
                length_data = self._recv_exact(2)
                if not length_data:
                    break
                length = struct.unpack("!H", length_data)[0]
                if length == 0 or length > 65535:
                    break

                data = self._recv_exact(length)
                if not data:
                    break

                response = self.resolver.resolve(data)
                if response:
                    self.conn.sendall(
                        struct.pack("!H", len(response)) + response,
                    )
        except (socket.timeout, ConnectionError, OSError):
            pass
        except Exception:
            logger.exception("TCP handler error for %s", self.addr)
        finally:
            self.conn.close()

    def _recv_exact(self, n: int) -> bytes | None:
        buf = bytearray()
        while len(buf) < n:
            chunk = self.conn.recv(n - len(buf))
            if not chunk:
                return None
            buf.extend(chunk)
        return bytes(buf)


class TCPListener(threading.Thread):
    """Accept loop for TCP DNS connections."""

    def __init__(
        self,
        host: str,
        port: int,
        resolver: DNSResolver,
        timeout: float,
    ):
        super().__init__(daemon=True)
        self.host = host
        self.port = port
        self.resolver = resolver
        self.timeout = timeout
        self.sock: socket.socket | None = None

    def run(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((self.host, self.port))
        self.sock.listen(256)
        logger.info("TCP listener on %s:%d", self.host, self.port)

        while True:
            try:
                conn, addr = self.sock.accept()
                TCPConnection(conn, addr, self.resolver, self.timeout).start()
            except OSError:
                break
            except Exception:
                logger.exception("TCP accept error")


# ---------------------------------------------------------------------------
# Server orchestrator
# ---------------------------------------------------------------------------

class DNSServer:
    """Ties together zone loading, caching, and network listeners."""

    def __init__(self, config_path: str):
        with open(config_path) as fh:
            self.config = yaml.safe_load(fh)

        self._setup_logging()

        self.zone_cache = ZoneCache()
        self.response_cache = LRUCache(
            maxsize=self.config.get("cache", {}).get("max_entries", 100_000),
        )
        self.resolver = DNSResolver(self.zone_cache, self.response_cache)

        from backends import load_backend
        self.backend = load_backend(self.config["backend"])

        self._running = False
        self._udp_sock: socket.socket | None = None
        self._tcp_listener: TCPListener | None = None

    # -- lifecycle --------------------------------------------------------

    def start(self):
        self._load_zones()
        self._running = True

        host = self.config["server"].get("host", "0.0.0.0")
        port = self.config["server"].get("port", 53)
        udp_workers = self.config["server"].get("udp_workers", 64)
        tcp_timeout = self.config["server"].get("tcp_timeout", 10)

        # UDP
        self._udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._udp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            self._udp_sock.setsockopt(
                socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024,
            )
            self._udp_sock.setsockopt(
                socket.SOL_SOCKET, socket.SO_SNDBUF, 4 * 1024 * 1024,
            )
        except OSError:
            pass  # not fatal — kernel caps may prevent this
        self._udp_sock.bind((host, port))

        for _ in range(udp_workers):
            UDPWorker(self._udp_sock, self.resolver).start()
        logger.info(
            "UDP server on %s:%d (%d workers)", host, port, udp_workers,
        )

        # TCP
        self._tcp_listener = TCPListener(host, port, self.resolver, tcp_timeout)
        self._tcp_listener.start()

        # Background refresh
        threading.Thread(target=self._refresh_loop, daemon=True).start()

        logger.info("DNS server ready")

    def stop(self):
        logger.info("Shutting down …")
        self._running = False
        if self._udp_sock:
            self._udp_sock.close()
        if self._tcp_listener and self._tcp_listener.sock:
            self._tcp_listener.sock.close()
        logger.info(
            "Response cache stats: %s", self.response_cache.stats,
        )

    # -- internal ---------------------------------------------------------

    def _setup_logging(self):
        cfg = self.config.get("logging", {})
        level = getattr(
            logging, cfg.get("level", "INFO").upper(), logging.INFO,
        )
        fmt = cfg.get(
            "format",
            "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        )
        logging.basicConfig(level=level, format=fmt)

    def _load_zones(self):
        logger.info("Loading zone data …")
        zone_records = self.backend.load_all_zones()
        self.zone_cache.load(zone_records)

    def _refresh_loop(self):
        interval = self.config["backend"].get("refresh_interval", 30)
        while self._running:
            time.sleep(interval)
            if not self._running:
                break
            try:
                zone_records = self.backend.load_all_zones()
                self.zone_cache.load(zone_records)
                logger.debug("Zone refresh complete")
            except Exception:
                logger.exception("Zone refresh failed")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    flags = {a for a in sys.argv[1:] if a.startswith("--")}

    config_path = args[0] if args else "config.yaml"

    if not os.path.exists(config_path):
        print(f"Error: config file not found: {config_path}")
        print("Edit config.yaml and set your backend type + options.")
        sys.exit(1)

    if "--setup" in flags:
        # One-time backend setup (e.g. create database tables).
        with open(config_path) as fh:
            config = yaml.safe_load(fh)
        from backends import load_backend
        backend = load_backend(config["backend"])
        backend.setup()
        print("Backend setup complete.")
        sys.exit(0)

    server = DNSServer(config_path)

    def _shutdown(signum, _frame):
        server.stop()
        sys.exit(0)

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    server.start()

    # Block the main thread.
    try:
        while True:
            time.sleep(60)
    except KeyboardInterrupt:
        server.stop()


if __name__ == "__main__":
    main()
