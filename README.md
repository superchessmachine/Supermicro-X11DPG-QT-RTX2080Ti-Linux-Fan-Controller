# Supermicro X11DPG-QT + RTX 2080 Ti Linux Fan Controller

Runtime-only fan-control tooling for the Supermicro SYS-7049GP-TRT /
X11DPG-QT platform with four NVIDIA GeForce RTX 2080 Ti GPUs.

The controller is designed for temporary fan holds and explicit restoration.
It does not install packages, create systemd units, create cron jobs, edit
`/etc/X11/xorg.conf`, install kernel modules, or add boot-time hooks.

## Supported Control Paths

- Supermicro chassis fans through the local BMC/IPMI runtime interface.
- NVIDIA GPU fans through `nvidia-settings` using a temporary headless
  `Xorg :99` control display with `Coolbits=4`.
- NVIDIA GPU target temperature through `nvidia-smi` for stock restore only.

## Quick Start

```bash
cd ~/FanControl
./scripts/fanctl.py status
./scripts/fanctl.py profiles
./scripts/fanctl.py max --duration 3m
./scripts/restore-default-fans.sh
```

The script asks for sudo when it needs to write BMC fan mode, set NVIDIA GPU
runtime state, or start/stop the temporary Xorg control display.

## Profiles

- `default` / `balanced`: current stock behavior on this host, Supermicro
  optimal fan mode and GPU target temp 84 C.
- `standard`: Supermicro standard fan mode, GPU fans unchanged.
- `optimal`: Supermicro optimal fan mode, GPU fans unchanged.
- `heavyio`: Supermicro high-airflow mode, GPU fans fixed at 75%, GPU target
  temp unchanged.
- `cool`: Supermicro high-airflow mode, GPU fans fixed at 85%, GPU target temp
  unchanged.
- `max`: Supermicro full chassis fan mode, GPU fans fixed at 100%, GPU target
  temp unchanged.
- `gpu-cool`: GPU fans fixed at 85%, chassis fans and GPU target temp
  unchanged.
- `gpu-max`: GPU fans fixed at 100%, chassis fans and GPU target temp
  unchanged.
- `case-full`: Supermicro full chassis fan mode only.

Examples:

```bash
./scripts/fanctl.py max --duration 180
./scripts/fanctl.py gpu-max --duration 60
./scripts/fanctl.py case-full --duration 10m
```

## Restoration

Non-default profile commands stay in the foreground during the hold. The script
snapshots the current BMC fan mode, GPU target temperatures, and GPU fan-control
state before applying a profile. Timer expiry, Ctrl-C, SSH hangup, or SIGTERM
restores the previous state.

The high-airflow profiles intentionally do not lower NVIDIA target temperature.
Lowering target temperature can make the driver report `SW Thermal Slowdown`
even while the physical fans are running faster. These profiles control fan
speed directly and leave the target temperature at the machine's current value.
If a GPU remains above the current target temperature under load, the driver may
still report real/default-target thermal slowdown; the profiles just avoid
creating an artificial slowdown by lowering the target.

After a hard power cut or `SIGKILL` during an active hold, run:

```bash
./scripts/restore-default-fans.sh
```

## Runtime Files

All controller runtime state is temporary:

- `/tmp/fanctl-sgpu-state.json`
- `/tmp/fanctl-sgpu-xorg.conf`
- `/tmp/fanctl-sgpu-xorg.log`
- `/tmp/fanctl-sgpu-xorg.pid`

These are removed or ignored on restore and do not persist across reboot.
