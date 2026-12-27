"""Compile the selected Exgentic v2 sessions outside the public artifact tree."""

import base64
import csv
import hashlib
import json
import shutil
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.request import urlopen

REVISION = "57f41f452d50ccd31e0827dca702dde50bce2b92"
SELECTION = Path(__file__).with_name("swebench_10min_no_failures.csv")
SHARDS = {
    "0005": "8c17536722567eec0d4e1ccce312cf745d4c7a3d8b871d4a5327043d98787669",
    "0006": "dbb30687d869358335dd8ff055a9d3f8c889ddad47445abb583100518639c9cc",
    "0007": "283450291c2b7b2220f2d0bcfcd8cae6f3dd74a5c28b98e8cdd3493290abecb7",
}

USAGE_COST_ATTRIBUTES = frozenset(
    {
        "exgentic.agent.agent_cost",
        "exgentic.agent_cost_delta",
        "exgentic.cost",
        "exgentic.session.cost",
        "mlflow.chat.tokenUsage",
        "mlflow.llm.cost",
    }
)


def shard(cache, name, checksum):
    path = cache / f"{name}.parquet"
    if path.exists():
        with path.open("rb") as src:
            if hashlib.file_digest(src, "sha256").hexdigest() != checksum:
                raise ValueError(f"Invalid Exgentic shard checksum: {path}")
        return path
    url = f"https://huggingface.co/datasets/Exgentic/traces-v2/resolve/{REVISION}/data/train/{path.name}"
    with NamedTemporaryFile(dir=cache, delete=False) as tmp:
        try:
            with urlopen(url, timeout=180) as response:
                shutil.copyfileobj(response, tmp)
            tmp.seek(0)
            if hashlib.file_digest(tmp, "sha256").hexdigest() != checksum:
                raise ValueError(f"Downloaded shard failed checksum: {name}")
            Path(tmp.name).replace(path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)
    return path


def encode_session(row, expected, *, omit_usage_cost=False):
    from opentelemetry.proto.common.v1.common_pb2 import AnyValue, ArrayValue, KeyValue
    from opentelemetry.proto.resource.v1.resource_pb2 import Resource
    from opentelemetry.proto.trace.v1.trace_pb2 import Span, Status

    def value(v):
        if isinstance(v, list):
            return AnyValue(array_value=ArrayValue(values=[value(item) for item in v]))
        field = {str: "string_value", bool: "bool_value", int: "int_value", float: "double_value"}[
            type(v)
        ]
        return AnyValue(**{field: v})

    def attributes(mapping):
        return [
            KeyValue(key=k, value=value(v))
            for k, v in mapping.items()
            if v is not None
            and not (
                omit_usage_cost and (k.startswith("gen_ai.usage.") or k in USAGE_COST_ATTRIBUTES)
            )
        ]

    def encoded(message):
        return base64.b64encode(message.SerializeToString()).decode("ascii")

    spans = sorted(
        row["spans"], key=lambda s: (datetime.fromisoformat(s["end_time"]), not s["parent_span_id"])
    )
    start = min(datetime.fromisoformat(s["start_time"]) for s in spans)

    def offset(timestamp):
        return round((datetime.fromisoformat(timestamp) - start).total_seconds() * 1000, 3)

    indices = {s["span_id"]: i for i, s in enumerate(spans)}
    if (
        row["benchmark"] != "swebench"
        or row["harness"] != expected["harness"]
        or len(spans) != int(expected["spans"])
        or len(indices) != len(spans)
        or sum(not s["parent_span_id"] for s in spans) != 1
        or abs(offset(spans[-1]["end_time"]) / 1000 - float(expected["duration_s"])) > 0.06
    ):
        raise ValueError(f"Session differs from the CSV: {row['session_id']}")
    output = []
    for s in spans:
        status = s["status"]
        static = Span(
            name=s["name"],
            kind=Span.SpanKind.Value(s["kind"]),
            status=Status(code=status["code"], message=status["message"] or ""),
            attributes=attributes(s["attributes"]),
        )
        events = []
        for event in json.loads(s["events"] or "[]"):
            payload = Span.Event(name=event["name"], attributes=attributes(event["attributes"]))
            events.append([offset(event["timestamp"]), encoded(payload)])
        output.append(
            dict(
                parent=indices[s["parent_span_id"]] if s["parent_span_id"] else None,
                start=offset(s["start_time"]),
                end=offset(s["end_time"]),
                events=events,
                resource=encoded(Resource(attributes=attributes(s["resource_attributes"]))),
                span=encoded(static),
            )
        )
    return output


def prepare(cache, *, omit_usage_cost=False):
    import pyarrow.parquet as pq

    cache = Path(cache).expanduser() / REVISION
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    with SELECTION.open() as f:
        selected = {r["session"]: r for r in csv.DictReader(f)}
    sessions = {}
    for name, checksum in SHARDS.items():
        data = pq.ParquetFile(shard(cache, name, checksum))
        for group in range(data.num_row_groups):
            ids = data.read_row_group(group, columns=["session_id"]).column(0).to_pylist()
            if not selected.keys() & set(ids):
                continue
            rows = data.read_row_group(
                group, columns=["session_id", "harness", "benchmark", "spans"]
            )
            for i, key in enumerate(ids):
                if key in selected:
                    if key in sessions:
                        raise ValueError(f"Duplicate session {key}")
                    sessions[key] = encode_session(
                        rows.slice(i, 1).to_pylist()[0],
                        selected[key],
                        omit_usage_cost=omit_usage_cost,
                    )
    if missing := selected.keys() - sessions.keys():
        raise ValueError(f"Missing Exgentic sessions: {sorted(missing)}")
    return [sessions[key] for key in selected]
