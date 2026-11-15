"""Capture a stopped vault/repository set or restore it into a new directory."""
import argparse
import json

from core.backup import BackupClient, BackupConfig, BackupRestoreClient
from core.execution_ownership import ExecutionSupervisor
from core.execution_stop import ExecutionStopClient


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    operations = parser.add_subparsers(dest="operation", required=True)
    capture = operations.add_parser("capture")
    capture.add_argument("database")
    capture.add_argument("destination")
    capture.add_argument("--application-revision", required=True)
    restore = operations.add_parser("restore")
    restore.add_argument("backup")
    restore.add_argument("destination")
    for command in (capture, restore):
        command.add_argument("--actor", required=True)
        command.add_argument("--reason", required=True)
    args = parser.parse_args(argv)
    if args.operation == "capture":
        config = BackupConfig(args.application_revision)
        supervisor = ExecutionSupervisor(args.database)
        result = BackupClient(args.database, ExecutionStopClient(supervisor), config).capture(
            args.destination, actor=args.actor, reason=args.reason)
    else:
        result = BackupRestoreClient(BackupConfig()).restore(args.backup, args.destination,
                                                            actor=args.actor, reason=args.reason)
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
