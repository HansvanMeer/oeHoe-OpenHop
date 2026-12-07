# Hardware and channels

oeHoe-OpenHop runs on a Raspberry Pi with the 64-bit Raspberry Pi OS. Two boards work today. Both have an SX1302 concentrator with two SX1250 radios and a side radio, driven by `lora_pkt_fwd` with the oeHoe-OpenHop changes to the SX1302 HAL.

## The boards

### SenseCAP M1, 868 MHz

A complete gateway: a Raspberry Pi 4 with an SX1302 LoRa concentrator module (an SX1303 works the same), two SX1250 radios, a SKY66420 front end on the transmit path, an SX1261 side radio and an STTS751 temperature sensor. Board profile `sensecap_m1`, 863 to 870 MHz.

### Seeed WM1302 on the Seeed WM1302 Pi HAT

The Seeed WM1302 LoRaWAN gateway module, SPI version for EU868, on Seeed's Pi HAT, on your own Raspberry Pi. The module has an SX1302 concentrator, two SX1250 radios and an SX1262 side radio. The HAT adds an STTS751 temperature sensor and a GPS (Quectel L76K). Board profile `wm1302_pihat`, 863 to 870 MHz. Only the version of the module with the side radio works.

### How they differ

| | SenseCAP M1 | WM1302 on the Pi HAT |
|---|---|---|
| Raspberry Pi | Built in (a Pi 4) | Your own; tested on a Pi 4 |
| Side radio (channel E) | SX1261 | SX1262 |
| GPS | None | Quectel L76K on the HAT; OpenHop reads it for its location and to keep the clock of the Pi right |
| Front end on the transmit path | SKY66420 | The module's own (one front end with SAW filters) |
| TX power | 12 to 27 dBm, from the TX gain table of the board | 12 to 27 dBm from the same table; the module is specified up to 26 dBm |
| One-time setup as root | SPI, I2C and the SPI tuning | The same, plus the UART for the GPS |

## The channels

Both boards have seven receive channels. Every channel you switch on becomes one radio in OpenHop, with a TCP port of its own.

> [!NOTE]
> At most two channels can be on at the same time, because OpenHop repeats between at most two radios.

| Channel | Receiver | Bandwidth | Spreading factor | Notes |
|---|---|---|---|---|
| A, B, C, D | The multi-SF chains of the SX1302 | 125 kHz | SF5 to SF12, all at once | |
| E | The side radio (SX1261 or SX1262) | 62.5, 125, 250 or 500 kHz | SF7 to SF12 | Hardware CAD from SF7; RX boost |
| F | The LoRa standard chain of the SX1302 | 125, 250 or 500 kHz | One of SF5 to SF12 | |
| G | Radio B, the second SX1250, as a LoRa receiver of its own | 62.5, 125, 250 or 500 kHz | SF7 to SF12 | Experimental; tested with 62.5 kHz and SF7 |

OpenHop sets the frequency, bandwidth, spreading factor, coding rate, TX power and preamble of each radio. oeHoe-OpenHop checks them against these limits:

- **Transmitting.** Every channel transmits through the SX1302 and the one antenna, one packet at a time, with SF5 to SF12. On 62.5 kHz it transmits SF7 to SF9 only.
- **One RF centre for channels A to D and F.** These channels receive through the same radio, so they must fit around one centre frequency: a 125 kHz channel at most 730 kHz from it, a 250 kHz channel at most 667.5 kHz, and a 500 kHz channel at most 542.5 kHz. oeHoe-OpenHop chooses the centre itself and keeps it at least 180 kHz away from channels E and G. The plugin page shows it.
- **Frequencies.** Within the range of the board (863 to 870 MHz for both) and the region chosen on the plugin page.
- **A busy channel.** Before a transmission, OpenHop can ask for a CAD; oeHoe-OpenHop runs it on the side radio (SF7 and up). An energy threshold per channel can also hold back a transmission while the channel is busy.

## Airtime

How long a packet is on air depends on the bandwidth, the spreading factor (SF) and the coding rate (CR). With a preamble of 16 symbols, as oeHoe-OpenHop computes it:

| Bandwidth | SF | CR | 50 bytes | 120 bytes | Channels |
|---|---|---|--:|--:|---|
| 62.5 kHz | SF7 | 4/5 | 211 ms | 416 ms | E, G |
| 62.5 kHz | SF8 | 4/8 | 542 ms | 1132 ms | E, G |
| 62.5 kHz | SF9 | 4/5 | 723 ms | 1337 ms | E, G |
| 125 kHz | SF7 | 4/5 | 106 ms | 208 ms | A to G |
| 125 kHz | SF8 | 4/5 | 191 ms | 375 ms | A to G |
| 125 kHz | SF10 | 4/5 | 682 ms | 1255 ms | A to G |
| 125 kHz | SF12 | 4/8 | 3547 ms | 7217 ms | A to G |
| 250 kHz | SF8 | 4/5 | 95 ms | 188 ms | E, F, G |
| 250 kHz | SF11 | 4/5 | 641 ms | 1133 ms | E, F, G |
| 500 kHz | SF9 | 4/5 | 90 ms | 167 ms | E, F, G |

Why it matters:

- **The board receives nothing while it transmits.** It has one antenna and sends one packet at a time.
- **Airtime adds up.** When OpenHop repeats a packet on both radios, the board sends it twice, one after the other. With one radio on 62.5 kHz, SF8, CR 4/8 and the other on 250 kHz, SF11, CR 4/5, a packet of 50 bytes is on air for 542 + 641 = 1183 ms.
- **The duty cycle limits the number of packets.** OpenHop sets it. With 10 % (6 seconds per minute, the limit on 869.4 to 869.65 MHz in Europe), a node can send at most 28 packets of 50 bytes a minute on 62.5 kHz, SF7, but only 11 on 62.5 kHz, SF8, CR 4/8.

> [!TIP]
> Choose the fastest settings your links allow: a lower SF or a wider bandwidth means less airtime, so fewer missed packets and more room within the duty cycle.

## Not tested yet

- **Raspberry Pi 3B.** It should work with the 64-bit system, but it has not been tested yet.
- **SenseCAP M1 for 915 MHz** (`sensecap_m1_915`). Its board profile is included, but it has not run on that hardware.
- **Other boards with an SX1302 or SX1303 concentrator.** They need an SX1261 or SX1262 side radio and a board profile. Modules without a side radio, such as the RAK2287 in many hotspot miners, do not work.
- **Planned:** oeHoe's own boards with two SX1262 radios.
