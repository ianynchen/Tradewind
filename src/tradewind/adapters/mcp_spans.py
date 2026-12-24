"""Which spans come from the `mcp` library. No address gets them: the library makes one for each
tool call, which has a span of ours already."""

from opentelemetry.sdk.trace import ReadableSpan


def is_from_mcp(span: ReadableSpan) -> bool:
    scope = span.instrumentation_scope
    return scope is not None and scope.name == "mcp-python-sdk"
