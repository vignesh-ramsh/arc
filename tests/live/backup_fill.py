"""Put something of every kind into a project that is about to be backed up. What to look for later goes to argv[1]."""

import hashlib
import json
import secrets
import sys
from pathlib import Path

import arc
from arc.testing import run_checks


async def main(check):
    password = "Corr3ct-horse-" + secrets.token_hex(6)
    user = {"username": "ann", "email": "ann@example.com", "status": "Active"}
    await arc.relay.save("_users", {**user, "password_hash": await arc.authn.hash_password(password)})

    for i in range(50):
        await arc.relay.save("trialorder", {"number": f"order{i}", "customer": "Zoë 'quoted' \\ 雪\nsecond line"})
    deleted = await arc.relay.save("trialorder", {"number": "deleted", "customer": "in the trash"})
    await arc.relay.delete("trialorder", deleted["id"])
    await arc.relay.save("trialnote", {"title": "encrypted", "notes": arc.encrypt("only the master key opens this")})

    content = secrets.token_hex(750_000).encode()  # more than one 1 MiB frame of an archive
    file = await arc.filer.upload(content, filename="long.txt", content_type="text/plain", private=True)
    facts = {"password": password, "file": file["file_id"], "sha256": hashlib.sha256(content).hexdigest()}
    Path(sys.argv[1]).write_text(json.dumps(facts))
    check("filled", True)


run_checks(main)
