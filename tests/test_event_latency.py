import asyncio
import copy
import hashlib
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from core.docker_rpc import DockerRpcClient, DockerRpcConfig
from core.event_latency import EventLatencyAnalyzer
from core.pi_client import PiAgentError
from scripts.analyze_event_latency import analyze


class TestEventLatency(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.stages = {"before": [{"before_ns": 1000, "source_ns": 100, "after_ns": 1020}],
                       "after": [{"before_ns": 2000, "source_ns": 1100, "after_ns": 2020}]}
        self.analyzer = EventLatencyAnalyzer()

    def event(self, sequence=1, source=500, host=1450):
        return {"type": "message_update", "_sifh_transport": {"version": 1, "run_id": "process",
                "sequence": sequence, "source_ns": str(source), "received_ns": host}}

    def test_empty_singleton_and_percentile_convention(self):
        empty = self.analyzer.analyze([], self.stages)
        self.assertEqual(empty["counts"]["total"], 0)
        self.assertIsNone(empty["valid_point_ms"])
        single = self.analyzer.analyze([self.event()], self.stages)
        self.assertEqual(single["counts"]["valid"], 1)
        self.assertAlmostEqual(single["valid_lower_ms"]["minimum"], 0.00003)
        self.assertAlmostEqual(single["valid_upper_ms"]["maximum"], 0.00005)
        self.assertEqual(self.analyzer.percentile([1, 2, 3], 0.95), 2.9)
        self.assertEqual(self.analyzer.percentile([2], 0.99), 2)

    def test_negative_ambiguous_and_missing_samples_are_counted_without_clipping(self):
        events = [self.event(), self.event(2, 600, 1510), self.event(3, 700, 1590), {"type": "agent_end"}]
        report = self.analyzer.analyze(events, self.stages)
        self.assertEqual(report["counts"], {"total": 4, "valid": 1, "ambiguous": 1, "negative": 1, "missing": 1})
        self.assertLess(report["samples"][2]["point_ms"], 0)

    def test_duplicate_unordered_nonfinite_and_mixed_process_samples_are_rejected(self):
        bad_samples = [[self.event(), self.event()], [self.event(2), self.event(1, 600, 1500)],
                       [self.event(), self.event(2, 400, 1500)], [self.event(), self.event(2, 600, 1400)]]
        mixed = self.event(2, 600, 1500)
        mixed["_sifh_transport"]["run_id"] = "different"
        bad_samples.append([self.event(), mixed])
        nonfinite = self.event()
        nonfinite["_sifh_transport"]["received_ns"] = float("nan")
        bad_samples.append([nonfinite])
        for events in bad_samples:
            with self.assertRaises(ValueError):
                self.analyzer.analyze(events, self.stages)
        with self.assertRaises(ValueError):
            self.analyzer.percentile([float("inf")], 0.5)

    def test_clock_drift_missing_calibration_and_ordering_are_rejected(self):
        for stages in ({}, {"before": self.stages["before"]},
                       {**self.stages, "after": [{"before_ns": 3000, "source_ns": 1100, "after_ns": 3020}]},
                       {**self.stages, "before": [{"before_ns": 1020, "source_ns": 100, "after_ns": 1000}]}):
            with self.assertRaises(ValueError):
                self.analyzer.analyze([self.event()], stages)

    def test_readonly_analysis_is_reproducible_and_preserves_vault(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            vault = root / "vault.db"
            vault.write_bytes(b"untouched-vault-sentinel")
            data = {"sessions": [{"session_id": "session", "status": "COMPLETED"}],
                "duration_seconds": 1, "signals": [
                    {"source_agent": "docker-rpc", "payload": {"session_id": "session", "phase": "CLOCK_CALIBRATION",
                        "stage": stage, "samples": samples}} for stage, samples in self.stages.items()] + [
                    {"source_agent": "pi", "payload": {"session_id": "session", "event": self.event()}}]}
            path = root / "evidence.json"
            path.write_text(json.dumps(data))
            before = (path.read_bytes(), vault.read_bytes())
            first, second = analyze(path), analyze(path)
            self.assertEqual(first, second)
            self.assertEqual(first["evidence_sha256"], hashlib.sha256(before[0]).hexdigest())
            self.assertEqual((path.read_bytes(), vault.read_bytes()), before)

    def test_real_node_preload_stamps_source_emission_and_preserves_record_order(self):
        module = Path("scripts/pi_source_timing.mjs").resolve()
        command = "for (const type of ['one', 'two']) process.stdout.write(JSON.stringify({type, text:'λ'})+'\\n');"
        result = subprocess.run(["node", "--import", str(module), "-e", command], capture_output=True, timeout=5, check=True)
        records = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual([row["type"] for row in records], ["one", "two"])
        self.assertEqual([row["_sifh_source"]["sequence"] for row in records], [1, 2])
        self.assertEqual(records[0]["_sifh_source"]["run_id"], records[1]["_sifh_source"]["run_id"])
        self.assertTrue(all(int(row["_sifh_source"]["source_ns"]) > 0 for row in records))

    async def test_instrumented_transport_rejects_missing_or_reordered_source_metadata(self):
        client = DockerRpcClient(None, "session", DockerRpcConfig(measure_latency=True))
        process = Mock(stdout=asyncio.StreamReader())
        first = self.event()["_sifh_transport"]
        del first["received_ns"]
        process.stdout.feed_data(json.dumps({"type": "event", "_sifh_source": first}).encode() + b"\n")
        record = await client._read(process)
        self.assertNotIn("_sifh_source", record)
        self.assertGreater(record["_sifh_transport"]["received_ns"], 0)
        process.stdout.feed_data(json.dumps({"type": "event", "_sifh_source": first}).encode() + b"\n")
        with self.assertRaises(PiAgentError):
            await client._read(process)
