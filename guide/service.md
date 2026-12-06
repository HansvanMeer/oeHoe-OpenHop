# oeHoe-OpenHop as a system service

Instead of as a plugin, oeHoe-OpenHop can run as a system service next to OpenHop. The plugin is easier; use the service only when you need it.

Requirements: the 64-bit Raspberry Pi OS (see the README), the official OpenHop installed with its own installer, and no other program that drives the concentrator.

1. Install OpenHop as OpenHop describes it:
   ```bash
   git clone https://github.com/openhop-dev/openhop_repeater.git
   cd openhop_repeater && sudo bash manage.sh install
   ```
2. Copy this repository to the Pi and run the installer:
   ```bash
   sudo ./install/install.sh --board sensecap_m1
   ```
3. Choose the receivers (modems) in `/etc/oehoe/config.yaml` (documented in `install/config.example.yaml`), check the file and add the radios to OpenHop. Then choose frequency, bandwidth and the rest in OpenHop:
   ```bash
   sudo /opt/oehoe/venv/bin/oehoe-radio check
   sudo /opt/oehoe/venv/bin/oehoe-radio apply-openhop-config
   sudo systemctl restart oehoe-radio openhop-repeater
   ```
   Reboot instead when the installer asks for it (boot settings for SPI and I2C).

The installer creates the service user `oehoe` (no root, no `sudo`), installs into `/opt/oehoe` with its own virtual environment, and keeps the configuration in `/etc/oehoe` and its data in `/var/lib/oehoe`. The only change to OpenHop is the radio part of `/etc/openhop_repeater/config.yaml` (`radios`, `fabric`, `radio_type`, `modem_tcp` and `radio`) plus oeHoe-OpenHop's own entries under `sensors` (one for oeHoe-OpenHop and one per sensor of the board, shown on OpenHop's sensor page), with a backup in `/var/backups/oehoe`. The random delay before a repeat (`delays`) stays OpenHop's own.

## Updating

- **OpenHop:** with OpenHop's own update (`manage.sh upgrade` or the web UI). oeHoe-OpenHop keeps working.
- **oeHoe-OpenHop as a plugin:** see the README.
- **oeHoe-OpenHop as a system service:** run the installer again from a newer copy of this repository. `/etc/oehoe/config.yaml` is kept.

## Removing

```bash
sudo ./install/uninstall.sh            # removes the service and the program, restores OpenHop's radio settings
sudo ./install/uninstall.sh --purge    # also removes /etc/oehoe and /var/lib/oehoe
```

## Command line

| Command | What it does |
|---|---|
| `oehoe-radio check` | Validate the configuration, including the limits of the hardware |
| `oehoe-radio openhop-config` | Show the radio settings for OpenHop |
| `oehoe-radio apply-openhop-config` | Write them into OpenHop's configuration, with a backup (`--dry-run` only shows them) |
| `oehoe-radio restore-openhop-config` | Restore OpenHop's radio settings from the backup |
| `oehoe-radio status` | Show the state of the running service |
| `oehoe-radio run` | Run the service (systemd does this) |

The status API listens on `127.0.0.1:5065`: `/api/status` gives the full state, `/api/stats` gives counters and temperature in the format of OpenHop's `openhop_modem` sensor.
