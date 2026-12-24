"""Connects the standard OpenTelemetry and LangFuse parts, so that the spans, the metrics and the
log lines of the process reach the addresses in the environment.

Tradewind never calls it: an application does, once. The SDK and `langfuse` are in the extra
`telemetry`: this module imports them, and the modules that do, only when an address is set."""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable, Sequence

from opentelemetry import metrics, propagate, trace
from opentelemetry.environment_variables import OTEL_LOGS_EXPORTER, OTEL_METRICS_EXPORTER
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from tradewind.domain.errors import ConfigError

_logger = logging.getLogger(__name__)

_OTLP = "OTEL_EXPORTER_OTLP_"
_LANGFUSE = "LANGFUSE_"


class Telemetry:
    """What `setup_telemetry` made. With no address it does nothing."""

    def __init__(self, *, text: bool = False, stops: Sequence[Callable[[], None]] = ()) -> None:
        self._text = text
        self._stops = stops

    @property
    def text(self) -> bool:
        """True when an address wants the text: the value for `TradewindConfig.trace_text`."""
        return self._text

    def close(self, seconds: float = 2.0) -> None:
        """Send what waits and stop, in at most `seconds`; what is not sent by then is lost."""
        stops, self._stops = self._stops, ()
        deadline = time.monotonic() + seconds
        threads = [threading.Thread(target=stop, daemon=True) for stop in stops]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(max(0.0, deadline - time.monotonic()))


def setup_telemetry(
    *, service_name: str, otel_text: bool = False, langfuse_text: bool = False
) -> Telemetry:
    """Send the spans of this process to the addresses in the environment, its metrics to the OTLP
    address (not with `OTEL_METRICS_EXPORTER=none`), and with `OTEL_LOGS_EXPORTER=otlp` also its
    log lines. Call it once, before the first turn and after the application has set up `logging`: a
    later `logging.basicConfig` does nothing, and a later `logging.config.dictConfig` with a `root`
    entry stops the log lines. It removes the keys from the environment. `ConfigError`: the extra is
    not installed, or a tracer provider is already set. Each other error is one warning, and
    the program runs without telemetry."""
    try:
        if not isinstance(trace.get_tracer_provider(), trace.ProxyTracerProvider):
            raise ConfigError(
                "a tracer provider is already set: call setup_telemetry once, and set no other one"
            )
        otlp, langfuse = bool(os.environ.get(f"{_OTLP}ENDPOINT")), _langfuse_is_set()
        measure = otlp and "otlp" in _exporters(OTEL_METRICS_EXPORTER, default="otlp")
        logs = _logs_are_set(otlp=otlp)
        if not otlp and not langfuse:
            return Telemetry()
        stops = _connect(
            service_name,
            otlp=otlp,
            otel_text=otel_text,
            measure=measure,
            logs=logs,
            langfuse=langfuse,
            langfuse_text=langfuse_text,
        )
        parts = {
            "traces to OTLP": otlp,
            "metrics to OTLP": measure,
            "log lines to OTLP": logs,
            "traces to LangFuse": langfuse,
        }
        _logger.info("telemetry: on: %s", ", ".join(part for part, on in parts.items() if on))
        return Telemetry(text=(otlp and otel_text) or (langfuse and langfuse_text), stops=stops)
    except ConfigError:
        raise
    except ImportError as error:
        raise ConfigError(
            "setup_telemetry needs the extra `telemetry`: install tradewind[telemetry]"
        ) from error
    except Exception as error:
        # The type only: the message can quote a variable, so also a key.
        _logger.warning(
            "telemetry: the setup failed (%s), the program runs without it", type(error).__name__
        )
        return Telemetry()
    finally:
        _forget(_OTLP)
        _forget(_LANGFUSE)


def _exporters(variable: str, *, default: str) -> list[str]:
    # An empty variable is the same as one that is not set, as the standard says.
    return [name.strip() for name in (os.environ.get(variable) or default).split(",")]


def _logs_are_set(*, otlp: bool) -> bool:
    if "otlp" not in _exporters(OTEL_LOGS_EXPORTER, default="none"):
        return False
    if not otlp:
        _logger.warning(
            "telemetry: no log line goes out: %s is otlp, but %sENDPOINT is not set",
            OTEL_LOGS_EXPORTER,
            _OTLP,
        )
    return otlp


def _langfuse_is_set() -> bool:
    # The library warns for a key that is not set, but takes an empty one as a key.
    names = (f"{_LANGFUSE}BASE_URL", f"{_LANGFUSE}PUBLIC_KEY", f"{_LANGFUSE}SECRET_KEY")
    missing = [name for name in names if not os.environ.get(name)]
    if 0 < len(missing) < len(names):
        _logger.warning("telemetry: nothing goes to LangFuse, not set: %s", ", ".join(missing))
    return not missing


def _forget(prefix: str) -> None:
    for name in [name for name in os.environ if name.startswith(prefix)]:
        del os.environ[name]


def _connect(
    service_name: str,
    *,
    otlp: bool,
    otel_text: bool,
    measure: bool,
    logs: bool,
    langfuse: bool,
    langfuse_text: bool,
) -> list[Callable[[], None]]:
    """Make the exporters, and make the two providers the global ones. Returns what stops them."""
    from opentelemetry.processor.baggage import ALLOW_ALL_BAGGAGE_KEYS, BaggageSpanProcessor
    from opentelemetry.sdk.resources import SERVICE_NAME, Resource
    from opentelemetry.sdk.trace import TracerProvider

    provider = TracerProvider(
        resource=Resource.create({SERVICE_NAME: service_name}), shutdown_on_exit=False
    )
    stops: list[Callable[[], None]] = [provider.shutdown]
    meter_provider: metrics.MeterProvider | None = None
    try:
        provider.add_span_processor(BaggageSpanProcessor(ALLOW_ALL_BAGGAGE_KEYS))
        if otlp:
            from tradewind.adapters.otlp_spans import otlp_queue

            provider.add_span_processor(otlp_queue(text=otel_text))
        if measure:
            from tradewind.adapters.otlp_metrics import otlp_meter_provider

            otlp_metrics = otlp_meter_provider(provider.resource)
            stops.append(otlp_metrics.shutdown)  # type: ignore[misc]  # the SDK gives it no return type
            meter_provider = otlp_metrics
        if logs:
            from tradewind.adapters.otlp_logs import send_log_lines

            stops.append(send_log_lines(provider.resource))
        _forget(_OTLP)  # LangFuse's exporter would send these headers too
        if langfuse:
            from tradewind.adapters.langfuse_spans import langfuse_client

            stops.append(langfuse_client(provider, text=langfuse_text).shutdown)
    except BaseException:
        Telemetry(stops=stops).close()
        raise
    trace.set_tracer_provider(provider)
    if meter_provider is not None:
        metrics.set_meter_provider(meter_provider)
    # Without the baggage: each outgoing call would give the caller's entries to another company.
    propagate.set_global_textmap(TraceContextTextMapPropagator())
    return stops
