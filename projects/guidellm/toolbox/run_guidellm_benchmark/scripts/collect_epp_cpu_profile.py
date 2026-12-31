"""Collect one in-cluster EPP CPU profile during a GuideLLM run."""

import gzip
import http.client
import json
import shutil
import ssl
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit


def wait_for_active(log_path: Path, stop: Path) -> int:
    while not stop.exists():
        if log_path.exists():
            break
        time.sleep(0.5)
    if stop.exists():
        raise RuntimeError("GuideLLM finished before reporting active measurement")

    with log_path.open(encoding="utf-8") as log:
        while not stop.exists():
            offset = log.tell()
            line = log.readline()
            if not line.endswith("\n"):
                log.seek(offset)
                time.sleep(0.5)
                continue
            progress = json.loads(line)["record"]["extra"]
            if progress.get("progress_status") == "active":
                return int(progress["benchmark_index"])
    raise RuntimeError("GuideLLM finished before reporting active measurement")


def capture_profile(url: str, seconds: int, path: Path, stop: Path) -> dict:
    target = urlsplit(url)
    if target.scheme != "https" or not target.hostname or not target.hostname.endswith(".svc"):
        raise ValueError("The EPP profiling endpoint must be an HTTPS cluster Service")
    credentials = Path("/var/run/epp-profiler")
    tls = ssl.create_default_context(cafile=str(credentials / "ca.crt"))
    token = (credentials / "token").read_text().strip()
    connection = http.client.HTTPSConnection(
        target.hostname, target.port, timeout=seconds + 10, context=tls
    )
    pending = path.with_suffix(".partial")
    started = datetime.now(UTC)
    try:
        connection.request(
            "GET", f"{target.path}?seconds={seconds}", headers={"Authorization": f"Bearer {token}"}
        )
        with connection.getresponse() as response, pending.open("wb") as output:
            if response.status != 200:
                raise RuntimeError(f"EPP pprof returned HTTP {response.status}")
            shutil.copyfileobj(response, output)
        finished = datetime.now(UTC)
        if stop.exists():
            raise RuntimeError("GuideLLM finished before the EPP capture completed")
        with gzip.open(pending, "rb") as profile:
            if not profile.read(1):
                raise RuntimeError("EPP returned an empty CPU profile")
        pending.replace(path)
        return {"started_at": started.isoformat(), "finished_at": finished.isoformat()}
    finally:
        connection.close()
        pending.unlink(missing_ok=True)


def main(url: str, seconds: int) -> None:
    results = Path("/results")
    output = results / "epp-profile"
    output.mkdir(exist_ok=True)
    stop = results / "stop-epp-profile"
    status = {"endpoint": url, "duration_seconds": seconds}
    try:
        benchmark_index = wait_for_active(results / "guidellm-progress.jsonl", stop)
        status["benchmark_index"] = benchmark_index
        profile = output / f"epp-cpu-{benchmark_index}.pprof"
        status.update(capture_profile(url, seconds, profile, stop))
        status["profile_file"] = profile.name
    except (OSError, ValueError, RuntimeError, http.client.HTTPException) as error:
        status["error"] = str(error)
        print(f"EPP CPU profiling failed: {error}", flush=True)
    finally:
        pending = output / "capture.tmp"
        pending.write_text(json.dumps(status, indent=2) + "\n", encoding="utf-8")
        pending.replace(output / "capture.json")

    while not (results / "done").exists():
        time.sleep(1)


if __name__ == "__main__":
    main(sys.argv[1], int(sys.argv[2]))
