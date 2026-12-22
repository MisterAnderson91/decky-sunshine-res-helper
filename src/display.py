"""
Connect and disconnect virtual displays by managing EDIDs and sysfs connector state.
"""

from __future__ import annotations

import functools
import logging
import os
import threading
import time
from pathlib import Path

from src.drm import (
    find_global_active_display,
    get_card_name_from_device,
    get_drm_devices,
    run_command,
)

log = logging.getLogger(__name__)
from src.edid import create_edid, find_exact_vic, find_hf_vsdb, get_pixel_clock_info, rank_fallback_modes
from src import cecd, steam_settings

SCRIPT_DIR = Path(__file__).parent.parent.absolute()
STEAM_RES_STATE_FILE = SCRIPT_DIR / "gamescope_game_resolution_global.state"
FC_STATE_FILE = SCRIPT_DIR / "gamescope_force_composite.state"
HDR_STATE_FILE = SCRIPT_DIR / "gamescope_hdr_enabled.state"
CONFIG_FILE = SCRIPT_DIR / "config.conf"

# Modes to try (requested + fallbacks) before giving up; each costs about a second
MAX_MODE_ATTEMPTS = 4

target_user = "deck"

# Held while the display changes. connect() and disconnect() are called from several
# threads (commands, sleep/shutdown signals, network drops) and must not overlap.
lock = threading.RLock()


def _one_at_a_time(func):
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        with lock:
            return func(*args, **kwargs)
    return wrapper


def _get_config() -> dict:
    import configparser
    cfg = {"enable_hdr": True, "native_res": True, "force_composite": False, "mask_cecd": False, "block_wol_tv": False}
    try:
        if CONFIG_FILE.exists():
            parser = configparser.ConfigParser()
            parser.read(CONFIG_FILE)
            if "Settings" in parser:
                cfg["enable_hdr"] = parser.getboolean("Settings", "enable_hdr", fallback=cfg["enable_hdr"])
                cfg["native_res"] = parser.getboolean("Settings", "native_res", fallback=cfg["native_res"])
                cfg["force_composite"] = parser.getboolean("Settings", "force_composite", fallback=cfg["force_composite"])
                cfg["mask_cecd"] = parser.getboolean("Settings", "mask_cecd", fallback=cfg["mask_cecd"])
                cfg["block_wol_tv"] = parser.getboolean("Settings", "block_wol_tv", fallback=cfg["block_wol_tv"])
    except Exception as e:
        log.error(f"Error reading config: {e}")
    return cfg


def _get_boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except Exception:
        return ""

def _save_durably(path: Path, text: str) -> None:
    """Write a file so a power cut leaves either the old contents or the new, never a partial file."""
    temp = path.with_name(path.name + ".tmp")
    with open(temp, "w") as f:
        _ = f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temp, path)
    dir_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _override_steam_settings(config: dict) -> None:
    """
    Save Steam's current "Maximum Game Resolution" and "Force Composite", and set them for streaming.
    Best-effort: any failure is logged and the display switch carries on.
    """
    try:
        if config.get("native_res", True):
            if STEAM_RES_STATE_FILE.exists():
                saved = STEAM_RES_STATE_FILE.read_text().strip().split("\n")[0]
                log.info(f"  Steam Maximum Game Resolution already saved as '{saved}' — keeping it")
            else:
                current = steam_settings.read_global_resolution(target_user)
                if current is None:
                    log.error("  Could not read Steam Maximum Game Resolution — leaving it unchanged")
                else:
                    _save_durably(STEAM_RES_STATE_FILE, f"{current}\n{_get_boot_id()}\n")
                    log.info(f"  ✓ Saved Steam Maximum Game Resolution: '{current}'")
                    if current != "Native":
                        if steam_settings.write_global_resolution("Native", target_user):
                            log.info("  ✓ Set Steam Maximum Game Resolution to 'Native'")
                        else:
                            log.error("  Could not set Steam Maximum Game Resolution to 'Native' — continuing")

        if config.get("force_composite", True):
            if FC_STATE_FILE.exists():
                saved_fc = FC_STATE_FILE.read_text().strip().split("\n")[0]
                log.info(f"  Steam Force Composite already saved as '{saved_fc}' — keeping it")
            else:
                current_fc = steam_settings.read_force_composite(target_user)
                _save_durably(FC_STATE_FILE, f"{current_fc}\n{_get_boot_id()}\n")
                log.info(f"  ✓ Saved Steam Force Composite: '{current_fc}'")
                if not current_fc:
                    if steam_settings.write_force_composite(True, target_user):
                        log.info("  ✓ Set Steam Force Composite to True")
                    else:
                        log.error("  Could not set Steam Force Composite to True — continuing")

    except Exception as exc:
        log.error(f"  Error while overriding Steam settings: {exc} — continuing")


def _restore_steam_settings() -> None:
    """
    Restore the settings saved by _override_steam_settings().
    Best-effort: on failure the state file is kept so a later disconnect can retry.
    """
    try:
        if STEAM_RES_STATE_FILE.exists():
            saved = STEAM_RES_STATE_FILE.read_text().strip().split("\n")[0]
            if saved:
                if steam_settings.write_global_resolution(saved, target_user):
                    STEAM_RES_STATE_FILE.unlink()
                    log.info(f"  ✓ Restored Steam Maximum Game Resolution to '{saved}'")
                else:
                    log.error(f"  Could not restore Steam Maximum Game Resolution to '{saved}' — kept for next attempt")
            else:
                log.warning("  Steam resolution state file was empty (likely corrupted by power cut), ignoring.")
                STEAM_RES_STATE_FILE.unlink()

        if FC_STATE_FILE.exists():
            saved_fc = FC_STATE_FILE.read_text().strip().split("\n")[0]
            if saved_fc:
                val = saved_fc == "True"
                if steam_settings.write_force_composite(val, target_user):
                    FC_STATE_FILE.unlink()
                    log.info(f"  ✓ Restored Steam Force Composite to '{val}'")
                else:
                    log.error(f"  Could not restore Steam Force Composite to '{val}' — kept for next attempt")
            else:
                log.warning("  Steam Force Composite state file was empty (likely corrupted by power cut), ignoring.")
                FC_STATE_FILE.unlink()

    except Exception as exc:
        log.error(f"  Error while restoring Steam settings: {exc} — continuing")

def _get_target_uid() -> int:
    import pwd
    try:
        return pwd.getpwnam(target_user).pw_uid
    except KeyError:
        return 1000

@_one_at_a_time
def connect(width: int, height: int, refresh_rate: int, device: str | None = None, enable_hdr: bool = False) -> bool:
    """
    Connect a virtual display:
    1. Generate custom EDID
    2. Find empty display slot
    3. Override EDID
    4. Turn on virtual display
    """
    log.info(f"Applying display resolution override: {width}x{height}@{refresh_rate}Hz")

    state_file = SCRIPT_DIR / "virt_display.state"
    was_stale_session = state_file.exists()
    if was_stale_session:
        stale = state_file.read_text().strip().split("\n")
        stale_card = stale[0] if len(stale) > 0 else ""
        stale_port = stale[1] if len(stale) > 1 else ""
        stale_edid = stale[2] if len(stale) > 2 else ""
        if stale_card and stale_port:
            log.info(f"  Stale session detected ({stale_card}-{stale_port}) — cleaning up...")
            if stale_edid:
                _ = run_command(f"sh -c 'echo -n reset > {stale_edid}'")
            _ = run_command(f"sh -c 'echo detect > /sys/class/drm/{stale_card}-{stale_port}/status'")
            time.sleep(0.5)
        state_file.unlink()

    # Step 1: Plan which modes to try
    log.info("Step 1: Planning display modes...")
    candidates = _plan_modes(width, height, refresh_rate)[:MAX_MODE_ATTEMPTS]

    config = _get_config()
    final_hdr = enable_hdr and config.get("enable_hdr", True)

    # Step 2 & 3: Find actively rendering display
    log.info("Step 2 & 3: Finding actively rendering display...")
    drm_device, card_name, active_port = find_global_active_display()
    
    if not drm_device or not active_port:
        log.error("Error: No active display slots found across any GPU")
        return False
        
    log.info(f"  ✓ Selected actively rendering display: {active_port} on {card_name}")
    slot_device = drm_device

    # Step 4: Save original EDID
    log.info(f"Step 4: Saving original EDID for {active_port}...")
    original_edid_path = Path(f"/sys/class/drm/{card_name}-{active_port}/edid")
    backup_edid_file = SCRIPT_DIR / "original_edid.bin"
    fallback_edid_file = SCRIPT_DIR / "tv_edid.bin"
    
    if was_stale_session and backup_edid_file.exists() and backup_edid_file.stat().st_size > 0:
        log.info(f"  ✓ Stale session active. Kept existing hardware EDID backup: {backup_edid_file}")
    else:
        if original_edid_path.exists():
            _ = run_command(f"sh -c 'cat {original_edid_path.absolute()} > {backup_edid_file.absolute()}'")
            
        if backup_edid_file.exists() and backup_edid_file.stat().st_size > 0:
            log.info(f"  ✓ Saved current hardware EDID to {backup_edid_file}")
        elif fallback_edid_file.exists() and fallback_edid_file.stat().st_size > 0:
            _ = run_command(f"sh -c 'cp {fallback_edid_file.absolute()} {backup_edid_file.absolute()}'")
            log.info(f"  ✓ Display asleep. Used persistent fallback TV EDID from {fallback_edid_file}")
        else:
            log.warning(f"  No original EDID found for {active_port} and no tv_edid.bin fallback exists!")

    # The physical display's HDMI link capabilities (max TMDS, FRL, DSC), so modes
    # advertised as VICs aren't limited to HDMI 2.0 by our own EDID
    hf_vsdb = None
    if backup_edid_file.exists():
        hf_vsdb = find_hf_vsdb(backup_edid_file.read_bytes())
    if hf_vsdb:
        log.info(f"  ✓ Using the display's HDMI link capabilities: {hf_vsdb.hex(' ')}")

    # Step 4b: Save Steam's Maximum Game Resolution and switch it to Native
    log.info("Step 4b: Saving Steam UI settings and conditionally applying streaming overrides...")
    _override_steam_settings(config)

    # Step 4c: Before the display changes, so cecd can't react by waking the TV
    if config.get("mask_cecd", False):
        log.info("Step 4c: Masking cecd...")
        cecd.mask(target_user)

    status_path = f"/sys/class/drm/{card_name}-{active_port}/status"
    edid_override_path = slot_device / active_port / "edid_override"
    edid_file = SCRIPT_DIR / "custom_edid.bin"

    accepted = False
    for attempt, (mode_width, mode_height, mode_refresh, vic) in enumerate(candidates, start=1):
        mode = f"{mode_width}x{mode_height}@{mode_refresh}Hz" + (f" (CTA VIC {vic})" if vic else "")
        log.info(f"Attempt {attempt}/{len(candidates)}: {mode}")

        edid_data = create_edid(
            width=mode_width,
            height=mode_height,
            refresh_rate=mode_refresh,
            enable_hdr=final_hdr,
            display_name="Virtual Display",
            vic=vic,
            hf_vsdb=hf_vsdb,
        )
        _ = edid_file.write_bytes(edid_data)

        # Step 5: Drop EDID cache by forcing disconnect
        log.info(f"Step 5: Forcing disconnect on ({active_port})...")
        _ = run_command(f"sh -c 'echo off > {status_path}'")
        time.sleep(0.5)

        # Step 6: Override EDID and force ON
        log.info(f"Step 6: Overriding EDID and forcing {active_port} ON...")
        _ = run_command(f"sh -c 'cat {edid_file.absolute()} > {edid_override_path}'")
        _ = run_command(f"sh -c 'echo on > {status_path}'")
        time.sleep(0.5)
        _ = state_file.write_text(f"{card_name}\n{active_port}\n{edid_override_path}\n{backup_edid_file}\n{_get_boot_id()}\n")

        # The driver drops modes it can't drive over the real link (HDMI TMDS/FRL,
        # DP bandwidth), so only hand Gamescope an EDID whose mode survived
        if _driver_lists_mode(card_name, active_port, mode_width, mode_height):
            log.info(f"  ✓ Driver accepted {mode}")
            accepted = True
            break
        log.warning(f"  Driver rejected {mode} on {active_port}")

    if not accepted:
        log.error("No mode was accepted by the driver — restoring the original display")
        _ = disconnect()
        return False

    # Force Gamescope to rescan the backend to trigger the display switch
    log.info("Step 7: Triggering Gamescope backend rescan...")
    target_uid = _get_target_uid()
    _ = run_command(f"sudo -u {target_user} XDG_RUNTIME_DIR=/run/user/{target_uid} gamescopectl backend_set_dirty")
    
    log.info(f"✓ Display override successfully applied on {card_name}-{active_port}")
    return True


def _plan_modes(width: int, height: int, refresh_rate: int) -> list[tuple[int, int, int, int | None]]:
    """
    The modes to try, in order: the requested mode (as a detailed timing, or as a
    CTA VIC if a detailed timing can't express it), then ranked fallbacks.
    Each entry is (width, height, refresh_rate, vic), with vic None for a detailed timing.
    """
    _, _, needs_vic = get_pixel_clock_info(width, height, refresh_rate)
    if not needs_vic:
        return [(width, height, refresh_rate, None)] + rank_fallback_modes(width, height, refresh_rate)

    vic = find_exact_vic(width, height, refresh_rate)
    if vic:
        log.info(f"  {width}x{height}@{refresh_rate}Hz can't be a detailed timing, advertising it as CTA VIC {vic}")
        return [(width, height, refresh_rate, vic)] + rank_fallback_modes(width, height, refresh_rate)

    log.warning(f"  {width}x{height}@{refresh_rate}Hz can't be a detailed timing and has no CTA VIC — using fallbacks")
    return rank_fallback_modes(width, height, refresh_rate)


def _driver_lists_mode(card_name: str, port: str, width: int, height: int) -> bool:
    """Whether the driver kept a width x height mode after validating it against the output link."""
    try:
        modes = Path(f"/sys/class/drm/{card_name}-{port}/modes").read_text().split()
    except OSError as exc:
        log.warning(f"  Could not read modes for {card_name}-{port}: {exc}")
        return False
    return f"{width}x{height}" in modes


@_one_at_a_time
def disconnect() -> bool:
    """
    Disconnect virtual display:
    1. Turn off virtual display
    """
    log.info("Reverting display resolution override...")
    state_file = SCRIPT_DIR / "virt_display.state"
    if not state_file.exists():
        _restore_steam_settings()
        cecd.restore(target_user)
        return False

    state_data = state_file.read_text().strip().split("\n")
    if len(state_data) < 2:
        _restore_steam_settings()
        cecd.restore(target_user)
        return False

    card_name = state_data[0]
    virtual_port = state_data[1]
    
    status_path = f"/sys/class/drm/{card_name}-{virtual_port}/status"
    
    log.info(f"Step 1: Forcing disconnect on ({virtual_port})...")
    _ = run_command(f"sh -c 'echo off > {status_path}'")
    time.sleep(0.5)
    
    edid_override_path = state_data[2] if len(state_data) > 2 else ""
    backup_edid_file = state_data[3] if len(state_data) > 3 else ""
    
    if backup_edid_file and Path(backup_edid_file).exists():
        log.info(f"Step 2: Restoring original EDID to poison kernel cache on ({virtual_port})...")
        # Write original EDID back to override
        _ = run_command(f"sh -c 'cat {backup_edid_file} > {edid_override_path}'")
        # Force it ON so the kernel caches the original EDID
        _ = run_command(f"sh -c 'echo on > {status_path}'")
        time.sleep(0.5)
        Path(backup_edid_file).unlink()
    else:
        log.info(f"Step 2: No backup EDID to restore for ({virtual_port})")

    log.info(f"Step 3: Clearing EDID override and returning ({virtual_port}) to hardware polling...")
    if edid_override_path:
        _ = run_command(f"sh -c 'echo -n reset > {edid_override_path}'")
    _ = run_command(f"sh -c 'echo detect > {status_path}'")
    
    time.sleep(1.0)
    target_uid = _get_target_uid()
    _ = run_command(f"sudo -u {target_user} XDG_RUNTIME_DIR=/run/user/{target_uid} gamescopectl backend_set_dirty")

    log.info("Step 4: Restoring Steam Maximum Game Resolution...")
    _restore_steam_settings()
    cecd.restore(target_user)

    state_file.unlink()
    log.info("✓ Display resolution reverted!")
    return True
