"""`arc deploy dev` on macOS — the same one-process-per-job layout as the systemd units, as launchd
LaunchAgents (arc/deploy_launchd.py, arc/deploy.py).

launchctl is faked (a dictionary of loaded / disabled services) so the suite runs anywhere; the last class
drives the REAL launchd on a Mac and is opt-in (`ARC_TEST_LAUNCHD=1`), since it loads and unloads jobs in
the user's own session.
"""

from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from arc import cli, deploy, deploy_launchd, events, sizing, status
from arc.deploy import Scope, SplitSpec
from arc.settings import SettingsManager

from .test_deploy_sizing import write_lock

SPEC = SplitSpec(
    project_root=Path("/Users/me/shop"),
    arc_bin="/Users/me/shop/.venv/bin/arc",
    host="127.0.0.1",
    port=8001,
    log_socket=Path("/Users/me/shop/.arc/runtime/log.sock"),
    gateway_workers=2,
    queue_workers={"default": 1, "mail": 2},
    scheduler=True,
)
BASE = "arc-shop"


class FakeLaunchd:
    """A launchctl that keeps the state a real one would: loaded services and the enable overrides."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.dir = tmp_path / "LaunchAgents"
        self.scope = Scope("user", self.dir, ("launchctl",), "", kind="launchd")
        self.calls: list[tuple[str, ...]] = []
        self.loaded: dict[str, str] = {}  # label -> `launchctl print` text
        self.overrides: dict[str, bool] = {}  # label -> disabled
        monkeypatch.setattr(deploy_launchd, "_run", self._run)
        monkeypatch.setattr(deploy_launchd, "domain", lambda: "gui/501")

    def _run(self, *args: str, capture: bool = True) -> subprocess.CompletedProcess:
        self.calls.append(args)
        verb, rest = args[0], args[1:]
        label = rest[-1].split("/", 2)[-1] if rest and rest[-1].startswith("gui/") else None
        ok = subprocess.CompletedProcess(args, 0, "", "")
        if verb == "disable":
            self.overrides[label] = True
        elif verb == "enable":
            self.overrides[label] = False
        elif verb == "bootstrap":
            name = Path(rest[-1]).stem
            if self.overrides.get(name):
                return subprocess.CompletedProcess(args, 5, "", "Bootstrap failed: 5: Input/output error")
            self.loaded[name] = "\tstate = running\n\tpid = 4242\n\truns = 1\n"
        elif verb == "bootout":
            self.loaded.pop(label, None)
        elif verb == "print-disabled":
            out = "".join(f'\t"{k}" => {"disabled" if v else "enabled"}\n' for k, v in self.overrides.items())
            return subprocess.CompletedProcess(args, 0, "disabled services = {\n" + out + "}\n", "")
        elif verb == "print":
            if label not in self.loaded:
                return subprocess.CompletedProcess(args, 113, "", "Could not find service")
            return subprocess.CompletedProcess(args, 0, f"gui/501/{label} = {{\n{self.loaded[label]}}}\n", "")
        elif verb == "kickstart":
            if label not in self.loaded:
                return subprocess.CompletedProcess(args, 113, "", "")
        return ok

    def names(self) -> set[str]:
        return {p.name for p in self.dir.glob("*.plist")} if self.dir.exists() else set()


@pytest.fixture
def launchd(tmp_path, monkeypatch) -> FakeLaunchd:
    return FakeLaunchd(tmp_path, monkeypatch)


def spec_in(tmp_path: Path, **changes) -> SplitSpec:
    return SplitSpec(**{**SPEC.__dict__, "project_root": tmp_path / "shop", **changes})


def install(launchd: FakeLaunchd, spec: SplitSpec, *, enable: bool, base: str = BASE):
    return deploy.install_split(base=base, spec=spec, scope=launchd.scope, enable=enable)


class TestGeneratedPlists:
    def plists(self, spec: SplitSpec = SPEC) -> dict[str, dict]:
        return {n: plistlib.loads(t.encode()) for n, t in deploy.split_plist_texts(BASE, spec).items()}

    def test_one_plist_per_process_with_no_target(self):
        assert list(self.plists()) == [
            "arc-shop-logs.plist",
            "arc-shop-gateway.plist",
            "arc-shop-worker-default-1.plist",
            "arc-shop-worker-mail-1.plist",
            "arc-shop-worker-mail-2.plist",
            "arc-shop-scheduler.plist",
        ]

    def test_the_processes_are_exactly_the_ones_the_systemd_units_run(self):
        units = [n for n in deploy.split_unit_names(BASE, SPEC) if n.endswith(".service")]
        assert [n[: -len(".service")] for n in units] == [n[: -len(".plist")] for n in self.plists()]

    def test_every_job_starts_at_login_and_is_restarted_when_it_dies(self):
        for name, data in self.plists().items():
            assert data["Label"] == name[: -len(".plist")]
            assert data["RunAtLoad"] is True and data["KeepAlive"] is True, name
            assert data["ThrottleInterval"] == 3 and data["ExitTimeOut"] == 30, name
            assert data["WorkingDirectory"] == str(SPEC.project_root)

    def test_commands_roles_and_log_socket_match_the_systemd_units(self):
        plists = self.plists()
        gateway = plists["arc-shop-gateway.plist"]
        assert gateway["ProgramArguments"] == [
            SPEC.arc_bin, "gateway", "serve", "--host", "127.0.0.1", "--port", "8001", "--workers", "2",
        ]
        assert gateway["EnvironmentVariables"]["ARC_PROCESS_ROLE"] == sizing.ROLE_GATEWAY
        assert gateway["EnvironmentVariables"]["ARC_LOG_SOCKET"] == str(SPEC.log_socket)
        assert "ARC_PROCESS_ROLE" not in plists["arc-shop-logs.plist"]["EnvironmentVariables"]
        assert plists["arc-shop-scheduler.plist"]["ProgramArguments"][1:] == ["lineup", "scheduler", "--queues", "default,mail"]

    def test_the_path_reaches_the_venv_and_homebrew_because_launchd_starts_with_almost_none(self):
        path = self.plists()["arc-shop-gateway.plist"]["EnvironmentVariables"]["PATH"].split(":")
        assert path[0] == "/Users/me/shop/.venv/bin" and "/opt/homebrew/bin" in path and "/usr/bin" in path

    def test_output_goes_to_a_log_file_in_the_project(self):
        data = self.plists()["arc-shop-worker-mail-2.plist"]
        assert data["StandardOutPath"] == data["StandardErrorPath"] == "/Users/me/shop/logs/launchd-worker-mail-2.log"

    def test_a_project_path_with_a_space_survives(self):
        spec = SplitSpec(**{**SPEC.__dict__, "arc_bin": "/Users/me/My Apps/shop/.venv/bin/arc"})
        assert self.plists(spec)["arc-shop-gateway.plist"]["ProgramArguments"][0] == "/Users/me/My Apps/shop/.venv/bin/arc"


class TestInstall:
    def test_without_enable_it_writes_files_and_keeps_new_jobs_from_loading_at_login(self, launchd, tmp_path):
        spec = spec_in(tmp_path)
        written = install(launchd, spec, enable=False)
        names = set(deploy.split_plist_texts(BASE, spec))
        assert {p.name for p in written} == names == launchd.names()
        assert (spec.project_root / "logs").is_dir()
        assert launchd.loaded == {}  # nothing started
        assert set(launchd.overrides) == {n[:-6] for n in names} and all(launchd.overrides.values())
        assert not any(c[0] in ("bootstrap", "bootout", "kickstart") for c in launchd.calls)

    def test_rerunning_without_enable_never_disables_what_the_operator_enabled(self, launchd, tmp_path):
        spec = spec_in(tmp_path)
        install(launchd, spec, enable=True)
        launchd.calls.clear()
        install(launchd, spec, enable=False)
        assert not any(c[0] in ("disable", "bootout") for c in launchd.calls)
        assert not any(launchd.overrides.values()) and len(launchd.loaded) == 6

    def test_with_enable_every_process_is_enabled_and_loaded(self, launchd, tmp_path):
        spec = spec_in(tmp_path)
        install(launchd, spec, enable=True)
        assert set(launchd.loaded) == {n[:-6] for n in deploy.split_plist_texts(BASE, spec)}
        assert not any(launchd.overrides.values())

    def test_enabling_a_previously_disabled_deployment_overrides_the_disable(self, launchd, tmp_path):
        spec = spec_in(tmp_path)
        install(launchd, spec, enable=False)
        install(launchd, spec, enable=True)
        assert len(launchd.loaded) == 6

    def test_rerunning_with_enable_reloads_so_new_content_is_read(self, launchd, tmp_path):
        spec = spec_in(tmp_path)
        install(launchd, spec, enable=True)
        launchd.calls.clear()
        install(launchd, spec, enable=True)
        verbs = [c[0] for c in launchd.calls]
        assert verbs.count("bootout") == 6 and verbs.count("bootstrap") == 6

    def test_jobs_of_an_older_bigger_deployment_are_unloaded_and_removed_on_enable(self, launchd, tmp_path):
        install(launchd, spec_in(tmp_path, queue_workers={"default": 1, "mail": 4}), enable=True)
        spec = spec_in(tmp_path)
        install(launchd, spec, enable=True)
        assert launchd.names() == set(deploy.split_plist_texts(BASE, spec))
        assert "arc-shop-worker-mail-4" not in launchd.loaded and len(launchd.loaded) == 6

    def test_stale_jobs_are_left_alone_when_not_enabling(self, launchd, tmp_path):
        install(launchd, spec_in(tmp_path, queue_workers={"default": 1, "mail": 4}), enable=False)
        install(launchd, spec_in(tmp_path), enable=False)
        assert "arc-shop-worker-mail-4.plist" in launchd.names()

    def test_another_projects_agents_are_never_touched(self, launchd, tmp_path):
        other = SplitSpec(**{**SPEC.__dict__, "project_root": tmp_path / "blog", "queue_workers": {"default": 3}})
        install(launchd, other, enable=True, base="arc-blog")
        (launchd.dir / "com.someone.else.plist").write_bytes(plistlib.dumps({"Label": "com.someone.else"}))
        launchd.calls.clear()
        install(launchd, spec_in(tmp_path), enable=True)
        assert "com.someone.else.plist" in launchd.names()
        assert {n for n in launchd.names() if n.startswith("arc-blog")} == set(deploy.split_plist_texts("arc-blog", other))
        assert not any(c[0] == "bootout" and "arc-blog" in c[-1] for c in launchd.calls)

    def test_a_launchctl_failure_becomes_a_deploy_error(self, launchd, tmp_path, monkeypatch):
        spec = spec_in(tmp_path)
        launchd.overrides = {}
        monkeypatch.setattr(deploy_launchd, "_must", lambda *a: (_ for _ in ()).throw(deploy_launchd.LaunchdError("boom")))
        with pytest.raises(deploy.DeployError, match="boom"):
            install(launchd, spec, enable=True)


class TestReadingBack:
    def test_the_deployment_is_read_from_the_plists(self, launchd, tmp_path):
        spec = spec_in(tmp_path)
        install(launchd, spec, enable=False)
        (found,) = deploy.read_deployments(spec.project_root, scopes=[launchd.scope])
        assert found.base == BASE and found.target == "arc-shop.target" and found.scope.kind == "launchd"
        roles = sorted(u.role for u in found.units)
        assert roles == ["gateway", "logs", "scheduler", "worker", "worker", "worker"]
        gw = next(u for u in found.units if u.role == "gateway")
        assert (gw.workers, gw.host, gw.port) == (2, "127.0.0.1", 8001)
        assert deploy.deployed_worker_queues(spec.project_root, scopes=[launchd.scope]) == {"default", "mail"}

    def test_another_project_and_foreign_plists_are_ignored(self, launchd, tmp_path):
        install(launchd, spec_in(tmp_path), enable=False)
        (launchd.dir / "junk.plist").write_text("not a plist")
        (launchd.dir / "com.apple.thing.plist").write_bytes(plistlib.dumps({"Label": "x", "ProgramArguments": ["/bin/ls"]}))
        assert deploy.read_deployments(tmp_path / "elsewhere", scopes=[launchd.scope]) == []

    def test_unit_states_come_from_launchctl_print(self, launchd, tmp_path):
        spec = spec_in(tmp_path)
        install(launchd, spec, enable=True)
        launchd.loaded["arc-shop-worker-mail-1"] = "\tstate = waiting\n\truns = 4\n\tlast exit code = 1\n"
        launchd.loaded["arc-shop-gateway"] = "\tstate = running\n\tpid = 99\n\truns = 3\n"
        del launchd.loaded["arc-shop-scheduler"]
        names = [*deploy.split_plist_texts(BASE, spec), "arc-shop.target"]
        states = status.read_unit_states(launchd.scope, names)
        gw = states["arc-shop-gateway.plist"]
        assert (gw.active_state, gw.main_pid, gw.restarts, gw.running) == ("active", 99, 2, True)
        mail = states["arc-shop-worker-mail-1.plist"]
        assert (mail.active_state, mail.restarts, mail.running, mail.result) == ("activating", 3, False, "exit code 1")
        assert states["arc-shop-scheduler.plist"].active_state == "inactive"
        assert states["arc-shop.target"].active_state == "inactive"  # one is not loaded

    def test_the_target_is_active_when_everything_is_loaded(self, launchd, tmp_path):
        spec = spec_in(tmp_path)
        install(launchd, spec, enable=True)
        states = status.read_unit_states(launchd.scope, [*deploy.split_plist_texts(BASE, spec), "arc-shop.target"])
        assert states["arc-shop.target"].active_state == "active"


class TestRestart:
    def test_the_restart_command_is_arc_itself_because_kickstart_takes_one_job(self, launchd):
        cmd = deploy.restart_command(launchd.scope, base=BASE, arc_bin="/Users/me/shop/.venv/bin/arc")
        assert cmd == "/Users/me/shop/.venv/bin/arc deploy restart --name arc-shop"

    def test_a_path_with_a_space_is_quoted_so_it_survives_the_direct_exec(self, launchd):
        cmd = deploy.restart_command(launchd.scope, base=BASE, arc_bin="/Users/me/My Apps/arc")
        assert cli._restart_argv(cmd)[:1] == ["/Users/me/My Apps/arc"]

    def test_linux_restart_commands_are_unchanged(self):
        assert deploy.restart_command(deploy.user_scope(), base=BASE, arc_bin="/x/arc") == "systemctl --user restart arc-shop.target"
        assert deploy.restart_command(deploy.system_scope("u", "g"), base=BASE, arc_bin="/x/arc") == "sudo systemctl restart arc-shop.target"

    def test_every_loaded_job_is_kickstarted(self, launchd, tmp_path):
        spec = spec_in(tmp_path)
        install(launchd, spec, enable=True)
        (found,) = deploy.read_deployments(spec.project_root, scopes=[launchd.scope])
        launchd.calls.clear()
        restarted = deploy.restart_deployment(found)
        assert len(restarted) == 6
        assert [c for c in launchd.calls if c[0] == "kickstart"] == [
            ("kickstart", "-k", f"gui/501/{label}") for label in restarted
        ]

    def test_a_job_that_is_not_loaded_says_how_to_enable_it(self, launchd, tmp_path):
        spec = spec_in(tmp_path)
        install(launchd, spec, enable=False)
        (found,) = deploy.read_deployments(spec.project_root, scopes=[launchd.scope])
        with pytest.raises(deploy.DeployError, match="arc deploy dev --enable"):
            deploy.restart_deployment(found)


class TestTheCommands:
    @pytest.fixture
    def env(self, project, monkeypatch, launchd):
        monkeypatch.chdir(project)
        write_lock(project, [{"name": "gateway", "capability": "gateway"}, {"name": "lineup", "capability": "lineup"}])
        SettingsManager(project / ".arc").set("lineup_queues", "default,mail")
        monkeypatch.setattr(cli.shutil, "which", lambda name: f"/usr/bin/{name}")
        monkeypatch.setattr(cli, "_find_arc_bin", lambda: "/x/arc")
        monkeypatch.setattr(deploy, "dev_scope", lambda: launchd.scope)
        monkeypatch.setattr(deploy, "enable_linger", lambda user: pytest.fail("linger is a Linux thing"))
        none = Scope("system", launchd.dir.with_name("none"), ("launchctl",), "", kind="launchd")
        monkeypatch.setattr(deploy, "machine_scope", lambda: none)  # never this machine's own
        return project

    def test_enable_starts_everything_and_sets_an_os_specific_restart_command(self, env, launchd):
        result = CliRunner().invoke(cli.app, ["deploy", "dev", "--enable"])
        assert result.exit_code == 0, result.output
        assert len(launchd.loaded) == 5  # logs, gateway, two queue workers, scheduler
        assert SettingsManager(env / ".arc").get("restart_command") == f"/x/arc deploy restart --name arc-{env.name}"
        assert "every login" in result.output and "systemctl" not in result.output and "linger" not in result.output

    def test_without_enable_nothing_runs_and_it_says_so(self, env, launchd):
        result = CliRunner().invoke(cli.app, ["deploy", "dev"])
        assert result.exit_code == 0, result.output
        assert launchd.loaded == {} and launchd.names()
        assert "NOT enabled" in result.output and "--enable" in result.output

    def test_the_sandbox_is_skipped_with_a_note_instead_of_pretending(self, env):
        out = CliRunner().invoke(cli.app, ["deploy", "dev"]).output
        assert "no equivalent of the systemd sandbox" in out

    def test_deploy_restart_restarts_every_process(self, env, launchd):
        CliRunner().invoke(cli.app, ["deploy", "dev", "--enable"])
        launchd.calls.clear()
        result = CliRunner().invoke(cli.app, ["deploy", "restart"])
        assert result.exit_code == 0, result.output
        assert len([c for c in launchd.calls if c[0] == "kickstart"]) == len(launchd.loaded)

    def test_prod_runs_as_launch_agents_too(self, env, launchd):
        result = CliRunner().invoke(cli.app, ["deploy", "prod"])
        assert result.exit_code == 0, result.output
        assert launchd.loaded and "when you log in, not at power-on" in " ".join(result.output.split())
        assert SettingsManager(env / ".arc").get("restart_command") == f"/x/arc deploy restart --name arc-{env.name}"

    def test_deploy_site_says_it_is_linux_only_instead_of_failing_on_nginx(self, env, monkeypatch):
        monkeypatch.setattr(cli.sys, "platform", "darwin")
        monkeypatch.setattr(deploy, "require_root", lambda: pytest.fail("must stop before anything else"))
        result = CliRunner().invoke(cli.app, ["deploy", "site", "--domain", "shop.example", "--yes"])
        assert result.exit_code == 1 and "Linux only" in result.output and "deploy prod" in result.output

    def test_disable_services_unloads_and_deletes_them_all(self, env, launchd):
        CliRunner().invoke(cli.app, ["deploy", "prod"])
        other = launchd.dir / "com.example.other.plist"
        other.write_text("not ours")
        assert CliRunner().invoke(cli.app, ["disable", "services"], input="n\n").exit_code == 1
        assert launchd.loaded
        result = CliRunner().invoke(cli.app, ["disable", "services", "--yes"])
        assert result.exit_code == 0, result.output
        assert launchd.loaded == {} and launchd.names() == {other.name}

    def test_daemons_of_the_system_need_root_and_stop_a_second_set(self, env, launchd, tmp_path, monkeypatch):
        """LaunchDaemons made from our plists: root's files, the user's processes."""
        CliRunner().invoke(cli.app, ["deploy", "prod"])
        daemons = tmp_path / "LaunchDaemons"
        launchd.dir.rename(daemons)
        files = sorted(daemons.iterdir())
        launchd.loaded.clear()
        launchd.calls.clear()
        scope = Scope("system", daemons, ("launchctl",), "", kind="launchd")
        monkeypatch.setattr(deploy, "machine_scope", lambda: scope)

        result = CliRunner().invoke(cli.app, ["deploy", "prod"])
        assert result.exit_code == 1 and "sudo /x/arc disable services" in result.output and not launchd.loaded
        result = CliRunner().invoke(cli.app, ["disable", "services", "--yes"])
        assert result.exit_code == 0 and "only root can remove" in result.output and sorted(daemons.iterdir()) == files

        monkeypatch.setattr(cli.os, "geteuid", lambda: 0)
        assert CliRunner().invoke(cli.app, ["disable", "services", "--yes"]).exit_code == 0
        assert list(daemons.iterdir()) == []
        assert ("bootout", f"system/arc-{env.name}-gateway") in launchd.calls

    def test_deploy_restart_without_a_deployment_is_a_clear_error(self, env, launchd):
        result = CliRunner().invoke(cli.app, ["deploy", "restart"])
        assert result.exit_code == 1 and "deploy dev --enable" in result.output


class TestPidStartTimeOnMacOS:
    """No /proc on a Mac: the process start time comes from `ps`, so a reused pid is still told apart."""

    def fake_ps(self, monkeypatch, stdout: str, returncode: int = 0):
        monkeypatch.setattr(
            events.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, returncode, stdout, "")
        )

    def test_ps_lstart_is_parsed_into_epoch_seconds(self, monkeypatch):
        self.fake_ps(monkeypatch, "Tue Dec  9 12:10:03 2026\n")
        import time

        assert events._pid_start_time_from_ps(1) == int(time.mktime(time.strptime("2026-12-09 12:10:03", "%Y-%m-%d %H:%M:%S")))

    @pytest.mark.parametrize("out,rc", [("", 1), ("garbage\n", 0), ("", 0)])
    def test_anything_ps_cannot_answer_is_none(self, monkeypatch, out, rc):
        self.fake_ps(monkeypatch, out, rc)
        assert events._pid_start_time_from_ps(1) is None

    def test_a_missing_ps_is_none(self, monkeypatch):
        def boom(*a, **kw):
            raise FileNotFoundError("ps")

        monkeypatch.setattr(events.subprocess, "run", boom)
        assert events._pid_start_time_from_ps(1) is None

    def test_darwin_falls_back_to_ps_when_there_is_no_proc(self, monkeypatch):
        monkeypatch.setattr(events.sys, "platform", "darwin")
        monkeypatch.setattr(events.Path, "read_text", lambda self, *a, **k: (_ for _ in ()).throw(FileNotFoundError()))
        monkeypatch.setattr(events, "_pid_start_time_from_ps", lambda pid: 12345)
        assert events._pid_start_time(7) == 12345

    def test_linux_without_proc_still_answers_none(self, monkeypatch):
        monkeypatch.setattr(events.sys, "platform", "linux")
        monkeypatch.setattr(events.Path, "read_text", lambda self, *a, **k: (_ for _ in ()).throw(FileNotFoundError()))
        monkeypatch.setattr(events, "_pid_start_time_from_ps", lambda pid: pytest.fail("ps is for macOS only"))
        assert events._pid_start_time(7) is None

    @pytest.mark.skipif(sys.platform != "darwin", reason="needs a real macOS ps")
    def test_a_real_process_has_a_stable_start_time(self):
        first = events._pid_start_time(os.getpid())
        assert first is not None and first == events._pid_start_time(os.getpid())


@pytest.mark.skipif(
    sys.platform != "darwin" or os.environ.get("ARC_TEST_LAUNCHD") != "1",
    reason="drives the real launchd: macOS only, and opt-in with ARC_TEST_LAUNCHD=1",
)
class TestRealLaunchd:
    def test_enable_runs_the_jobs_restart_replaces_them_and_cleanup_removes_them(self, tmp_path):
        import time
        import uuid

        fake_arc = tmp_path / "arc"
        fake_arc.write_text("#!/bin/sh\nexec sleep 300\n")
        fake_arc.chmod(0o755)
        base = f"arc-pytest-{uuid.uuid4().hex[:8]}"
        spec = SplitSpec(**{**SPEC.__dict__, "project_root": tmp_path / "proj", "arc_bin": str(fake_arc),
                            "gateway_workers": None, "queue_workers": {"q": 1}, "scheduler": False})
        scope = Scope("user", tmp_path / "LaunchAgents", ("launchctl",), "", kind="launchd")
        names = [n for n in deploy.split_plist_texts(base, spec)]
        labels = [deploy_launchd.label_of(n) for n in names]
        try:
            deploy.install_split(base=base, spec=spec, scope=scope, enable=True)
            time.sleep(1.5)
            (found,) = deploy.read_deployments(spec.project_root, scopes=[scope])
            before = status.read_unit_states(scope, [*(u.name for u in found.units), found.target])
            assert all(before[u.name].running for u in found.units) and before[found.target].active_state == "active"
            deploy.restart_deployment(found)
            time.sleep(1.5)
            after = status.read_unit_states(scope, [u.name for u in found.units])
            assert all(after[n].running and after[n].main_pid != before[n].main_pid for n in after)
        finally:
            for label in labels:
                deploy_launchd.stop(label)
                deploy_launchd._run("enable", f"{deploy_launchd.domain()}/{label}")
        assert not any(deploy_launchd.is_loaded(label) for label in labels)


class TestStatusWording:
    def test_status_says_launchagents_not_systemd_units(self, launchd, tmp_path, capsys):
        spec = spec_in(tmp_path)
        install(launchd, spec, enable=True)
        (found,) = deploy.read_deployments(spec.project_root, scopes=[launchd.scope])
        states = status.read_unit_states(launchd.scope, [found.target, *(u.name for u in found.units)])
        report = status.build_report(
            found, states, status.Counter(), desired=None, desired_has_queue_list=False, sources={},
            log_writer_answers=True, restart_command=None,
        )
        assert report.manager == "launchd" and "manager" not in report.to_dict()["deployment"]
        status.render(report)
        out = capsys.readouterr().out
        assert "per-user LaunchAgents" in out and "systemd" not in out
