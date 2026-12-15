"""The one place that knows how the backend reaches the simulator host (PX4 SITL + Gazebo).

The backend never drives PX4 or Gazebo itself: it runs one of two fixed, allowlisted Python tools on the simulator host
(`backend/tools/wsl_fleet_manager.py` and `backend/tools/wsl_mission_executor.py`) with validated arguments and reads one JSON line back.
This module decides HOW that tool is started:

    wsl    Windows: `wsl.exe --distribution <distro> --exec python3 <tools>/<tool> ...`   (today's behaviour, byte for byte)
    local  this machine: `<python> <tools>/<tool> ...`                                  (a Linux host; native macOS is experimental)
    ssh    a Linux VM or machine: `ssh -T -o BatchMode=yes ... <host> -- '<quoted command>'`

Choose with TRINETRA_SIM_BACKEND. The default is `wsl` on Windows and `ssh` on macOS (an Ubuntu VM; see README "Running on a Mac"),
and `local` on Linux. Every setting is read from the environment; with nothing set on Windows the commands are exactly the ones the
backend always used.

Software-only: the runner only wraps argument lists that the adapters have already validated. It never builds a shell string from
browser input, never runs an arbitrary command, and never handles a password (SSH uses keys, BatchMode=yes, so it never prompts).
"""
from __future__ import annotations

import logging
import os
import posixpath
import re
import shlex
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

FLEET_MANAGER_TOOL = "wsl_fleet_manager.py"
MISSION_EXECUTOR_TOOL = "wsl_mission_executor.py"
TOOLS = frozenset({FLEET_MANAGER_TOOL, MISSION_EXECUTOR_TOOL})
BACKENDS = ("wsl", "local", "ssh")

# Today's Windows values: with no environment set, the WSL runner produces exactly the commands the backend has always run.
WSL_DEFAULT_DISTRO = "Ubuntu"
WSL_DEFAULT_TOOLS_DIR = "/mnt/d/TRINETRA/backend/tools"
WSL_DEFAULT_PX4_ROOT = "/home/apt8055/uav-sim/PX4-Autopilot"
WSL_DEFAULT_PYTHON = "python3"
# SSH defaults match the README's Multipass VM (user `ubuntu`, this folder mounted at the same place inside the VM).
SSH_DEFAULT_TOOLS_DIR = "/home/ubuntu/Trinetra_Mac/backend/tools"
SSH_DEFAULT_PX4_ROOT = "/home/ubuntu/PX4-Autopilot"
SSH_DEFAULT_PYTHON = "python3"
LOCAL_DEFAULT_TOOLS_DIR = (Path(__file__).resolve().parents[1] / "tools").as_posix()      # forward slashes on every system
LOCAL_DEFAULT_PX4_ROOT = (Path.home() / "PX4-Autopilot").as_posix()

PX4_BINARY_RELATIVE = "build/px4_sitl_default/bin/px4"
_SSH_HOST = re.compile(r"^(?:[A-Za-z0-9._-]+@)?[A-Za-z0-9][A-Za-z0-9._-]*$")      # user@host, host, or an ~/.ssh/config alias; never an option
_SAFE_PATH = re.compile(r"^[A-Za-z0-9_./~+@:-]+$")                                  # paths go into argv (and, for ssh, a quoted string)

_LOGGER = logging.getLogger("trinetra.sim_runner")


class SimRunnerConfigError(RuntimeError):
    """A TRINETRA_SIM_* setting is invalid. The message names the setting, never a secret."""


def default_backend(os_name: str | None = None, platform: str | None = None) -> str:
    os_name = os.name if os_name is None else os_name
    platform = sys.platform if platform is None else platform
    if os_name == "nt":
        return "wsl"
    if platform == "darwin":
        return "ssh"
    return "local"


def _check_path(name: str, value: str) -> str:
    if not value or not _SAFE_PATH.fullmatch(value):
        raise SimRunnerConfigError(f"{name} must be a plain path (letters, digits, / . _ - ~ + @ :)")
    return value


@dataclass(frozen=True)
class SimSettings:
    backend: str
    tools_dir: str
    px4_root: str
    python: str
    wsl_distro: str = WSL_DEFAULT_DISTRO
    ssh_host: str = ""
    ssh_port: int | None = None
    ssh_key: str = ""
    ssh_control: bool = True
    ssh_connect_timeout: int = 10
    gz_bin_dir: str = ""
    extra: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None, *, os_name: str | None = None, platform: str | None = None) -> "SimSettings":
        env = os.environ if environ is None else environ

        def get(name: str) -> str:
            return (env.get(name) or "").strip()

        backend = (get("TRINETRA_SIM_BACKEND") or default_backend(os_name, platform)).lower()
        if backend not in BACKENDS:
            raise SimRunnerConfigError(f"TRINETRA_SIM_BACKEND must be one of {', '.join(BACKENDS)}")
        defaults = {
            "wsl": (WSL_DEFAULT_TOOLS_DIR, WSL_DEFAULT_PX4_ROOT, WSL_DEFAULT_PYTHON),
            "ssh": (SSH_DEFAULT_TOOLS_DIR, SSH_DEFAULT_PX4_ROOT, SSH_DEFAULT_PYTHON),
            "local": (LOCAL_DEFAULT_TOOLS_DIR, LOCAL_DEFAULT_PX4_ROOT, sys.executable or "python3"),
        }[backend]

        def path_setting(name: str, default: str) -> str:
            # Only what a person typed is checked. The built-in defaults are this program's own paths (argv entries, never shell
            # text), and on Windows the running interpreter's path has backslashes that the check would refuse.
            return _check_path(name, get(name)) if get(name) else default

        tools_dir = path_setting("TRINETRA_SIM_TOOLS_DIR", defaults[0])
        px4_root = path_setting("TRINETRA_PX4_ROOT", defaults[1])
        python = path_setting("TRINETRA_SIM_PYTHON", defaults[2])
        gz_bin_dir = get("TRINETRA_GZ_BIN_DIR")
        if gz_bin_dir:
            _check_path("TRINETRA_GZ_BIN_DIR", gz_bin_dir)
        distro = get("TRINETRA_WSL_DISTRO") or WSL_DEFAULT_DISTRO
        if not re.fullmatch(r"[A-Za-z0-9._-]+", distro):
            raise SimRunnerConfigError("TRINETRA_WSL_DISTRO must be a distribution name (letters, digits, . _ -)")
        host = get("TRINETRA_SIM_SSH_HOST")
        if host and not _SSH_HOST.fullmatch(host):
            raise SimRunnerConfigError("TRINETRA_SIM_SSH_HOST must be host, user@host or an ~/.ssh/config alias")
        port_text = get("TRINETRA_SIM_SSH_PORT")
        port = None
        if port_text:
            if not port_text.isdigit() or not 1 <= int(port_text) <= 65535:
                raise SimRunnerConfigError("TRINETRA_SIM_SSH_PORT must be a port number from 1 to 65535")
            port = int(port_text)
        key = get("TRINETRA_SIM_SSH_KEY")
        if key:
            _check_path("TRINETRA_SIM_SSH_KEY", key)
        control = get("TRINETRA_SIM_SSH_CONTROL").lower() not in {"0", "false", "no", "off"}
        return cls(backend=backend, tools_dir=tools_dir, px4_root=px4_root, python=python, wsl_distro=distro, ssh_host=host,
                   ssh_port=port, ssh_key=key, ssh_control=control, gz_bin_dir=gz_bin_dir)


class SimRunner:
    """Builds and runs commands on the simulator host. Subclasses only decide how an argv reaches that host (`wrap`)."""

    name = "base"

    def __init__(self, settings: SimSettings):
        self.settings = settings

    # --- paths on the simulator host (the small path helper) ---------------------------------------------------------------------
    def tool_path(self, tool: str) -> str:
        if tool not in TOOLS:
            raise ValueError("unknown simulator tool")
        return posixpath.join(self.settings.tools_dir, tool)

    @property
    def px4_root(self) -> str:
        return self.settings.px4_root

    @property
    def px4_binary(self) -> str:
        return posixpath.join(self.settings.px4_root, PX4_BINARY_RELATIVE)

    # --- commands --------------------------------------------------------------------------------------------------------------
    def wrap(self, argv: list[str]) -> list[str]:
        raise NotImplementedError

    def _with_gz_path(self, argv: list[str]) -> list[str]:
        """Only when TRINETRA_GZ_BIN_DIR is set: put that directory first on PATH for the tool (where `gz` lives on a non-apt install)."""
        if not self.settings.gz_bin_dir:
            return argv
        return ["sh", "-c", 'PATH="$0:$PATH"; export PATH; exec "$@"', self.settings.gz_bin_dir, *argv]

    def tool_command(self, tool: str, args: list[str]) -> list[str]:
        """`<python> <tools>/<tool> <args...>` on the simulator host. `args` must already be validated by the caller."""
        if any(not isinstance(item, str) for item in args):
            raise TypeError("simulator tool arguments must be strings")
        return self.wrap(self._with_gz_path([self.settings.python, self.tool_path(tool), *args]))

    def run(self, command: list[str], *, timeout: float, runner: Callable[..., Any] | None = None, **extra: Any) -> Any:
        """Run a command built by this runner: an argv list, never a shell, never check=True. `runner` defaults to subprocess.run;
        the adapters pass their own module's `subprocess.run` so the test-suite guard that replaces it keeps working. `extra`
        (for example `input=` for a mission on standard input) is passed through unchanged."""
        if not isinstance(command, list) or not command:
            raise ValueError("a simulator command is a non-empty argv list")
        run = runner or subprocess.run
        return run(command, capture_output=True, text=True, timeout=timeout, check=False, **extra)

    # --- startup check ---------------------------------------------------------------------------------------------------------
    def probe_command(self) -> list[str]:
        """A read-only check on the simulator host: is the PX4 SITL binary built, is `gz` on PATH, are the tools there, does pymavlink import."""
        q = shlex.quote
        script = (
            f"if [ -x {q(self.px4_binary)} ]; then echo px4=yes; else echo px4=no; fi; "
            "if command -v gz >/dev/null 2>&1; then echo gz=yes; else echo gz=no; fi; "
            f"if [ -f {q(self.tool_path(FLEET_MANAGER_TOOL))} ] && [ -f {q(self.tool_path(MISSION_EXECUTOR_TOOL))} ]; then echo tools=yes; else echo tools=no; fi; "
            f"if {q(self.settings.python)} -c 'import pymavlink' >/dev/null 2>&1; then echo pymavlink=yes; else echo pymavlink=no; fi"
        )
        return self.wrap(self._with_gz_path(["sh", "-c", script]))

    def describe(self) -> str:
        raise NotImplementedError


class WslRunner(SimRunner):
    """Windows: today's behaviour. `wsl.exe --distribution Ubuntu --exec python3 /mnt/d/TRINETRA/backend/tools/<tool> ...`."""

    name = "wsl"

    def wrap(self, argv: list[str]) -> list[str]:
        return ["wsl.exe", "--distribution", self.settings.wsl_distro, "--exec", *argv]

    def describe(self) -> str:
        return f"wsl (distribution {self.settings.wsl_distro})"


class LocalRunner(SimRunner):
    """This machine: the tool runs directly. Works on a Linux host. On macOS it is EXPERIMENTAL: the tools find PX4, Gazebo and their
    bridges through Linux /proc, which macOS does not have (see README)."""

    name = "local"

    def wrap(self, argv: list[str]) -> list[str]:
        return list(argv)

    def describe(self) -> str:
        return "local (this machine)" + (" - EXPERIMENTAL on macOS" if sys.platform == "darwin" else "")


class SshRunner(SimRunner):
    """A Linux VM or machine over SSH (key-based, BatchMode=yes: it never prompts for or handles a password).

    ssh joins its remote arguments into ONE string for the remote shell, so the argv is shell-quoted here (shlex.join): every
    argument reaches the remote tool exactly as it was validated, nothing is interpreted by the remote shell. A shared connection
    (ControlMaster) keeps each call near the WSL timing instead of a full SSH handshake per status poll."""

    name = "ssh"

    def __init__(self, settings: SimSettings):
        super().__init__(settings)
        if not settings.ssh_host:
            raise SimRunnerConfigError("TRINETRA_SIM_BACKEND=ssh needs TRINETRA_SIM_SSH_HOST (host, user@host or an ~/.ssh/config alias)")

    def ssh_options(self) -> list[str]:
        options = ["-T", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={self.settings.ssh_connect_timeout}"]
        if self.settings.ssh_control:
            options += ["-o", "ControlMaster=auto", "-o", "ControlPath=~/.ssh/trinetra-%C", "-o", "ControlPersist=120"]
        if self.settings.ssh_port is not None:
            options += ["-p", str(self.settings.ssh_port)]
        if self.settings.ssh_key:
            options += ["-i", self.settings.ssh_key]
        return options

    def wrap(self, argv: list[str]) -> list[str]:
        return ["ssh", *self.ssh_options(), self.settings.ssh_host, "--", shlex.join(argv)]

    def describe(self) -> str:
        return f"ssh (host {self.settings.ssh_host})"


_RUNNERS = {"wsl": WslRunner, "local": LocalRunner, "ssh": SshRunner}
_cache_lock = threading.Lock()
_cached: SimRunner | None = None


def make_runner(settings: SimSettings) -> SimRunner:
    return _RUNNERS[settings.backend](settings)


def get_runner() -> SimRunner:
    """The runner for this process, built once from the environment (reset_runner() makes the next call read it again)."""
    global _cached
    with _cache_lock:
        if _cached is None:
            _cached = make_runner(SimSettings.from_env())
        return _cached


def reset_runner() -> None:
    global _cached
    with _cache_lock:
        _cached = None


# --- startup check -------------------------------------------------------------------------------------------------------------------

def parse_probe(stdout: str) -> dict[str, bool]:
    found = {"px4": False, "gz": False, "tools": False, "pymavlink": False}
    for line in (stdout or "").splitlines():
        key, _, value = line.strip().partition("=")
        if key in found:
            found[key] = value == "yes"
    return found


def check_simulator(runner: SimRunner | None = None, *, timeout: float = 20.0, run: Callable[..., Any] | None = None) -> dict[str, Any]:
    """Which backend is active and whether PX4, Gazebo, the TRINETRA tools and pymavlink are found on the simulator host.
    Read-only. Returns a report; never raises for an unreachable host (that is a finding, `reachable: False`)."""
    try:
        runner = runner or get_runner()
    except SimRunnerConfigError as error:
        backend = (os.environ.get("TRINETRA_SIM_BACKEND", "") or default_backend()).strip().lower()
        return {"backend": backend, "ok": False, "reachable": False, "found": parse_probe(""), "problems": [str(error)],
                "description": f"{backend} (not configured)"}
    report: dict[str, Any] = {"backend": runner.name, "description": runner.describe(), "px4_root": runner.px4_root,
                              "tools_dir": runner.settings.tools_dir, "reachable": False, "found": parse_probe(""), "problems": []}
    try:
        result = runner.run(runner.probe_command(), timeout=timeout, runner=run)
    except (OSError, subprocess.TimeoutExpired) as error:
        report["problems"].append(f"the simulator host could not be reached through {runner.name} ({type(error).__name__})")
        report["ok"] = False
        return report
    report["found"] = parse_probe(getattr(result, "stdout", "") or "")
    report["reachable"] = any(f"{key}=" in (getattr(result, "stdout", "") or "") for key in report["found"])
    if not report["reachable"]:
        report["problems"].append(f"the simulator host did not answer through {runner.name} (exit status {getattr(result, 'returncode', '?')})")
    else:
        found = report["found"]
        if not found["px4"]:
            report["problems"].append(f"PX4 SITL is not built: {runner.px4_binary} is missing (set TRINETRA_PX4_ROOT or run `make px4_sitl_default` there)")
        if not found["gz"]:
            report["problems"].append("Gazebo (`gz`) is not on PATH on the simulator host (install Gazebo Harmonic, or set TRINETRA_GZ_BIN_DIR)")
        if not found["tools"]:
            report["problems"].append(f"the TRINETRA simulator tools are not in {runner.settings.tools_dir} (set TRINETRA_SIM_TOOLS_DIR)")
        if not found["pymavlink"]:
            report["problems"].append(f"{runner.settings.python} cannot import pymavlink on the simulator host (set TRINETRA_SIM_PYTHON or install pymavlink)")
    report["ok"] = not report["problems"]
    return report


def format_report(report: dict[str, Any]) -> str:
    found = report.get("found", {})
    marks = ", ".join(f"{name} {'found' if found.get(key) else 'NOT found'}" for key, name in
                      (("px4", "PX4"), ("gz", "Gazebo"), ("tools", "tools"), ("pymavlink", "pymavlink")))
    head = f"Simulator backend: {report.get('description', report.get('backend'))}"
    if not report.get("reachable"):
        return f"{head}; " + "; ".join(report.get("problems") or ["not reachable"])
    tail = "" if report.get("ok") else " -- " + "; ".join(report["problems"])
    return f"{head}; {marks}{tail}"
