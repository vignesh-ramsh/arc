"""arc.settings.SettingsManager — plain/secret get/set/delete, and the
typed declare()/get()/validate_declared()/list_all() surface added for the
Improvement Doc's §1 P0 ("typed settings declaration"). Exercised directly
against a temp .arc/ dir — no boot() needed for any of this."""

from __future__ import annotations

from pathlib import Path

import pytest

from arc import store
from arc.settings import REDACTED, SettingsError, SettingsManager


def hand_edit(mgr: SettingsManager, key: str, value: str) -> None:
    """Put a value in the store the way an old release or a hand edit of the file would have: past set()'s own check.
    What reading it and booting do with such a value is what these tests are about."""
    store.set_plain(mgr._conn, key, value, "hand-edit")
    mgr._value_cache.pop(key, None)


@pytest.fixture
def mgr(project: Path) -> SettingsManager:
    return SettingsManager(project / ".arc")


class TestPlainGetSetDelete:
    def test_unset_key_is_none(self, mgr: SettingsManager):
        assert mgr.get("nope") is None

    def test_set_then_get_round_trips_as_a_string(self, mgr: SettingsManager):
        mgr.set("greeting", "hello")
        assert mgr.get("greeting") == "hello"

    def test_delete_existing_key_returns_true(self, mgr: SettingsManager):
        mgr.set("greeting", "hello")
        assert mgr.delete("greeting") is True
        assert mgr.get("greeting") is None

    def test_delete_missing_key_returns_false(self, mgr: SettingsManager):
        assert mgr.delete("nope") is False


class TestSecrets:
    def test_secret_get_without_reveal_is_redacted(self, mgr: SettingsManager):
        mgr.set("token", "super-secret-value", secret=True)
        assert mgr.get("token") == REDACTED

    def test_secret_get_with_reveal_returns_the_real_value(self, mgr: SettingsManager):
        mgr.set("token", "super-secret-value", secret=True)
        assert mgr.get("token", reveal=True) == "super-secret-value"

    def test_setting_a_declared_secret_key_as_plain_raises(self, mgr: SettingsManager):
        mgr.set("token", "value", secret=True)
        with pytest.raises(SettingsError):
            mgr.set("token", "value2", secret=False)

    def test_declaring_secret_over_an_existing_plain_key_raises(self, mgr: SettingsManager):
        mgr.set("token", "plain-value")
        with pytest.raises(SettingsError):
            mgr.declare("token", type=str, secret=True)


class TestTypedDeclareAndGet:
    def test_unset_typed_key_returns_its_declared_default(self, mgr: SettingsManager):
        mgr.declare("pool_size", type=int, default=10, doc="pool size")
        assert mgr.get("pool_size") == 10

    def test_set_typed_int_value_is_coerced(self, mgr: SettingsManager):
        mgr.declare("pool_size", type=int, default=10)
        mgr.set("pool_size", "25")
        value = mgr.get("pool_size")
        assert value == 25
        assert isinstance(value, int)

    def test_bad_int_value_raises_naming_the_key(self, mgr: SettingsManager):
        mgr.declare("pool_size", type=int, default=10)
        hand_edit(mgr, "pool_size", "not-a-number")
        with pytest.raises(SettingsError, match="pool_size"):
            mgr.get("pool_size")

    def test_set_refuses_a_value_of_the_wrong_type_and_stores_nothing(self, mgr: SettingsManager):
        mgr.declare("pool_size", type=int, default=10)
        with pytest.raises(SettingsError, match="'pool_size' is a int setting: 'nine' is not a valid int"):
            mgr.set("pool_size", "nine")
        assert mgr.get("pool_size") == 10
        mgr.set("pool_size", "12")
        assert mgr.get("pool_size") == 12

    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("true", True),
            ("false", False),
            ("1", True),
            ("0", False),
            ("yes", True),
            ("no", False),
            ("on", True),
            ("off", False),
            ("TRUE", True),
            ("False", False),
        ],
    )
    def test_bool_coercion(self, mgr: SettingsManager, raw, expected):
        mgr.declare("flag", type=bool, default=False)
        mgr.set("flag", raw)
        assert mgr.get("flag") is expected

    def test_bad_bool_value_raises(self, mgr: SettingsManager):
        mgr.declare("flag", type=bool, default=False)
        hand_edit(mgr, "flag", "maybe")
        with pytest.raises(SettingsError):
            mgr.get("flag")

    def test_float_coercion(self, mgr: SettingsManager):
        mgr.declare("ratio", type=float, default=1.0)
        mgr.set("ratio", "0.75")
        assert mgr.get("ratio") == 0.75

    def test_unsupported_type_raises_at_declare_time(self, mgr: SettingsManager):
        with pytest.raises(SettingsError):
            mgr.declare("bad", type=list)

    def test_redeclaring_same_type_is_idempotent(self, mgr: SettingsManager):
        mgr.declare("pool_size", type=int, default=10)
        mgr.declare("pool_size", type=int, default=10)  # must not raise
        assert mgr.get("pool_size") == 10

    def test_redeclaring_with_a_different_type_raises(self, mgr: SettingsManager):
        mgr.declare("pool_size", type=int, default=10)
        with pytest.raises(SettingsError):
            mgr.declare("pool_size", type=str, default="10")

    @pytest.mark.parametrize(
        ("type_", "default"),
        [(int, "10"), (int, True), (bool, 1), (str, 5), (float, "1.5")],
    )
    def test_default_of_the_wrong_type_raises_at_declare_time(
        self, mgr: SettingsManager, type_: type, default: object
    ):
        with pytest.raises(SettingsError, match="not a"):
            mgr.declare("k", type=type_, default=default)

    def test_int_default_is_accepted_for_a_float_key(self, mgr: SettingsManager):
        mgr.declare("ratio", type=float, default=1)
        assert mgr.get("ratio") == 1

    def test_default_none_is_accepted_for_any_type(self, mgr: SettingsManager):
        mgr.declare("cap", type=int, default=None)
        assert mgr.get("cap") is None

    def test_secret_typed_default_is_also_checked(self, mgr: SettingsManager):
        with pytest.raises(SettingsError, match="not a"):
            mgr.declare("api_timeout", secret=True, type=int, default="30")

    def test_secret_typed_value_is_coerced_only_when_revealed(self, mgr: SettingsManager):
        mgr.declare("api_timeout", secret=True, type=int, default=30)
        mgr.set("api_timeout", "60", secret=True)
        assert mgr.get("api_timeout") == REDACTED  # never coerces the placeholder
        assert mgr.get("api_timeout", reveal=True) == 60


class TestValidateDeclared:
    def test_all_valid_values_pass_silently(self, mgr: SettingsManager):
        mgr.declare("pool_size", type=int, default=10)
        mgr.set("pool_size", "42")
        mgr.validate_declared()  # must not raise

    def test_one_bad_value_raises_naming_it(self, mgr: SettingsManager):
        mgr.declare("pool_size", type=int, default=10)
        hand_edit(mgr, "pool_size", "garbage")
        with pytest.raises(SettingsError, match="pool_size"):
            mgr.validate_declared()

    def test_multiple_bad_values_are_all_named_in_one_error(self, mgr: SettingsManager):
        mgr.declare("pool_size", type=int, default=10)
        mgr.declare("ratio", type=float, default=1.0)
        hand_edit(mgr, "pool_size", "garbage")
        hand_edit(mgr, "ratio", "also-garbage")
        with pytest.raises(SettingsError) as exc_info:
            mgr.validate_declared()
        assert "pool_size" in str(exc_info.value)
        assert "ratio" in str(exc_info.value)

    def test_a_str_key_takes_any_text(self, mgr: SettingsManager):
        mgr.declare("url", type=str)
        mgr.set("url", "not-checked-against-anything")
        mgr.validate_declared()  # must not raise

    def test_declare_without_a_type_is_refused(self, mgr: SettingsManager):
        with pytest.raises(SettingsError, match="a type is required"):
            mgr.declare("url", doc="Where it is.")


class TestListAll:
    def test_declared_but_unset_key_shows_its_default(self, mgr: SettingsManager):
        mgr.declare("pool_size", type=int, default=10, doc="the pool size")
        data = mgr.list_all()
        assert data["pool_size"]["value"] is None
        assert data["pool_size"]["default"] == 10
        assert data["pool_size"]["type"] == "int"
        assert data["pool_size"]["doc"] == "the pool size"
        assert data["pool_size"]["kind"] == "setting"

    def test_set_key_shows_its_raw_string_value(self, mgr: SettingsManager):
        mgr.declare("pool_size", type=int, default=10)
        mgr.set("pool_size", "42")
        assert mgr.list_all()["pool_size"]["value"] == "42"

    def test_secret_never_shows_a_value(self, mgr: SettingsManager):
        mgr.set("token", "real-secret", secret=True)
        entry = mgr.list_all()["token"]
        assert entry["value"] is None
        assert entry["kind"] == "secret"

    def test_undeclared_plain_key_has_no_type_metadata(self, mgr: SettingsManager):
        mgr.set("random_key", "some-value")
        entry = mgr.list_all()["random_key"]
        assert entry["value"] == "some-value"
        assert entry["type"] is None
        assert entry["default"] is None
        assert entry["doc"] == ""


class TestSecretAccessAudit:
    """Reading a secret never writes an audit row; a person being shown one
    is recorded explicitly. The regression this pins: `get(key,
    reveal=True)` used to INSERT+COMMIT a secret_access_log row on every
    call, and the system itself calls it on hot paths (authn's CSRF key on
    every cookie-authenticated POST) — a synchronous write on a SQLite file
    shared by every worker process, per request."""

    def test_revealing_a_secret_writes_no_audit_row(self, mgr: SettingsManager):
        mgr.set("token", "super-secret-value", secret=True)
        for _ in range(50):
            assert mgr.get("token", reveal=True) == "super-secret-value"
        assert mgr.access_log() == []

    def test_a_masked_read_writes_no_audit_row(self, mgr: SettingsManager):
        mgr.set("token", "super-secret-value", secret=True)
        mgr.get("token")
        assert mgr.access_log() == []

    def test_record_secret_access_writes_one_row_with_who_and_when(self, mgr: SettingsManager):
        mgr.set("token", "super-secret-value", secret=True)
        mgr.record_secret_access("token", "admin@example.com")
        (row,) = mgr.access_log()
        assert row["key"] == "token"
        assert row["accessed_by"] == "admin@example.com"
        assert row["accessed_at"]  # stamped by the store

    def test_each_record_is_its_own_row_newest_first(self, mgr: SettingsManager):
        mgr.set("token", "v", secret=True)
        mgr.record_secret_access("token", "first@example.com")
        mgr.record_secret_access("token", "second@example.com")
        assert [r["accessed_by"] for r in mgr.access_log()] == [
            "second@example.com",
            "first@example.com",
        ]

    def test_the_log_can_be_filtered_to_one_key(self, mgr: SettingsManager):
        mgr.set("a", "1", secret=True)
        mgr.set("b", "2", secret=True)
        mgr.record_secret_access("a", "x@example.com")
        mgr.record_secret_access("b", "y@example.com")
        assert [r["key"] for r in mgr.access_log(key="a")] == ["a"]

    def test_recording_access_to_a_plain_setting_is_rejected(self, mgr: SettingsManager):
        mgr.set("greeting", "hello")
        with pytest.raises(SettingsError):
            mgr.record_secret_access("greeting", "admin@example.com")
        assert mgr.access_log() == []

    def test_recording_access_to_a_secret_with_no_value_is_rejected(self, mgr: SettingsManager):
        mgr.declare("never_set", type=str, secret=True)
        with pytest.raises(SettingsError):
            mgr.record_secret_access("never_set", "admin@example.com")
        assert mgr.access_log() == []

    def test_reading_still_works_after_an_audit_row_exists(self, mgr: SettingsManager):
        mgr.set("token", "super-secret-value", secret=True)
        mgr.record_secret_access("token", "admin@example.com")
        assert mgr.get("token", reveal=True) == "super-secret-value"
        assert len(mgr.access_log()) == 1  # the read added nothing

    def test_get_no_longer_takes_an_accessed_by_argument(self, mgr: SettingsManager):
        """The parameter used to be persisted on reveal; accepting and
        silently ignoring it would let a caller believe it was being audited."""
        mgr.set("token", "v", secret=True)
        with pytest.raises(TypeError):
            mgr.get("token", reveal=True, accessed_by="someone")  # type: ignore[call-arg]


class TestSecretsOnDefault:
    def test_lists_declared_secrets_that_have_a_default_and_no_value(self, mgr: SettingsManager):
        mgr.declare("jwt_key", type=str, secret=True, default="dev-only-key")
        mgr.declare("zeta_key", type=str, secret=True, default="z")
        assert mgr.secrets_on_default() == ["jwt_key", "zeta_key"]

    def test_a_stored_value_removes_it_from_the_list(self, mgr: SettingsManager):
        mgr.declare("jwt_key", type=str, secret=True, default="dev-only-key")
        mgr.set("jwt_key", "real-secret", secret=True)
        assert mgr.secrets_on_default() == []

    def test_secret_without_a_default_is_not_listed(self, mgr: SettingsManager):
        mgr.declare("api_token", type=str, secret=True)
        assert mgr.secrets_on_default() == []

    def test_plain_key_with_a_default_is_not_listed(self, mgr: SettingsManager):
        mgr.declare("pool_size", type=int, default=10)
        assert mgr.secrets_on_default() == []
