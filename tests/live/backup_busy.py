"""Keep saving pairs of rows and uploading files until the file argv[1] exists, while a backup is made."""

import asyncio
import sys
from pathlib import Path

import arc
from arc.testing import run_checks


async def main(check):
    stop = Path(sys.argv[1])
    count = 0

    async def pair():
        await arc.relay.save("trialorder", {"number": f"pair{count}"})
        await arc.relay.save("trialnote", {"title": f"pair{count}"})

    while not stop.exists():
        await arc.relay.run_in_transaction(pair)
        await arc.filer.upload(b"%d" % count, filename=f"{count}.txt", content_type="text/plain", private=True)
        count += 1
        await asyncio.sleep(0)
    check("saved something", count > 0)


run_checks(main)
