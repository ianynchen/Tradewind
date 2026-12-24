"""The metrics for the OTLP address: their exporter and the reader that sends them at an interval.
The exporter reads the standard variables when it is made."""

from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource


def otlp_meter_provider(resource: Resource) -> MeterProvider:
    """The caller makes it the global one, and shuts it down: this sends the last measurements."""
    reader = PeriodicExportingMetricReader(OTLPMetricExporter())
    try:
        return MeterProvider(metric_readers=[reader], resource=resource, shutdown_on_exit=False)
    except BaseException:
        reader.shutdown()  # its thread runs already
        raise
