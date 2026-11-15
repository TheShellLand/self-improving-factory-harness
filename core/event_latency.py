"""Read-only integer clock correlation and explicitly bounded event latency."""
import math


class EventLatencyAnalyzer:
    @staticmethod
    def percentile(values, probability):
        if (not values or not 0 <= probability <= 1 or any(type(value) not in (int, float)
                or not math.isfinite(value) for value in values)):
            raise ValueError("Finite nonempty samples and a probability are required")
        ordered = sorted(values)
        position = (len(ordered) - 1) * probability
        lower = int(position)
        upper = min(lower + 1, len(ordered) - 1)
        return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)

    @classmethod
    def distribution(cls, values):
        if not values:
            return None
        return {"minimum": min(values), "median": cls.percentile(values, 0.5),
                "p95": cls.percentile(values, 0.95), "p99": cls.percentile(values, 0.99), "maximum": max(values)}

    @staticmethod
    def clock_bounds(stages):
        if set(stages) != {"before", "after"}:
            raise ValueError("Clock calibration is required before and after the operation")
        intervals = []
        previous_source = previous_host = None
        for stage in ("before", "after"):
            samples = stages[stage]
            if not isinstance(samples, list) or not samples:
                raise ValueError("Clock calibration samples are missing")
            for sample in samples:
                if (not isinstance(sample, dict) or set(sample) != {"before_ns", "source_ns", "after_ns"}
                        or any(type(value) is not int or value <= 0 for value in sample.values())):
                    raise ValueError("Malformed clock calibration")
                before, source, after = (sample[key] for key in ("before_ns", "source_ns", "after_ns"))
                if (before > after or previous_source is not None and source <= previous_source
                        or previous_host is not None and before < previous_host):
                    raise ValueError("Clock calibration ordering is invalid")
                previous_source, previous_host = source, after
                intervals.append((before - source, after - source))
        lower, upper = max(value[0] for value in intervals), min(value[1] for value in intervals)
        if lower > upper:
            raise ValueError("Clock correlation drift exceeds the retained uncertainty")
        return lower, upper

    def analyze(self, events, stages):
        lower_offset, upper_offset = self.clock_bounds(stages)
        midpoint = (lower_offset + upper_offset) / 2
        rows, identities, groups = [], set(), {}
        previous_source = previous_host = previous_sequence = None
        process_id = None
        counts = {"total": 0, "valid": 0, "missing": 0, "negative": 0, "ambiguous": 0}
        for event in events:
            counts["total"] += 1
            timing = event.get("_sifh_transport")
            event_type = event.get("type", "unknown")
            group = groups.setdefault(event_type, {"total": 0, "valid": 0, "point_ms": []})
            group["total"] += 1
            if timing is None:
                counts["missing"] += 1
                rows.append({"type": event_type, "decision": "missing"})
                continue
            if (not isinstance(timing, dict) or type(timing.get("version")) is not int or timing["version"] != 1
                    or not isinstance(timing.get("run_id"), str) or not timing["run_id"]
                    or type(timing.get("sequence")) is not int or timing["sequence"] <= 0
                    or not isinstance(timing.get("source_ns"), str) or not timing["source_ns"].isdigit()
                    or type(timing.get("received_ns")) is not int or timing["received_ns"] <= 0):
                raise ValueError("Malformed event timing")
            source, host, sequence = int(timing["source_ns"]), timing["received_ns"], timing["sequence"]
            if source <= 0 or not stages["before"][0]["source_ns"] <= source <= stages["after"][-1]["source_ns"]:
                raise ValueError("Event source timestamp is outside its calibration window")
            identifier = (timing["run_id"], sequence)
            if (identifier in identities or process_id not in (None, identifier[0])
                    or previous_sequence is not None and sequence <= previous_sequence
                    or previous_source is not None and source < previous_source
                    or previous_host is not None and host < previous_host):
                raise ValueError("Duplicate or unordered event timing")
            identities.add(identifier)
            process_id, previous_sequence, previous_source, previous_host = identifier[0], sequence, source, host
            low, high = host - source - upper_offset, host - source - lower_offset
            decision = "negative" if high < 0 else "ambiguous" if low < 0 else "valid"
            counts[decision] += 1
            point = (host - source - midpoint) / 1_000_000
            row = {"type": event_type, "run_id": identifier[0], "sequence": sequence,
                   "decision": decision, "point_ms": point, "lower_ms": low / 1_000_000, "upper_ms": high / 1_000_000}
            rows.append(row)
            if decision == "valid":
                group["valid"] += 1
                group["point_ms"].append(point)
        valid = [row for row in rows if row["decision"] == "valid"]
        return {"metric": "pi process RPC emission interceptor to complete host JSONL record availability",
                "units": "milliseconds", "percentile_convention": "R7 linear interpolation at (n-1)*p",
                "clock_assumption": "Constant monotonic clock offset within intersecting before/after calibration bounds",
                "instrumentation_overhead": "Source JSON parse/encode and added wire metadata are included",
                "clock_offset_ns": {"lower": lower_offset, "upper": upper_offset,
                                    "uncertainty": (upper_offset - lower_offset) / 2},
                "counts": counts,
                "valid_point_ms": self.distribution([row["point_ms"] for row in valid]),
                "valid_lower_ms": self.distribution([row["lower_ms"] for row in valid]),
                "valid_upper_ms": self.distribution([row["upper_ms"] for row in valid]),
                "groups": {key: {"total": group["total"], "valid": group["valid"],
                                  "valid_point_ms": self.distribution(group["point_ms"])} for key, group in groups.items()},
                "samples": rows}
