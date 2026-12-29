"""The master key: choosing it at `arc init`, and `arc master-key rotate`.

Covers the key's own validation, the all-or-nothing re-encryption of the stored secrets, the way a key is
accepted (file, standard input, hidden prompt, generated) at init and at rotation, the old key being handed
back, and the recovery of a rotation that stopped half way.
"""

from __future__ import annotations

import sqlite3
import stat
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from typer.testing import CliRunner

import arc
from arc import cli, crypto, masterkeycmd, store
from arc.secrets import SecretsError, fernet_for_key, parse_master_key, read_master_key
from arc.settings import SettingsManager

KEY_A = "a" * 64
KEY_B = "b" * 64


@pytest.fixture(autouse=True)
def _no_kernel_left_booted():
    yield
    arc.shutdown()


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def reveal(project: Path, key: str) -> str | None:
    """A secret as a fresh process would read it: new connection, key read from the file."""
    store._connections.clear()
    conn = sqlite3.connect(project / ".arc" / "arc.store.db")
    try:
        return store.reveal_secret(conn, project / ".arc" / "arc.mkey", key)
    finally:
        conn.close()


def seed_secrets(project: Path) -> None:
    manager = SettingsManager(project / ".arc")
    manager.set("api_token", "token-value", secret=True)
    manager.set("db_password", "p@ss word", secret=True)
    manager.set("plain_setting", "plain")


class TestParseMasterKey:
    def test_accepts_64_hex_and_normalises_case_and_whitespace(self):
        assert parse_master_key(f"  {'AB' * 32}\n") == "ab" * 32

    @pytest.mark.parametrize("bad", ["", "abc", "g" * 64, "a" * 62, "a" * 66])
    def test_refuses_anything_that_is_not_exactly_32_bytes_of_hex(self, bad):
        with pytest.raises(SecretsError):
            parse_master_key(bad)


class TestRekeySecrets:
    def test_every_secret_moves_to_the_new_key_in_one_go(self, project):
        seed_secrets(project)
        conn = store.open_db(project / ".arc" / "arc.store.db")
        old, new = fernet_for_key(read_master_key(project / ".arc" / "arc.mkey").hex()), fernet_for_key(KEY_B)
        assert store.rekey_secrets(conn, old, new) == 2
        assert store.secrets_open_with(conn, new)
        assert not store.secrets_open_with(conn, old)

    def test_a_secret_the_old_key_cannot_open_changes_nothing(self, project):
        seed_secrets(project)
        conn = store.open_db(project / ".arc" / "arc.store.db")
        old = fernet_for_key(read_master_key(project / ".arc" / "arc.mkey").hex())
        conn.execute("UPDATE secret SET ciphertext = ? WHERE key = 'db_password'", (Fernet(Fernet.generate_key()).encrypt(b"x"),))
        conn.commit()
        before = conn.execute("SELECT key, ciphertext FROM secret ORDER BY key").fetchall()
        with pytest.raises(SecretsError, match="db_password"):
            store.rekey_secrets(conn, old, fernet_for_key(KEY_B))
        assert conn.execute("SELECT key, ciphertext FROM secret ORDER BY key").fetchall() == before
        assert not conn.in_transaction

    def test_an_empty_store_is_fine(self, project):
        conn = store.open_db(project / ".arc" / "arc.store.db")
        assert store.rekey_secrets(conn, fernet_for_key(KEY_A), fernet_for_key(KEY_B)) == 0


class TestInitChoosesTheKey:
    @pytest.fixture
    def init(self, tmp_path, monkeypatch):
        def fake_run(cmd, cwd):
            if cmd[:2] == ["git", "clone"]:
                Path(cmd[-1]).mkdir(parents=True, exist_ok=True)

        monkeypatch.setattr(cli, "run", fake_run)
        project = tmp_path / "shop"

        def invoke(*extra: str, input: str | None = None):
            result = CliRunner().invoke(cli.app, ["init", str(project), "--kernel-repo", "x", *extra], input=input)
            return result, project / ".arc" / "arc.mkey"

        return invoke

    def test_a_key_file_is_used_as_given(self, init, tmp_path):
        key_file = tmp_path / "chosen.key"
        key_file.write_text(KEY_A.upper() + "\n")
        result, mkey = init("--master-key-file", str(key_file))
        assert result.exit_code == 0, result.output
        assert mkey.read_text() == KEY_A and mode(mkey) == 0o600
        assert "you provided" in " ".join(result.output.split())

    def test_standard_input_can_carry_the_key(self, init):
        result, mkey = init("--master-key-file", "-", input=KEY_B + "\n")
        assert result.exit_code == 0, result.output
        assert mkey.read_text() == KEY_B

    def test_a_bad_key_stops_init_before_any_key_is_written(self, init, tmp_path):
        key_file = tmp_path / "short.key"
        key_file.write_text("abc")
        result, mkey = init("--master-key-file", str(key_file))
        assert result.exit_code == 1
        assert not mkey.exists()

    def test_with_no_terminal_and_no_file_a_key_is_generated(self, init):
        result, mkey = init()
        assert result.exit_code == 0, result.output
        assert len(parse_master_key(mkey.read_text())) == 64
        assert "Generated master key" in result.output

    def test_a_person_at_a_terminal_is_asked_and_the_typing_is_hidden(self, init, monkeypatch):
        monkeypatch.setattr(masterkeycmd, "interactive", lambda: True)
        answers = iter([KEY_A, KEY_A])
        monkeypatch.setattr(masterkeycmd.getpass, "getpass", lambda prompt="": next(answers))
        result, mkey = init()
        assert result.exit_code == 0, result.output
        assert mkey.read_text() == KEY_A
        assert KEY_A not in result.output

    def test_pressing_enter_at_the_prompt_generates_one(self, init, monkeypatch):
        monkeypatch.setattr(masterkeycmd, "interactive", lambda: True)
        monkeypatch.setattr(masterkeycmd.getpass, "getpass", lambda prompt="": "")
        result, mkey = init()
        assert result.exit_code == 0, result.output
        assert "Generated master key" in result.output
        assert len(parse_master_key(mkey.read_text())) == 64

    def test_an_invalid_or_mismatched_key_is_asked_for_again_then_gives_up(self, init, monkeypatch):
        monkeypatch.setattr(masterkeycmd, "interactive", lambda: True)
        answers = iter(["not-hex", KEY_A, KEY_B, "short", "short", "x"])
        monkeypatch.setattr(masterkeycmd.getpass, "getpass", lambda prompt="": next(answers))
        result, mkey = init()
        assert result.exit_code == 1
        assert not mkey.exists()

    def test_an_existing_key_is_never_overwritten(self, init, tmp_path):
        first, mkey = init()
        assert first.exit_code == 0
        original = mkey.read_text()
        key_file = tmp_path / "other.key"
        key_file.write_text(KEY_A)
        again, _ = init("--master-key-file", str(key_file))
        assert again.exit_code == 0
        assert mkey.read_text() == original
        assert "ignored" in " ".join(again.output.split())


class TestRotate:
    @pytest.fixture
    def run(self, project, monkeypatch):
        monkeypatch.chdir(project)

        def invoke(*args: str, input: str | None = None):
            result = CliRunner().invoke(cli.app, ["master-key", "rotate", *args], input=input)
            return result, " ".join(result.output.split())

        return invoke

    @pytest.fixture
    def key_file(self, tmp_path):
        path = tmp_path / "new.key"
        path.write_text(KEY_B)
        return path

    def test_every_secret_is_readable_with_the_new_key_and_the_old_key_is_kept(self, project, run, key_file, tmp_path):
        seed_secrets(project)
        old_hex = read_master_key(project / ".arc" / "arc.mkey").hex()
        old_file = tmp_path / "old.key"

        result, _ = run("--key-file", str(key_file), "--old-key-file", str(old_file), "--yes")

        assert result.exit_code == 0, result.output
        assert (project / ".arc" / "arc.mkey").read_text() == KEY_B
        assert mode(project / ".arc" / "arc.mkey") == 0o600
        assert not (project / ".arc" / masterkeycmd.PENDING_NAME).exists()
        assert reveal(project, "api_token") == "token-value"
        assert reveal(project, "db_password") == "p@ss word"
        assert old_file.read_text() == old_hex and mode(old_file) == 0o600
        assert old_hex not in result.output

    def test_the_old_key_is_printed_when_a_person_is_at_the_terminal(self, project, run, key_file, monkeypatch):
        seed_secrets(project)
        old_hex = read_master_key(project / ".arc" / "arc.mkey").hex()
        monkeypatch.setattr(masterkeycmd, "interactive", lambda: True)
        result, flat = run("--key-file", str(key_file), input="y\n")
        assert result.exit_code == 0, result.output
        assert "not re-encrypted" in flat  # the warning came first
        assert old_hex in result.output.split()
        assert reveal(project, "api_token") == "token-value"

    def test_a_key_generated_at_the_prompt_works(self, project, run, monkeypatch, tmp_path):
        seed_secrets(project)
        monkeypatch.setattr(masterkeycmd, "interactive", lambda: True)
        monkeypatch.setattr(masterkeycmd.getpass, "getpass", lambda prompt="": "")
        result, _ = run(input="y\n")
        assert result.exit_code == 0, result.output
        assert "with a generated key" in result.output
        assert reveal(project, "api_token") == "token-value"

    def test_declining_the_confirmation_changes_nothing(self, project, run, key_file, monkeypatch):
        seed_secrets(project)
        before = (project / ".arc" / "arc.mkey").read_text()
        monkeypatch.setattr(masterkeycmd, "interactive", lambda: True)
        result, flat = run("--key-file", str(key_file), input="n\n")
        assert result.exit_code == 1
        assert "nothing was changed" in flat
        assert (project / ".arc" / "arc.mkey").read_text() == before
        assert reveal(project, "api_token") == "token-value"

    def test_without_a_terminal_it_refuses_to_lose_the_old_key(self, project, run, key_file):
        before = (project / ".arc" / "arc.mkey").read_text()
        result, flat = run("--key-file", str(key_file), "--yes")
        assert result.exit_code == 1 and "--old-key-file" in flat
        assert (project / ".arc" / "arc.mkey").read_text() == before

    def test_without_a_terminal_it_will_not_proceed_unconfirmed(self, project, run, key_file, tmp_path):
        result, flat = run("--key-file", str(key_file), "--old-key-file", str(tmp_path / "old.key"))
        assert result.exit_code == 1 and "--yes" in flat

    def test_an_existing_old_key_file_is_not_overwritten(self, project, run, key_file, tmp_path):
        old_file = tmp_path / "old.key"
        old_file.write_text("precious")
        result, _ = run("--key-file", str(key_file), "--old-key-file", str(old_file), "--yes")
        assert result.exit_code == 1
        assert old_file.read_text() == "precious"

    def test_the_same_key_is_refused(self, project, run, tmp_path):
        same = tmp_path / "same.key"
        same.write_text(read_master_key(project / ".arc" / "arc.mkey").hex())
        result, flat = run("--key-file", str(same), "--old-key-file", str(tmp_path / "old.key"), "--yes")
        assert result.exit_code == 1 and "same" in flat
        assert not (tmp_path / "old.key").exists()

    def test_secrets_that_do_not_open_stop_it_before_anything_changes(self, project, run, key_file, tmp_path):
        seed_secrets(project)
        conn = store.open_db(project / ".arc" / "arc.store.db")
        conn.execute("UPDATE secret SET ciphertext = ?", (Fernet(Fernet.generate_key()).encrypt(b"x"),))
        conn.commit()
        before = (project / ".arc" / "arc.mkey").read_text()
        result, flat = run("--key-file", str(key_file), "--old-key-file", str(tmp_path / "old.key"), "--yes")
        assert result.exit_code == 1 and "do not open" in flat
        assert (project / ".arc" / "arc.mkey").read_text() == before
        assert not (project / ".arc" / masterkeycmd.PENDING_NAME).exists()
        assert not (tmp_path / "old.key").exists()

    def test_a_bad_new_key_changes_nothing(self, project, run, tmp_path):
        seed_secrets(project)
        bad = tmp_path / "bad.key"
        bad.write_text("nope")
        before = (project / ".arc" / "arc.mkey").read_text()
        result, _ = run("--key-file", str(bad), "--old-key-file", str(tmp_path / "old.key"), "--yes")
        assert result.exit_code == 1
        assert (project / ".arc" / "arc.mkey").read_text() == before

    def test_the_printed_old_key_decrypts_what_arc_encrypt_made_with_the_default_key(self, project):
        old_hex = read_master_key(project / ".arc" / "arc.mkey").hex()
        derived_from_file = crypto._derive_fernet_key(read_master_key(project / ".arc" / "arc.mkey"))
        assert crypto._resolve_key(bytes.fromhex(old_hex)) == derived_from_file
        assert crypto._resolve_key(old_hex) != derived_from_file  # the hex TEXT is not the key

    def test_a_rotation_stopped_after_the_store_committed_is_finished_by_the_next_run(
        self, project, run, key_file, tmp_path
    ):
        seed_secrets(project)
        arc_dir = project / ".arc"
        # the crash: new key written beside the old, store re-encrypted, rename never happened
        (arc_dir / masterkeycmd.PENDING_NAME).write_text(KEY_A)
        conn = store.open_db(arc_dir / "arc.store.db")
        store.rekey_secrets(conn, fernet_for_key(read_master_key(arc_dir / "arc.mkey").hex()), fernet_for_key(KEY_A))

        result, flat = run("--key-file", str(key_file), "--old-key-file", str(tmp_path / "old.key"), "--yes")

        assert result.exit_code == 0, result.output
        assert "interrupted" in flat
        assert (tmp_path / "old.key").read_text() == KEY_A  # the key the interrupted rotation had installed
        assert (arc_dir / "arc.mkey").read_text() == KEY_B
        assert reveal(project, "api_token") == "token-value"

    def test_a_leftover_from_a_rotation_that_never_reached_the_store_is_removed(
        self, project, run, key_file, tmp_path
    ):
        seed_secrets(project)
        arc_dir = project / ".arc"
        (arc_dir / masterkeycmd.PENDING_NAME).write_text(KEY_A)
        result, flat = run("--key-file", str(key_file), "--old-key-file", str(tmp_path / "old.key"), "--yes")
        assert result.exit_code == 0, result.output
        assert "never reached the store" in flat
        assert reveal(project, "api_token") == "token-value"

    def test_the_command_needs_a_project(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        result = CliRunner().invoke(cli.app, ["master-key", "rotate", "--yes", "--old-key-file", "x"])
        assert result.exit_code == 1
        assert "Not an ARC project" in result.output
