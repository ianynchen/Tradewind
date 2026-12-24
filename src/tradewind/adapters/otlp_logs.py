"""The log lines for the OTLP address: their exporter, their queue and the handler of the root
logger. The exporter reads the standard variables when it is made."""

import logging
from collections.abc import Callable

from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
from opentelemetry.instrumentation.logging.handler import LoggingHandler
from opentelemetry.instrumentation.utils import is_instrumentation_enabled
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.resources import Resource


def send_log_lines(resource: Resource) -> Callable[[], None]:
    """Send the lines that reach the root logger. Returns what stops it."""
    provider = LoggerProvider(resource, shutdown_on_exit=False)
    provider.add_log_record_processor(BatchLogRecordProcessor(OTLPLogExporter()))
    handler = _Handler(logger_provider=provider)
    handler.addFilter(_is_not_of_the_telemetry)
    logging.getLogger().addHandler(handler)

    def stop() -> None:
        logging.getLogger().removeHandler(handler)
        provider.shutdown()

    return stop


class _Handler(LoggingHandler):
    """The standard handler, but an error in it does not reach the code that logs."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            super().emit(record)
        except Exception:
            self.handleError(record)


def _is_not_of_the_telemetry(record: logging.LogRecord) -> bool:
    """Else the lines of one export, also those of the HTTP library, are the next export. The SDK
    marks the context of an export, but the handler does not look at the mark. A line that the
    application logs inside `suppress_instrumentation()` has the same mark, so it does not go out."""
    library = record.name.partition(".")[0]
    return is_instrumentation_enabled() and library not in ("opentelemetry", "langfuse")
