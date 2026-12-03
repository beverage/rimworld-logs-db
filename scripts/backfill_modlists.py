"""Give every part uploaded before modlists files existed its modlists file.

Run it once, on the machine that builds the archive, between runs, and never
at the same time as `remove`: src/rimworld_logs_db/backfill.py says why.
Running it again skips the parts that already have one, so a backfill that
stopped is started the same way. It prints a line per part and counts only:
no key, no log id and no log text.

Run:  uv run python scripts/backfill_modlists.py [env file] [data folder]
"""

import os
import sqlite3
import sys
from pathlib import Path

from rimworld_logs_db import backfill, bucket, settings
from rimworld_logs_db.common import OutOfDate, UploadError


def main() -> int:
    if len(sys.argv) > 1:
        os.environ[settings.ENV_VARIABLE] = sys.argv[1]
    env = settings.load_env()
    data = Path(sys.argv[2]).expanduser() if len(sys.argv) > 2 else settings.DEFAULT_DATA
    # Read-only: the backfill writes nothing to the index, and a missing index is an error, not a new one.
    con = sqlite3.connect(f"file:{data / 'index.sqlite'}?mode=ro", uri=True)
    try:
        parts, logs, already = backfill.backfill(
            con, bucket.r2_client(env), bucket.arrow_filesystem(env), f"{env['R2_BUCKET']}/", env["R2_BUCKET"], data
        )
    except (OutOfDate, UploadError, backfill.Mismatch) as exc:
        print(f"stopped: {exc}", file=sys.stderr)
        print("RESULT backfill failed")
        return 1
    print(f"RESULT backfill ok parts={parts} logs={logs} already={already}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
