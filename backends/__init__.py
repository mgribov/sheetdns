"""
Pluggable backend system for Robin DNS.

Built-in backends:
    sheets   – Google Sheets spreadsheet
    postgres – PostgreSQL database

Custom backends:
    Subclass ``BaseBackend``, implement ``load_all_zones()``, and reference
    your class in config.yaml as ``type: "my_package.module.MyBackend"``.
"""

import importlib
import logging
from abc import ABC, abstractmethod

logger = logging.getLogger("dns.backend")

VALID_RECORD_TYPES = {
    "A", "AAAA", "CNAME", "MX", "NS", "TXT",
    "SOA", "SRV", "PTR", "CAA",
}


# ---------------------------------------------------------------------------
# Base class
# ---------------------------------------------------------------------------

class BaseBackend(ABC):
    """
    Abstract base class that every DNS backend must subclass.

    The constructor receives the full ``backend:`` config section as a dict.
    Each backend picks the keys it needs and ignores the rest.
    """

    def __init__(self, config: dict):
        self.config = config

    @abstractmethod
    def load_all_zones(self) -> dict[str, list[dict]]:
        """
        Load all zone data from the backend.

        Returns
        -------
        dict
            Mapping of ``zone_name`` (str) to a list of record dicts.

            Each record dict **must** contain:

            ========  ============================================================
            Key       Description
            ========  ============================================================
            name      FQDN, lowercase, no trailing dot.  Use ``normalize_name()``.
            type      Uppercase record type (A, AAAA, CNAME, MX, NS, TXT, SOA,
                      SRV, PTR, CAA).
            value     Record data as a string.
            ttl       TTL in seconds (as a string).
            zone      Zone name, lowercase, no trailing dot.
            ========  ============================================================

            Optional keys (used by MX / SRV):

            ========  ============================================================
            priority  Record priority (as a string).
            weight    SRV weight (as a string).
            port      SRV port (as a string).
            ========  ============================================================
        """
        ...

    def setup(self):
        """
        Optional one-time setup (e.g. create database tables).

        Called via ``python server.py --setup [config.yaml]``.
        The default implementation is a no-op.
        """
        logger.info("No setup action required for this backend")

    # -- shared helpers ----------------------------------------------------

    @staticmethod
    def normalize_name(name: str, zone: str) -> str:
        """
        Convert a relative record name to a FQDN.

        Examples (zone = ``"example.com"``):

        ==========  =======================
        Input       Output
        ==========  =======================
        ``@``       ``example.com``
        ``www``     ``www.example.com``
        ``*.dev``   ``*.dev.example.com``
        ==========  =======================
        """
        zone = zone.lower().rstrip(".")
        name = name.lower().strip(".")
        if name == "@":
            return zone
        if name.endswith(f".{zone}") or name == zone:
            return name
        return f"{name}.{zone}"


# ---------------------------------------------------------------------------
# Backend registry & loader
# ---------------------------------------------------------------------------

# Maps short names to "module.ClassName" import paths.
# Dependencies are imported lazily so only the selected backend must be
# installed.
_BUILTIN = {
    "sheets":   "backends.sheets.SheetsBackend",
    "postgres": "backends.postgres.PostgresBackend",
}


def load_backend(config: dict) -> BaseBackend:
    """
    Instantiate a backend from the ``backend:`` config section.

    The ``type`` key selects which backend to use:

    * ``sheets``              – built-in Google Sheets backend
    * ``postgres``            – built-in PostgreSQL backend
    * ``my_pkg.mod.MyClass``  – any importable ``BaseBackend`` subclass
    """
    backend_type = config.get("type")
    if not backend_type:
        raise ValueError(
            "backend.type is required in config.yaml  "
            "(e.g. type: sheets, type: postgres, type: my_module.MyBackend)"
        )

    # Resolve short names to full import paths.
    import_path = _BUILTIN.get(backend_type, backend_type)

    if "." not in import_path:
        available = ", ".join(sorted(_BUILTIN))
        raise ValueError(
            f"Unknown backend type: {backend_type!r}. "
            f"Built-in backends: {available}. "
            f"For a custom backend use the full import path: "
            f"'my_package.module.MyBackend'"
        )

    module_path, class_name = import_path.rsplit(".", 1)

    try:
        module = importlib.import_module(module_path)
    except ImportError as exc:
        raise ImportError(
            f"Cannot import backend module '{module_path}': {exc}. "
            f"Make sure the required dependencies are installed."
        ) from exc

    cls = getattr(module, class_name, None)
    if cls is None:
        raise AttributeError(
            f"Module '{module_path}' has no class '{class_name}'"
        )

    if not (isinstance(cls, type) and issubclass(cls, BaseBackend)):
        raise TypeError(
            f"{cls!r} must be a subclass of backends.BaseBackend"
        )

    logger.info("Using backend: %s (%s)", backend_type, import_path)
    return cls(config)
