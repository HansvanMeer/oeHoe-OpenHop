# oeHoe-OpenHop and OpenHop

oeHoe-OpenHop drives the radio hardware itself and offers it to OpenHop as one or more virtual **openHop Modems** over TCP (OpenHop radio type `modem_tcp`). OpenHop connects to them as to any other TCP modem. Nothing in OpenHop is changed, so OpenHop can be updated on its own.

On a board with an SX1302 concentrator, the path to the hardware looks like this:

```mermaid
flowchart TB
    OH["OpenHop<br/>(unchanged)"]
    P["oeHoe-OpenHop<br/>TX queue, CAD and LBT, RX pipeline, status API on 127.0.0.1:5065"]
    D["lora_pkt_fwd and the SX1302 HAL<br/>with the oeHoe-OpenHop changes"]
    H["SX1302 concentrator<br/>and side radio (SX1261 or SX1262)"]
    OH <-- "openHop Modem protocol over TCP, 127.0.0.1:5055<br/>one port per modem" --> P
    P <-- "Semtech UDP, 127.0.0.1:1730" --> D
    D <-- SPI --> H
```

## Who does what

OpenHop does what it can do itself, and oeHoe-OpenHop does not do it a second time:

- **Radio settings.** Frequency, bandwidth, spreading factor, coding rate, TX power and preamble are chosen in OpenHop, per radio (Configuration, Radio Hardware). oeHoe-OpenHop checks them against the hardware and applies them. A setting that the hardware cannot do is shown on the plugin page with the reason; OpenHop keeps retrying it until you change it in OpenHop.
- **Duty cycle, repeating between radios, sensors and GPS.** OpenHop sets the duty cycle, repeats between at most two radios, shows the sensors of the board on its sensor page and reads the GPS of the board. Whether the node advertises its location is set in OpenHop as well.
- **TX power.** oeHoe-OpenHop sets no legal TX power limit: staying within the rules of your country, with your antenna and cable, is up to you. The only limit is the TX gain table of the board.

## What oeHoe-OpenHop adds

- **One transmitter.** All channels transmit through one radio and one antenna, one packet at a time.
- **TX queue** per channel, with priority for ACKs, round robin between channels, a time to live and retries.
- **Hardware CAD** on the side radio (SX1261 or SX1262) whenever OpenHop asks for one; OpenHop waits and retries when the channel is busy, as it does for all hardware.
- **Energy threshold** on or off per channel: no transmission while the RSSI on the channel is above a level in dBm.
- **Receive only:** a switch on the plugin page makes oeHoe-OpenHop refuse every transmission before the radio, with a line in the log for each refused request; OpenHop carries on without reconnecting. Set OpenHop's mode to `no_tx` as well, so that it does not try.
- **Frame log:** a switch for one CSV line per received frame, also with a CRC error (time in UTC, RSSI, SNR, length, a hash of the bytes and the settings of the channel), for comparing the reception with another node frame by frame. Off by default; every hour a line with the offset of the clock according to NTP.
- **62.5 kHz channels**, received through the side radio or radio B.
- **Receive side:** CRC counting with SNR bands, dropping a frame that two demodulators read out (byte for byte the same), an RSSI offset per receiver and RX boost. Repeats by neighbours and echoes of the node's own packets go to OpenHop, which recognises its own echo and learns paths and neighbour links from the copies.
- **Regions of the world:** 30 regions (LoRaWAN Regional Parameters and the national bands Meshtastic keeps) and CUSTOM; a board allows every region within its frequency range. Which frequencies a channel may transmit on follows from the region.
- **Health:** systemd watchdog, a warning on long silence on the receive side (also for a single receiver that hears nothing while another one does), counters and temperature on a small HTTP API. The LoRa receiver of the side radio is watched: when it is found out of RX it is started again at once, and when it gets no frame at all for 5 minutes it is set up again with a CAD, with its last state in the log. Every transmission and every CAD already sets it up again, so on a node that transmits this is rarely needed. On a channel where nothing arrives it waits twice as long after each attempt, up to an hour, so a quiet channel does not fill the log; only the first attempt of a silence is a warning.

`lora_pkt_fwd` and the SX1302 HAL carry the oeHoe-OpenHop overlay: CAD on request and the energy threshold on the side radio, feedback after every transmission and fixes (`hal/`). The plugin brings them ready-built; the system service builds them from source during installation.

## The one-time setup as root

The setup does what the plugin cannot do as OpenHop's user. It shows each change and changes nothing twice:

- SPI and I2C on in `config.txt`, and a fixed VPU clock (`core_freq_min`), so that the SPI clock stays stable;
- on a board whose side radio has its chip select on another pin than CE1: the overlay that moves CE1 there;
- on a board with a GPS on the UART: the UART on, no serial console on it, and OpenHop's user in the group `dialout`, so that OpenHop can read the GPS;
- `i2c-dev` loaded at boot, and a small service that tunes the SPI at every boot (CPU governor `performance`, SPI polling, real-time priority for the SPI thread);
- OpenHop's user (`repeater`) in the groups `spi`, `i2c` and `gpio`.

Once it runs, oeHoe-OpenHop writes one `modem_tcp` radio per modem and its sensors into OpenHop's configuration (with a backup) and restarts OpenHop. After a restart of the plugin, OpenHop reconnects within 30 seconds.

## The plugin page

The page has the look of OpenHop's own pages and follows the theme chosen in OpenHop (light, dark or one of its other themes), with the oeHoe logo in the header. OpenHop opens it in a new tab; *← OpenHop* goes back.

### Status

- The state of oeHoe-OpenHop and the board, the region, and what oeHoe-OpenHop does with the radio settings in OpenHop. The button restarts oeHoe-OpenHop; reception stops for about 15 seconds.
- *What the Pi still needs*: a problem that stops the radio, with the command that fixes it.
- *For the GPS of the board*: what the GPS still needs from the Pi. This does not stop the radio.
- *RF centre close to channel E or G* and *Channel G receives nothing*: something that keeps channel E or G from receiving well (the frequency the SX1302 is tuned to, or an old `lora_pkt_fwd` without channel G), with what to do about it. The other channels go on.
- *GPS of the board*: the fix, the satellites, the strongest signal, the time from the GPS, and whether OpenHop keeps the clock of the Pi right with it. The position is never shown here; OpenHop's own GPS page has it.
- *Modems*: per channel the receiver, the address for OpenHop, the settings OpenHop chose, and the counters (CRC errors also as a share of all packets). Click a row for all its counters, CAD included. A setting that the hardware cannot do is shown with the reason; OpenHop keeps retrying it until you change it in OpenHop. Below the table a bar shows the channels, the RF centre of the SX1302 and where that centre may not be (too close to channel E or G).
- *Hardware*: `lora_pkt_fwd` (its build, its link and its restarts), the RF centre and how far it is from channel E and G, and how the radios of channel E and G are doing. Then *Sensors of the board* and *Recent events*.

### Charts

per radio, the SNR and RSSI of received packets, and CRC errors next to weak packets, read from OpenHop's own records.

### Settings

| Setting | What it does |
|---|---|
| Board profile, region | The hardware, and the region of the world. The region sets the frequencies oeHoe-OpenHop may transmit on; with CUSTOM you set the limits yourself. |
| Sensors | Read the sensors of the board and show them in OpenHop. |
| GPS | Only on a board with a GPS: OpenHop reads it for its location and to keep the clock of the Pi right. Whether OpenHop advertises the location is set in OpenHop. On by default. |
| Radios | The channels of the board. Each channel you switch on becomes a virtual openHop Modem with its own TCP port, shown with its address for OpenHop. At most two at a time, because OpenHop repeats between at most two radios. A new name here also renames the radio in OpenHop (a name given in OpenHop itself stays as long as the name here does not change). |
| Radio settings in OpenHop | Written by oeHoe-OpenHop (the default), left alone, or given back to OpenHop (before you remove the plugin). |
| Receive only | oeHoe-OpenHop refuses every transmission before the radio, with a line in the log for each one. Set OpenHop's mode to `no_tx` as well. |
| Frame log | One CSV line per received frame, in the data folder of the plugin. Off by default. |
| Advanced | Queue size, lifetime and retries per modem, the deadline per transmission, the sensor interval, oeHoe-OpenHop's HTTP port and the RF centre of the SX1302. |

"Save and restart" applies them. All settings are also in OpenHop's plugin settings (Plugins, oeHoe-OpenHop, Settings), as JSON with the same keys as `install/config.example.yaml`.

### Log

The last 300 lines of oeHoe-OpenHop's log.

## Updating and removing the plugin

- **Updating:** disable the plugin, install the newer wheel in the same way, and enable it again. The settings stay.
- **Removing:** on the Settings tab, choose "Give OpenHop its own radio settings back" and save; OpenHop gets its radio settings back from the backup. Then disable and remove the plugin. The changes of the setup step (SPI, I2C and the rest) stay.
