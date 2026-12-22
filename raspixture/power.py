"""Display power scheduling and Raspberry Pi 4 HDMI/monitor control."""

from __future__ import annotations

import logging
import os
import platform
import shutil
import subprocess
from datetime import datetime
from typing import Any

logger = logging.getLogger("raspixture.power")


def is_schedule_active(dp_cfg: dict[str, Any], now: datetime | None = None) -> bool:
    """Return True if the display should currently be ON according to the schedule."""
    if not dp_cfg.get("schedule_enabled", True):
        return True

    now = now or datetime.now()
    active_days = dp_cfg.get("active_days", [0, 1, 2, 3, 4, 5, 6])
    if now.weekday() not in active_days:
        return False

    on_h, on_m = (int(x) for x in dp_cfg.get("on_time", "07:00").split(":"))
    off_h, off_m = (int(x) for x in dp_cfg.get("off_time", "22:30").split(":"))

    now_mins = now.hour * 60 + now.minute
    on_mins = on_h * 60 + on_m
    off_mins = off_h * 60 + off_m

    if on_mins == off_mins:
        return True
    if on_mins < off_mins:
        return on_mins <= now_mins < off_mins
    # Overnight window (e.g., 18:00 -> 02:00)
    return now_mins >= on_mins or now_mins < off_mins


class DisplayPowerController:
    """Evaluates desired screen state and applies hardware/software power toggles."""

    def __init__(self) -> None:
        self.current_state: bool = True
        self.last_command: str = ""
        self.last_error: str | None = None

    def desired_state(self, dp_cfg: dict[str, Any], now: datetime | None = None) -> tuple[bool, str]:
        override = dp_cfg.get("manual_override")
        if override == "on":
            return True, "manual_on"
        if override == "off":
            return False, "manual_off"
        scheduled = is_schedule_active(dp_cfg, now=now)
        return scheduled, "schedule"

    def resolve_backend(self, requested: str) -> str:
        if requested != "auto":
            return requested
        if platform.system() != "Linux":
            return "software"
        if shutil.which("wlr-randr") and (
            os.environ.get("WAYLAND_DISPLAY") or os.path.exists(f"/run/user/{os.getuid()}/wayland-0")
        ):
            return "wlr-randr"
        if shutil.which("ddcutil"):
            return "ddcutil"
        if shutil.which("cec-client"):
            return "cec"
        return "software"

    def apply(self, dp_cfg: dict[str, Any], now: datetime | None = None, force: bool = False) -> dict[str, Any]:
        target_on, reason = self.desired_state(dp_cfg, now=now)
        backend = self.resolve_backend(dp_cfg.get("backend", "auto"))

        if force or target_on != self.current_state:
            self._execute_backend(backend, target_on, dp_cfg.get("output_name", "HDMI-A-1"))
            self.current_state = target_on

        return self.status(dp_cfg, now=now)

    def _execute_backend(self, backend: str, turn_on: bool, output_name: str) -> None:
        self.last_error = None
        if backend == "software":
            self.last_command = f"software:{'on' if turn_on else 'off'}"
            return

        if backend == "wlr-randr":
            flag = "--on" if turn_on else "--off"
            cmd = ["wlr-randr", "--output", output_name, flag]
            env = os.environ.copy()
            env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
            env.setdefault("WAYLAND_DISPLAY", "wayland-0")
            self._run_cmd(cmd, env=env)
        elif backend == "ddcutil":
            val = "1" if turn_on else "5"
            self._run_cmd(["ddcutil", "setvcp", "d6", val])
        elif backend == "cec":
            msg = "on 0\n" if turn_on else "standby 0\n"
            self._run_cmd(["cec-client", "-s", "-d", "1"], stdin_text=msg)

    def _run_cmd(
        self,
        cmd: list[str],
        env: dict[str, str] | None = None,
        stdin_text: str | None = None,
    ) -> None:
        self.last_command = " ".join(cmd)
        try:
            subprocess.run(
                cmd,
                input=stdin_text,
                text=True,
                env=env,
                check=True,
                capture_output=True,
                timeout=10,
            )
        except Exception as exc:
            self.last_error = str(exc)
            logger.warning("Display power command failed (%s): %s", self.last_command, exc)

    def status(self, dp_cfg: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
        target_on, reason = self.desired_state(dp_cfg, now=now)
        return {
            "is_on": target_on,
            "reason": reason,
            "backend": self.resolve_backend(dp_cfg.get("backend", "auto")),
            "last_command": self.last_command,
            "last_error": self.last_error,
        }
