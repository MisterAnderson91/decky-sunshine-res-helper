"""
Keep SteamOS's HDMI-CEC daemon (cecd) from turning on the TV for a streaming session.

cecd.service is a systemd *user* unit. Two separate options mask it:
- mask_cecd: while streaming
- block_wol_tv: while asleep, and briefly after the network (Wake-on-LAN) wakes the machine

The mask is a runtime one and
the state file is in /run, so a reboot always clears both. Masks the user set themselves
are left alone.
"""

import logging
import pwd
import subprocess
import threading
import time
from pathlib import Path

log = logging.getLogger(__name__)

UNIT = "cecd.service"
STATE_FILE = Path("/run/decky-sunshine-res-helper-cecd.state")

# SteamOS itself tells cecd to wake the TV a few seconds after a resume, so
# stay masked until that has passed
WAKE_QUIET_SECONDS = 20

# If unmasking fails, keep trying so CEC doesn't stay off until the next reboot
RETRY_SECONDS = 30
MAX_RETRIES = 10

_lock = threading.RLock()
_hold = False               # going to sleep or shutting down: don't bring cecd back
_quiet_until = 0.0          # time.monotonic() before which cecd must stay masked
_timer: threading.Timer | None = None
_retries = 0
_counts_before_sleep: dict[str, int] = {}


def _run_as(user: str, *command: str) -> str:
    """Run a command in the user's session and return its output. Raises on failure."""
    uid = pwd.getpwnam(user).pw_uid
    result = subprocess.run(
        ["sudo", "-u", user, f"XDG_RUNTIME_DIR=/run/user/{uid}", *command],
        capture_output=True, text=True, timeout=10,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or f"{command[0]} exited with {result.returncode}")
    return result.stdout


def _systemctl(user: str, *args: str) -> str:
    return _run_as(user, "systemctl", "--user", *args)


def _cancel_timer() -> None:
    global _timer
    if _timer is not None:
        _timer.cancel()
        _timer = None


def mask(user: str) -> None:
    """Mask and stop cecd. Best-effort: failures are logged and streaming carries on."""
    with _lock:
        _cancel_timer()
        try:
            if STATE_FILE.exists():
                log.info("  cecd is already masked — keeping it")
                return

            output = _systemctl(user, "show", "-p", "LoadState", "-p", "ActiveState", UNIT)
            props = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
            if props.get("LoadState") != "loaded":
                log.info(f"  cecd is {props.get('LoadState', 'unknown')} — leaving it alone")
                return

            # Saved first, so a failure part-way through is still undone later
            was_running = props.get("ActiveState") not in ("inactive", "failed")
            _ = STATE_FILE.write_text("running" if was_running else "stopped")
            _ = _systemctl(user, "mask", "--runtime", UNIT)
            _ = _systemctl(user, "stop", UNIT)
            log.info("  ✓ Masked cecd (HDMI-CEC)")
        except Exception as exc:
            log.error(f"  Could not mask cecd: {exc} — continuing")


def restore(user: str, wake_tv: bool = False, force: bool = False) -> None:
    """
    Undo mask(). Does nothing if we didn't mask cecd, or if the system is going down.
    During the quiet period after a network wake it's postponed, unless force is set.
    """
    global _retries
    with _lock:
        try:
            if not STATE_FILE.exists():
                return
            if _hold:
                log.info("  Going to sleep or shutting down — keeping cecd masked")
                return
            if not force and time.monotonic() < _quiet_until:
                delay = _quiet_until - time.monotonic() + 0.1
                log.info(f"  Unmasking cecd in {delay:.0f}s unless a stream needs it masked")
                _schedule_restore(user, delay)
                return

            _cancel_timer()
            was_running = STATE_FILE.read_text().strip() == "running"
            _ = _systemctl(user, "unmask", "--runtime", UNIT)
            if was_running:
                _ = _systemctl(user, "start", *([] if wake_tv else ["--no-block"]), UNIT)
            STATE_FILE.unlink()
            _retries = 0
            log.info("  ✓ Unmasked cecd (HDMI-CEC)")
        except Exception as exc:
            log.error(f"  Could not unmask cecd: {exc} — kept for next attempt")
            if _retries < MAX_RETRIES:
                _retries += 1
                _schedule_restore(user, RETRY_SECONDS)
            return

        if was_running and wake_tv:
            _wake_tv(user)


def _schedule_restore(user: str, delay: float) -> None:
    global _timer
    _cancel_timer()
    _timer = threading.Timer(delay, restore, args=(user,))
    _timer.daemon = True
    _timer.start()


def _wake_tv(user: str) -> None:
    """Ask cecd to wake the TV, as it would have done itself, if Steam's setting allows it."""
    target = ("com.steampowered.CecDaemon1", "/com/steampowered/CecDaemon1/Daemon")
    try:
        setting = _run_as(user, "busctl", "--user", "get-property", *target,
                          "com.steampowered.CecDaemon1.Config1", "WakeTv")
        if setting.split() != ["b", "true"]:
            log.info("  Steam's setting to wake the TV is off — not waking it")
            return
        _ = _run_as(user, "busctl", "--user", "call", *target,
                    "com.steampowered.CecDaemon1.Daemon1", "Wake")
        log.info("  ✓ Asked cecd to wake the TV")
    except Exception as exc:
        log.warning(f"  Could not ask cecd to wake the TV: {exc}")


# ---------------------------------------------------------------------------
# Sleep and shutdown
# ---------------------------------------------------------------------------

def set_hold(hold: bool) -> None:
    """While held (going to sleep or shutting down), restore() leaves cecd masked."""
    global _hold, _counts_before_sleep
    with _lock:
        _hold = hold
        if hold:
            _cancel_timer()
            _counts_before_sleep = {}


def mask_for_sleep(user: str) -> None:
    """Mask cecd just before sleep, so it can't react to the wake before we know the cause."""
    global _counts_before_sleep, _quiet_until
    with _lock:
        _quiet_until = 0.0
        _counts_before_sleep = _network_wake_counts()
        log.info(f"  Network wake counts before sleep: {_counts_before_sleep}")
        if not STATE_FILE.exists():
            _wait_for_tv_standby()
        mask(user)


def after_wake(user: str, resuming_stream: bool) -> None:
    """Bring cecd back after a wake: at once and waking the TV, or quietly after a network wake."""
    global _quiet_until
    with _lock:
        set_hold(False)
        if not STATE_FILE.exists():
            return
        if _woken_by_network():
            log.info("Woken by the network — keeping the TV out of it")
            _quiet_until = time.monotonic() + WAKE_QUIET_SECONDS
            restore(user)
        elif not resuming_stream:
            log.info("Not woken by the network — bringing HDMI-CEC back")
            restore(user, wake_tv=True)


def is_system_stopping() -> bool:
    try:
        result = subprocess.run(["systemctl", "is-system-running"], capture_output=True, text=True, timeout=3)
        return result.stdout.strip() == "stopping"
    except Exception:
        return False


def _network_wake_counts() -> dict[str, int]:
    """How many times each network card has signalled a wake since boot."""
    counts = {}
    for path in Path("/sys/class/net").glob("*/device/power/wakeup_active_count"):
        try:
            counts[path.parts[4]] = int(path.read_text())
        except (OSError, ValueError):
            continue  # Empty when the card isn't allowed to wake the machine
    return counts


def _woken_by_network() -> bool:
    if not _counts_before_sleep:
        return False  # Not asked to check, or no network card can wake the machine
    # The kernel may count the wake slightly after telling us about it
    deadline = time.monotonic() + 0.5
    while True:
        counts = _network_wake_counts()
        woken = any(count > _counts_before_sleep.get(name, count) for name, count in counts.items())
        if woken or time.monotonic() >= deadline:
            log.info(f"  Network wake counts after sleep: {counts}")
            return woken
        time.sleep(0.05)


def _wait_for_tv_standby() -> None:
    """cecd holds a sleep lock until it has told the TV to turn off, so let it finish."""
    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline:
        try:
            result = subprocess.run(["systemd-inhibit", "--list", "--no-legend", "--no-pager"],
                                    capture_output=True, text=True, timeout=1)
        except Exception:
            return
        if not any(line.split()[:1] == ["cecd"] for line in result.stdout.splitlines()):
            return
        time.sleep(0.05)
    log.warning("  cecd still holds its sleep lock — stopping it anyway")
