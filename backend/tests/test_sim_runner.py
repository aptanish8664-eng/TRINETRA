"""app/sim_runner.py: the WSL, local and SSH runners. The subprocess layer is always mocked: nothing here starts wsl.exe, ssh or a tool."""
from __future__ import annotations

import shlex
import subprocess

import pytest

from app import sim_runner
from app.sim_runner import (FLEET_MANAGER_TOOL, MISSION_EXECUTOR_TOOL, LocalRunner, SimRunnerConfigError, SimSettings, SshRunner, WslRunner,
                            check_simulator, default_backend, format_report, make_runner, parse_probe)
from app.telemetry import fleet_manager, mission_executor
from app.telemetry.fleet_manager import build_fleet_manager_command, invoke_fleet_manager
from app.telemetry.mission_executor import build_batch_command, build_executor_command, invoke_mission_executor


class FakeRun:
    """Records each call and answers with a fixed CompletedProcess (or raises)."""

    def __init__(self, stdout: str = "", returncode: int = 0, raises: BaseException | None = None):
        self.calls: list[tuple[list[str], dict]] = []
        self.stdout, self.returncode, self.raises = stdout, returncode, raises

    def __call__(self, command, **kwargs):
        self.calls.append((command, kwargs))
        if self.raises is not None:
            raise self.raises
        return subprocess.CompletedProcess(command, self.returncode, stdout=self.stdout, stderr="")


def settings(**env: str) -> SimSettings:
    return SimSettings.from_env(env, os_name="posix", platform="linux")


# --- choosing the backend ----------------------------------------------------------------------------------------------------------

def test_default_backend_is_wsl_on_windows_ssh_on_macos_and_local_on_linux():
    assert default_backend("nt", "win32") == "wsl"
    assert default_backend("posix", "darwin") == "ssh"
    assert default_backend("posix", "linux") == "local"


def test_with_nothing_set_on_windows_the_settings_are_todays_values():
    found = SimSettings.from_env({}, os_name="nt", platform="win32")
    assert (found.backend, found.wsl_distro, found.tools_dir, found.px4_root, found.python) == (
        "wsl", "Ubuntu", "/mnt/d/TRINETRA/backend/tools", "/home/apt8055/uav-sim/PX4-Autopilot", "python3")


def test_the_backend_setting_wins_over_the_platform_default_and_bad_values_are_refused():
    assert SimSettings.from_env({"TRINETRA_SIM_BACKEND": "LOCAL"}, os_name="nt", platform="win32").backend == "local"
    with pytest.raises(SimRunnerConfigError, match="TRINETRA_SIM_BACKEND"):
        settings(TRINETRA_SIM_BACKEND="docker")


@pytest.mark.parametrize("name, value", [
    ("TRINETRA_SIM_SSH_HOST", "-oProxyCommand=evil"), ("TRINETRA_SIM_SSH_HOST", "host; rm -rf /"), ("TRINETRA_SIM_SSH_HOST", "a b"),
    ("TRINETRA_PX4_ROOT", "/home/x/PX4; reboot"), ("TRINETRA_SIM_TOOLS_DIR", "$(whoami)"), ("TRINETRA_SIM_PYTHON", "python3 -c x"),
    ("TRINETRA_SIM_SSH_PORT", "0"), ("TRINETRA_SIM_SSH_PORT", "22x"), ("TRINETRA_WSL_DISTRO", "Ubuntu --exec sh"), ("TRINETRA_GZ_BIN_DIR", "/a`b`"),
])
def test_settings_that_could_become_options_or_shell_text_are_refused(name, value):
    with pytest.raises(SimRunnerConfigError, match=name):
        settings(**{"TRINETRA_SIM_BACKEND": "ssh", "TRINETRA_SIM_SSH_HOST": "vm", name: value})


def test_ssh_needs_a_host():
    with pytest.raises(SimRunnerConfigError, match="TRINETRA_SIM_SSH_HOST"):
        make_runner(settings(TRINETRA_SIM_BACKEND="ssh"))


# --- the three runners ----------------------------------------------------------------------------------------------------------------

def test_wsl_runner_builds_exactly_todays_command():
    runner = make_runner(SimSettings.from_env({}, os_name="nt", platform="win32"))
    assert isinstance(runner, WslRunner)
    assert runner.tool_command(FLEET_MANAGER_TOOL, ["status", "--px4-root", runner.px4_root]) == [
        "wsl.exe", "--distribution", "Ubuntu", "--exec", "python3", "/mnt/d/TRINETRA/backend/tools/wsl_fleet_manager.py",
        "status", "--px4-root", "/home/apt8055/uav-sim/PX4-Autopilot"]


def test_wsl_runner_reads_distro_paths_and_python_from_the_environment():
    runner = make_runner(SimSettings.from_env({"TRINETRA_WSL_DISTRO": "Ubuntu-24.04", "TRINETRA_SIM_TOOLS_DIR": "/mnt/e/T/backend/tools",
                                               "TRINETRA_PX4_ROOT": "/home/u/PX4-Autopilot"}, os_name="nt", platform="win32"))
    assert runner.tool_command(MISSION_EXECUTOR_TOOL, ["status"])[:6] == [
        "wsl.exe", "--distribution", "Ubuntu-24.04", "--exec", "python3", "/mnt/e/T/backend/tools/wsl_mission_executor.py"]
    assert runner.px4_binary == "/home/u/PX4-Autopilot/build/px4_sitl_default/bin/px4"


def test_local_runner_runs_the_tool_directly_with_no_prefix():
    runner = make_runner(settings(TRINETRA_SIM_BACKEND="local", TRINETRA_SIM_TOOLS_DIR="/opt/trinetra/tools", TRINETRA_SIM_PYTHON="/usr/bin/python3",
                                  TRINETRA_PX4_ROOT="/opt/PX4-Autopilot"))
    assert isinstance(runner, LocalRunner)
    assert runner.tool_command(FLEET_MANAGER_TOOL, ["inventory"]) == ["/usr/bin/python3", "/opt/trinetra/tools/wsl_fleet_manager.py", "inventory"]


def test_local_runner_defaults_to_this_checkout_and_this_python():
    runner = make_runner(settings(TRINETRA_SIM_BACKEND="local"))
    assert runner.settings.tools_dir == sim_runner.LOCAL_DEFAULT_TOOLS_DIR and runner.settings.tools_dir.endswith("backend/tools")
    assert runner.settings.python == sim_runner.sys.executable


def test_ssh_runner_quotes_the_command_into_one_remote_argument():
    runner = make_runner(settings(TRINETRA_SIM_BACKEND="ssh", TRINETRA_SIM_SSH_HOST="ubuntu@trinetra-vm"))
    assert isinstance(runner, SshRunner)
    command = runner.tool_command(FLEET_MANAGER_TOOL, ["start", "--home-lat=-33.5000000", "--count", "2"])
    assert command[0] == "ssh" and "-T" in command and "BatchMode=yes" in command
    host_at = command.index("ubuntu@trinetra-vm")
    assert command[host_at + 1] == "--" and len(command) == host_at + 3            # options, host, --, ONE quoted remote command
    assert shlex.split(command[-1]) == ["python3", "/home/ubuntu/Trinetra_Mac/backend/tools/wsl_fleet_manager.py",
                                        "start", "--home-lat=-33.5000000", "--count", "2"]


def test_ssh_runner_keeps_hostile_looking_text_as_one_literal_argument():
    runner = make_runner(settings(TRINETRA_SIM_BACKEND="ssh", TRINETRA_SIM_SSH_HOST="vm"))
    remote = runner.tool_command(FLEET_MANAGER_TOOL, ["status", "a; rm -rf / $(x) `y`"])[-1]
    assert shlex.split(remote)[-1] == "a; rm -rf / $(x) `y`"


def test_ssh_runner_options_port_key_and_shared_connection():
    runner = make_runner(settings(TRINETRA_SIM_BACKEND="ssh", TRINETRA_SIM_SSH_HOST="vm", TRINETRA_SIM_SSH_PORT="2222", TRINETRA_SIM_SSH_KEY="~/.ssh/trinetra_vm"))
    options = runner.ssh_options()
    assert options[options.index("-p") + 1] == "2222" and options[options.index("-i") + 1] == "~/.ssh/trinetra_vm"
    assert "ControlMaster=auto" in options
    plain = make_runner(settings(TRINETRA_SIM_BACKEND="ssh", TRINETRA_SIM_SSH_HOST="vm", TRINETRA_SIM_SSH_CONTROL="off"))
    assert "ControlMaster=auto" not in plain.ssh_options() and "-p" not in plain.ssh_options() and "-i" not in plain.ssh_options()


def test_gz_bin_dir_is_put_first_on_path_only_when_set():
    runner = make_runner(settings(TRINETRA_SIM_BACKEND="local", TRINETRA_SIM_PYTHON="python3", TRINETRA_SIM_TOOLS_DIR="/t", TRINETRA_GZ_BIN_DIR="/opt/homebrew/bin"))
    assert runner.tool_command(FLEET_MANAGER_TOOL, ["status"]) == [
        "sh", "-c", 'PATH="$0:$PATH"; export PATH; exec "$@"', "/opt/homebrew/bin", "python3", "/t/wsl_fleet_manager.py", "status"]
    wsl = make_runner(SimSettings.from_env({}, os_name="nt", platform="win32"))
    assert "sh" not in wsl.tool_command(FLEET_MANAGER_TOOL, ["status"])


def test_unknown_tools_and_non_string_arguments_are_refused():
    runner = make_runner(settings(TRINETRA_SIM_BACKEND="local"))
    with pytest.raises(ValueError):
        runner.tool_command("bash", [])
    with pytest.raises(TypeError):
        runner.tool_command(FLEET_MANAGER_TOOL, ["status", 3])  # type: ignore[list-item]


@pytest.mark.parametrize("env", [{"TRINETRA_SIM_BACKEND": "wsl"}, {"TRINETRA_SIM_BACKEND": "local"},
                                 {"TRINETRA_SIM_BACKEND": "ssh", "TRINETRA_SIM_SSH_HOST": "vm"}])
def test_every_runner_runs_an_argv_list_without_a_shell_and_passes_input_through(env):
    runner = make_runner(settings(**env))
    fake = FakeRun(stdout='{"ok": true}\n')
    command = runner.tool_command(MISSION_EXECUTOR_TOOL, ["start", "--instance", "0"])
    result = runner.run(command, timeout=7, runner=fake, input='{"items": []}')
    assert result.stdout == '{"ok": true}\n'
    called, kwargs = fake.calls[0]
    assert called == command and kwargs == {"capture_output": True, "text": True, "timeout": 7, "check": False, "input": '{"items": []}'}
    assert "shell" not in kwargs
    with pytest.raises(ValueError):
        runner.run("wsl.exe status", timeout=1, runner=fake)  # type: ignore[arg-type]


# --- the adapters go through the runner ------------------------------------------------------------------------------------------------

def test_with_the_wsl_runner_the_adapters_build_the_same_commands_as_before():
    # conftest pins TRINETRA_SIM_BACKEND=wsl for every test
    assert build_fleet_manager_command("status")[:7] == ["wsl.exe", "--distribution", "Ubuntu", "--exec", "python3",
                                                         "/mnt/d/TRINETRA/backend/tools/wsl_fleet_manager.py", "status"]
    assert build_executor_command("abort", instance=1, execution_id="b" * 32) == [
        "wsl.exe", "--distribution", "Ubuntu", "--exec", "python3", "/mnt/d/TRINETRA/backend/tools/wsl_mission_executor.py", "abort",
        "--instance", "1", "--px4-root", "/home/apt8055/uav-sim/PX4-Autopilot", "--execution-id", "b" * 32]
    assert build_batch_command([(0, -1), (1, 3)]) == [
        "wsl.exe", "--distribution", "Ubuntu", "--exec", "python3", "/mnt/d/TRINETRA/backend/tools/wsl_mission_executor.py", "status-batch",
        "--batch", "0:-1,1:3", "--px4-root", "/home/apt8055/uav-sim/PX4-Autopilot"]


def test_with_the_ssh_runner_the_adapters_send_the_same_tool_arguments_over_ssh(monkeypatch):
    monkeypatch.setenv("TRINETRA_SIM_BACKEND", "ssh")
    monkeypatch.setenv("TRINETRA_SIM_SSH_HOST", "trinetra-vm")
    monkeypatch.setenv("TRINETRA_PX4_ROOT", "/home/ubuntu/PX4-Autopilot")
    sim_runner.reset_runner()
    command = build_executor_command("status", instance=0, events_after=12)
    assert command[0] == "ssh" and command[-3:-1] == ["trinetra-vm", "--"]
    assert shlex.split(command[-1]) == ["python3", "/home/ubuntu/Trinetra_Mac/backend/tools/wsl_mission_executor.py", "status",
                                        "--instance", "0", "--px4-root", "/home/ubuntu/PX4-Autopilot", "--events-after", "12"]


def test_with_the_local_runner_the_fleet_manager_is_called_directly_and_its_json_is_read(monkeypatch):
    monkeypatch.setenv("TRINETRA_SIM_BACKEND", "local")
    monkeypatch.setenv("TRINETRA_SIM_PYTHON", "python3")
    monkeypatch.setenv("TRINETRA_SIM_TOOLS_DIR", "/srv/trinetra/tools")
    monkeypatch.setenv("TRINETRA_PX4_ROOT", "/srv/PX4-Autopilot")
    sim_runner.reset_runner()
    fake = FakeRun(stdout='{"instances": [], "manager": "px4_wsl_fleet_v1"}\n')
    monkeypatch.setattr(fleet_manager.subprocess, "run", fake)
    answer = fleet_manager._invoke_fleet_manager("inventory")
    assert answer == {"instances": [], "manager": "px4_wsl_fleet_v1"}
    assert fake.calls[0][0] == ["python3", "/srv/trinetra/tools/wsl_fleet_manager.py", "inventory", "--px4-root", "/srv/PX4-Autopilot"]


def test_the_mission_is_passed_on_standard_input_through_any_runner(monkeypatch):
    monkeypatch.setenv("TRINETRA_SIM_BACKEND", "ssh")
    monkeypatch.setenv("TRINETRA_SIM_SSH_HOST", "trinetra-vm")
    sim_runner.reset_runner()
    fake = FakeRun(stdout='{"started": true}\n')
    monkeypatch.setattr(mission_executor.subprocess, "run", fake)
    answer = invoke_mission_executor("start", instance=0, mission={"execution_id": "a" * 32, "items": []})
    assert answer == {"started": True}
    command, kwargs = fake.calls[0]
    assert command[0] == "ssh" and '"execution_id": "' in kwargs["input"]


def test_a_missing_ssh_host_is_an_unreachable_answer_not_a_crash(monkeypatch):
    monkeypatch.setenv("TRINETRA_SIM_BACKEND", "ssh")
    sim_runner.reset_runner()
    fleet = fleet_manager._invoke_fleet_manager("inventory")
    assert "Simulator backend is not configured" in fleet["failure"] and "TRINETRA_SIM_SSH_HOST" in fleet["failure"]
    executor = invoke_mission_executor("cleanup", instance=0)
    assert executor["failure_code"] == "executor_unreachable" and "not configured" in executor["failure"]


def test_validation_errors_are_still_raised_before_any_runner_is_involved():
    with pytest.raises(ValueError, match="unsupported"):
        build_fleet_manager_command("shell")
    with pytest.raises(ValueError):
        build_executor_command("status", instance=99)


# --- startup check ---------------------------------------------------------------------------------------------------------------------

def test_parse_probe_reads_each_flag():
    assert parse_probe("px4=yes\ngz=no\ntools=yes\npymavlink=yes\n") == {"px4": True, "gz": False, "tools": True, "pymavlink": True}
    assert parse_probe("") == {"px4": False, "gz": False, "tools": False, "pymavlink": False}


@pytest.mark.parametrize("env, prefix", [({"TRINETRA_SIM_BACKEND": "wsl"}, ["wsl.exe", "--distribution", "Ubuntu", "--exec", "sh", "-c"]),
                                         ({"TRINETRA_SIM_BACKEND": "local"}, ["sh", "-c"]),
                                         ({"TRINETRA_SIM_BACKEND": "ssh", "TRINETRA_SIM_SSH_HOST": "vm"}, ["ssh"])])
def test_the_probe_is_one_read_only_shell_check_on_the_simulator_host(env, prefix):
    runner = make_runner(settings(**env))
    command = runner.probe_command()
    assert command[:len(prefix)] == prefix
    script = command[-1] if runner.name != "ssh" else shlex.split(command[-1])[-1]
    assert "build/px4_sitl_default/bin/px4" in script and "command -v gz" in script and "import pymavlink" in script
    assert all(word not in script for word in ("rm ", "kill", "make ", "sudo", "apt-get", "apt install"))


def test_check_simulator_reports_everything_found():
    runner = make_runner(settings(TRINETRA_SIM_BACKEND="ssh", TRINETRA_SIM_SSH_HOST="vm"))
    report = check_simulator(runner, run=FakeRun(stdout="px4=yes\ngz=yes\ntools=yes\npymavlink=yes\n"))
    assert report["ok"] and report["reachable"] and report["backend"] == "ssh" and not report["problems"]
    assert format_report(report) == "Simulator backend: ssh (host vm); PX4 found, Gazebo found, tools found, pymavlink found"


def test_check_simulator_names_what_is_missing():
    runner = make_runner(settings(TRINETRA_SIM_BACKEND="local", TRINETRA_PX4_ROOT="/nope/PX4"))
    report = check_simulator(runner, run=FakeRun(stdout="px4=no\ngz=no\ntools=yes\npymavlink=yes\n"))
    assert not report["ok"] and report["reachable"]
    text = format_report(report)
    assert "PX4 NOT found" in text and "Gazebo NOT found" in text and "/nope/PX4/build/px4_sitl_default/bin/px4" in text


@pytest.mark.parametrize("fake", [FakeRun(raises=FileNotFoundError("ssh")), FakeRun(raises=subprocess.TimeoutExpired("ssh", 20)),
                                  FakeRun(stdout="", returncode=255)])
def test_check_simulator_reports_an_unreachable_host_without_raising(fake):
    runner = make_runner(settings(TRINETRA_SIM_BACKEND="ssh", TRINETRA_SIM_SSH_HOST="vm"))
    report = check_simulator(runner, run=fake)
    assert not report["ok"] and not report["reachable"] and report["problems"]
    assert "Simulator backend: ssh (host vm)" in format_report(report)


def test_check_simulator_reports_bad_settings(monkeypatch):
    monkeypatch.setenv("TRINETRA_SIM_BACKEND", "ssh")
    sim_runner.reset_runner()
    report = check_simulator()
    assert not report["ok"] and "TRINETRA_SIM_SSH_HOST" in report["problems"][0]


def test_tests_never_reach_a_real_simulator_through_the_runner(blocked_wsl_calls):
    report = check_simulator()                          # conftest replaced sim_runner.subprocess: the call is recorded, not run
    assert not report["reachable"] and blocked_wsl_calls[-1][0] == "wsl.exe"


def test_required_simulator_refuses_to_start_with_the_reason(monkeypatch):
    import asyncio
    from app import main
    monkeypatch.setenv("TRINETRA_SIM_REQUIRED", "on")
    monkeypatch.setattr(sim_runner, "check_simulator", lambda: {"backend": "ssh", "description": "ssh (host vm)", "reachable": True, "ok": False,
                                                                 "found": {"px4": False, "gz": True, "tools": True, "pymavlink": True},
                                                                 "problems": ["PX4 SITL is not built"]})
    with pytest.raises(RuntimeError, match="PX4 SITL is not built"):
        asyncio.run(main._simulator_startup_gate())


def test_the_startup_check_runs_in_the_background_and_can_be_switched_off(monkeypatch, capsys):
    import asyncio
    from app import main
    monkeypatch.setattr(sim_runner, "check_simulator", lambda: {"backend": "wsl", "description": "wsl (distribution Ubuntu)", "reachable": True, "ok": True,
                                                                 "found": {"px4": True, "gz": True, "tools": True, "pymavlink": True}, "problems": []})

    async def started():
        task = await main._simulator_startup_gate()
        if task is not None:
            await task
        return task

    monkeypatch.setenv("TRINETRA_SIM_STARTUP_CHECK", "off")
    assert asyncio.run(started()) is None
    monkeypatch.setenv("TRINETRA_SIM_STARTUP_CHECK", "on")
    assert asyncio.run(started()) is not None
    assert "[TRINETRA] Simulator backend: wsl (distribution Ubuntu); PX4 found, Gazebo found" in capsys.readouterr().err
