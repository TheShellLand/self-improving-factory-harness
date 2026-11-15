"""Verify that a completed nonimproving live comparison cannot change baseline."""
import argparse
import json
from pathlib import Path

from core.evaluation_evidence import EvaluationEvidenceClient
from core.strategy_activation import StrategySnapshotClient


class StrategyRefusalCheck:
    def __init__(self, directory):
        self.root = Path(directory)

    def run(self):
        report = EvaluationEvidenceClient().verify(self.root / "comparison")
        if report["decision"] not in ("REGRESSION", "NO_CHANGE"):
            raise ValueError("This check requires a verified nonimproving comparison")
        snapshots = StrategySnapshotClient(self.root / "analysis.db")
        before = snapshots.active()
        try:
            snapshots.activate("verified-live-nonimprovement-refusal", before["version"], self.root / "comparison")
        except ValueError as error:
            refusal = str(error)
        else:
            raise RuntimeError("A nonimproving strategy was activated")
        after = snapshots.active()
        if before != after:
            raise RuntimeError("The accepted baseline changed after refusal")
        result = {"report": report, "before": before, "refusal": refusal, "after": after}
        (self.root / "verified-activation-refusal.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
        return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory")
    print(json.dumps(StrategyRefusalCheck(parser.parse_args().directory).run()))
