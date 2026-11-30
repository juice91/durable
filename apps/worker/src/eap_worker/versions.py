"""The application versions of the DBOS system database, for the operator and deploy/scripts.

    python -m eap_worker.versions list              the registered versions, newest first, and their unfinished workflows
    python -m eap_worker.versions promote VERSION   make VERSION the latest: new scheduled workflows go to it

A worker of the current version promotes itself when it starts (eap_worker.app). `promote` is for a deploy that fails
back to the previous version while its workers keep running. Reads EAP_DBOS_URL and EAP_DBOS_SYSTEM_SCHEMA.
"""

from __future__ import annotations

import argparse
import os
import sys

from dbos import DBOSClient

UNFINISHED = ["PENDING", "ENQUEUED", "DELAYED"]
_DEFAULT_DBOS_DB = "postgresql://eap_dbos:eap_dbos_password@localhost:54329/eap_dbos"


def client_from_env() -> DBOSClient:
    return DBOSClient(
        system_database_url=os.environ.get("EAP_DBOS_URL", os.environ.get("DBOS_SYSTEM_DATABASE_URL", _DEFAULT_DBOS_DB)),
        dbos_system_schema=os.environ.get("EAP_DBOS_SYSTEM_SCHEMA", "dbos"),
    )


def unfinished(client: DBOSClient, version: str) -> int:
    """How many workflows of `version` still have to run (waiting ones included)."""
    return len(client.list_workflows(app_version=version, status=UNFINISHED, load_input=False, load_output=False))


def promote(client: DBOSClient, version: str) -> None:
    if version not in {v["version_name"] for v in client.list_application_versions()}:
        raise LookupError(f"no application version {version} is registered")
    client.set_latest_application_version(version)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m eap_worker.versions")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="registered versions, newest first, with their unfinished workflows")
    commands.add_parser("promote", help="make a registered version the latest").add_argument("version")
    args = parser.parse_args(argv)
    client = client_from_env()
    try:
        if args.command == "list":
            for found in client.list_application_versions():
                name = found["version_name"]
                print(f"{name} unfinished={unfinished(client, name)}")
        else:
            promote(client, args.version)
            print(f"{args.version} is now the latest application version")
        return 0
    except LookupError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        client.destroy()


if __name__ == "__main__":
    sys.exit(main())
