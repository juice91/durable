"""Ask models whether they take images: `python -m eap_api.probe_models` (eap_api.services.model_probes).

Without options, every offered model whose probe is due (never probed, or older than EAP_MODEL_PROBE_MAX_AGE_DAYS).
`--force` probes them all again; `--model provider:name` (repeatable) probes exactly those, now. Run it where the API
runs: it needs EAP_DATABASE_URL, EAP_ALLOWED_MODELS and the providers' settings. One line a model: its id, `ok`,
`wrong`, `refused` or `error`, and the error's short code.

Exit status: 0; 1 when a probe ended in an error, a named model was not probed or the platform is quiesced after a
restore; 2 for a model that cannot be probed.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence

from eap_api.database import get_engine
from eap_api.services.model_probes import DEFAULT_MAX_AGE_DAYS, ModelProbeService
from eap_api.services.restore_quiesce import RestoreGate
from eap_run_store import ModelProbeStore, RestoreQuiesceStore
from eap_schemas import settings as platform_settings


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m eap_api.probe_models", description=__doc__.splitlines()[0])
    parser.add_argument("--model", action="append", metavar="PROVIDER:NAME", help="probe this model now (repeatable)")
    parser.add_argument("--force", action="store_true", help="probe models whatever the age of their last probe")
    args = parser.parse_args(argv)

    max_age = platform_settings.get("EAP_MODEL_PROBE_MAX_AGE_DAYS")  # `off` stops only the API's own runs
    engine = get_engine()
    try:
        if RestoreGate(RestoreQuiesceStore(engine)).quiesced():
            print("the platform is quiesced after a restore: nothing is probed", file=sys.stderr)
            return 1
        service = ModelProbeService(
            ModelProbeStore(engine), max_age_days=DEFAULT_MAX_AGE_DAYS if max_age == "off" else max_age)
        try:
            reports = asyncio.run(service.run(args.model, force=args.force))
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 2
    finally:
        engine.dispose()
    for report in sorted(reports, key=lambda r: r.model_id):
        print(" ".join(filter(None, (report.model_id, report.outcome, report.error_code))))
    print(f"{len(reports)} model{'' if len(reports) == 1 else 's'} probed")
    missing = sorted(set(args.model or ()) - {r.model_id for r in reports})
    for model_id in missing:
        print(f"{model_id} not probed: its provider is not configured here, or another process is probing it",
              file=sys.stderr)
    return 1 if missing or any(r.outcome == "error" for r in reports) else 0


if __name__ == "__main__":
    raise SystemExit(main())
