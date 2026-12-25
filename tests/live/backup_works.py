"""Is a restored project one that works? argv[1] is what backup_fill.py wrote down."""

import hashlib
import json
import sys
from pathlib import Path

import arc
from arc.testing import http_client, run_checks


async def main(check):
    facts = json.loads(Path(sys.argv[1]).read_text())

    async with http_client() as client:
        response = await client.post("/login", json={"email": "ann@example.com", "password": facts["password"]})
        check("the user signs in with the same password", response.status_code == 200, response.text)
        response = await client.get(await arc.filer.sign_url(facts["file"], one_time=False))
        got = response.status_code, hashlib.sha256(response.content).hexdigest()
        check("the uploaded file downloads, byte for byte", got == (200, facts["sha256"]), (got, response.text[:200]))

    note = await arc.relay.get("trialnote", {"title": "encrypted"}, ["notes"])
    check("a value encrypted in the database opens", arc.decrypt(note["notes"]) == "only the master key opens this")

    try:
        got = await arc.relay.save("trialorder", {"number": "order1"})
    except Exception as exc:
        got = str(exc)
    check("a number that exists is still refused", "must be unique" in str(got), got)
    row = await arc.relay.save("trialorder", {"number": "new", "customer": "after the restore"})
    await arc.relay.delete("trialorder", row["id"])
    trash = {
        row["snapshot"]["number"]: row["id"]
        for row in await arc.relay.sql("SELECT id, snapshot FROM _trash WHERE \"table\" = 'trialorder' AND restored_at IS NULL")
    }
    check("a row deleted now goes to the trash", "new" in trash, trash)
    await arc.relay.call("admin.restore_trash_row", trash_id=str(trash["deleted"]))
    row = await arc.relay.get("trialorder", {"number": "deleted"}, ["customer"])
    check("a row deleted before the backup comes back from the trash", row and row["customer"] == "in the trash", row)


run_checks(main)
