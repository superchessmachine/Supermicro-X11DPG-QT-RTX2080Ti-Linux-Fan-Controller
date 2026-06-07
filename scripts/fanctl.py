#!/usr/bin/env python3
"""
Temporary fan controller for sgpu.

This machine is a Supermicro SYS-7049GP-TRT / X11DPG-QT with four NVIDIA
RTX 2080 Ti GPUs. Chassis fan profiles are controlled through the BMC/IPMI
runtime interface. Direct GPU fan-percent control is done through a temporary
headless Xorg/Coolbits control display created under /tmp, then torn down when
the timed hold restores automatic fan control.
"""

from __future__ import annotations

import argparse
import ctypes
import errno
import json
import os
import re
import select
import signal
import subprocess
import sys
import time
from pathlib import Path


STATE_PATH = Path("/tmp/fanctl-sgpu-state.json")
TEMP_X_DISPLAY = ":99"
TEMP_X_CONFIG = Path("/tmp/fanctl-sgpu-xorg.conf")
TEMP_X_LOG = Path("/tmp/fanctl-sgpu-xorg.log")
TEMP_X_PID = Path("/tmp/fanctl-sgpu-xorg.pid")
DEFAULT_GPU_TARGET_TEMP = 84
DEFAULT_BMC_MODE = "optimal"
DEFAULT_HOLD_SECONDS = 300

FAN_MODES = {
    0x00: "standard",
    0x01: "full",
    0x02: "optimal",
    0x04: "heavyio",
}
FAN_MODE_VALUES = {v: k for k, v in FAN_MODES.items()}

PROFILES = {
    "default": {
        "desc": "Current stock behavior for this host: Supermicro optimal mode and GPU target temp 84 C.",
        "bmc_mode": DEFAULT_BMC_MODE,
        "gpu_target_temp": DEFAULT_GPU_TARGET_TEMP,
        "hold": 0,
    },
    "balanced": {
        "desc": "Alias for default/stock behavior.",
        "bmc_mode": DEFAULT_BMC_MODE,
        "gpu_target_temp": DEFAULT_GPU_TARGET_TEMP,
        "hold": 0,
    },
    "standard": {
        "desc": "Supermicro standard chassis fan profile; GPU target temp unchanged.",
        "bmc_mode": "standard",
        "hold": DEFAULT_HOLD_SECONDS,
    },
    "optimal": {
        "desc": "Supermicro optimal chassis fan profile; GPU target temp unchanged.",
        "bmc_mode": "optimal",
        "hold": DEFAULT_HOLD_SECONDS,
    },
    "heavyio": {
        "desc": "Supermicro high-airflow profile; GPU fans fixed at 75%.",
        "bmc_mode": "heavyio",
        "gpu_fan_percent": 75,
        "gpu_target_temp": 75,
        "hold": DEFAULT_HOLD_SECONDS,
    },
    "cool": {
        "desc": "Higher chassis airflow; GPU fans fixed at 85%.",
        "bmc_mode": "heavyio",
        "gpu_fan_percent": 85,
        "gpu_target_temp": 70,
        "hold": DEFAULT_HOLD_SECONDS,
    },
    "max": {
        "desc": "Full chassis fan mode; GPU fans fixed at 100%.",
        "bmc_mode": "full",
        "gpu_fan_percent": 100,
        "gpu_target_temp": 65,
        "hold": DEFAULT_HOLD_SECONDS,
    },
    "gpu-cool": {
        "desc": "GPU fans fixed at 85%; chassis fan mode unchanged.",
        "gpu_fan_percent": 85,
        "gpu_target_temp": 70,
        "hold": DEFAULT_HOLD_SECONDS,
    },
    "gpu-max": {
        "desc": "GPU fans fixed at 100%; chassis fan mode unchanged.",
        "gpu_fan_percent": 100,
        "gpu_target_temp": 65,
        "hold": DEFAULT_HOLD_SECONDS,
    },
    "case-full": {
        "desc": "Supermicro full chassis fan mode only; GPU target temps unchanged.",
        "bmc_mode": "full",
        "hold": DEFAULT_HOLD_SECONDS,
    },
}


IPMI_SYSTEM_INTERFACE_ADDR_TYPE = 0x0C
IPMI_BMC_CHANNEL = 0x0F
IPMI_RESPONSE_RECV_TYPE = 1
IPMI_IOC_MAGIC = ord("i")

_IOC_NRBITS = 8
_IOC_TYPEBITS = 8
_IOC_SIZEBITS = 14
_IOC_NRSHIFT = 0
_IOC_TYPESHIFT = _IOC_NRSHIFT + _IOC_NRBITS
_IOC_SIZESHIFT = _IOC_TYPESHIFT + _IOC_TYPEBITS
_IOC_DIRSHIFT = _IOC_SIZESHIFT + _IOC_SIZEBITS
_IOC_READ = 2
_IOC_WRITE = 1


def _ioc(direction: int, type_: int, nr: int, size: int) -> int:
    return (
        (direction << _IOC_DIRSHIFT)
        | (type_ << _IOC_TYPESHIFT)
        | (nr << _IOC_NRSHIFT)
        | (size << _IOC_SIZESHIFT)
    )


class IpmiSystemInterfaceAddr(ctypes.Structure):
    _fields_ = [
        ("addr_type", ctypes.c_int),
        ("channel", ctypes.c_short),
        ("lun", ctypes.c_ubyte),
    ]


class IpmiMsg(ctypes.Structure):
    _fields_ = [
        ("netfn", ctypes.c_ubyte),
        ("cmd", ctypes.c_ubyte),
        ("data_len", ctypes.c_ushort),
        ("data", ctypes.POINTER(ctypes.c_ubyte)),
    ]


class IpmiReq(ctypes.Structure):
    _fields_ = [
        ("addr", ctypes.c_void_p),
        ("addr_len", ctypes.c_uint),
        ("msgid", ctypes.c_long),
        ("msg", IpmiMsg),
    ]


class IpmiRecv(ctypes.Structure):
    _fields_ = [
        ("recv_type", ctypes.c_int),
        ("addr", ctypes.c_void_p),
        ("addr_len", ctypes.c_uint),
        ("msgid", ctypes.c_long),
        ("msg", IpmiMsg),
    ]


IPMICTL_SEND_COMMAND = _ioc(_IOC_READ, IPMI_IOC_MAGIC, 13, ctypes.sizeof(IpmiReq))
IPMICTL_RECEIVE_MSG_TRUNC = _ioc(
    _IOC_READ | _IOC_WRITE, IPMI_IOC_MAGIC, 11, ctypes.sizeof(IpmiRecv)
)


class FanctlError(RuntimeError):
    pass


def run(
    args: list[str],
    *,
    check: bool = True,
    capture: bool = True,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        check=check,
        text=True,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
    )


def sudo_reexec_if_needed() -> None:
    if os.geteuid() == 0:
        return
    os.execvp("sudo", ["sudo", sys.executable, os.path.abspath(__file__), *sys.argv[1:]])


def ipmi_raw(netfn: int, cmd: int, data: list[int] | tuple[int, ...] = ()) -> bytes:
    libc = ctypes.CDLL(None, use_errno=True)
    libc.ioctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_void_p]
    fd = os.open("/dev/ipmi0", os.O_RDWR | os.O_NONBLOCK)
    try:
        payload = (ctypes.c_ubyte * max(1, len(data)))(*data)
        addr = IpmiSystemInterfaceAddr(
            IPMI_SYSTEM_INTERFACE_ADDR_TYPE,
            IPMI_BMC_CHANNEL,
            0,
        )
        msgid = int(time.time_ns() & 0x7FFFFFFF)
        req = IpmiReq(
            ctypes.cast(ctypes.pointer(addr), ctypes.c_void_p),
            ctypes.sizeof(addr),
            msgid,
            IpmiMsg(netfn, cmd, len(data), payload),
        )
        if libc.ioctl(fd, IPMICTL_SEND_COMMAND, ctypes.byref(req)) < 0:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err))

        deadline = time.time() + 5
        while time.time() < deadline:
            select.select([fd], [], [], max(0, min(0.5, deadline - time.time())))
            addr_buf = (ctypes.c_ubyte * 32)()
            data_buf = (ctypes.c_ubyte * 1024)()
            recv = IpmiRecv(
                0,
                ctypes.cast(addr_buf, ctypes.c_void_p),
                ctypes.sizeof(addr_buf),
                0,
                IpmiMsg(0, 0, ctypes.sizeof(data_buf), data_buf),
            )
            result = libc.ioctl(fd, IPMICTL_RECEIVE_MSG_TRUNC, ctypes.byref(recv))
            if result < 0:
                err = ctypes.get_errno()
                if err in (errno.EAGAIN, errno.EINTR):
                    continue
                raise OSError(err, os.strerror(err))
            if recv.recv_type != IPMI_RESPONSE_RECV_TYPE or recv.msgid != msgid:
                continue

            response = bytes(data_buf[: recv.msg.data_len])
            if not response:
                raise FanctlError("empty IPMI response")
            completion = response[0]
            if completion != 0:
                raise FanctlError(
                    f"IPMI command {netfn:#04x}/{cmd:#04x} failed with completion {completion:#04x}"
                )
            return response[1:]
        raise TimeoutError("timed out waiting for IPMI response")
    finally:
        os.close(fd)


def bmc_available() -> bool:
    return Path("/dev/ipmi0").exists()


def get_bmc_mode() -> int | None:
    if not bmc_available():
        return None
    response = ipmi_raw(0x30, 0x45, [0x00])
    if not response:
        return None
    return response[0]


def set_bmc_mode(name: str) -> None:
    value = FAN_MODE_VALUES[name]
    ipmi_raw(0x30, 0x45, [0x01, value])


def get_bmc_zone_percent(zone: int) -> int | None:
    response = ipmi_raw(0x30, 0x70, [0x66, 0x00, zone])
    if not response:
        return None
    return response[0]


def nvidia_gpu_indices() -> list[int]:
    try:
        result = run(
            [
                "nvidia-smi",
                "--query-gpu=index",
                "--format=csv,noheader,nounits",
            ]
        )
    except (FileNotFoundError, subprocess.CalledProcessError):
        return []
    indices = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if line:
            indices.append(int(line))
    return indices


def nvidia_status() -> list[dict[str, str]]:
    try:
        result = run(
            [
                "nvidia-smi",
                "--query-gpu=index,name,temperature.gpu,fan.speed,power.draw,power.limit,clocks.sm,pstate,clocks_throttle_reasons.active",
                "--format=csv,noheader,nounits",
            ]
        )
    except (FileNotFoundError, subprocess.CalledProcessError):
        return []
    rows = []
    keys = [
        "index",
        "name",
        "temp_c",
        "fan_pct",
        "power_w",
        "power_limit_w",
        "sm_clock_mhz",
        "pstate",
        "throttle",
    ]
    for line in result.stdout.splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) == len(keys):
            rows.append(dict(zip(keys, parts)))
    targets = get_gpu_target_temps()
    for row in rows:
        if row["index"] in targets:
            row["target_temp_c"] = str(targets[row["index"]])
    return rows


def get_gpu_target_temps() -> dict[str, int]:
    try:
        result = run(["nvidia-smi", "-q", "-d", "TEMPERATURE"])
    except (FileNotFoundError, subprocess.CalledProcessError):
        return {}
    targets: dict[str, int] = {}
    current_index: str | None = None
    for line in result.stdout.splitlines():
        gpu_match = re.match(r"GPU\s+[0-9A-Fa-f]{8}:", line.strip())
        if gpu_match:
            current_index = str(len(targets))
            continue
        target_match = re.search(r"GPU Target Temperature\s*:\s*(\d+)\s*C", line)
        if target_match and current_index is not None:
            targets[current_index] = int(target_match.group(1))
            current_index = None
    return targets


def set_gpu_target_temp(temp: int) -> None:
    for index in nvidia_gpu_indices():
        run(["nvidia-smi", "-i", str(index), f"--gpu-target-temp={temp}"], capture=True)


def process_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def temp_xorg_pid() -> int | None:
    if not TEMP_X_PID.exists():
        return None
    try:
        pid = int(TEMP_X_PID.read_text().strip())
    except ValueError:
        return None
    if process_alive(pid):
        return pid
    TEMP_X_PID.unlink(missing_ok=True)
    return None


def xenv() -> dict[str, str]:
    env = os.environ.copy()
    env["DISPLAY"] = TEMP_X_DISPLAY
    return env


def nvidia_settings(args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["nvidia-settings", *args],
        check=check,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=xenv(),
    )


def temp_xorg_ready() -> bool:
    try:
        result = nvidia_settings(["-q", "gpus", "-q", "fans"], check=False)
    except FileNotFoundError:
        return False
    return result.returncode == 0 and "[fan:" in result.stdout


def generate_temp_xorg_config() -> None:
    run(
        [
            "nvidia-xconfig",
            "--enable-all-gpus",
            "--allow-empty-initial-configuration",
            "--cool-bits=4",
            "--use-display-device=None",
            "--no-connect-to-acpid",
            f"--output-xconfig={TEMP_X_CONFIG}",
        ]
    )


def stop_temp_xorg() -> None:
    pid = temp_xorg_pid()
    if pid is None:
        for path in (TEMP_X_PID, TEMP_X_CONFIG):
            path.unlink(missing_ok=True)
        return
    try:
        os.kill(pid, signal.SIGTERM)
        deadline = time.time() + 5
        while time.time() < deadline:
            if not process_alive(pid):
                break
            time.sleep(0.2)
        if process_alive(pid):
            os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    finally:
        for path in (TEMP_X_PID, TEMP_X_CONFIG):
            path.unlink(missing_ok=True)


def ensure_temp_xorg() -> None:
    if temp_xorg_ready():
        return
    stop_temp_xorg()
    generate_temp_xorg_config()
    log = TEMP_X_LOG.open("ab")
    proc = subprocess.Popen(
        [
            "Xorg",
            TEMP_X_DISPLAY,
            "-config",
            str(TEMP_X_CONFIG),
            "-logfile",
            str(TEMP_X_LOG),
            "-noreset",
            "-nolisten",
            "tcp",
        ],
        stdout=log,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    log.close()
    TEMP_X_PID.write_text(f"{proc.pid}\n")

    deadline = time.time() + 15
    while time.time() < deadline:
        if proc.poll() is not None:
            raise FanctlError(f"temporary Xorg exited early; see {TEMP_X_LOG}")
        if temp_xorg_ready():
            return
        time.sleep(0.5)
    raise FanctlError(f"temporary Xorg did not become ready; see {TEMP_X_LOG}")


def query_gpu_fan_control() -> dict[str, dict[str, int]]:
    ensure_temp_xorg()
    result = nvidia_settings(["-q", "GPUFanControlState", "-q", "GPUTargetFanSpeed"])
    state: dict[str, dict[str, int]] = {
        "gpu_control_state": {},
        "fan_target_speed": {},
    }
    for line in result.stdout.splitlines():
        gpu_match = re.search(r"GPUFanControlState'.*\[gpu:(\d+)\]\):\s*(\d+)", line)
        if gpu_match:
            state["gpu_control_state"][gpu_match.group(1)] = int(gpu_match.group(2))
            continue
        fan_match = re.search(r"GPUTargetFanSpeed'.*\[fan:(\d+)\]\):\s*(\d+)", line)
        if fan_match:
            state["fan_target_speed"][fan_match.group(1)] = int(fan_match.group(2))
    return state


def set_gpu_auto_fans() -> None:
    ensure_temp_xorg()
    assignments: list[str] = []
    for index in nvidia_gpu_indices():
        assignments.extend(["-a", f"[gpu:{index}]/GPUFanControlState=0"])
    if assignments:
        nvidia_settings(assignments)


def set_gpu_manual_fans(percent: int) -> None:
    ensure_temp_xorg()
    assignments: list[str] = []
    for index in nvidia_gpu_indices():
        assignments.extend(["-a", f"[gpu:{index}]/GPUFanControlState=1"])
    for index in nvidia_gpu_indices():
        assignments.extend(["-a", f"[fan:{index}]/GPUTargetFanSpeed={percent}"])
    if assignments:
        nvidia_settings(assignments)


def restore_gpu_fan_control(snapshot: object) -> None:
    if not isinstance(snapshot, dict):
        set_gpu_auto_fans()
        return
    control_state = snapshot.get("gpu_control_state", {})
    target_speed = snapshot.get("fan_target_speed", {})
    if not isinstance(control_state, dict):
        set_gpu_auto_fans()
        return

    ensure_temp_xorg()
    assignments: list[str] = []
    for index, value in control_state.items():
        if int(value) == 1 and isinstance(target_speed, dict) and str(index) in target_speed:
            assignments.extend(["-a", f"[fan:{index}]/GPUTargetFanSpeed={int(target_speed[str(index)])}"])
        assignments.extend(["-a", f"[gpu:{index}]/GPUFanControlState={int(value)}"])
    if assignments:
        nvidia_settings(assignments)
    else:
        set_gpu_auto_fans()


def snapshot_state(include_gpu_fans: bool = False) -> dict[str, object]:
    state: dict[str, object] = {
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "host": os.uname().nodename,
    }
    try:
        mode = get_bmc_mode()
        if mode is not None:
            state["bmc_mode"] = mode
    except Exception as exc:
        state["bmc_error"] = str(exc)
    targets = get_gpu_target_temps()
    if targets:
        state["gpu_target_temps"] = targets
    if include_gpu_fans:
        state["gpu_fan_control"] = query_gpu_fan_control()
    return state


def write_state_once(state: dict[str, object]) -> None:
    if STATE_PATH.exists():
        return
    tmp_path = STATE_PATH.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
    tmp_path.replace(STATE_PATH)


def restore_state(state: dict[str, object] | None = None) -> None:
    if state is None and STATE_PATH.exists():
        state = json.loads(STATE_PATH.read_text())
    if state is None:
        state = {
            "bmc_mode": FAN_MODE_VALUES[DEFAULT_BMC_MODE],
            "gpu_target_temps": {
                str(index): DEFAULT_GPU_TARGET_TEMP for index in nvidia_gpu_indices()
            },
        }

    if "bmc_mode" in state and bmc_available():
        mode_value = int(state["bmc_mode"])
        mode_name = FAN_MODES.get(mode_value, "standard")
        set_bmc_mode(mode_name)

    target_temps = state.get("gpu_target_temps", {})
    if isinstance(target_temps, dict) and target_temps:
        for index, temp in target_temps.items():
            run(["nvidia-smi", "-i", str(index), f"--gpu-target-temp={int(temp)}"])
    else:
        set_gpu_target_temp(DEFAULT_GPU_TARGET_TEMP)

    if "gpu_fan_control" in state:
        restore_gpu_fan_control(state.get("gpu_fan_control"))
        stop_temp_xorg()
    elif temp_xorg_pid() is not None:
        set_gpu_auto_fans()
        stop_temp_xorg()

    if STATE_PATH.exists():
        STATE_PATH.unlink()


def apply_profile(profile_name: str) -> None:
    profile = PROFILES[profile_name]
    if "bmc_mode" in profile:
        set_bmc_mode(str(profile["bmc_mode"]))
    if "gpu_target_temp" in profile:
        set_gpu_target_temp(int(profile["gpu_target_temp"]))
    if "gpu_fan_percent" in profile:
        set_gpu_manual_fans(int(profile["gpu_fan_percent"]))


def print_status(as_json: bool = False) -> None:
    status: dict[str, object] = {
        "state_file": str(STATE_PATH) if STATE_PATH.exists() else "",
        "gpus": nvidia_status(),
    }
    if bmc_available():
        try:
            mode = get_bmc_mode()
            status["bmc"] = {
                "mode": FAN_MODES.get(mode, f"unknown-{mode}") if mode is not None else "unknown",
                "mode_value": mode,
            }
            zones = {}
            for zone in (0, 1):
                try:
                    zones[str(zone)] = get_bmc_zone_percent(zone)
                except Exception:
                    pass
            if zones:
                status["bmc"]["zones_pct"] = zones  # type: ignore[index]
        except PermissionError:
            status["bmc"] = "permission denied; run with sudo for BMC fan mode"
        except Exception as exc:
            status["bmc"] = f"unavailable: {exc}"
    else:
        status["bmc"] = "no /dev/ipmi0"

    if as_json:
        print(json.dumps(status, indent=2, sort_keys=True))
        return

    print(f"state_file: {status['state_file'] or 'none'}")
    print(f"bmc: {status['bmc']}")
    if status["gpus"]:
        for gpu in status["gpus"]:  # type: ignore[assignment]
            target = gpu.get("target_temp_c", "na")
            print(
                "gpu {index}: {name} temp={temp_c}C target={target}C "
                "fan={fan_pct}% power={power_w}/{power_limit_w}W "
                "clock={sm_clock_mhz}MHz pstate={pstate} throttle={throttle}".format(
                    target=target,
                    **gpu,
                )
            )
    if temp_xorg_pid() is not None:
        try:
            print(f"gpu_direct_fan_control: {query_gpu_fan_control()}")
        except Exception as exc:
            print(f"gpu_direct_fan_control: unavailable: {exc}")


def print_profiles() -> None:
    for name, profile in PROFILES.items():
        hold = int(profile.get("hold", 0))
        hold_text = "restore immediately" if hold == 0 else f"default hold {hold}s"
        print(f"{name:10s} {hold_text:22s} {profile['desc']}")


def parse_duration(value: str) -> int:
    match = re.fullmatch(r"\s*(\d+)\s*([smhdSMHD]?)\s*", value)
    if not match:
        raise argparse.ArgumentTypeError("duration must look like 180, 60s, 3m, 2h, or 1d")
    amount = int(match.group(1))
    unit = match.group(2).lower() or "s"
    multipliers = {
        "s": 1,
        "m": 60,
        "h": 3600,
        "d": 86400,
    }
    return amount * multipliers[unit]


def hold_then_restore(profile_name: str, duration: int) -> None:
    profile = PROFILES[profile_name]
    original = snapshot_state(include_gpu_fans="gpu_fan_percent" in profile)
    write_state_once(original)
    restored = False

    def handle_signal(signum: int, _frame: object) -> None:
        nonlocal restored
        if not restored:
            print(f"\nreceived signal {signum}; restoring previous fan state", file=sys.stderr)
            restore_state(original)
            restored = True
        raise SystemExit(128 + signum)

    old_handlers = {}
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        old_handlers[sig] = signal.signal(sig, handle_signal)

    try:
        apply_profile(profile_name)
        print(f"applied {profile_name}; holding for {duration}s")
        deadline = time.monotonic() + duration
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(remaining, 5))
        restore_state(original)
        restored = True
        print("restored previous fan state")
    finally:
        for sig, handler in old_handlers.items():
            signal.signal(sig, handler)
        if not restored:
            restore_state(original)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Temporary fan profiles for sgpu")
    subparsers = parser.add_subparsers(dest="command")

    subparsers.add_parser("profiles")
    status_parser = subparsers.add_parser("status")
    status_parser.add_argument("--json", action="store_true")
    subparsers.add_parser("restore")

    apply_parser = subparsers.add_parser("apply")
    apply_parser.add_argument("profile", nargs="?", choices=sorted(PROFILES))
    apply_parser.add_argument("--profile", dest="profile_opt", choices=sorted(PROFILES))
    apply_parser.add_argument("--duration", type=parse_duration, help="hold duration, e.g. 180, 60s, 3m, 2h")

    for name in PROFILES:
        shortcut = subparsers.add_parser(name)
        shortcut.add_argument("--duration", type=parse_duration, help="hold duration, e.g. 180, 60s, 3m, 2h")

    args = parser.parse_args(argv)
    command = args.command or "status"

    if command == "profiles":
        print_profiles()
        return 0
    if command == "status":
        print_status(as_json=args.json)
        return 0

    sudo_reexec_if_needed()

    if command == "restore":
        restore_state()
        print_status()
        return 0

    if command == "apply":
        profile_name = args.profile_opt or args.profile
        if profile_name is None:
            parser.error("apply requires a profile name or --profile")
    else:
        profile_name = command

    profile = PROFILES[profile_name]
    default_hold = int(profile.get("hold", DEFAULT_HOLD_SECONDS))
    duration = args.duration if getattr(args, "duration", None) is not None else default_hold

    if duration <= 0:
        apply_profile(profile_name)
        if profile_name in ("default", "balanced"):
            if STATE_PATH.exists():
                STATE_PATH.unlink()
        print_status()
        return 0

    hold_then_restore(profile_name, duration)
    print_status()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
