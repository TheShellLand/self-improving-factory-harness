"""Analyze retained live-container timing without opening or changing its vault."""
import argparse
import hashlib
import json
from pathlib import Path

from core.event_latency import EventLatencyAnalyzer


def analyze(path):
    path = Path(path)
    if path.stat().st_size > 64 * 1024 * 1024:
        raise ValueError("Timing evidence exceeds the analysis budget")
    raw = path.read_bytes()
    evidence = json.loads(raw)
    events, stages, operation = [], {}, None
    session_ids = {row["session_id"] for row in evidence["sessions"]}
    if len(session_ids) != 1:
        raise ValueError("Analyze each run separately")
    for signal in evidence["signals"]:
        payload = json.loads(signal["payload"]) if isinstance(signal["payload"], str) else signal["payload"]
        if signal["source_agent"] == "docker-rpc" and payload.get("phase") == "CLOCK_CALIBRATION":
            if payload["stage"] in stages or payload["session_id"] not in session_ids:
                raise ValueError("Duplicate or mixed-session calibration")
            stages[payload["stage"]] = payload["samples"]
        if signal["source_agent"] == "pi":
            if payload["session_id"] not in session_ids:
                raise ValueError("Mixed-session event timing")
            events.append(payload["event"])
        if signal["source_agent"] == "docker-rpc" and payload.get("phase") == "OPERATION_TIMING":
            if operation is not None or payload["session_id"] not in session_ids:
                raise ValueError("Duplicate or mixed-session operation timing")
            operation = payload
    report = EventLatencyAnalyzer().analyze(events, stages)
    report.update(evidence_sha256=hashlib.sha256(raw).hexdigest(),
                  session_id=next(iter(session_ids)), operation_duration_seconds=evidence["duration_seconds"],
                  outcome=evidence["sessions"][0]["status"], provider=evidence.get("provider_definition"))
    if operation is not None:
        dispatch, first, finish = (operation[key] for key in ("dispatch_ns", "first_event_received_ns", "finished_ns"))
        if (any(type(value) is not int for value in (dispatch, first, finish)) or not 0 < dispatch <= first <= finish):
            raise ValueError("Invalid host operation timing")
        report["rpc_operation_duration_ms"] = (finish - dispatch) / 1_000_000
        report["time_to_first_event_ms"] = (first - dispatch) / 1_000_000
    receipt_times = [event["_sifh_transport"]["received_ns"] for event in events if "_sifh_transport" in event]
    report["inter_event_ms"] = EventLatencyAnalyzer.distribution([
        (current - previous) / 1_000_000 for previous, current in zip(receipt_times, receipt_times[1:])])
    if path.read_bytes() != raw:
        raise ValueError("Timing evidence changed during read-only analysis")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evidence")
    print(json.dumps(analyze(parser.parse_args().evidence), indent=2, allow_nan=False))
