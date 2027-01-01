"""arc.backup: the archive format, its encryption, and what a restore reads back.

The point of each class:
  * TestCreate           what a backup folder holds, how it is protected, and that a failure leaves nothing
  * TestEncryption       a wrong key, a flipped bit, a cut-off or extended file, frames moved around
  * TestScan             what the authentication pass refuses (hostile names, wrong kind, old formats)
  * TestExtract          files / database / settings come back as they went in
  * TestApplySettings    the settings merge: secrets and operator-only settings stay put unless asked for
"""

from __future__ import annotations

import io
import json
import os
import secrets as stdlib_secrets
import sqlite3
import stat
import tarfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
import tomlkit
import zstandard

from arc import backup, store
from arc.settings import SettingsManager

PASSPHRASE = "correct horse battery staple"
WHEN = datetime(2026, 12, 2, 9, 15, 0, tzinfo=UTC)
STAMP = "20261202T091500Z"


def make_project(root: Path, key: str | None = None, name: str = "shop") -> Path:
    """A project with a store, a master key and a few settings, as `arc init` + `arc settings set` leave one."""
    arc_dir = root / ".arc"
    arc_dir.mkdir(parents=True)
    doc = tomlkit.document()
    doc["project"] = tomlkit.table()
    doc["project"]["name"] = name
    (arc_dir / "arc.toml").write_text(tomlkit.dumps(doc))
    (arc_dir / "arc.mkey").write_text(key or stdlib_secrets.token_hex(32))
    (arc_dir / "plugins.lock").write_text('[plugins.pgdb]\nversion = "0.1.0"\n')
    manager = SettingsManager(arc_dir)
    manager.set("site_title", "Shop")
    manager.set("api_token", "token-value", secret=True)
    manager.set("pgdb_dsn", "postgresql://shop:pw@db.internal/shopdb", secret=True)
    manager.set("restart_command", "systemctl restart shop", operator=True)
    (root / "config").mkdir()
    (root / "config" / "common.toml").write_text("# common overrides\n")
    (root / "files").mkdir()
    (root / "files" / "a.txt").write_text("uploaded")
    (root / "files" / "sub").mkdir()
    (root / "files" / "sub" / "b.txt").write_text("nested")
    return root


def dumper(content: bytes = b"PGDMP-fake"):
    def dump(path: Path) -> None:
        path.write_bytes(content)

    return dump


def make_backup(project: Path, out: Path, **overrides):
    options = {
        "scopes": backup.SCOPES,
        "passphrase": PASSPHRASE,
        "project_name": "shop",
        "arc_version": "0.1.5",
        "dump_database": dumper(),
        "database_name": "shopdb",
        "file_roots": [backup.FileRoot("filer", project / "files", "files")],
        "when": WHEN,
        **overrides,
    }
    return backup.create(project, out, **options)


def mkey(project: Path) -> str:
    return (project / ".arc" / "arc.mkey").read_text().strip()


@pytest.fixture
def source(tmp_path: Path) -> Path:
    return make_project(tmp_path / "source")


@pytest.fixture
def folder(source: Path, tmp_path: Path) -> Path:
    return make_backup(source, tmp_path / "backups")[0]


def plain_archive(path: Path, members: dict[str, bytes], *, kind: str = "db", **meta) -> Path:
    """A hand-made, unencrypted archive: for the shapes a real writer never produces."""
    document = {"format": backup.FORMAT_VERSION, "kind": kind, "key_check": "0" * 32, **meta}
    raw = io.BytesIO()
    with zstandard.ZstdCompressor(write_checksum=True).stream_writer(raw, closefd=False) as compressed:
        with tarfile.open(fileobj=compressed, mode="w|") as tar:
            for name, data in {backup.META: json.dumps(document).encode(), **members}.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
    path.write_bytes(raw.getvalue())
    return path


class TestCreate:
    def test_a_timestamped_folder_holds_four_archives_the_key_and_a_manifest(self, folder):
        assert folder.name == STAMP
        assert sorted(p.name for p in folder.iterdir()) == [
            f"db-{STAMP}.tar.zst.enc",
            f"files-{STAMP}.tar.zst.enc",
            "key.enc",
            f"logs-{STAMP}.tar.zst.enc",
            "manifest.json",
            f"settings-{STAMP}.tar.zst.enc",
        ]

    def test_the_manifest_describes_it_without_secrets(self, folder, source):
        manifest = json.loads((folder / "manifest.json").read_text())
        assert manifest["format"] == backup.FORMAT_VERSION and manifest["encrypted"] is True
        assert manifest["key_check"] == backup.key_check(mkey(source))
        assert manifest["database"] == {"included": True, "name": "shopdb"}
        assert manifest["files"] == [{"label": "filer", "relative": "files", "files": 2, "bytes": 14}]
        assert set(manifest["archives"]) == {f"{kind}-{STAMP}.tar.zst.enc" for kind in backup.SCOPES}
        assert mkey(source) not in (folder / "manifest.json").read_text()

    def test_everything_is_private_to_the_owner(self, folder):
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700
        assert stat.S_IMODE(folder.parent.stat().st_mode) == 0o700
        for path in folder.iterdir():
            assert stat.S_IMODE(path.stat().st_mode) == 0o600, path.name

    def test_the_archives_are_encrypted_by_default(self, folder):
        for path in folder.glob("*.tar.zst.enc"):
            raw = path.read_bytes()
            assert raw.startswith(b"ARCBAK3\n")
            assert b"PGDMP-fake" not in raw and b"uploaded" not in raw and b"token-value" not in raw
            assert backup.inspect(path).encrypted

    def test_no_encrypt_writes_plain_zstd_and_still_writes_the_key(self, source, tmp_path):
        plain, manifest = make_backup(source, tmp_path / "plain", encrypt=False)
        names = sorted(p.name for p in plain.iterdir())
        assert names == [f"db-{STAMP}.tar.zst", f"files-{STAMP}.tar.zst", "key.enc", f"logs-{STAMP}.tar.zst", "manifest.json", f"settings-{STAMP}.tar.zst"]
        assert manifest["encrypted"] is False
        info = backup.inspect(plain / f"db-{STAMP}.tar.zst")
        assert not info.encrypted and info.key_check == backup.key_check(mkey(source))
        assert backup.open_key((plain / "key.enc").read_bytes(), PASSPHRASE) == mkey(source)

    def test_logs_that_grow_and_rotate_meanwhile(self, source, tmp_path, monkeypatch):
        logs = source / "logs"
        logs.mkdir(exist_ok=True)
        for age, name in enumerate(["gateway.jsonl", "gateway.jsonl.1", "gateway.jsonl.2"]):
            (logs / name).write_text(f"{name}\n")
            os.utime(logs / name, (1000 - age, 1000 - age))
        (logs / ".gitkeep").touch()
        (logs / "link").symlink_to(source / ".arc" / "arc.mkey")
        real, seen = backup._Writer.add_file, []

        def add_file(self, name, path, **options):
            size = real(self, name, path, **options)
            if options.get("growing") and not seen:
                seen.append(name)
                (logs / "gateway.jsonl.2").unlink()
                (logs / "gateway.jsonl.1").rename(logs / "gateway.jsonl.2")
                (logs / "gateway.jsonl").rename(logs / "gateway.jsonl.1")
            return size

        monkeypatch.setattr(backup._Writer, "add_file", add_file)
        folder, manifest = make_backup(source, tmp_path / "out", scopes=["logs"])
        assert manifest["warnings"] == [] and manifest["logs"]["files"] == 3
        restored = tmp_path / "restored"
        assert backup.extract_logs(folder / f"logs-{STAMP}.tar.zst.enc", mkey(source), restored) == 3
        texts = [path.read_text() for path in sorted(restored.iterdir())]
        assert {"gateway.jsonl\n", "gateway.jsonl.1\n"} <= set(texts)  # twice is fine, lost is not

    def test_one_scope_makes_one_archive(self, source, tmp_path):
        only, manifest = make_backup(source, tmp_path / "one", scopes=["settings"])
        assert sorted(manifest["archives"]) == [f"settings-{STAMP}.tar.zst.enc"]
        assert manifest["database"]["included"] is False
        assert not any(p.name.startswith(("db-", "files-")) for p in only.iterdir())

    def test_the_key_file_opens_only_with_the_passphrase(self, folder, source):
        blob = (folder / "key.enc").read_bytes()
        assert backup.open_key(blob, PASSPHRASE) == mkey(source)
        with pytest.raises(backup.BackupError, match="wrong passphrase"):
            backup.open_key(blob, "another passphrase entirely")
        assert mkey(source).encode() not in blob

    def test_a_hostile_key_file_cannot_ask_for_huge_scrypt_costs(self, folder):
        doc = json.loads((folder / "key.enc").read_bytes())
        doc["n"] = 2**30
        with pytest.raises(backup.BackupError, match="outside"):
            backup.open_key(json.dumps(doc).encode(), PASSPHRASE)

    def test_a_short_passphrase_is_refused_before_anything_is_dumped(self, source, tmp_path):
        calls = []
        with pytest.raises(backup.BackupError, match="at least 12"):
            make_backup(source, tmp_path / "b", passphrase="short", dump_database=lambda p: calls.append(p))
        assert calls == [] and not (tmp_path / "b").exists()

    def test_a_failing_dump_leaves_no_folder_behind(self, source, tmp_path):
        def failing(path: Path) -> None:
            raise RuntimeError("pg_dump failed")

        with pytest.raises(RuntimeError):
            make_backup(source, tmp_path / "b", dump_database=failing)
        assert list((tmp_path / "b").iterdir()) == []

    def test_an_existing_backup_is_never_overwritten(self, source, tmp_path):
        make_backup(source, tmp_path / "b")
        with pytest.raises(backup.BackupError, match="never overwritten"):
            make_backup(source, tmp_path / "b")

    def test_the_database_scope_needs_something_to_dump(self, source, tmp_path):
        with pytest.raises(backup.BackupError, match="no database"):
            make_backup(source, tmp_path / "b", dump_database=None)

    def test_an_unknown_or_empty_scope_is_refused(self, source, tmp_path):
        for scopes in ([], ["everything"]):
            with pytest.raises(backup.BackupError, match="choose what to back up"):
                make_backup(source, tmp_path / "b", scopes=scopes)

    def test_a_folder_that_is_not_a_project_is_refused(self, tmp_path):
        with pytest.raises(backup.BackupError, match="is this an ARC project"):
            make_backup(tmp_path, tmp_path / "b")


class TestPruneAndGitignore:
    @staticmethod
    def old(directory, day, project="shop", key="k1"):
        folder = directory / f"202001{day:02}T000000Z"
        folder.mkdir()
        (folder / "manifest.json").write_text(json.dumps({"project": project, "key_check": key}))
        return folder

    @staticmethod
    def names(paths):
        return sorted(p.name[6:8] for p in paths)

    def test_prune_keeps_the_newest_folders_and_only_touches_timestamped_ones(self, tmp_path):
        folders = [self.old(tmp_path, day) for day in (1, 2, 3)]
        (tmp_path / "keepme").mkdir()
        (tmp_path / "notes.txt").write_text("x")
        assert [self.names(paths) for paths in backup.prune(tmp_path, 1, written=folders[-1])] == [["01", "02"], []]
        assert sorted(p.name for p in tmp_path.iterdir()) == ["20200103T000000Z", "keepme", "notes.txt"]

    def test_prune_never_counts_or_deletes_another_projects_backups(self, tmp_path):
        self.old(tmp_path, 1)
        self.old(tmp_path, 2, project="blog")
        self.old(tmp_path, 3, project="blog")
        mine = self.old(tmp_path, 4)
        self.old(tmp_path, 5, project="blog")
        assert [self.names(paths) for paths in backup.prune(tmp_path, 2, written=mine)] == [[], []]
        assert [self.names(paths) for paths in backup.prune(tmp_path, 1, written=mine)] == [["01"], []]
        assert self.names(tmp_path.iterdir()) == ["02", "03", "04", "05"]

    def test_prune_leaves_backups_of_another_master_key_and_names_them(self, tmp_path):
        self.old(tmp_path, 1, key="before")
        self.old(tmp_path, 2)
        mine = self.old(tmp_path, 3)
        assert [self.names(paths) for paths in backup.prune(tmp_path, 1, written=mine)] == [["02"], ["01"]]
        assert self.names(tmp_path.iterdir()) == ["01", "03"]

    def test_prune_leaves_what_it_cannot_tell(self, tmp_path):
        for day, manifest in enumerate((None, "", "[]", "{}", '{"project": "shop"', '{"key_check": "k1"}'), start=1):
            folder = tmp_path / f"202001{day:02}T000000Z"
            folder.mkdir()
            if manifest is not None:
                (folder / "manifest.json").write_text(manifest)
        mine = self.old(tmp_path, 9)
        assert backup.prune(tmp_path, 1, written=mine) == ([], [])
        (mine / "manifest.json").unlink()  # not even its own: then nothing is certain
        self.old(tmp_path, 8)
        assert backup.prune(tmp_path, 1, written=mine) == ([], [])

    def test_the_backup_just_written_is_never_deleted(self, tmp_path):
        mine = self.old(tmp_path, 1)  # the clock went backwards
        self.old(tmp_path, 2)
        assert [self.names(paths) for paths in backup.prune(tmp_path, 1, written=mine)] == [[], []]

    def test_a_line_is_added_on_a_line_of_its_own(self, tmp_path):
        path = tmp_path / ".gitignore"
        for before, after in ((None, "a\nb\n"), ("", "a\nb\n"), ("x\n", "x\na\nb\n"), ("x\n!.env", "x\n!.env\na\nb\n")):
            path.unlink(missing_ok=True)
            if before is not None:
                path.write_text(before)
            backup.add_lines(path, ["a", "b"])
            assert path.read_text() == after
        backup.add_lines(path, [])
        assert path.read_text() == "x\n!.env\na\nb\n"

    def test_a_gitignore_without_a_last_line_break_keeps_its_last_rule(self, source):
        (source / ".gitignore").write_text("node_modules\n.env")
        backup.ensure_gitignored(source, source / "backups")
        assert (source / ".gitignore").read_text() == "node_modules\n.env\nbackups/*\n"

    def test_the_backups_folder_is_added_to_gitignore_once(self, source):
        (source / ".gitignore").write_text("logs/*\n")
        assert backup.ensure_gitignored(source, source / "backups") is True
        assert backup.ensure_gitignored(source, source / "backups") is False
        assert "backups/*" in (source / ".gitignore").read_text()

    def test_a_folder_outside_the_project_needs_no_entry(self, source, tmp_path):
        (source / ".gitignore").write_text("x\n")
        assert backup.ensure_gitignored(source, tmp_path / "elsewhere") is False


class TestEncryption:
    @pytest.fixture
    def big(self, source, tmp_path):
        """A database archive of about 3 MiB, so it spans several encrypted frames."""
        payload = os.urandom(3 * 1024 * 1024)
        folder = make_backup(source, tmp_path / "big", scopes=["db"], dump_database=dumper(payload))[0]
        return folder / f"db-{STAMP}.tar.zst.enc", payload

    @staticmethod
    def frames(raw: bytes) -> list[bytes]:
        offset, found = backup._HEADER_LENGTH, []
        while offset < len(raw):
            _flag, length = backup._FRAME.unpack_from(raw, offset)
            end = offset + backup._FRAME.size + length
            found.append(raw[offset:end])
            offset = end
        return found

    def test_it_opens_with_its_own_key_and_the_content_is_intact(self, big, source, tmp_path):
        path, payload = big
        scan = backup.scan(path, mkey(source), kind="db")
        assert scan.members == {backup.DATABASE: len(payload)}
        dump = backup.extract_database(path, mkey(source), tmp_path / "out")
        assert dump.read_bytes() == payload and stat.S_IMODE(dump.stat().st_mode) == 0o600

    def test_another_key_is_named_as_such_not_as_damage(self, big):
        with pytest.raises(backup.WrongKeyError, match="different master key"):
            backup.scan(big[0], stdlib_secrets.token_hex(32), kind="db")

    def test_no_key_at_all_asks_for_one(self, big):
        with pytest.raises(backup.NeedsKeyError):
            backup.scan(big[0], None, kind="db")

    def test_the_key_fingerprint_is_readable_without_the_key(self, big, source):
        assert backup.inspect(big[0]).key_check == backup.key_check(mkey(source))

    def test_the_fingerprint_differs_per_key_and_hides_the_key(self):
        a, b = stdlib_secrets.token_hex(32), stdlib_secrets.token_hex(32)
        assert backup.key_check(a) == backup.key_check(a) != backup.key_check(b)
        assert a[:16] not in backup.key_check(a) and len(backup.key_check(a)) == 32

    @pytest.mark.parametrize("where", ["header", "early", "middle", "late"])
    def test_a_flipped_bit_anywhere_is_refused(self, big, source, tmp_path, where):
        path, _ = big
        raw = bytearray(path.read_bytes())
        position = {"header": 20, "early": 60, "middle": len(raw) // 2, "late": len(raw) - 10}[where]
        raw[position] ^= 0x01
        broken = tmp_path / "flipped.enc"
        broken.write_bytes(bytes(raw))
        with pytest.raises(backup.BackupError):
            backup.scan(broken, mkey(source), kind="db")

    def test_a_file_cut_short_is_refused(self, big, source, tmp_path):
        raw = big[0].read_bytes()
        for cut in (10, 200, len(raw) // 2, len(raw) - 1):
            broken = tmp_path / f"cut{cut}.enc"
            broken.write_bytes(raw[:cut])
            with pytest.raises(backup.BackupError):
                backup.scan(broken, mkey(source), kind="db")

    def test_dropping_the_last_frame_is_noticed_even_though_the_rest_is_valid(self, big, source, tmp_path):
        """Each frame is valid alone; what makes the file complete is the frame marked last."""
        raw = big[0].read_bytes()
        frames = self.frames(raw)
        assert len(frames) >= 3
        broken = tmp_path / "no-last.enc"
        broken.write_bytes(raw[: len(raw) - len(frames[-1])])
        with pytest.raises(backup.BackupError, match="truncated"):
            backup.scan(broken, mkey(source), kind="db")

    def test_bytes_added_after_the_last_frame_are_refused(self, big, source, tmp_path):
        broken = tmp_path / "extended.enc"
        broken.write_bytes(big[0].read_bytes() + b"extra")
        with pytest.raises(backup.BackupError, match="after its last frame"):
            backup.scan(broken, mkey(source), kind="db")

    def test_two_frames_swapped_are_refused(self, big, source, tmp_path):
        raw = big[0].read_bytes()
        frames = self.frames(raw)
        frames[0], frames[1] = frames[1], frames[0]
        broken = tmp_path / "swapped.enc"
        broken.write_bytes(raw[: backup._HEADER_LENGTH] + b"".join(frames))
        with pytest.raises(backup.BackupError, match="authentication"):
            backup.scan(broken, mkey(source), kind="db")

    def test_every_file_has_its_own_key(self, source, tmp_path):
        a = make_backup(source, tmp_path / "a", scopes=["settings"])[0] / f"settings-{STAMP}.tar.zst.enc"
        b = make_backup(source, tmp_path / "b", scopes=["settings"])[0] / f"settings-{STAMP}.tar.zst.enc"
        assert a.read_bytes()[8:24] != b.read_bytes()[8:24]  # the per-file salt

    def test_a_file_that_is_not_a_backup_is_named_as_such(self, tmp_path):
        for content in (b"", b"just text", b"PK\x03\x04zip"):
            path = tmp_path / "x.bin"
            path.write_bytes(content)
            with pytest.raises(backup.BackupError):
                backup.inspect(path)

    def test_an_old_format_tar_is_refused_with_that_explanation(self, tmp_path):
        old = tmp_path / "arc-backup-x.tar"
        with tarfile.open(old, "w") as tar:
            info = tarfile.TarInfo("manifest.json")
            info.size = 2
            tar.addfile(info, io.BytesIO(b"{}"))
        with pytest.raises(backup.BackupError, match="older versions"):
            backup.inspect(old)


class TestScan:
    def test_a_plain_archive_needs_no_key(self, tmp_path):
        path = plain_archive(tmp_path / "db.tar.zst", {backup.DATABASE: b"dump"})
        assert backup.scan(path, None, kind="db").members == {backup.DATABASE: 4}

    def test_an_archive_of_another_kind_is_refused(self, folder, source):
        with pytest.raises(backup.BackupError, match="not a 'db' one"):
            backup.scan(folder / f"files-{STAMP}.tar.zst.enc", mkey(source), kind="db")

    @pytest.mark.parametrize("name", ["../escape", "/etc/passwd", "files/../../x", "files//x", "a\\b"])
    def test_unsafe_member_names_are_refused(self, tmp_path, name):
        path = plain_archive(tmp_path / "x.tar.zst", {backup.DATABASE: b"d", name: b"x"})
        with pytest.raises(backup.BackupError):
            backup.scan(path, None, kind="db")

    def test_a_member_the_kind_does_not_allow_is_refused(self, tmp_path):
        path = plain_archive(tmp_path / "x.tar.zst", {backup.DATABASE: b"d", "state/arc.mkey": b"k"})
        with pytest.raises(backup.BackupError, match="unexpected member"):
            backup.scan(path, None, kind="db")

    def test_a_settings_archive_cannot_carry_the_master_key_or_code(self, tmp_path):
        for name in ("state/arc.mkey", "arc/cli.py", "plugins/x.py", ".arc/arc.mkey"):
            path = plain_archive(tmp_path / "s.tar.zst", {backup.STORE: b"s", name: b"x"}, kind="settings")
            with pytest.raises(backup.BackupError, match="unexpected member"):
                backup.scan(path, None, kind="settings")

    def test_a_link_is_not_a_regular_file(self, tmp_path):
        raw = io.BytesIO()
        with zstandard.ZstdCompressor().stream_writer(raw, closefd=False) as compressed:
            with tarfile.open(fileobj=compressed, mode="w|") as tar:
                meta = json.dumps({"format": backup.FORMAT_VERSION, "kind": "files", "key_check": "0" * 32}).encode()
                info = tarfile.TarInfo(backup.META)
                info.size = len(meta)
                tar.addfile(info, io.BytesIO(meta))
                link = tarfile.TarInfo("files/filer/passwd")
                link.type, link.linkname = tarfile.SYMTYPE, "/etc/passwd"
                tar.addfile(link)
        path = tmp_path / "x.tar.zst"
        path.write_bytes(raw.getvalue())
        with pytest.raises(backup.BackupError, match="not a regular file"):
            backup.scan(path, None, kind="files")

    def test_the_first_member_must_be_the_meta(self, tmp_path):
        raw = io.BytesIO()
        with zstandard.ZstdCompressor().stream_writer(raw, closefd=False) as compressed:
            with tarfile.open(fileobj=compressed, mode="w|") as tar:
                info = tarfile.TarInfo(backup.DATABASE)
                info.size = 1
                tar.addfile(info, io.BytesIO(b"d"))
        path = tmp_path / "x.tar.zst"
        path.write_bytes(raw.getvalue())
        with pytest.raises(backup.BackupError, match="does not start with"):
            backup.scan(path, None, kind="db")

    def test_another_format_version_is_refused(self, tmp_path):
        path = plain_archive(tmp_path / "x.tar.zst", {backup.DATABASE: b"d"})
        tar_bytes = zstandard.ZstdDecompressor().stream_reader(io.BytesIO(path.read_bytes())).read()
        path.write_bytes(zstandard.ZstdCompressor().compress(tar_bytes.replace(b'"format": 3', b'"format": 2')))
        with pytest.raises(backup.BackupError, match="format 2"):
            backup.scan(path, None, kind="db")

    def test_a_database_archive_without_a_dump_is_refused(self, tmp_path):
        path = plain_archive(tmp_path / "x.tar.zst", {})
        with pytest.raises(backup.BackupError, match="no database dump"):
            backup.scan(path, None, kind="db")

    def test_a_settings_archive_without_a_store_is_refused(self, tmp_path):
        path = plain_archive(tmp_path / "x.tar.zst", {backup.TOML: b"x"}, kind="settings")
        with pytest.raises(backup.BackupError, match="no settings store"):
            backup.scan(path, None, kind="settings")

    def test_a_damaged_compressed_stream_is_refused(self, tmp_path):
        path = plain_archive(tmp_path / "x.tar.zst", {backup.DATABASE: os.urandom(5000)})
        raw = bytearray(path.read_bytes())
        raw[len(raw) // 2] ^= 0xFF
        path.write_bytes(bytes(raw))
        with pytest.raises(backup.BackupError):
            backup.scan(path, None, kind="db")

    def test_the_manifest_catches_a_changed_archive(self, folder):
        archive = folder / f"db-{STAMP}.tar.zst.enc"
        assert backup.manifest_problem(archive) is None
        archive.write_bytes(archive.read_bytes() + b"x")
        assert "does not match manifest.json" in backup.manifest_problem(archive)

    def test_without_a_manifest_there_is_nothing_to_compare(self, tmp_path):
        path = plain_archive(tmp_path / "x.tar.zst", {backup.DATABASE: b"d"})
        assert backup.manifest_problem(path) is None


class TestExtract:
    def test_files_come_back_under_the_destination(self, folder, source, tmp_path):
        target = tmp_path / "restored"
        result = backup.extract_files(folder / f"files-{STAMP}.tar.zst.enc", mkey(source), lambda label: target, overwrite=False)
        assert (target / "a.txt").read_text() == "uploaded" and (target / "sub" / "b.txt").read_text() == "nested"
        assert result.written == 2 and result.skipped == 0 and result.roots == {"filer": target}
        assert stat.S_IMODE((target / "a.txt").stat().st_mode) == 0o640

    def test_a_file_that_exists_is_kept_unless_overwrite(self, folder, source, tmp_path):
        target = tmp_path / "restored"
        target.mkdir()
        (target / "a.txt").write_text("newer")
        archive = folder / f"files-{STAMP}.tar.zst.enc"
        kept = backup.extract_files(archive, mkey(source), lambda label: target, overwrite=False)
        assert (target / "a.txt").read_text() == "newer" and kept.skipped == 1 and kept.written == 1
        replaced = backup.extract_files(archive, mkey(source), lambda label: target, overwrite=True)
        assert (target / "a.txt").read_text() == "uploaded" and replaced.written == 2

    def test_a_label_that_could_name_a_path_is_refused(self, tmp_path):
        path = plain_archive(tmp_path / "f.tar.zst", {"files/a b/c": b"2"}, kind="files")
        with pytest.raises(backup.BackupError, match="unusable name"):
            backup.extract_files(path, None, lambda label: tmp_path / "out", overwrite=False)

    def test_a_symlinked_destination_cannot_be_used_to_escape(self, folder, source, tmp_path):
        outside = tmp_path / "outside"
        outside.mkdir()
        target = tmp_path / "restored"
        target.mkdir()
        (target / "sub").symlink_to(outside)
        with pytest.raises(backup.BackupError, match="outside"):
            backup.extract_files(folder / f"files-{STAMP}.tar.zst.enc", mkey(source), lambda label: target, overwrite=False)
        assert list(outside.iterdir()) == []

    def test_the_settings_store_comes_back_as_a_working_database(self, folder, source, tmp_path):
        snapshot = backup.extract_settings(folder / f"settings-{STAMP}.tar.zst.enc", mkey(source), tmp_path / "work")
        rows = dict(sqlite3.connect(snapshot.store).execute("SELECT key, is_secret FROM setting"))
        assert rows["site_title"] == 0 and rows["api_token"] == 1
        assert snapshot.config == {"common.toml": tmp_path / "work" / "config" / "common.toml"}

    def test_a_large_file_is_streamed_intact(self, source, tmp_path):
        payload = os.urandom(2_500_000)
        (source / "files" / "big.bin").write_bytes(payload)
        folder = make_backup(source, tmp_path / "b", scopes=["files"])[0]
        out = tmp_path / "out"
        backup.extract_files(folder / f"files-{STAMP}.tar.zst.enc", mkey(source), lambda label: out, overwrite=False)
        assert (out / "big.bin").read_bytes() == payload


class TestApplySettings:
    @pytest.fixture
    def site(self, tmp_path) -> Path:
        """Another project, with its own key and a few settings of its own."""
        project = make_project(tmp_path / "site", name="site")
        manager = SettingsManager(project / ".arc")
        manager.set("site_title", "Old title")
        manager.set("only_here", "stays")
        manager.set("api_token", "site-token", secret=True)
        manager.set("pgdb_dsn", "postgresql://site:pw@new-db/sitedb", secret=True)
        manager.set("restart_command", "echo mine", operator=True)
        return project

    @pytest.fixture
    def snapshot(self, folder, source, tmp_path):
        return backup.extract_settings(folder / f"settings-{STAMP}.tar.zst.enc", mkey(source), tmp_path / "work")

    def apply(self, site, snapshot, source, **kwargs):
        options = {"arc_dir": site / ".arc", "project_root": site, "source_key": mkey(source), "include_secrets": False}
        return backup.apply_settings(snapshot, **options | kwargs)

    def value(self, site: Path, key: str):
        return SettingsManager(site / ".arc").get(key, reveal=True)

    def test_plain_settings_are_merged_and_secrets_left_as_they_are(self, site, snapshot, source):
        report = self.apply(site, snapshot, source)
        assert self.value(site, "site_title") == "Shop"  # overwritten by the backup
        assert self.value(site, "only_here") == "stays"  # only here: untouched
        assert self.value(site, "api_token") == "site-token"
        assert self.value(site, "pgdb_dsn") == "postgresql://site:pw@new-db/sitedb"
        assert "site_title" in report.applied
        assert sorted(report.skipped_protected) == ["api_token", "pgdb_dsn", "restart_command"]
        assert report.secrets_applied == []

    def test_operator_only_settings_count_as_protected(self, site, snapshot, source):
        self.apply(site, snapshot, source)
        assert self.value(site, "restart_command") == "echo mine"

    def test_with_secrets_they_come_back_decrypted_and_stored_under_the_sites_own_key(self, site, snapshot, source):
        site_key_before = mkey(site)
        report = self.apply(site, snapshot, source, include_secrets=True)
        assert self.value(site, "api_token") == "token-value"
        assert self.value(site, "restart_command") == "systemctl restart shop"
        assert sorted(report.secrets_applied) == ["api_token", "pgdb_dsn"]
        assert mkey(site) == site_key_before != mkey(source)
        # stored under the SITE's key: a connection that only knows that key can read it
        conn = sqlite3.connect(site / ".arc" / "arc.store.db")
        assert store.reveal_secret(conn, site / ".arc" / "arc.mkey", "api_token") == "token-value"

    def test_exclude_keeps_chosen_keys_even_with_secrets(self, site, snapshot, source):
        report = self.apply(site, snapshot, source, include_secrets=True, exclude=["pgdb-dsn", "RESTART_COMMAND"])
        assert self.value(site, "pgdb_dsn") == "postgresql://site:pw@new-db/sitedb"
        assert self.value(site, "restart_command") == "echo mine"
        assert self.value(site, "api_token") == "token-value"
        assert sorted(report.skipped_excluded) == ["pgdb_dsn", "restart_command"]

    def test_exclude_also_works_for_a_plain_setting(self, site, snapshot, source):
        self.apply(site, snapshot, source, exclude=["site_title"])
        assert self.value(site, "site_title") == "Old title"

    def test_the_wrong_key_for_the_secrets_is_refused_and_nothing_secret_changes(self, site, snapshot, source):
        with pytest.raises(backup.WrongKeyError):
            self.apply(site, snapshot, source, include_secrets=True, source_key=stdlib_secrets.token_hex(32))
        assert self.value(site, "api_token") == "site-token"

    def test_secrets_without_any_key_ask_for_one(self, site, snapshot, source):
        with pytest.raises(backup.NeedsKeyError):
            self.apply(site, snapshot, source, include_secrets=True, source_key=None)

    def test_config_overlays_are_written_but_arc_toml_and_the_lock_are_not(self, site, snapshot, source):
        (site / "config" / "common.toml").write_text("# site's own\n")
        toml_before = (site / ".arc" / "arc.toml").read_text()
        lock_before = (site / ".arc" / "plugins.lock").read_text()
        report = self.apply(site, snapshot, source)
        assert (site / "config" / "common.toml").read_text() == "# common overrides\n"
        assert report.config_written == ["common.toml"]
        assert (site / ".arc" / "arc.toml").read_text() == toml_before
        assert (site / ".arc" / "plugins.lock").read_text() == lock_before

    def test_a_dry_run_reports_and_changes_nothing(self, site, snapshot, source):
        report = self.apply(site, snapshot, source, include_secrets=True, write=False)
        assert "site_title" in report.applied and "api_token" in report.secrets_applied
        assert self.value(site, "site_title") == "Old title" and self.value(site, "api_token") == "site-token"
        assert (site / "config" / "common.toml").read_text() == "# common overrides\n"

    def test_an_unreadable_store_is_a_message(self, site, tmp_path):
        broken = tmp_path / "broken"
        broken.mkdir()
        (broken / "arc.store.db").write_bytes(b"not a database" * 100)
        with pytest.raises(backup.BackupError, match="unreadable"):
            backup.apply_settings(
                backup.SettingsSnapshot(work=broken, store=broken / "arc.store.db"),
                arc_dir=site / ".arc",
                project_root=site,
                source_key=None,
                include_secrets=False,
            )
