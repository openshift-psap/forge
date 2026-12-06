"""Compare declared benchmark manifests with Kubernetes-defaulted live resources."""

import re
from decimal import Decimal


def storage_bytes(value):
    """Compare canonical Kubernetes storage quantities, including pre-created larger claims."""
    value = str(value)
    match = re.fullmatch(r"([0-9]+(?:[.][0-9]+)?)([KMGTPE]i|[kMGTPE])", value)
    if match:
        number, unit = match.groups()
        power = "KMGTPE".index(unit[0].upper()) + 1
        return Decimal(number) * (1024 if unit.endswith("i") else 1000) ** power
    number = Decimal(value)
    if not number.is_finite():
        raise ValueError("Storage size must be finite")
    return number


def matches_declared_fields(expected, actual):
    # API defaulting adds fields. Compare the declared manifest including list order.
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(
            k in actual and matches_declared_fields(v, actual[k]) for k, v in expected.items()
        )
    if isinstance(expected, list):
        return (
            isinstance(actual, list)
            and len(expected) == len(actual)
            and all(matches_declared_fields(a, b) for a, b in zip(expected, actual, strict=True))
        )
    return expected == actual


def check_existing_claim(wanted, actual):
    name = wanted["metadata"]["name"]
    desired, live = wanted["spec"], actual["spec"]
    if (
        (
            desired["storageClassName"] is not None
            and live.get("storageClassName") != desired["storageClassName"]
        )
        or live.get("volumeMode", "Filesystem") != "Filesystem"
        or set(live["accessModes"]) != {"ReadWriteOnce"}
        or storage_bytes(live["resources"]["requests"]["storage"])
        < storage_bytes(desired["resources"]["requests"]["storage"])
        or actual.get("status", {}).get("phase") == "Lost"
    ):
        raise ValueError(f"Existing PVC/{name} differs from the configured storage requirements")
