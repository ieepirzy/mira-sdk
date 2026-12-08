from __future__ import annotations

from typing import TYPE_CHECKING, Any

__all__ = ["ExportStats", "MiraTelemetry"]

__version__ = "0.2.0"

if TYPE_CHECKING:
    from .telemetry import ExportStats, MiraTelemetry


def __getattr__(name: str) -> Any:
    # Lazy (PEP 562) so that importing another face -- miraasdk.mcp in an MCP
    # server, miraasdk.driver in the driver process -- does not load the
    # OpenTelemetry SDK and its OTLP HTTP exporter. `from miraasdk import
    # MiraTelemetry` works exactly as before.
    if name in __all__:
        from . import telemetry

        return getattr(telemetry, name)
    if name == "telemetry":  # `import miraasdk; miraasdk.telemetry.X` as before
        import importlib

        return importlib.import_module(".telemetry", __name__)
    raise AttributeError(f"module 'miraasdk' has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted({*globals(), *__all__, "telemetry"})
