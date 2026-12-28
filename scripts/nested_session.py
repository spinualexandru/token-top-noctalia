#!/usr/bin/env python3
"""Run a disposable Hyprland + Noctalia session in a window, with hooks.

The session gets its own HOME, runtime directory, D-Bus and (optionally) an
unlocked throwaway keyring, so it does not touch the real shell's settings.
It is isolation for testing, not a security sandbox: scripts still run as you.

Register hooks:

    from nested_session import NestedSession

    session = NestedSession(workspace=3, plugin_source=".", plugins=["me/hello"])

    @session.on("ready")
    def capture(s):
        s.msg("panel-open", "me/hello:panel")
        s.sleep(1)
        s.screenshot("panel.png")

    session.run()

Or subclass, overriding on_setup / on_compositor / on_ready / on_teardown:

    class Demo(NestedSession):
        def on_ready(self):
            self.run_script("./my-script.sh", "arg")
            self.wait()  # keep the window open until it is closed

    Demo(workspace=3).run()

Events, in order (a method runs before the hooks registered for its event):
    setup       directories and configs exist, nothing has started
    compositor  Hyprland is up, Noctalia has not started
    ready       Noctalia answers IPC
    teardown    about to stop; also runs after a failure, once setup has begun

Requires Hyprland 0.55+ (Lua config) as the host, plus noctalia, dbus-daemon,
grim for screenshots, and gnome-keyring-daemon unless keyring=False.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

EVENTS = ("setup", "compositor", "ready", "teardown")
Hook = Callable[["NestedSession"], Any]


class NestedSessionError(RuntimeError):
    pass


class NestedSession:
    def __init__(
        self,
        *,
        workspace: int | None = None,
        plugin_source: str | Path | None = None,
        plugins: Sequence[str] = (),
        noctalia_config: str = "",
        hyprland_config: str = "",
        env: Mapping[str, str] | None = None,
        theme_mode: str = "dark",
        scale: float = 1,
        keyring: bool = True,
        keep_home: bool = False,
        timeout: float = 20,
    ) -> None:
        """
        workspace        host workspace to open on; must be empty. None: current one.
        plugin_source    plugin repo to load (the directory holding catalog.toml).
        plugins          plugin ids to enable.
        noctalia_config  TOML appended to the generated config.toml.
        hyprland_config  Lua appended to the generated Hyprland config.
        env              extra variables, e.g. {"CODEX_HOME": "/home/me/.codex"}.
        keep_home        keep the temporary HOME (and logs/) after the run.
        """
        self.workspace = workspace
        self.plugin_source = Path(plugin_source).resolve() if plugin_source else None
        self.plugins = list(plugins)
        self.noctalia_config = noctalia_config
        self.hyprland_config = hyprland_config
        self.extra_env = dict(env or {})
        self.theme_mode = theme_mode
        self.scale = scale
        self.keyring = keyring
        self.keep_home = keep_home
        self.timeout = timeout

        self.home: Path
        self.runtime_dir: Path
        self.env: dict[str, str] = {}
        self._hooks: dict[str, list[Hook]] = {event: [] for event in EVENTS}
        self._compositor: subprocess.Popen[bytes] | None = None
        self._previous_workspace: int | None = None
        self._active = False

    # Hooks ------------------------------------------------------------------

    def on(self, event: str) -> Callable[[Hook], Hook]:
        """Decorator registering a hook. Hooks run in registration order."""
        if event not in self._hooks:
            raise ValueError(f"unknown event {event!r}; expected one of {', '.join(EVENTS)}")

        def register(hook: Hook) -> Hook:
            self._hooks[event].append(hook)
            return hook

        return register

    def on_setup(self) -> None: ...
    def on_compositor(self) -> None: ...
    def on_ready(self) -> None: ...
    def on_teardown(self) -> None: ...

    def _emit(self, event: str) -> None:
        getattr(self, f"on_{event}")()
        for hook in self._hooks[event]:
            hook(self)

    # Things to call from hooks ----------------------------------------------

    def run_script(self, *command: str | Path, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        """Run a command inside the session and wait; raises if it fails."""
        kwargs.setdefault("check", True)
        return subprocess.run([str(part) for part in command], env=self.env, **kwargs)

    def spawn(self, *command: str | Path, log: str | None = None) -> subprocess.Popen[bytes]:
        """Start a background process; it is stopped with the session."""
        name = log or Path(command[0]).name
        with self.log_path(name).open("ab") as output:
            return subprocess.Popen(
                [str(part) for part in command],
                env=self.env,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )

    def msg(self, *args: str) -> str:
        """`noctalia msg ...` to the nested shell."""
        return self._output("noctalia", "msg", *args)

    def hyprctl(self, *args: str) -> str:
        """`hyprctl ...` to the nested compositor."""
        return self._output("hyprctl", *args)

    def screenshot(self, path: str | Path, geometry: str | None = None) -> Path:
        """Capture the nested screen; geometry is grim's "X,Y WxH"."""
        path = Path(path)
        self.run_script("grim", *(["-g", geometry] if geometry else []), path)
        return path

    def set_scale(self, scale: float) -> None:
        """Change the nested monitor's scale, e.g. 2 for sharper captures.

        Reopen panels afterwards: open ones keep their old position.
        """
        self.scale = scale
        self._write_hyprland_config()
        self.hyprctl("reload")

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def wait(self) -> None:
        """Block until the nested window is closed (or Ctrl+C)."""
        if self._compositor is not None:
            self._compositor.wait()

    def wait_for(self, condition: Callable[[], Any], what: str, timeout: float | None = None) -> Any:
        """Poll until condition() is truthy and return its value."""
        deadline = time.monotonic() + (timeout or self.timeout)
        while True:
            value = condition()
            if value:
                return value
            if time.monotonic() >= deadline:
                raise NestedSessionError(f"timed out waiting for {what}")
            time.sleep(0.1)

    def log_path(self, name: str) -> Path:
        return self.home / "logs" / f"{name}.log"

    # Lifecycle --------------------------------------------------------------

    def run(self) -> None:
        """Start, fire every event, and always stop."""
        with self:
            pass

    def __enter__(self) -> NestedSession:
        if self._active:
            raise NestedSessionError("session is already running")
        self._check_host()
        self._active = True
        try:
            self._start()
        except BaseException:
            self._stop()
            raise
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stop()

    def build_noctalia_config(self) -> str:
        """The generated config.toml; override for full control."""
        quote = lambda value: json.dumps(str(value), ensure_ascii=False)  # noqa: E731
        lines = [
            "[shell]",
            "telemetry_enabled = false",
            "setup_wizard_enabled = false",
            "[theme]",
            f"mode = {quote(self.theme_mode)}",
            'source = "builtin"',
            "[theme.templates]",
            "enable_builtin_templates = false",
            "enable_community_templates = false",
            "[plugins]",
            f"enabled = [{', '.join(quote(plugin) for plugin in self.plugins)}]",
            'auto_update = "none"',
        ]
        if self.plugin_source:
            lines += [
                "[[plugins.source]]",
                'name = "nested-dev"',
                'kind = "path"',
                f"location = {quote(self.plugin_source)}",
                "enabled = true",
            ]
        return "\n".join(lines) + "\n" + self.noctalia_config

    def _check_host(self) -> None:
        needed = ["Hyprland", "hyprctl", "noctalia", "dbus-daemon", "dbus-update-activation-environment"]
        if self.keyring:
            needed.append("gnome-keyring-daemon")
        missing = [tool for tool in needed if shutil.which(tool) is None]
        if missing:
            raise NestedSessionError(f"missing commands: {', '.join(missing)}")
        for variable in ("XDG_RUNTIME_DIR", "WAYLAND_DISPLAY", "HYPRLAND_INSTANCE_SIGNATURE"):
            if not os.environ.get(variable):
                raise NestedSessionError(f"{variable} is not set; run this from a Hyprland session")
        if self.workspace is not None:
            workspaces = json.loads(self._host_hyprctl("workspaces", "-j"))
            if any(item["id"] == self.workspace and item["windows"] for item in workspaces):
                raise NestedSessionError(f"workspace {self.workspace} is not empty")

    def _start(self) -> None:
        host_runtime = Path(os.environ["XDG_RUNTIME_DIR"])
        self.home = Path(tempfile.mkdtemp(prefix="nested-session-"))
        # Unix socket paths are limited to 107 characters and Hyprland appends about
        # 82 of its own, so with /run/user/1000 this name must stay within 10.
        # Its unique name is also the marker _stop() identifies processes by.
        self.runtime_dir = Path(tempfile.mkdtemp(prefix="n-", dir=host_runtime))
        directories = {
            "XDG_CONFIG_HOME": self.home / ".config",
            "XDG_DATA_HOME": self.home / ".local/share",
            "XDG_STATE_HOME": self.home / ".local/state",
            "XDG_CACHE_HOME": self.home / ".cache",
        }
        for directory in (*directories.values(), self.home / "logs", self.home / ".config/noctalia"):
            directory.mkdir(parents=True, exist_ok=True)

        self.env = dict(os.environ)
        # Without these, helpers could reach the real session or open windows in it.
        for name in (
            "WAYLAND_DISPLAY",
            "DISPLAY",
            "HYPRLAND_INSTANCE_SIGNATURE",
            "DBUS_SESSION_BUS_ADDRESS",
            "GNOME_KEYRING_CONTROL",
            "NOTIFY_SOCKET",
        ):
            self.env.pop(name, None)
        self.env.update({name: str(path) for name, path in directories.items()})
        self.env.update(self.extra_env)
        self.env.update(HOME=str(self.home), XDG_RUNTIME_DIR=str(self.runtime_dir), HYPRLAND_NO_SD_VARS="1")

        (self.home / ".config/noctalia/config.toml").write_text(self.build_noctalia_config())
        self._write_hyprland_config()
        self._emit("setup")

        self._start_bus()
        if self.keyring:
            self._start_keyring()
        self._start_compositor(host_runtime)
        self._emit("compositor")

        shell = self.spawn("noctalia")
        self.wait_for(lambda: self._alive(shell, "noctalia") and self._noctalia_answers(), "Noctalia IPC")
        self._emit("ready")

    def _start_bus(self) -> None:
        address = f"unix:path={self.runtime_dir}/bus"
        bus = self.spawn("dbus-daemon", "--session", "--nofork", f"--address={address}")
        self.wait_for(
            lambda: self._alive(bus, "dbus-daemon") and (self.runtime_dir / "bus").exists(), "the D-Bus session"
        )
        self.env["DBUS_SESSION_BUS_ADDRESS"] = address

    def _start_keyring(self) -> None:
        # Creates and unlocks a new login keyring, so nothing prompts for one.
        with self.log_path("gnome-keyring").open("wb") as log:
            subprocess.run(
                ["gnome-keyring-daemon", "--unlock", "--components=secrets"],
                input=b"nested-session",
                env=self.env,
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=self.timeout,
                check=True,
            )

    def _start_compositor(self, host_runtime: Path) -> None:
        if self.workspace is not None:
            self._previous_workspace = json.loads(self._host_hyprctl("activeworkspace", "-j"))["id"]
            self._focus_host_workspace(self.workspace)
        # Joining keeps WAYLAND_DISPLAY as is when it is already absolute.
        self.env["WAYLAND_DISPLAY"] = str(host_runtime / os.environ["WAYLAND_DISPLAY"])
        compositor = self._compositor = self.spawn("Hyprland", "-c", self.home / "hyprland.lua")

        def sockets() -> tuple[str, str] | None:
            self._alive(compositor, "Hyprland")
            display = next((p for p in self.runtime_dir.glob("wayland-*") if p.is_socket()), None)
            control = next(self.runtime_dir.glob("hypr/*/.socket.sock"), None)
            return (display.name, control.parent.name) if display and control else None

        display, signature = self.wait_for(sockets, "the nested Hyprland")
        self.env["WAYLAND_DISPLAY"] = display
        self.env["HYPRLAND_INSTANCE_SIGNATURE"] = signature
        self.wait_for(self._has_monitor, "the nested monitor")
        self.run_script("dbus-update-activation-environment", "WAYLAND_DISPLAY", "HYPRLAND_INSTANCE_SIGNATURE")

    def _stop(self) -> None:
        if not self._active:
            return
        try:
            if self.env:
                self._emit("teardown")
        finally:
            self._active = False
            self._cleanup()

    def _cleanup(self) -> None:
        if self.env:
            self._signal_session(signal.SIGTERM)
            deadline = time.monotonic() + 5
            while self._session_pids() and time.monotonic() < deadline:
                time.sleep(0.1)
            self._signal_session(signal.SIGKILL)
        if self._previous_workspace is not None:
            # Leave the user where they are if they already moved elsewhere.
            if json.loads(self._host_hyprctl("activeworkspace", "-j"))["id"] == self.workspace:
                self._focus_host_workspace(self._previous_workspace)
            self._previous_workspace = None
        if self.env:
            shutil.rmtree(self.runtime_dir, ignore_errors=True)
            if self.keep_home:
                print(f"nested session files kept in {self.home}")
            else:
                shutil.rmtree(self.home, ignore_errors=True)
        self.env = {}
        self._compositor = None

    # Internals --------------------------------------------------------------

    def _belongs_to_session(self, pid: int) -> bool:
        """Match this run's unique runtime dir, never a process name."""
        try:
            environ = Path(f"/proc/{pid}/environ").read_bytes()
        except OSError:
            return False
        return f"XDG_RUNTIME_DIR={self.runtime_dir}".encode() in environ.split(b"\0")

    def _session_pids(self) -> list[int]:
        pids = (int(entry.name) for entry in Path("/proc").iterdir() if entry.name.isdigit())
        return [pid for pid in pids if pid != os.getpid() and self._belongs_to_session(pid)]

    def _signal_session(self, signum: signal.Signals) -> None:
        for pid in self._session_pids():
            try:
                handle = os.pidfd_open(pid)
            except ProcessLookupError:
                continue
            try:
                # Recheck through the pidfd so a recycled PID is never signalled.
                if self._belongs_to_session(pid):
                    signal.pidfd_send_signal(handle, signum)
            except ProcessLookupError:
                pass
            finally:
                os.close(handle)

    def _alive(self, process: subprocess.Popen[bytes], name: str) -> bool:
        if process.poll() is not None:
            tail = "\n".join(self.log_path(name).read_text(errors="replace").splitlines()[-15:])
            raise NestedSessionError(f"{name} exited with status {process.returncode}:\n{tail}")
        return True

    def _noctalia_answers(self) -> bool:
        return self.run_script("noctalia", "msg", "theme-mode-get", check=False, capture_output=True).returncode == 0

    def _has_monitor(self) -> bool:
        result = self.run_script("hyprctl", "monitors", "-j", check=False, capture_output=True)
        try:
            return result.returncode == 0 and bool(json.loads(result.stdout))
        except json.JSONDecodeError:
            return False

    def _output(self, *command: str) -> str:
        result = self.run_script(*command, check=False, capture_output=True, text=True)
        if result.returncode != 0:
            raise NestedSessionError(f"{' '.join(command)} failed: {(result.stderr or result.stdout).strip()}")
        return result.stdout.strip()

    def _write_hyprland_config(self) -> None:
        (self.home / "hyprland.lua").write_text(
            f'hl.monitor({{ output = "", mode = "preferred", position = "auto", scale = {self.scale} }})\n'
            "hl.config({ animations = { enabled = false }, "
            "misc = { force_default_wallpaper = 0, disable_hyprland_logo = true, disable_watchdog_warning = true } })\n" + self.hyprland_config
        )

    @staticmethod
    def _host_hyprctl(*args: str) -> str:
        return subprocess.run(["hyprctl", *args], check=True, capture_output=True, text=True).stdout

    def _focus_host_workspace(self, workspace: int) -> None:
        self._host_hyprctl("dispatch", f"hl.dsp.focus({{ workspace = {workspace} }})")
