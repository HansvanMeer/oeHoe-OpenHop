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
 * See loragw_sx1250_lora.c.
 */

#ifndef _LORAGW_SX1250_LORA_H
#define _LORAGW_SX1250_LORA_H

#include <stdint.h>
#include <stdbool.h>

#include "loragw_hal.h"

/* The if_chain of a packet from radio B, as 9 marks the SX1261 (channel E). */
#define SX1250_LORA_IF_CHAIN 10

/* Limits of the poll interval (ms). */
#define SX1250_LORA_POLL_MIN_MS 10
#define SX1250_LORA_POLL_MAX_MS 1000

struct lgw_conf_radio_b_lora_s {
    bool     enable;
    uint32_t freq_hz;
    uint8_t  bandwidth;         /* BW_62K5HZ .. BW_500KHZ (the same codes as the SX126x) */
    uint8_t  datarate;          /* SF 7..12 */
    uint8_t  coderate;          /* CR_LORA_4_5 .. CR_LORA_4_8 (1..4, as the SX126x) */
    uint16_t preamble;          /* symbols (6..65535) */
    bool     boosted;           /* RX gain boosted (register 0x08AC = 0x96) */
    /* Two ways to keep its gain control from staying at a low gain after a strong signal (see set_agc_fix()). */
    bool     agc_step_fix;      /* register 0x08A3 AND 0x01 */
    bool     agc_lock_fix;      /* bit 0 of register 0x08B5 */
    uint16_t poll_interval_ms;  /* how often the host looks at radio B */
    uint8_t  agc_ana_gain;      /* fixed gain of the AGC firmware while channel G is on */
    uint8_t  agc_dec_gain;
    uint16_t sx1261_restart_s;  /* restart the LoRa RX of the SX1261 this often (0: never) */
};

/* Configuration, before lgw_start(). */
int  sx1250_lora_rx_setconf(const struct lgw_conf_radio_b_lora_s *conf);
bool sx1250_lora_rx_enabled(void);
void sx1250_lora_rx_agc_gains(uint8_t *ana_gain, uint8_t *dec_gain);

/* From lgw_start(), after the AGC firmware runs and the SX1261 is set up. */
int  sx1250_lora_rx_start(void);
/* From lgw_receive(): at most one packet, and only once per poll interval. */
int  sx1250_lora_rx_fetch(struct lgw_pkt_rx_s *pkt_data, uint8_t max_pkt);
/* From lgw_send(), before the TX request: radio B to standby until the TX is over. */
void sx1250_lora_rx_tx_begin(uint8_t rf_chain);
/* From lgw_stop(). */
int  sx1250_lora_rx_stop(void);
bool sx1250_lora_rx_active(void);

#endif

/* --- EOF ------------------------------------------------------------------ */
