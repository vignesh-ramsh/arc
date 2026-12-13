"""Plugin discovery, resolution and boot under hostile / broken input.

Added for the v1 readiness pass: the existing suite covered the happy path and a handful of failure
modes; these cover what a real operator hits — a lock file edited by hand, a plugin whose import or
register() blows up half-way through a boot, a dependency cycle, a version pin nobody satisfies.
The property under test is always the same: a bad plugin set FAILS LOUDLY and LEAVES NO HALF-BOOTED
KERNEL BEHIND, and fixing the cause lets the very next boot() succeed.
"""

from __future__ import annotations

import random
from pathlib import Path

import pytest
import tomlkit

import arc
from arc import _state
from arc.registry import (
    PluginManifest,
    RegistryError,
    discover_plugins,
    list_plugins,
    load_lock,
    merge_manifests_into_lock,
    read_manifest,
    save_lock,
    set_enabled,
    validate_requires,
)
from arc.resolver import ResolutionError, resolve
from arc.runtime import BootError, boot

from .conftest import FakeEntryPoint, write_lock
from .test_resolver_versions import _eps, _lock_doc


# --------------------------------------------------------------------------- resolver
class TestResolverRefusals:
    def test_a_hard_dependency_cycle_is_refused_and_names_the_plugins(self):
        doc = _lock_doc([{"name": "a", "requires": ["b"]}, {"name": "b", "requires": ["a"]}])
        with pytest.raises(ResolutionError, match="cycle") as exc:
            resolve(lock_doc=doc, entry_points=_eps("a", "b"))
        assert "'a'" in str(exc.value) and "'b'" in str(exc.value)

    def test_a_three_plugin_cycle_is_refused(self):
        doc = _lock_doc([
            {"name": "a", "requires": ["b"]}, {"name": "b", "requires": ["c"]}, {"name": "c", "requires": ["a"]},
        ])
        with pytest.raises(ResolutionError, match="cycle"):
            resolve(lock_doc=doc, entry_points=_eps("a", "b", "c"))

    def test_a_plugin_requiring_itself_is_refused(self):
        doc = _lock_doc([{"name": "a", "requires": ["a"]}])
        with pytest.raises(ResolutionError):
            resolve(lock_doc=doc, entry_points=_eps("a"))

    def test_a_hard_version_pin_nobody_satisfies_is_refused(self):
        doc = _lock_doc([{"name": "pgdb", "version": "1.0.0"}, {"name": "app", "requires": ["pgdb>=2.0"]}])
        with pytest.raises(ResolutionError, match="pgdb"):
            resolve(lock_doc=doc, entry_points=_eps("pgdb", "app"))

    def test_a_malformed_hard_requires_specifier_is_refused(self):
        doc = _lock_doc([{"name": "pgdb"}, {"name": "app", "requires": ["pgdb>>>nonsense"]}])
        with pytest.raises(ResolutionError, match="invalid requires"):
            resolve(lock_doc=doc, entry_points=_eps("pgdb", "app"))

    def test_KNOWN_GAP_a_malformed_optional_specifier_is_only_a_warning(self):
        """resolver.py's comment says a typo'd specifier fails boot "either way" (hard or optional). It does not:
        for optional_requires it degrades to a misleading 'wrong version' warning, and to NO warning when the target
        plugin is absent. Pinned here so the gap is visible; flip these asserts if it is made to fail loudly."""
        present = resolve(lock_doc=_lock_doc([{"name": "pgdb"}, {"name": "app", "optional_requires": ["pgdb>>>x"]}]),
                          entry_points=_eps("pgdb", "app"))
        assert any("treating 'pgdb' as absent" in w for w in present.warnings)
        absent = resolve(lock_doc=_lock_doc([{"name": "app", "optional_requires": ["pgdb>>>x"]}]), entry_points=_eps("app"))
        assert absent.warnings == []

    def test_an_enabled_plugin_with_no_installed_entry_point_is_refused_with_the_fix(self):
        doc = _lock_doc([{"name": "ghost"}])
        with pytest.raises(ResolutionError, match="entry point") as exc:
            resolve(lock_doc=doc, entry_points=[])
        assert "arc build" in str(exc.value)

    def test_two_packages_providing_the_same_plugin_name_are_refused(self):
        doc = _lock_doc([{"name": "dup"}])
        with pytest.raises(ResolutionError, match="two installed packages"):
            resolve(lock_doc=doc, entry_points=_eps("dup", "dup"))

    def test_two_plugins_exporting_one_capability_are_refused(self):
        doc = _lock_doc([{"name": "x", "capability": "shared"}, {"name": "y", "capability": "shared"}])
        with pytest.raises(ResolutionError, match="both export capability"):
            resolve(lock_doc=doc, entry_points=_eps("x", "y"))

    def test_a_reserved_or_invalid_capability_name_is_refused(self):
        doc = _lock_doc([{"name": "x", "capability": "Bad Name!"}])
        with pytest.raises(ResolutionError, match="invalid capability"):
            resolve(lock_doc=doc, entry_points=_eps("x"))

    def test_requiring_a_disabled_plugin_says_to_enable_it(self):
        doc = _lock_doc([{"name": "pgdb", "enabled": False}, {"name": "app", "requires": ["pgdb"]}])
        with pytest.raises(ResolutionError, match="DISABLED"):
            resolve(lock_doc=doc, entry_points=_eps("pgdb", "app"))


class TestResolverDegradesGracefully:
    def test_an_installed_but_unlocked_plugin_is_skipped_with_a_warning(self):
        plan = resolve(lock_doc=_lock_doc([{"name": "a"}]), entry_points=_eps("a", "stray"))
        assert [s.name for s in plan.load_order] == ["a"]
        assert any("stray" in w and "NOT be loaded" in w for w in plan.warnings)

    def test_a_disabled_plugin_is_skipped_not_failed(self):
        plan = resolve(lock_doc=_lock_doc([{"name": "a"}, {"name": "b", "enabled": False}]), entry_points=_eps("a", "b"))
        assert [s.name for s in plan.load_order] == ["a"]
        assert [s.name for s in plan.skipped] == ["b"]

    def test_an_optional_dependency_with_the_wrong_version_is_treated_as_absent(self):
        doc = _lock_doc([{"name": "pgdb", "version": "1.0.0"}, {"name": "app", "optional_requires": ["pgdb>=2.0"]}])
        plan = resolve(lock_doc=doc, entry_points=_eps("pgdb", "app"))
        assert {s.name for s in plan.load_order} == {"pgdb", "app"}
        assert any("treating 'pgdb' as absent" in w for w in plan.warnings)

    def test_an_optional_dependency_that_would_close_a_cycle_is_ordered_after_with_a_warning(self):
        doc = _lock_doc([
            {"name": "a", "requires": ["b"]},
            {"name": "b", "optional_requires": ["a"]},  # b <-opt- a would make a cycle: must not fail the boot
        ])
        plan = resolve(lock_doc=doc, entry_points=_eps("a", "b"))
        assert [s.name for s in plan.load_order] == ["b", "a"]
        assert any("optional ordering skipped" in w for w in plan.warnings)

    def test_an_absent_optional_dependency_is_fine(self):
        plan = resolve(lock_doc=_lock_doc([{"name": "a", "optional_requires": ["nobody"]}]), entry_points=_eps("a"))
        assert [s.name for s in plan.load_order] == ["a"]

    def test_load_order_is_deterministic_whatever_order_things_are_discovered_in(self):
        # neutral names on purpose: real capability names ("relay", "gateway") collide with attributes other tests leave on `arc`
        specs = [
            {"name": "xdb"}, {"name": "xrel", "requires": ["xdb"]},
            {"name": "xauth", "requires": ["xdb", "xrel"]}, {"name": "xgate", "optional_requires": ["xauth"]},
            {"name": "xadmin", "requires": ["xrel", "xgate", "xauth", "xdb"]},
        ]
        names = [s["name"] for s in specs]
        baseline = [s.name for s in resolve(lock_doc=_lock_doc(specs), entry_points=_eps(*names)).load_order]
        rng = random.Random(7)
        for _ in range(50):
            shuffled_specs, shuffled_eps = specs[:], names[:]
            rng.shuffle(shuffled_specs)
            rng.shuffle(shuffled_eps)
            order = [s.name for s in resolve(lock_doc=_lock_doc(shuffled_specs), entry_points=_eps(*shuffled_eps)).load_order]
            assert order == baseline
        assert baseline.index("xdb") < baseline.index("xrel") < baseline.index("xauth") < baseline.index("xadmin")


# --------------------------------------------------------------------------- boot under failure
class TestBootWithABrokenPlugin:
    def _good(self, name):
        return FakeEntryPoint(name, lambda k, _n=name: k.export(_n, object(), requires=(), optional_requires=()))

    def test_a_plugin_failing_after_others_registered_leaves_no_half_booted_kernel(self, project: Path):
        write_lock(project, [{"name": "first"}, {"name": "second", "requires": ["first"]}, {"name": "third", "requires": ["second"]}])

        def second(kernel):
            raise RuntimeError("second blew up mid-boot")

        eps = [self._good("first"), FakeEntryPoint("second", second), self._good("third")]
        with pytest.raises(BootError, match="second blew up"):
            boot(project_root=project, entry_points=eps)
        assert _state.get_kernel() is None
        assert not hasattr(arc, "first") or arc.__dict__.get("first") is None

    def test_after_the_fix_the_very_next_boot_works_and_loads_everything(self, project: Path):
        write_lock(project, [{"name": "first"}, {"name": "second", "requires": ["first"]}])

        def broken(kernel):
            raise ValueError("bad config")

        with pytest.raises(BootError):
            boot(project_root=project, entry_points=[self._good("first"), FakeEntryPoint("second", broken)])

        kernel = boot(project_root=project, entry_points=[self._good("first"), FakeEntryPoint("second", lambda k: k.export("second", object(), requires=("first",)))])
        assert kernel.has("first") and kernel.has("second")

    def test_an_import_error_in_the_plugin_package_is_a_boot_error_that_names_the_plugin(self, project: Path):
        class Unimportable:
            name, value = "p", "pkg.missing:register"

            def load(self):
                raise ImportError("No module named 'pkg.missing'")

        write_lock(project, [{"name": "p"}])
        with pytest.raises(BootError, match="could not import plugin 'p'"):
            boot(project_root=project, entry_points=[Unimportable()])
        assert _state.get_kernel() is None

    def test_a_plugin_raising_baseexception_subclass_style_errors_is_still_reported(self, project: Path):
        def register(kernel):
            raise KeyError("missing setting")

        write_lock(project, [{"name": "p"}])
        with pytest.raises(BootError):
            boot(project_root=project, entry_points=[FakeEntryPoint("p", register)])

    def test_a_cycle_in_the_lock_fails_boot_before_any_plugin_code_runs(self, project: Path):
        ran = []
        write_lock(project, [{"name": "a", "requires": ["b"]}, {"name": "b", "requires": ["a"]}])
        eps = [FakeEntryPoint(n, lambda k, _n=n: ran.append(_n)) for n in ("a", "b")]
        with pytest.raises(ResolutionError):
            boot(project_root=project, entry_points=eps)
        assert ran == []

    def test_a_plugin_exporting_a_second_capability_is_refused(self, project: Path):
        def register(kernel):
            kernel.export("p", object())
            kernel.export("extra", object())

        write_lock(project, [{"name": "p"}])
        with pytest.raises(Exception, match="second capability"):
            boot(project_root=project, entry_points=[FakeEntryPoint("p", register)])
        assert _state.get_kernel() is None

    def test_a_disabled_plugin_is_never_imported(self, project: Path):
        class Tripwire:
            name, value = "off", "pkg:register"

            def load(self):
                raise AssertionError("a disabled plugin's code must not be loaded")

        write_lock(project, [{"name": "on"}, {"name": "off", "enabled": False}])
        kernel = boot(project_root=project, entry_points=[self._good("on"), Tripwire()])
        assert kernel.has("on") and not kernel.has("off")


class TestCorruptLockFile:
    @pytest.mark.parametrize("content", ["[plugins\nbroken = ", "[[[[", "plugins = 5"])
    def test_a_corrupt_or_wrongly_shaped_lock_fails_boot_rather_than_booting_with_no_plugins(self, project: Path, content: str):
        (project / ".arc" / "plugins.lock").write_text(content)
        with pytest.raises(Exception):
            boot(project_root=project, entry_points=[])
        assert _state.get_kernel() is None

    def test_an_empty_lock_boots_with_no_plugins(self, project: Path):
        (project / ".arc" / "plugins.lock").write_text("")
        assert boot(project_root=project, entry_points=[]) is not None


# --------------------------------------------------------------------------- registry
def _write_plugin(root: Path, name: str, body: str) -> None:
    (root / name).mkdir(parents=True)
    (root / name / "plugin.toml").write_text(body)


class TestDiscoverAndManifests:
    def test_a_missing_plugins_directory_is_a_clear_error(self, tmp_path: Path):
        with pytest.raises(RegistryError, match="not found"):
            discover_plugins(tmp_path / "nope")

    def test_discovery_ignores_files_and_dirs_without_a_manifest_and_is_sorted(self, tmp_path: Path):
        _write_plugin(tmp_path, "zeta", '[plugin]\nname = "zeta"\n')
        _write_plugin(tmp_path, "alpha", '[plugin]\nname = "alpha"\nversion = "1.2.3"\n')
        (tmp_path / "stray.txt").write_text("x")
        (tmp_path / "empty_dir").mkdir()
        found = discover_plugins(tmp_path)
        assert [m.name for m in found] == ["alpha", "zeta"]
        assert found[0].version == "1.2.3" and found[1].version == "0.0.0"  # documented default
        assert found[1].capability == "zeta"  # capability defaults to the name

    def test_only_selects_one_plugin_and_complains_when_it_is_absent(self, tmp_path: Path):
        _write_plugin(tmp_path, "a", '[plugin]\nname = "a"\n')
        assert [m.name for m in discover_plugins(tmp_path, only="a")] == ["a"]
        with pytest.raises(RegistryError, match="No plugin named 'b'"):
            discover_plugins(tmp_path, only="b")

    @pytest.mark.parametrize(
        ("body", "match"),
        [('[other]\nx = 1\n', "missing a \\[plugin\\] section"), ('[plugin]\nversion = "1"\n', "missing 'name'")],
    )
    def test_a_manifest_missing_required_parts_is_refused(self, tmp_path: Path, body: str, match: str):
        _write_plugin(tmp_path, "bad", body)
        with pytest.raises(RegistryError, match=match):
            read_manifest(tmp_path / "bad" / "plugin.toml")

    def test_requires_entries_and_title_are_read(self, tmp_path: Path):
        _write_plugin(tmp_path, "m", '[plugin]\nname = "m"\ntitle = "Mailer"\nrequires = ["pgdb>=1"]\noptional_requires = ["redix"]\n')
        m = read_manifest(tmp_path / "m" / "plugin.toml")
        assert m.title == "Mailer" and m.requires == ["pgdb>=1"] and m.optional_requires == ["redix"]


class TestValidateRequires:
    def _m(self, name, version="1.0.0", requires=()):
        return PluginManifest(name=name, version=version, capability=name, requires=list(requires))

    def test_a_satisfied_set_has_no_warnings(self):
        assert validate_requires([self._m("a"), self._m("b", requires=["a>=1"])]) == []

    def test_a_missing_capability_is_reported(self):
        (w,) = validate_requires([self._m("b", requires=["a"])])
        assert "requires capability `a`" in w

    def test_an_unsatisfied_pin_is_reported_with_both_versions(self):
        (w,) = validate_requires([self._m("a", "1.0.0"), self._m("b", requires=["a>=2"])])
        assert "a>=2" in w and "1.0.0" in w

    def test_an_invalid_entry_is_reported_not_raised(self):
        (w,) = validate_requires([self._m("a"), self._m("b", requires=["a>>>"])])
        assert "invalid requires entry" in w

    def test_a_subset_can_be_checked_against_a_wider_universe(self):
        a, b = self._m("a"), self._m("b", requires=["a"])
        assert validate_requires([b]) != []
        assert validate_requires([b], universe=[a, b]) == []


class TestLockFile:
    def test_merge_preserves_enabled_and_adds_new_plugins_enabled(self):
        doc = _lock_doc([{"name": "a", "enabled": False}])
        merge_manifests_into_lock(doc, [PluginManifest("a", "2.0.0", "a"), PluginManifest("b", "1.0.0", "b")])
        assert doc["plugins"]["a"]["enabled"] is False and doc["plugins"]["a"]["version"] == "2.0.0"
        assert doc["plugins"]["b"]["enabled"] is True

    def test_a_scoped_merge_leaves_other_entries_untouched(self):
        doc = _lock_doc([{"name": "a", "version": "1.0.0"}, {"name": "b", "version": "1.0.0"}])
        merge_manifests_into_lock(doc, [PluginManifest("a", "9.9.9", "a")])
        assert doc["plugins"]["b"]["version"] == "1.0.0"

    def test_set_enabled_on_an_unknown_plugin_lists_what_is_known(self):
        with pytest.raises(RegistryError, match=r"Known plugins: \['a'\]"):
            set_enabled(_lock_doc([{"name": "a"}]), "zzz", False)
        with pytest.raises(RegistryError, match="none"):
            set_enabled(tomlkit.document(), "zzz", False)

    def test_save_then_load_round_trips_and_list_plugins_reads_it(self, tmp_path: Path):
        path = tmp_path / "plugins.lock"
        save_lock(path, _lock_doc([{"name": "a", "requires": ["b"]}, {"name": "b"}]))
        assert [n for n, _ in list_plugins(load_lock(path))] == ["a", "b"]

    def test_a_missing_lock_loads_as_an_empty_plugin_table(self, tmp_path: Path):
        assert list(load_lock(tmp_path / "absent.lock")["plugins"]) == []
