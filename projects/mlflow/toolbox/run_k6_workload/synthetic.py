"""Small, deterministic OTLP trace for short end-to-end replay checks."""

import base64


def prepare(span_count: int = 30, interval_seconds: int = 2) -> list[list[dict]]:
    """Return one trace whose spans are emitted at a fixed cadence."""
    from opentelemetry.proto.common.v1.common_pb2 import AnyValue, KeyValue
    from opentelemetry.proto.resource.v1.resource_pb2 import Resource
    from opentelemetry.proto.trace.v1.trace_pb2 import Span

    if span_count < 1 or interval_seconds < 1:
        raise ValueError("Synthetic span count and interval must be positive")

    def encode(message):
        return base64.b64encode(message.SerializeToString()).decode("ascii")

    resource = encode(
        Resource(
            attributes=[
                KeyValue(key="service.name", value=AnyValue(string_value="forge-smoke-test"))
            ]
        )
    )
    root_index = span_count - 1
    spans = []
    for index in range(span_count):
        is_root = index == root_index
        if is_root:
            start, end = 0, span_count * interval_seconds * 1000
        else:
            end = (index + 1) * interval_seconds * 1000
            start = max(0, end - min(1000, interval_seconds * 500))
        static = Span(
            name=f"smoke.span.{index + 1:02d}",
            kind=1,
            attributes=[
                KeyValue(key="forge.synthetic", value=AnyValue(bool_value=True)),
                KeyValue(key="forge.span_index", value=AnyValue(int_value=index + 1)),
            ],
        )
        spans.append(
            {
                "parent": None if is_root else root_index,
                "start": start,
                "end": end,
                "events": [],
                "resource": resource,
                "span": encode(static),
            }
        )
    return [spans]
