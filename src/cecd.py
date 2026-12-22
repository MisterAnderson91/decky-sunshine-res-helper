"""
Mask SteamOS's HDMI-CEC daemon (cecd) while streaming, so it can't turn on the TV.

cecd.service is a systemd *user* unit. The mask is a runtime one, and the state file is
in /run too, so a reboot always clears both. Masks the user set themselves are left alone.
"""

import logging
import pwd
import subprocess
from pathlib import Path

log = logging.getLogger(__name__)

UNIT = "cecd.service"
STATE_FILE = Path("/run/decky-sunshine-res-helper-cecd.state")


def _systemctl(user: str, *args: str) -> str:
    """Run `systemctl --user` as the given user and return its output. Raises on failure."""
    uid = pwd.getpwnam(user).pw_uid
    result = subprocess.run(
        ["sudo", "-u", user, f"XDG_RUNTIME_DIR=/run/user/{uid}", "systemctl", "--user", *args],
        capture_output=True, text=True, timeout=10,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or f"systemctl exited with {result.returncode}")
    return result.stdout


def mask(user: str) -> None:
    """Mask and stop cecd. Best-effort: failures are logged and streaming carries on."""
    try:
        if STATE_FILE.exists():
            log.info("  cecd is already masked for streaming — keeping it")
            return

        output = _systemctl(user, "show", "-p", "LoadState", "-p", "ActiveState", UNIT)
        props = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
        if props.get("LoadState") != "loaded":
            log.info(f"  cecd is {props.get('LoadState', 'unknown')} — leaving it alone")
            return

        # Saved first, so a failure part-way through is still undone on disconnect
        was_running = props.get("ActiveState") not in ("inactive", "failed")
        _ = STATE_FILE.write_text("running" if was_running else "stopped")
        _ = _systemctl(user, "mask", "--runtime", UNIT)
        _ = _systemctl(user, "stop", UNIT)
        log.info("  ✓ Masked cecd (HDMI-CEC) while streaming")
    except Exception as exc:
        log.error(f"  Could not mask cecd: {exc} — continuing")


def restore(user: str) -> None:
    """Undo mask(). Does nothing if we didn't mask cecd. Kept for a later retry on failure."""
    try:
        if not STATE_FILE.exists():
            return
        was_running = STATE_FILE.read_text().strip() == "running"
        _ = _systemctl(user, "unmask", "--runtime", UNIT)
        if was_running:
            _ = _systemctl(user, "start", "--no-block", UNIT)
        STATE_FILE.unlink()
        log.info("  ✓ Unmasked cecd (HDMI-CEC)")
    except Exception as exc:
        log.error(f"  Could not unmask cecd: {exc} — kept for next attempt")
