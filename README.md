<p align="center"><img src="docs/assets/oehoe-logo.svg" alt="oeHoe" width="160"></p>

# oeHoe-OpenHop

oeHoe-OpenHop is a plugin for [OpenHop](https://github.com/openhop-dev/openhop_repeater). It lets the official, unmodified OpenHop use a multi-channel LoRa concentrator: every channel you switch on appears in OpenHop as a radio of its own, an openHop TCP modem.

oeHoe-OpenHop uses what OpenHop already offers wherever it can. OpenHop chooses the radio settings, sets the duty cycle, repeats between radios, shows the sensors and reads the GPS. oeHoe-OpenHop drives the hardware and adds only what OpenHop cannot do itself.

**License:** noncommercial. The code is under PolyForm Noncommercial 1.0.0 and the documentation under CC BY-NC 4.0; commercial use needs a separate written agreement, see [COMMERCIAL.md](COMMERCIAL.md).

## Hardware that works

| Board | What it has |
|---|---|
| SenseCAP M1, 868 MHz | A Raspberry Pi 4 with an SX1302 concentrator and an SX1261 side radio |
| Seeed WM1302 (SPI, EU868) on the Seeed WM1302 Pi HAT | An SX1302 concentrator with an SX1262 side radio, and a GPS on the HAT |

Both boards have seven receive channels. The [hardware guide](guide/hardware.md) shows which LoRa settings each channel can use.

## What you need

- A Raspberry Pi with the **64-bit** Raspberry Pi OS. Tested: Raspberry Pi OS trixie, 64-bit and headless, on a Raspberry Pi 4. Not tested yet: a Raspberry Pi 3B. Check the system with `dpkg --print-architecture`: it must say `arm64` (`uname -m` is not enough, because the 32-bit system can run a 64-bit kernel).
- One of the boards above.
- OpenHop, installed with its own installer.

## Installation

1. Install OpenHop as OpenHop describes it.
2. Open OpenHop's web interface and go through its setup wizard. As the radio, choose the **openHop TCP modem** on `127.0.0.1`, port `5055`.
3. Download the plugin, `oehoe-<version>-py3-none-linux_aarch64.whl`, from the releases of this repository.
4. In OpenHop, open **Plugins**, install the plugin from the file and enable it.
5. Open the oeHoe-OpenHop page at `http://<pi>:8000/plugins/oehoe/`. If your board is not the SenseCAP M1, choose its board profile on the **Settings** tab and save.
6. The **Status** tab shows whether the Pi needs a one-time step as root. If it does, it shows the exact command, for example:
   ```bash
   sudo /var/lib/openhop_repeater/plugins/oehoe/current/venv/bin/oehoe-plugin setup --board <profile>
   ```
   Run it on the command line of the Pi, then reboot.

oeHoe-OpenHop then writes its radios into OpenHop's configuration, with a backup, and restarts OpenHop. To update oeHoe-OpenHop, disable the plugin, install the newer file and enable it again; the settings stay.

## More information

- [Hardware and channels](guide/hardware.md): the boards, how they differ, and the LoRa settings per channel.
- [oeHoe-OpenHop and OpenHop](guide/openhop.md): how they work together, the plugin page and its settings, and how to remove the plugin.
- [System service](guide/service.md): oeHoe-OpenHop without the plugin, and its command line.

## Scope and contributions

oeHoe-OpenHop has a clear scope and uses OpenHop's own features wherever possible. Bug reports are welcome as issues. Requests for features that OpenHop already offers, or that fall outside this scope, are closed. Pull requests are not accepted. There is no promise of support or of a reply.

## License

| What | License |
|---|---|
| Code | [PolyForm Noncommercial 1.0.0](LICENSES/PolyForm-Noncommercial-1.0.0.txt) |
| Documentation | [CC BY-NC 4.0](LICENSES/CC-BY-NC-4.0.txt) |
| Name and logo | All rights reserved |

Commercial use needs a separate agreement, see [COMMERCIAL.md](COMMERCIAL.md). Parts made by others keep their own licenses: the parts of the HAL overlay in `hal/overlay/` that come from Semtech (Revised BSD), Chart.js and the colour tokens of OpenHop's web interface (MIT), and the fonts Inter and Michroma (SIL Open Font License). See [LICENSE](LICENSE) for the full terms.
