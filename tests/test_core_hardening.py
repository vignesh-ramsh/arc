"""Core seams that had little or no coverage before the v1 readiness pass: how plugin CLIs are mounted (a broken
plugin CLI must never take `arc` itself down) and the master-key / secrets primitives every encrypted value rests on."""

from __future__ import annotations

import base64
from pathlib import Path
from types import SimpleNamespace

import pytest
import typer
from cryptography.fernet import Fernet, InvalidToken

from arc import plugin_cli, secrets
from arc.secrets import SecretsError, fernet_for_key, read_master_key

from .conftest import write_lock


# --------------------------------------------------------------------------- plugin CLIs
class _EP:
    def __init__(self, name, target=None, error=None):
        self.name, self._target, self._error = name, target, error

    def load(self):
        if self._error:
            raise self._error
        return self._target


def _mount(monkeypatch, project: Path, eps: list, capsys):
    monkeypatch.chdir(project)
    monkeypatch.setattr(plugin_cli, "_installed_entry_points", lambda group: eps)
    app = typer.Typer()
    plugin_cli.mount_plugin_clis(app)
    return app, capsys.readouterr().out


def _group_names(app: typer.Typer) -> set[str]:
    return {g.name for g in app.registered_groups}


class TestMountPluginClis:
    def test_outside_a_project_nothing_is_mounted_and_nothing_raises(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(plugin_cli, "_installed_entry_points", lambda group: pytest.fail("must not even look"))
        plugin_cli.mount_plugin_clis(typer.Typer())

    def test_a_project_without_a_lock_mounts_nothing(self, project, monkeypatch):
        monkeypatch.chdir(project)
        monkeypatch.setattr(plugin_cli, "_installed_entry_points", lambda group: pytest.fail("no lock, no look"))
        plugin_cli.mount_plugin_clis(typer.Typer())

    def test_a_good_plugin_cli_is_mounted(self, project, monkeypatch, capsys):
        write_lock(project, [{"name": "mail"}])
        app, _ = _mount(monkeypatch, project, [_EP("mail", typer.Typer())], capsys)
        assert _group_names(app) == {"mail"}

    def test_a_zero_arg_callable_returning_an_app_is_accepted(self, project, monkeypatch, capsys):
        write_lock(project, [{"name": "mail"}])
        app, _ = _mount(monkeypatch, project, [_EP("mail", lambda: typer.Typer())], capsys)
        assert _group_names(app) == {"mail"}

    def test_a_plugin_cli_that_fails_to_import_is_skipped_with_a_hint_not_a_crash(self, project, monkeypatch, capsys):
        write_lock(project, [{"name": "mail"}, {"name": "authn"}])
        eps = [_EP("mail", error=ImportError("No module named boto3")), _EP("authn", typer.Typer())]
        app, out = _mount(monkeypatch, project, eps, capsys)
        assert _group_names(app) == {"authn"}  # the healthy one still mounted
        assert "Could not import CLI for plugin 'mail'" in out and "ImportError" in out

    def test_an_entry_point_that_is_not_a_typer_app_is_skipped(self, project, monkeypatch, capsys):
        write_lock(project, [{"name": "mail"}])
        app, out = _mount(monkeypatch, project, [_EP("mail", "i am a string")], capsys)
        assert _group_names(app) == set() and "must resolve to a typer.Typer" in out

    def test_a_plugin_cannot_claim_a_builtin_command_name(self, project, monkeypatch, capsys):
        write_lock(project, [{"name": "settings"}])
        app, out = _mount(monkeypatch, project, [_EP("settings", typer.Typer())], capsys)
        assert _group_names(app) == set() and "reserved" in out

    def test_a_duplicate_entry_point_is_mounted_once(self, project, monkeypatch, capsys):
        write_lock(project, [{"name": "mail"}])
        app, out = _mount(monkeypatch, project, [_EP("mail", typer.Typer()), _EP("mail", typer.Typer())], capsys)
        assert len(app.registered_groups) == 1 and "duplicate" in out

    def test_an_installed_plugin_the_project_does_not_use_is_ignored(self, project, monkeypatch, capsys):
        write_lock(project, [{"name": "mail"}])
        app, _ = _mount(monkeypatch, project, [_EP("stranger", typer.Typer())], capsys)
        assert _group_names(app) == set()


# --------------------------------------------------------------------------- master key & secrets
class TestReadMasterKey:
    def test_a_valid_key_is_32_bytes(self, tmp_path):
        p = tmp_path / "k"
        p.write_text("ab" * 32 + "\n")
        assert read_master_key(p) == bytes.fromhex("ab" * 32)

    def test_a_missing_key_says_to_run_init(self, tmp_path):
        with pytest.raises(SecretsError, match="arc init"):
            read_master_key(tmp_path / "absent")

    @pytest.mark.parametrize("text", ["not-hex-at-all", "zz" * 32])
    def test_a_non_hex_key_is_refused(self, tmp_path, text):
        p = tmp_path / "k"
        p.write_text(text)
        with pytest.raises(SecretsError, match="not valid hex"):
            read_master_key(p)

    @pytest.mark.parametrize("n", [0, 8, 16, 31, 33, 64])
    def test_a_key_of_the_wrong_length_is_refused(self, tmp_path, n):
        p = tmp_path / "k"
        p.write_text("ab" * n)
        with pytest.raises(SecretsError, match="32 bytes"):
            read_master_key(p)


class TestFernetCache:
    def test_the_cache_follows_a_replaced_key_file(self, tmp_path):
        p = tmp_path / "k"
        p.write_text("11" * 32)
        first = secrets._fernet_from_mkey(p)
        token = first.encrypt(b"hello")
        assert secrets._fernet_from_mkey(p) is first  # cached while the file is unchanged
        p.write_text("22" * 32 + " ")  # a rotation: new content and a new size/mtime
        second = secrets._fernet_from_mkey(p)
        assert second is not first
        with pytest.raises(InvalidToken):
            second.decrypt(token)  # the old key's ciphertext is NOT readable with the new key

    def test_an_unreadable_key_raises_the_clear_error_not_a_bare_oserror(self, tmp_path):
        with pytest.raises(SecretsError):
            secrets._fernet_from_mkey(tmp_path / "gone")


class TestLegacyFlatFileStore:
    """`secrets.load()` is the read side of the pre-SQLite store; only the one-time migration uses it."""

    def _write(self, tmp_path, payload: bytes, key_hex="cd" * 32):
        mkey = tmp_path / "arc.mkey"
        mkey.write_text(key_hex)
        f = Fernet(base64.urlsafe_b64encode(bytes.fromhex(key_hex)))
        store = tmp_path / "arc.secrets"
        store.write_bytes(f.encrypt(payload))
        return store, mkey

    def test_it_reads_what_was_written(self, tmp_path):
        store, mkey = self._write(tmp_path, b'{"smtp": "s3cret"}')
        assert secrets.load(store, mkey) == {"smtp": "s3cret"}

    def test_a_missing_or_empty_store_is_an_empty_dict(self, tmp_path):
        mkey = tmp_path / "arc.mkey"
        mkey.write_text("cd" * 32)
        assert secrets.load(tmp_path / "none", mkey) == {}
        (tmp_path / "empty").write_bytes(b"")
        assert secrets.load(tmp_path / "empty", mkey) == {}

    def test_the_wrong_master_key_is_a_clear_error_not_garbage(self, tmp_path):
        store, _ = self._write(tmp_path, b'{"a": "b"}')
        other = tmp_path / "other.mkey"
        other.write_text("ef" * 32)
        with pytest.raises(SecretsError, match="wrong master key"):
            secrets.load(store, other)

    def test_a_returned_dict_can_be_mutated_without_poisoning_the_cache(self, tmp_path):
        store, mkey = self._write(tmp_path, b'{"a": "1"}')
        got = secrets.load(store, mkey)
        got["a"] = "tampered"
        assert secrets.load(store, mkey) == {"a": "1"}

    def test_a_corrupt_store_is_refused(self, tmp_path):
        mkey = tmp_path / "arc.mkey"
        mkey.write_text("cd" * 32)
        store = tmp_path / "arc.secrets"
        store.write_bytes(b"this is not a fernet token")
        with pytest.raises(SecretsError):
            secrets.load(store, mkey)
