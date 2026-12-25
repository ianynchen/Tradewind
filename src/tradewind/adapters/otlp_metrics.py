"""The metrics for the OTLP address: their exporter and the reader that sends them at an interval.
The exporter reads the standard variables when it is made."""

from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.metrics.view import ExplicitBucketHistogramAggregation, View
from opentelemetry.sdk.resources import Resource

# The buckets of the standard. OpenTelemetry's database packages for Python do not set them, and the
# SDK's own start with 0 to 5 s, so each query would look equally slow.
_DATABASE_CALLS = View(
    instrument_name="db.client.operation.duration",
    aggregation=ExplicitBucketHistogramAggregation(
        (0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)
    ),
)


def otlp_meter_provider(resource: Resource) -> MeterProvider:
    """The caller makes it the global one, and shuts it down: this sends the last measurements."""
    reader = PeriodicExportingMetricReader(OTLPMetricExporter())
    try:
        return MeterProvider(
            metric_readers=[reader],
            resource=resource,
            shutdown_on_exit=False,
            views=[_DATABASE_CALLS],
        )
    except BaseException:
        reader.shutdown()  # its thread runs already
        raise
