"""Connects the standard OpenTelemetry and LangFuse parts, so that the spans of the process reach
the addresses in the environment.

Tradewind never calls it: an application does, once. The SDK and `langfuse` are in the extra
`telemetry` and are imported only when an address is set."""

from __future__ import annotations

import base64
import logging
import os
import threading
import time
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING

from opentelemetry import propagate, trace
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from tradewind.domain.errors import ConfigError

if TYPE_CHECKING:
    from langfuse import Langfuse
    from langfuse.types import MaskOtelSpansParams, MaskOtelSpansResult
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SpanExporter

_logger = logging.getLogger(__name__)

_OTLP = "OTEL_EXPORTER_OTLP_"
_LANGFUSE = "LANGFUSE_"
_OPERATION = "gen_ai.operation.name"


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
    """Send the spans of this process to the addresses in the environment. Call it once, before
    the first turn. It removes the keys from the environment. `ConfigError`: the extra is not
    installed, or a tracer provider is already set. Each other error is one warning, and the
    program runs without telemetry."""
    try:
        if not isinstance(trace.get_tracer_provider(), trace.ProxyTracerProvider):
            raise ConfigError(
                "a tracer provider is already set: call setup_telemetry once, and set no other one"
            )
        otlp, langfuse = bool(os.environ.get(f"{_OTLP}ENDPOINT")), _langfuse_is_set()
        if not otlp and not langfuse:
            return Telemetry()
        stops = _connect(
            service_name,
            otlp=otlp,
            otel_text=otel_text,
            langfuse=langfuse,
            langfuse_text=langfuse_text,
        )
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


def _langfuse_is_set() -> bool:
    if not os.environ.get(f"{_LANGFUSE}BASE_URL"):
        return False
    # The library warns for a key that is not set, but takes an empty one as a key.
    keys = (f"{_LANGFUSE}PUBLIC_KEY", f"{_LANGFUSE}SECRET_KEY")
    missing = [name for name in keys if not os.environ.get(name)]
    if missing:
        _logger.warning("telemetry: nothing goes to LangFuse, not set: %s", ", ".join(missing))
    return not missing


def _forget(prefix: str) -> None:
    for name in [name for name in os.environ if name.startswith(prefix)]:
        del os.environ[name]


def _connect(
    service_name: str, *, otlp: bool, otel_text: bool, langfuse: bool, langfuse_text: bool
) -> list[Callable[[], None]]:
    """Make the provider and its exporters, and make it the global one. Returns what stops them."""
    from opentelemetry.processor.baggage import ALLOW_ALL_BAGGAGE_KEYS, BaggageSpanProcessor
    from opentelemetry.sdk.resources import SERVICE_NAME, Resource
    from opentelemetry.sdk.trace import TracerProvider

    provider = TracerProvider(
        resource=Resource.create({SERVICE_NAME: service_name}), shutdown_on_exit=False
    )
    # The provider first: once it stops the OTLP queue, the flush of LangFuse does not wait for it.
    stops: list[Callable[[], None]] = [provider.shutdown]
    try:
        provider.add_span_processor(BaggageSpanProcessor(ALLOW_ALL_BAGGAGE_KEYS))
        if otlp:
            _add_otlp(provider, text=otel_text)
        _forget(_OTLP)  # LangFuse's exporter would send these headers too
        if langfuse:
            stops.append(_langfuse_client(provider, text=langfuse_text).shutdown)
    except BaseException:
        provider.shutdown()
        raise
    trace.set_tracer_provider(provider)
    # Without the baggage: each outgoing call would give the caller's entries to another company.
    propagate.set_global_textmap(TraceContextTextMapPropagator())
    return stops


def _add_otlp(provider: TracerProvider, *, text: bool) -> None:
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

    from tradewind.adapters.span_text import QueueWithoutMcp, WithoutText

    exporter = OTLPSpanExporter()
    provider.add_span_processor(QueueWithoutMcp(exporter if text else WithoutText(exporter)))


def _langfuse_client(provider: TracerProvider, *, text: bool) -> Langfuse:
    from langfuse import Langfuse
    from langfuse.span_filter import is_default_export_span

    from tradewind.adapters.span_text import WithoutText, is_from_mcp

    exporter: SpanExporter | None = None  # the library makes its own
    if not text:
        # `mask_otel_spans` cannot reach an exception's message, and the upload of media in a
        # text comes before each hook.
        os.environ[f"{_LANGFUSE}MEDIA_UPLOAD_ENABLED"] = "false"
        exporter = WithoutText(_langfuse_exporter())
    return Langfuse(
        tracer_provider=provider,
        should_export_span=lambda span: is_default_export_span(span) and not is_from_mcp(span),
        mask_otel_spans=_let_turns_show_their_cost,
        span_exporter=exporter,
    )


def _let_turns_show_their_cost(*, params: MaskOtelSpansParams) -> MaskOtelSpansResult:
    """LangFuse's server ignores the model, the tokens and the cost of an `invoke_agent` span, so a
    generation goes there without that name."""
    from langfuse.types import MaskOtelSpansResult, OtelSpanPatch

    without_name = OtelSpanPatch(delete_attributes=(_OPERATION,))
    return MaskOtelSpansResult(
        span_patches={
            key: without_name
            for key, span in params.spans.items()
            if span.attributes.get(_OPERATION) == "invoke_agent"
            and span.attributes.get("langfuse.observation.type") == "generation"
        }
    )


def _langfuse_exporter() -> SpanExporter:
    """The exporter that the library makes when it gets none: it does not give its own away."""
    from opentelemetry.exporter.otlp.proto.http import Compression
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

    keys = f"{os.environ[f'{_LANGFUSE}PUBLIC_KEY']}:{os.environ[f'{_LANGFUSE}SECRET_KEY']}"
    return OTLPSpanExporter(
        endpoint=os.environ[f"{_LANGFUSE}BASE_URL"].rstrip("/") + "/api/public/otel/v1/traces",
        headers={
            "Authorization": "Basic " + base64.b64encode(keys.encode()).decode(),
            "x-langfuse-ingestion-version": "4",
        },
        compression=Compression.Gzip,
    )
