"""Shared identity for all DCH lifecycle phases."""

import hashlib
import os


def namespace():
    job = os.getenv("FJOB_NAME") or os.getenv("DCH_RUN_ID")
    if not job:
        raise ValueError("FJOB_NAME or DCH_RUN_ID is required for cleanup ownership")
    return "dch-" + hashlib.sha256(job.encode()).hexdigest()[:20]
