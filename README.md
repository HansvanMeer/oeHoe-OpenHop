<p align="center"><img src="docs/assets/oehoe-logo.svg" alt="oeHoe" width="160"></p>

<h1 align="center">oeHoe-OpenHop</h1>

<p align="center"><b>Multi-channel LoRa hardware as radios for OpenHop</b></p>

<p align="center">
  <a href="https://github.com/HansvanMeer/oeHoe-OpenHop/releases/latest">Download</a> ·
  <a href="https://github.com/HansvanMeer/oeHoe-OpenHop/wiki/Hardware-and-channels">Hardware</a> ·
  <a href="https://github.com/HansvanMeer/oeHoe-OpenHop/wiki/How-it-works">How it works</a> ·
  <a href="https://github.com/HansvanMeer/oeHoe-OpenHop/issues">Issues</a>
</p>

oeHoe-OpenHop is a plugin for [OpenHop](https://github.com/openhop-dev/openhop_repeater). It lets the official, unmodified OpenHop use multi-channel LoRa hardware: every channel you switch on appears in OpenHop as a radio of its own, an openHop TCP modem. Among others, it works with SX1302 and SX1303 concentrator modules that have an SX1261 or SX1262 side radio.

oeHoe-OpenHop uses what OpenHop already offers wherever it can. OpenHop chooses the radio settings, sets the duty cycle, repeats between radios, shows the sensors and reads the GPS. oeHoe-OpenHop drives the hardware and adds only what OpenHop cannot do itself.

> [!NOTE]
> **Noncommercial license.** The code is under PolyForm Noncommercial 1.0.0 and the documentation under CC BY-NC 4.0. Commercial use needs a separate written agreement, see [COMMERCIAL.md](COMMERCIAL.md).

## How it works

```mermaid
flowchart LR
    subgraph Pi["Raspberry Pi"]
        OH["OpenHop<br/>(unchanged)"]
        P["oeHoe-OpenHop<br/>plugin"]
        D["Hardware driver<br/>(SX1302 boards: lora_pkt_fwd)"]
    end
    OH <-- "one TCP modem<br/>per channel" --> P
    P <--> D
    D <--> H["LoRa radio hardware"]
```

## The plugin page

<table>
  <tr>
    <td align="center" valign="top"><b>Status</b><br><img src="docs/assets/screenshot-status.png" alt="The Status tab: the state, the GPS of the board, the modems and their frequencies" width="260"></td>
    <td align="center" valign="top"><b>Charts</b><br><img src="docs/assets/screenshot-charts.png" alt="The Charts tab: the SNR of received packets per band, and CRC errors next to weak packets" width="260"></td>
    <td align="center" valign="top"><b>Settings</b><br><img src="docs/assets/screenshot-settings.png" alt="The Settings tab: the board, the region and the seven channels of the board" width="260"></td>
  </tr>
</table>

## Hardware that works

| Board | What it has |
|---|---|
| SenseCAP M1, 868 MHz | A Raspberry Pi 4 with an SX1302 concentrator and an SX1261 side radio |
| Seeed WM1302 (SPI, EU868) on the Seeed WM1302 Pi HAT | An SX1302 concentrator with an SX1262 side radio, and a GPS on the HAT |

Both boards have seven receive channels. The [wiki](https://github.com/HansvanMeer/oeHoe-OpenHop/wiki/Hardware-and-channels) shows which LoRa settings each channel can use, and how long a packet is on air.

Not tested yet, but they should work: the SenseCAP M1 for 915 MHz, and the Seeed WM1302 (SPI) for US915 or AS923 with an SX1262 side radio. See [Not tested yet](https://github.com/HansvanMeer/oeHoe-OpenHop/wiki/Hardware-and-channels#not-tested-yet) on the wiki.

> [!IMPORTANT]
> An SX1302 or SX1303 concentrator module must have an SX1261 or SX1262 side radio. Modules without one, such as the RAK2287 in many hotspot miners, do not work with oeHoe-OpenHop.

## What you need

- A Raspberry Pi with the **64-bit** Raspberry Pi OS: see [Which Raspberry Pi](#which-raspberry-pi). Tested with Raspberry Pi OS trixie, 64-bit and headless.
- One of the boards above.
- OpenHop 1.1.5 or newer, installed with its own installer.

> [!IMPORTANT]
> The plugin only runs on the 64-bit Raspberry Pi OS. Check it with `dpkg --print-architecture`: it must say `arm64`. `uname -m` is not enough, because the 32-bit system can run a 64-bit kernel.

### Which Raspberry Pi

| Raspberry Pi | Works? |
|---|---|
| Pi 4 Model B, Pi 3 Model B+ | Yes, tested |
| Pi 400, Compute Module 4, Pi 3 Model B | Not tested, but they should work: they have the processor of a tested model |
| Pi Zero 2 W, Pi 3 Model A+ | Not tested yet: they have only 512 MB of memory |
| Pi 5, Pi 500, Compute Module 5 | Not tested yet: they have a different chip for the pins (RP1) |
| Pi 1, Pi Zero, Pi Zero W, Pi 2 Model B | No: they have no 64-bit processor (only the rare Pi 2 Model B v1.2 has one) |

The wiki says more about each of them: [Which Raspberry Pi](https://github.com/HansvanMeer/oeHoe-OpenHop/wiki/Hardware-and-channels#which-raspberry-pi).

## Installation

1. Install OpenHop as OpenHop describes it.
2. Open OpenHop's web interface and go through its setup wizard. As the radio, choose the **openHop TCP modem** on `127.0.0.1`, port `5055`.
3. Download the plugin, `oehoe-<version>-py3-none-linux_aarch64.whl`, from the [releases](https://github.com/HansvanMeer/oeHoe-OpenHop/releases/latest) of this repository.
4. In OpenHop, open **Plugins**, install the plugin from the file and enable it.
5. Open the oeHoe-OpenHop page at `http://<pi>:8000/plugins/oehoe/`. If your board is not the SenseCAP M1, choose its board profile on the **Settings** tab and save.
6. The **Status** tab shows whether the Pi needs a one-time step as root. If it does, it shows the exact command, for example:
   ```bash
   sudo /var/lib/openhop_repeater/plugins/oehoe/current/venv/bin/oehoe-plugin setup --board <profile>
   ```
   Run it on the command line of the Pi, then reboot.

oeHoe-OpenHop then writes its radios into OpenHop's configuration, with a backup, and restarts OpenHop. To update oeHoe-OpenHop, disable the plugin, install the newer file and enable it again; the settings stay.

> [!WARNING]
> Use oeHoe-OpenHop at your own risk (see the disclaimer in [LICENSE](LICENSE)). It does not limit the TX power to what the law allows: the rules of your country, with your antenna and cable, are up to you.

## More information

The [wiki](https://github.com/HansvanMeer/oeHoe-OpenHop/wiki) has the rest:

- [Before you install](https://github.com/HansvanMeer/oeHoe-OpenHop/wiki/Before-you-install): what the plugin needs, changes, runs and sends.
- [Hardware and channels](https://github.com/HansvanMeer/oeHoe-OpenHop/wiki/Hardware-and-channels): the boards, how they differ, the LoRa settings per channel and the airtime of a packet.
- [How it works](https://github.com/HansvanMeer/oeHoe-OpenHop/wiki/How-it-works): how oeHoe-OpenHop and OpenHop work together, the plugin page and its settings, and how to remove the plugin.
- [System service](https://github.com/HansvanMeer/oeHoe-OpenHop/wiki/System-service): oeHoe-OpenHop without the plugin, and its command line.

## Scope and contributions

oeHoe-OpenHop has a clear scope and uses OpenHop's own features wherever possible. Bug reports are welcome as issues. Requests for features that OpenHop already offers, or that fall outside this scope, are closed. Pull requests are not accepted. There is no promise of support or of a reply.

## License

| What | License | In short |
|---|---|---|
| Code | [PolyForm Noncommercial 1.0.0](LICENSES/PolyForm-Noncommercial-1.0.0.txt) | Use, change and share it for any noncommercial purpose |
| Documentation | [CC BY-NC 4.0](LICENSES/CC-BY-NC-4.0.txt) | Share and adapt it with credit, for noncommercial purposes |
| Name and logo | All rights reserved | You may use them to refer to this project |

Commercial use needs a separate agreement, see [COMMERCIAL.md](COMMERCIAL.md). Parts made by others keep their own licenses: the parts of the HAL overlay in `hal/overlay/` that come from Semtech (Revised BSD), Chart.js and the colour tokens of OpenHop's web interface (MIT), and the fonts Inter and Michroma (SIL Open Font License). See [LICENSE](LICENSE) for the full terms.
