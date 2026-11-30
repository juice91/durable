"""`python -m eap_run_store.reseal_accounts`: after a platform key rotation, re-encrypt the connected accounts' sealed
values under the current key (docs/configuration.md, "Key rotation"). Reads EAP_DATABASE_URL, EAP_SECRETS_KEY and
EAP_SECRETS_OLD_KEYS. Idempotent. Prints counts only; exit 1 when a value could not be opened, 2 for a missing
setting."""

from __future__ import annotations

import os
import sys

from sqlalchemy import create_engine

from eap_secrets import SecretsError, load_keyring

from eap_run_store.connected_accounts import reseal


def main() -> int:
    url = os.environ.get("EAP_DATABASE_URL", "").strip()
    if not url:
        print("EAP_DATABASE_URL is not set", file=sys.stderr)
        return 2
    try:
        ring = load_keyring()
    except SecretsError as exc:  # carries no key material
        print(str(exc), file=sys.stderr)
        return 2
    engine = create_engine(url)
    try:
        report = reseal(engine, ring)
    finally:
        engine.dispose()
    print(f"connected accounts: {report.resealed} values re-encrypted, {report.failed} not opened by any key")
    return 1 if report.failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
