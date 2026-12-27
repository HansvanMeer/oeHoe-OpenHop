<p align="center"><img src="docs/assets/oehoe-logo.svg" alt="oeHoe" width="160"></p>

<h1 align="center">oeHoe</h1>

<p align="center"><b>Multi-channel LoRa hardware as radios for OpenHop</b></p>

<p align="center">
  <a href="https://github.com/HansvanMeer/oeHoe-OpenHop/releases/latest">Download</a> ·
  <a href="https://github.com/HansvanMeer/oeHoe-OpenHop/wiki/Hardware-and-channels">Hardware</a> ·
  <a href="https://github.com/HansvanMeer/oeHoe-OpenHop/wiki/How-it-works">How it works</a> ·
  <a href="https://github.com/HansvanMeer/oeHoe-OpenHop/issues">Issues</a>
</p>

oeHoe is a plugin for [OpenHop](https://github.com/openhop-dev/openhop_repeater). It connects LoRa hardware with more than one receiver to the official, unmodified OpenHop: every channel you switch on appears there as a radio of its own. OpenHop keeps doing what it does, such as the radio settings, the duty cycle and the repeating; oeHoe drives the hardware and shows what it receives.

<p align="center"><img src="docs/assets/overview.gif" alt="The Overview tab of the plugin page, live: packets come in and go out on the timeline of each channel, and pointing at a packet shows its details" width="820"></p>

- **More channels from one board.** The SenseCAP M1 and the WM1302 have seven receive channels, of which OpenHop uses up to two at a time.
- **A second chance when packets collide.** While channel E is off, its receiver listens along with channel G and goes for the stronger packet.
- **See what happens.** Every frame shows live on the page, with charts of the last hours and days, and a clear message when something needs attention.

## Supported hardware

| | SenseCAP M1<br>868 MHz | Seeed WM1302 (SPI)<br>on the WM1302 Pi HAT, EU868 | oeHoe stack<br>Dual-RF v1.4a + PWR v1.4a, 868 MHz |
|---|:---:|:---:|:---:|
| LoRa radios | SX1302 + SX1261 | SX1302 + SX1262 | 2 |
| Receive channels | 7 | 7 | 2 |
| Channels in OpenHop at a time | 2 | 2 | 2 |
| TX power | 12 to 27 dBm | 12 to 27 dBm | 1 to 30 dBm |
| Check for a free channel before sending | ✅ | ✅ | ✅ |
| Second receiver (mirror) for packets that collide | ✅ | ✅ | ✅ |
| Spectrum of the band | ✅ | ✅ | ✅ |
| GPS, for the location and the clock of the Pi | – | ✅ | – |
| Temperature | ✅ | ✅ | ✅ |
| Measures the antenna (VSWR) and the power sent | – | – | ✅ |
| Watches the supplies and the fan | – | – | ✅ |
| Live page with charts and a log | ✅ | ✅ | ✅ |
| Checks whether the Pi is set up right | ✅ | ✅ | ✅ |

Included but not tested: the SenseCAP M1 for 915 MHz, and the WM1302 for US915 and AS923. The [wiki](https://github.com/HansvanMeer/oeHoe-OpenHop/wiki/Hardware-and-channels) shows which LoRa settings each channel can use.

> [!IMPORTANT]
> An SX1302 or SX1303 module needs an SX1261 or SX1262 side radio. Modules without one, such as the RAK2287 in many hotspot miners, do not work with oeHoe.

### The oeHoe stack

Two boards for OpenHop on 868 MHz that stack on a Raspberry Pi. Their firmware and services come with oeHoe.

- **Dual-RF v1.4a** has two LoRa radios on one antenna. One keeps listening while the other checks the channel, listens along or scans the band. It transmits up to 30 dBm at the antenna connector, and measures the antenna with every packet.
- **PWR v1.4a** powers the stack and the Pi, and watches the supplies, the temperatures and the fan.

oeHoe turns all of that into one verdict: all good, or what is wrong and what to do about it. The one-time command below also puts the two services of the stack on the Pi.

## What you need

- One of the supported boards.
- A Raspberry Pi 4 Model B or 3 Model B+ (tested; [other models](https://github.com/HansvanMeer/oeHoe-OpenHop/wiki/Hardware-and-channels#which-raspberry-pi)).
- The latest **64-bit** Raspberry Pi OS, preferably a clean install. `dpkg --print-architecture` must say `arm64`.
- OpenHop 1.1.5 or newer, installed with its own installer.

## Installation

1. In OpenHop's setup wizard, choose **Network Wi-Fi Based** as the hardware, then **openHop Modem (Wi-Fi / Ethernet)**, with the address `127.0.0.1` and port `5055`.
2. In OpenHop, open **Plugins**, then **Catalogue**, and choose **Install** at oeHoe.
3. Open the oeHoe page at `http://<pi>:8000/plugins/oehoe/`, in the browser where you are logged in to OpenHop. If your board is not the SenseCAP M1 for 868 MHz, choose it on the **Settings** tab and press **Save and restart**.
4. If the **Overview** tab shows a command, run it once on the command line of the Pi, then reboot. For the SenseCAP M1 it is:
   ```bash
   sudo /var/lib/openhop_repeater/plugins/oehoe/current/venv/bin/oehoe-plugin setup
   ```

oeHoe then adds its radios to OpenHop's configuration, with a backup, and restarts OpenHop. It works when the Overview tab says *Running, all good* and each channel is *in OpenHop*. You change the frequency and the other radio settings in OpenHop, as for any radio.

**To update**, choose **Update** under **Plugins** in OpenHop; your settings stay. The wiki has the rest: [before you install](https://github.com/HansvanMeer/oeHoe-OpenHop/wiki/Before-you-install), [when something is wrong](https://github.com/HansvanMeer/oeHoe-OpenHop/wiki/How-it-works#when-something-is-wrong), and [updating and removing](https://github.com/HansvanMeer/oeHoe-OpenHop/wiki/How-it-works#updating-and-removing-the-plugin).

> [!WARNING]
> Use oeHoe at your own risk. It does not limit the TX power to what the law allows: the rules of your country, with your antenna and cable, are up to you.

## Contributions

Bug reports are welcome as issues. Requests for what OpenHop already offers are closed, and pull requests are not accepted. There is no promise of support or of a reply.

## License

oeHoe is free for noncommercial use: the code under [PolyForm Noncommercial 1.0.0](LICENSES/PolyForm-Noncommercial-1.0.0.txt), the documentation under [CC BY-NC 4.0](LICENSES/CC-BY-NC-4.0.txt). The name and the logo are reserved. Commercial use needs a separate written agreement, see [COMMERCIAL.md](COMMERCIAL.md). Parts made by others keep their own licenses, see [LICENSE](LICENSE).
