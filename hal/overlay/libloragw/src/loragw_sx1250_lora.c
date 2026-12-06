/*
 * ----------------------------------------------------------------------
 * oeHoe — changes to the SX1302 HAL for oeHoe
 * ----------------------------------------------------------------------
 * Copyright (c) 2026 Hans van Meer  (GitHub: @HansvanMeer)
 *
 * Licensed under the PolyForm Noncommercial License 1.0.0.
 * See LICENSE and COMMERCIAL.md in the oeHoe repository.
 *
 * This file is an original addition of oeHoe; it contains no code from
 * Semtech's sx1302_hal.
 *
 * Commercial use is NOT permitted without a separate written agreement.
 * See COMMERCIAL.md for commercial licensing inquiries.
 * ----------------------------------------------------------------------
 */

/*
 * Radio B (the second SX1250) as a separate LoRa receiver: channel G (experimental).
 *
 * The SX1250 is an SX1261 die (its version register 0x0320 reads "SX1261 V2D 2D02") with a
 * working LoRa modem. Normally the SX1302 uses it in I/Q mode (register 0x0587) as the second
 * RF chain; oeHoe receives everything through radio A, so radio B is free. With channel G the
 * host takes it over after lgw_start(): through the SPI pass-through of the SX1302 (mux target
 * radio B) it sets it up as an SX126x LoRa receiver, on its own frequency and with any bandwidth
 * of the SX126x, 62.5 kHz included. Found and tested on a WM1302 (05/06-12-2026):
 *
 * - The radio SPI belongs to the AGC firmware of the SX1302, which sets the gain of the radios
 *   and starts each transmission. The host takes it (HOST_RADIO_CTRL) only for short windows:
 *   once per poll interval, and never while a transmission is scheduled or on air. lgw_send()
 *   puts radio B in standby first; the first poll after TX_FREE (plus 5 ms) starts its RX again.
 * - Windows disturb the automatic gain control of radio A, so while channel G is on the AGC runs
 *   with a fixed gain (lgw_start() passes agc_ana_gain and agc_dec_gain instead of AUTO).
 * - BUSY of radio B is not readable: sx1250_spi.c waits 1 ms before every command. A poll
 *   without a packet (one command) costs about 1.2 ms under the concentrator mutex, a packet
 *   five commands more.
 * - The SX126x keeps the last packet in its buffer, so polling every poll_interval_ms loses
 *   nothing as long as no two packets end within one interval (oeHoe sets the interval from
 *   the shortest possible packet).
 * - The SX1261/SX1262 of channel E went deaf within minutes (noise 25 dB up, SNR from +8 to -9 dB)
 *   when an SX1250 left in the state of the I/Q mode (gain fixed by the SX1302 in register 0x08B6)
 *   had its oscillator on or near the frequency of channel E: radio B as LoRa receiver after the I/Q
 *   setup, radio B in the I/Q mode tuned to E, and radio A in the I/Q mode tuned to E all did it; radio B
 *   as LoRa receiver after a reset, on the very same frequency, did not (WM1302, 06-12-2026). So radio B
 *   is reset before it becomes a LoRa receiver, and oeHoe keeps the RF centre of the SX1302 (where the
 *   oscillators of the I/Q mode sit) away from channel E and G. With the reset a periodic restart of the
 *   RX of the SX1261 is no longer needed (12 minutes without it, G on the frequency of E, no CAD and no
 *   transmission); it is still there for sx1261_restart_s > 0, and comes right after a packet of channel E.
 */

/* -------------------------------------------------------------------------- */
/* --- DEPENDANCIES --------------------------------------------------------- */

/* fix an issue between POSIX and C99 */
#if __STDC_VERSION__ >= 199901L
    #define _XOPEN_SOURCE 600
#else
    #define _XOPEN_SOURCE 500
#endif

#include <stdint.h>
#include <stdbool.h>
#include <stdio.h>
#include <string.h>
#include <time.h>

#include "loragw_hal.h"
#include "loragw_aux.h"
#include "loragw_reg.h"
#include "loragw_sx1302.h"
#include "loragw_sx1250.h"
#include "sx1250_defs.h"
#include "loragw_sx1261.h"
#include "loragw_sx1250_lora.h"

/* -------------------------------------------------------------------------- */
/* --- PRIVATE CONSTANTS ---------------------------------------------------- */

#define RADIO_B                 1
#define OP_GET_RSSI_INST        0x15    /* not in sx1250_defs.h */
#define IRQ_RX_DONE             0x0002
#define IRQ_PREAMBLE_DETECTED   0x0004
#define IRQ_HEADER_ERR          0x0020
#define IRQ_CRC_ERR             0x0040
#define IRQ_RX_MASK             0x0276  /* RxDone, preamble, header valid/error, CRC error, timeout */
#define MODE_RX                 5
#define DIAG_INTERVAL_S         10.0
#define TX_SETTLE_S             0.005   /* after TX_FREE, as lora_pkt_fwd waits before the SX1261 */
#define TX_FIRST_CHECK_S        0.010   /* an IMMEDIATE TX is not yet on air right after lgw_send() */

/* -------------------------------------------------------------------------- */
/* --- PRIVATE VARIABLES ---------------------------------------------------- */

static struct lgw_conf_radio_b_lora_s rb_conf;
static bool rb_active = false;          /* radio B is set up as a LoRa receiver */
static bool rb_tx_pending = false;      /* lgw_send() put it in standby; not yet back in RX */
static uint8_t rb_tx_chain = 0;
static double rb_tx_begin = 0, rb_tx_free_since = 0;
static double rb_last_poll = 0, rb_last_diag = 0, rb_last_e_restart = 0;
static unsigned rb_not_rx = 0;
static bool rb_light_tried = false;     /* the last stall got a light restart (RX again) first */
static uint32_t rb_polls = 0, rb_packets = 0, rb_crc_errors = 0, rb_header_errors = 0, rb_preambles = 0;
static uint32_t rb_tx_restarts = 0, rb_rx_stalls = 0, rb_e_restarts = 0;
static uint32_t rb_e_restart_waits = 0; /* restarts that came without a packet of channel E (forced) */

/* -------------------------------------------------------------------------- */
/* --- PRIVATE FUNCTIONS ---------------------------------------------------- */

static double mono_s(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return ts.tv_sec + ts.tv_nsec / 1e9;
}

static int cmd_w(sx1250_op_code_t op, const uint8_t *data, uint16_t n) {
    uint8_t buf[16];
    if (n > sizeof buf) return LGW_REG_ERROR;
    memcpy(buf, data, n);
    return sx1250_reg_w(op, buf, n, RADIO_B);
}

static int cmd_r(sx1250_op_code_t op, uint8_t *buf, uint16_t n) {
    memset(buf, 0, n);
    return sx1250_reg_r(op, buf, n, RADIO_B);
}

static int reg_w1(uint16_t addr, uint8_t v) {
    uint8_t buf[3] = {(uint8_t)(addr >> 8), (uint8_t)addr, v};
    return sx1250_reg_w(WRITE_REGISTER, buf, 3, RADIO_B);
}

static int reg_r1(uint16_t addr, uint8_t *v) {
    uint8_t buf[4] = {(uint8_t)(addr >> 8), (uint8_t)addr, 0, 0};
    int err = sx1250_reg_r(READ_REGISTER, buf, 4, RADIO_B);
    *v = buf[3];
    return err;
}

static int chip_mode(void) {
    uint8_t s[1];
    if (cmd_r(GET_STATUS, s, 1) != 0) return -1;
    return (s[0] >> 4) & 0x07;
}

/* Image calibration for the band of the frequency (SX126x datasheet, 9.2.1). */
static void image_cal_bytes(uint32_t f, uint8_t cal[2]) {
    if (f > 900000000)      { cal[0] = 0xE1; cal[1] = 0xE9; }
    else if (f > 850000000) { cal[0] = 0xD7; cal[1] = 0xDB; }
    else if (f > 770000000) { cal[0] = 0xC1; cal[1] = 0xC5; }
    else if (f > 460000000) { cal[0] = 0x75; cal[1] = 0x81; }
    else                    { cal[0] = 0x6B; cal[1] = 0x6F; }
}

static double symbol_ms(void) {
    double bw_khz = rb_conf.bandwidth == BW_500KHZ ? 500.0 : rb_conf.bandwidth == BW_250KHZ ? 250.0 :
                    rb_conf.bandwidth == BW_125KHZ ? 125.0 : 62.5;
    return (double)(1u << rb_conf.datarate) / bw_khz;
}

/* Clear the IRQ flags and receive continuously. Inside a window. */
static int rx_again(void) {
    uint8_t clr[2] = {0xFF, 0xFF}, rx[3] = {0xFF, 0xFF, 0xFF};
    int err = cmd_w(CLR_IRQ_STATUS, clr, 2);
    err |= cmd_w(SET_RX, rx, 3);
    return err;
}

/* Reset radio B: sx1302_radio_reset() without its switch of CLK32_RIF_CTRL, which would stop the
   running concentrator (radio A gives the SX1302 its clock, so radio B can be reset on its own).
   Needed because the I/Q setup of lgw_start (sx1250_setup) and the AGC firmware leave radio B in the
   state of the I/Q mode, with a gain fixed by the SX1302 (register 0x08B6 = 0x2D instead of 0x0A).
   In that state, with its oscillator on or near the frequency of channel E, the SX1261/SX1262 went
   deaf within minutes; after a reset, on the very same frequency, it did not (06-12-2026). */
static int reset_radio_b(void) {
    int err = 0;
    err |= lgw_reg_w(SX1302_REG_AGC_MCU_RF_EN_B_RADIO_EN, 0x01);
    err |= lgw_reg_w(SX1302_REG_AGC_MCU_RF_EN_B_RADIO_RST, 0x01);
    wait_ms(500);
    err |= lgw_reg_w(SX1302_REG_AGC_MCU_RF_EN_B_RADIO_RST, 0x00);
    wait_ms(10);
    err |= lgw_reg_w(SX1302_REG_AGC_MCU_RF_EN_B_RADIO_RST, 0x01);
    wait_ms(10); /* auto calibration of the SX1250 */
    err |= sx1302_radio_set_mode(RADIO_B, LGW_RADIO_TYPE_SX1250);
    return err;
}

/* The whole setup as an SX126x LoRa receiver (the sequence tested on 05-12-2026). Inside a window. */
static int setup_lora_rx(void) {
    uint8_t b[8], v = 0;
    int err = 0;
    b[0] = 0x00; err |= cmd_w(SET_STANDBY, b, 1); wait_ms(10);          /* STDBY_RC */
    b[0] = 0x7F; err |= cmd_w(CALIBRATE, b, 1); wait_ms(20);            /* all blocks */
    b[0] = 0x01; err |= cmd_w(SET_STANDBY, b, 1); wait_ms(10);          /* STDBY_XOSC */
    err |= reg_w1(0x0587, 0x00);                                        /* leave the I/Q mode */
    b[0] = 0x01; err |= cmd_w(SET_PACKET_TYPE, b, 1);                   /* LoRa */
    uint32_t fr = SX1250_FREQ_TO_REG(rb_conf.freq_hz);
    uint8_t f4[4] = {(uint8_t)(fr >> 24), (uint8_t)(fr >> 16), (uint8_t)(fr >> 8), (uint8_t)fr};
    err |= cmd_w(SET_RF_FREQUENCY, f4, 4);
    uint8_t cal[2];
    image_cal_bytes(rb_conf.freq_hz, cal);
    err |= cmd_w(CALIBRATE_IMAGE, cal, 2); wait_ms(10);
    uint8_t mod[4] = {rb_conf.datarate, rb_conf.bandwidth, rb_conf.coderate, (uint8_t)(symbol_ms() > 16.38 ? 1 : 0)};
    err |= cmd_w(SET_MODULATION_PARAMS, mod, 4);
    /* explicit header, maximum length, CRC on, standard IQ */
    uint8_t pkt[6] = {(uint8_t)(rb_conf.preamble >> 8), (uint8_t)rb_conf.preamble, 0x00, 0xFF, 0x01, 0x00};
    err |= cmd_w(SET_PACKET_PARAMS, pkt, 6);
    err |= reg_w1(0x0740, 0x14);                                        /* sync word 0x12 (private) */
    err |= reg_w1(0x0741, 0x24);
    if (reg_r1(0x0736, &v) == 0) err |= reg_w1(0x0736, v | 0x04);       /* standard IQ (errata 15.4) */
    else err |= LGW_REG_ERROR;
    err |= reg_w1(0x08AC, rb_conf.boosted ? 0x96 : 0x94);               /* RX gain */
    if (reg_r1(0x08B5, &v) == 0) err |= reg_w1(0x08B5, v | 0x01);       /* as openhop_core on the SX126x */
    else err |= LGW_REG_ERROR;
    uint8_t base[2] = {0, 0};
    err |= cmd_w(SET_BUFFER_BASE_ADDRESS, base, 2);
    uint8_t irq[8] = {0x03, 0xFF, 0, 0, 0, 0, 0, 0};                    /* flags only, no DIO */
    err |= cmd_w(SET_DIO_IRQ_PARAMS, irq, 8);
    err |= rx_again();
    wait_ms(2);
    return err;
}

/* -------------------------------------------------------------------------- */
/* --- PUBLIC FUNCTIONS ----------------------------------------------------- */

int sx1250_lora_rx_setconf(const struct lgw_conf_radio_b_lora_s *conf) {
    if (conf == NULL) return LGW_HAL_ERROR;
    if (conf->enable) {
        if (conf->bandwidth < BW_62K5HZ || conf->bandwidth > BW_500KHZ) {
            printf("ERROR: radio B LoRa RX: bandwidth code %u is not 62.5 to 500 kHz\n", conf->bandwidth);
            return LGW_HAL_ERROR;
        }
        if (conf->datarate < 7 || conf->datarate > 12) {
            printf("ERROR: radio B LoRa RX: SF%u is not SF7 to SF12\n", conf->datarate);
            return LGW_HAL_ERROR;
        }
        if (conf->coderate < 1 || conf->coderate > 4) {
            printf("ERROR: radio B LoRa RX: coding rate code %u is not 1 to 4\n", conf->coderate);
            return LGW_HAL_ERROR;
        }
        if (conf->freq_hz < 150000000 || conf->freq_hz > 960000000) {
            printf("ERROR: radio B LoRa RX: %u Hz is outside 150 to 960 MHz\n", conf->freq_hz);
            return LGW_HAL_ERROR;
        }
    }
    rb_conf = *conf;
    if (rb_conf.preamble < 6) rb_conf.preamble = 6;
    if (rb_conf.poll_interval_ms < SX1250_LORA_POLL_MIN_MS) rb_conf.poll_interval_ms = SX1250_LORA_POLL_MIN_MS;
    if (rb_conf.poll_interval_ms > SX1250_LORA_POLL_MAX_MS) rb_conf.poll_interval_ms = SX1250_LORA_POLL_MAX_MS;
    if (rb_conf.agc_ana_gain > 15) rb_conf.agc_ana_gain = 15;
    if (rb_conf.agc_dec_gain > 15) rb_conf.agc_dec_gain = 15;
    return LGW_HAL_SUCCESS;
}

bool sx1250_lora_rx_enabled(void) {
    return rb_conf.enable;
}

void sx1250_lora_rx_agc_gains(uint8_t *ana_gain, uint8_t *dec_gain) {
    if (ana_gain != NULL) *ana_gain = rb_conf.agc_ana_gain;
    if (dec_gain != NULL) *dec_gain = rb_conf.agc_dec_gain;
}

bool sx1250_lora_rx_active(void) {
    return rb_active;
}

int sx1250_lora_rx_start(void) {
    if (!rb_conf.enable) return LGW_HAL_SUCCESS;
    rb_active = false;
    rb_tx_pending = false;
    int err = reset_radio_b();
    if (err != 0) printf("WARNING: radio B (channel G): reset failed\n");
    sx1302_radio_host_ctrl(true);
    err |= setup_lora_rx();
    int mode = chip_mode();
    sx1302_radio_host_ctrl(false);
    double now = mono_s();
    rb_last_poll = rb_last_diag = rb_last_e_restart = now;
    if (err != 0 || mode != MODE_RX) {
        printf("ERROR: radio B LoRa RX (channel G) did not start (chip mode %d, SPI %s)\n", mode, err ? "error" : "ok");
        return LGW_HAL_ERROR;
    }
    rb_active = true;
    printf("INFO: radio B LoRa RX (channel G) started: %u Hz, BW code %u, SF%u, CR code %u, preamble %u, "
           "poll every %u ms, AGC fixed gain %u/%u, SX1261 RX restart every %u s\n",
           rb_conf.freq_hz, rb_conf.bandwidth, rb_conf.datarate, rb_conf.coderate, rb_conf.preamble,
           rb_conf.poll_interval_ms, rb_conf.agc_ana_gain, rb_conf.agc_dec_gain, rb_conf.sx1261_restart_s);
    return LGW_HAL_SUCCESS;
}

void sx1250_lora_rx_tx_begin(uint8_t rf_chain) {
    if (!rb_active) return;
    uint8_t sb[1] = {0x01}; /* STDBY_XOSC: keeps the oscillator, so RX is back at once */
    sx1302_radio_host_ctrl(true);
    cmd_w(SET_STANDBY, sb, 1);
    sx1302_radio_host_ctrl(false);
    rb_tx_pending = true;
    rb_tx_chain = rf_chain;
    rb_tx_begin = mono_s();
    rb_tx_free_since = 0;
}

int sx1250_lora_rx_fetch(struct lgw_pkt_rx_s *pkt_data, uint8_t max_pkt) {
    if (!rb_active || pkt_data == NULL || max_pkt == 0) return 0;
    double now = mono_s();

    if (rb_tx_pending) {
        /* Never a window while a TX is scheduled or on air: the AGC firmware needs the radio SPI. */
        uint8_t st = TX_STATUS_UNKNOWN;
        if (now - rb_tx_begin < TX_FIRST_CHECK_S) return 0;
        if (lgw_status(rb_tx_chain, TX_STATUS, &st) != LGW_HAL_SUCCESS) return 0;
        if (st != TX_FREE) {
            rb_tx_free_since = 0;
            return 0;
        }
        if (rb_tx_free_since == 0) {
            rb_tx_free_since = now;
            return 0;
        }
        if (now - rb_tx_free_since < TX_SETTLE_S) return 0;
        sx1302_radio_host_ctrl(true);
        rx_again();
        sx1302_radio_host_ctrl(false);
        rb_tx_pending = false;
        rb_tx_restarts++;
        rb_last_poll = now;
        return 0;
    }

    int nb = 0;
    if (now - rb_last_poll >= rb_conf.poll_interval_ms / 1000.0) {
        uint8_t b[3 + 256];
        rb_last_poll = now;
        rb_polls++;
        sx1302_radio_host_ctrl(true);
        cmd_r(GET_IRQ_STATUS, b, 3);
        uint16_t irq = ((uint16_t)b[1] << 8) | b[2];
        if (irq & IRQ_PREAMBLE_DETECTED) rb_preambles++;
        if (irq & IRQ_HEADER_ERR) rb_header_errors++;
        if (irq & IRQ_RX_DONE) {
            uint8_t rbs[3], ps[4];
            uint32_t timestamp = 0;
            cmd_r(GET_RX_BUFFER_STATUS, rbs, 3);
            cmd_r(GET_PACKET_STATUS, ps, 4);
            int len = rbs[1];
            memset(b, 0, sizeof b);
            b[0] = rbs[2]; /* start of the packet in the buffer */
            if (len > 0 && sx1250_reg_r(READ_BUFFER, b, (uint16_t)(2 + len), RADIO_B) != LGW_REG_SUCCESS) {
                printf("WARNING: radio B (channel G): reading a packet of %d bytes failed; dropped\n", len);
                len = 0; /* no packet with the contents of the memset */
            }
            if (lgw_get_instcnt(&timestamp) != LGW_HAL_SUCCESS) timestamp = 0;
            if (len > 0) {
                memset(&pkt_data[0], 0, sizeof(struct lgw_pkt_rx_s));
                pkt_data[0].freq_hz = rb_conf.freq_hz;
                pkt_data[0].if_chain = SX1250_LORA_IF_CHAIN;
                pkt_data[0].rf_chain = RADIO_B;
                pkt_data[0].modulation = MOD_LORA;
                pkt_data[0].bandwidth = rb_conf.bandwidth;
                pkt_data[0].datarate = rb_conf.datarate;
                pkt_data[0].coderate = rb_conf.coderate;
                pkt_data[0].rssic = -ps[1] / 2.0f;  /* raw; oeHoe adds rssi_offsets_db.radio_b */
                pkt_data[0].rssis = -ps[3] / 2.0f;
                pkt_data[0].snr = ((int8_t)ps[2]) / 4.0f;
                pkt_data[0].snr_min = pkt_data[0].snr;
                pkt_data[0].snr_max = pkt_data[0].snr;
                pkt_data[0].count_us = timestamp;
                pkt_data[0].size = (uint16_t)len;
                pkt_data[0].status = (irq & IRQ_CRC_ERR) ? STAT_CRC_BAD : STAT_CRC_OK;
                memcpy(pkt_data[0].payload, b + 2, len);
                nb = 1;
                rb_packets++;
                if (irq & IRQ_CRC_ERR) rb_crc_errors++;
                printf("RADIOB: LoRa RX packet received - %d bytes, RSSI=%.1f dBm, SNR=%.2f dB, CRC=%s\n", len,
                       (double)pkt_data[0].rssic, (double)pkt_data[0].snr, (irq & IRQ_CRC_ERR) ? "BAD" : "OK");
            }
        }
        if (irq & IRQ_RX_MASK) {
            /* only the flags that were read: a flag that was not up when read stays for the next poll. A second
               RxDone between reading and clearing would still be cleared; with the interval shorter than the
               shortest packet that cannot happen. */
            uint8_t clr[2] = {(uint8_t)(irq >> 8), (uint8_t)irq};
            cmd_w(CLR_IRQ_STATUS, clr, 2);
        }
        if (now - rb_last_diag >= DIAG_INTERVAL_S) {
            /* About every 10 s: is radio B still in RX, its error flags and the RSSI of this moment. */
            uint8_t e[3], r[2], g = 0;
            int mode = chip_mode();
            cmd_r(GET_DEVICE_ERRORS, e, 3);
            cmd_r((sx1250_op_code_t)OP_GET_RSSI_INST, r, 2);
            reg_r1(0x08B6, &g); /* 0x0A after the reset: its own gain control; 0x2x: a gain fixed by the SX1302 */
            rb_last_diag = now;
            printf("RADIOB-DIAG: mode=%d errors=0x%02X%02X gain=0x%02X rssi_inst=%.1f dBm polls=%u packets=%u crc_errors=%u "
                   "header_errors=%u preambles=%u rx_after_tx=%u stalls=%u sx1261_restarts=%u (forced %u)\n",
                   mode, e[1], e[2], g, -r[1] / 2.0, rb_polls, rb_packets, rb_crc_errors, rb_header_errors,
                   rb_preambles, rb_tx_restarts, rb_rx_stalls, rb_e_restarts, rb_e_restart_waits);
            if (mode >= 0 && mode != MODE_RX) {
                if (++rb_not_rx >= 2) {
                    /* As for the SX1261: out of RX twice in a row outside a TX means it stopped. First only RX
                       again (two commands); the whole setup (about 50 ms with the radio SPI and the mutex held)
                       only when that did not help. */
                    rb_not_rx = 0;
                    rb_rx_stalls++;
                    printf("ERROR: radio B LoRa RX (channel G) had stopped (chip mode %d; %u %s since the start); %s\n",
                           mode, rb_rx_stalls, rb_rx_stalls == 1 ? "time" : "times", rb_light_tried ? "set up again" : "RX again");
                    if (rb_light_tried) setup_lora_rx();
                    else rx_again();
                    rb_light_tried = !rb_light_tried;
                }
            } else {
                rb_not_rx = 0;
                rb_light_tried = false;
            }
        }
        sx1302_radio_host_ctrl(false);
    }

    if (rb_conf.sx1261_restart_s > 0 && now - rb_last_e_restart >= rb_conf.sx1261_restart_s) {
        /* Right after a packet of channel E, or after half an interval more without one. */
        bool force = now - rb_last_e_restart >= 1.5 * rb_conf.sx1261_restart_s;
        int r = sx1261_lora_rx_restart_if_idle(force);
        if (r != 0) {
            if (r > 0) rb_e_restarts++;
            if (r > 0 && force) rb_e_restart_waits++;
            rb_last_e_restart = now;
        }
    }
    return nb;
}

int sx1250_lora_rx_stop(void) {
    if (!rb_active) return LGW_HAL_SUCCESS;
    uint8_t sb[1] = {0x00}; /* STDBY_RC; the next lgw_start() resets the radio into I/Q mode */
    sx1302_radio_host_ctrl(true);
    cmd_w(SET_STANDBY, sb, 1);
    sx1302_radio_host_ctrl(false);
    rb_active = false;
    rb_tx_pending = false;
    return LGW_HAL_SUCCESS;
}

/* --- EOF ------------------------------------------------------------------ */
