/*
 / _____)             _              | |
( (____  _____ ____ _| |_ _____  ____| |__
 \____ \| ___ |    (_   _) ___ |/ ___)  _ \
 _____) ) ____| | | || |_| ____( (___| | | |
(______/|_____)_|_|_| \__)_____)\____)_| |_|
  (C)2019 Semtech

Description:
    Functions used to handle LoRa concentrator SX1261 radio used to handle LBT,
    Spectral Scan, CAD and LoRa RX (Channel E).

License: Revised BSD License, see LICENSE.TXT file include in the project
*/


/*
 * ----------------------------------------------------------------------
 * oeHoe — changes to the SX1302 HAL for oeHoe
 * ----------------------------------------------------------------------
 * Copyright (c) 2026 Hans van Meer  (GitHub: @HansvanMeer)
 *
 * Licensed under the PolyForm Noncommercial License 1.0.0.
 * See LICENSE and COMMERCIAL.md in the oeHoe repository.
 *
 * Any portions of this file derived from Semtech's sx1302_hal remain
 * under Semtech's Revised BSD License (where applicable, see header
 * above). Modifications and original additions in this file are
 * licensed under PolyForm Noncommercial 1.0.0.
 *
 * Commercial use is NOT permitted without a separate written agreement.
 * See COMMERCIAL.md for commercial licensing inquiries.
 * ----------------------------------------------------------------------
 */

#ifndef _LORAGW_SX1261_H
#define _LORAGW_SX1261_H

/* -------------------------------------------------------------------------- */
/* --- DEPENDANCIES --------------------------------------------------------- */

#include <stdint.h>     /* C99 types*/
#include <stdbool.h>    /* bool type */

#include "loragw_hal.h"
#include "sx1261_defs.h"

#include "config.h"     /* library configuration options (dynamically generated) */

/* -------------------------------------------------------------------------- */
/* --- PUBLIC MACROS -------------------------------------------------------- */

/* -------------------------------------------------------------------------- */
/* --- PUBLIC CONSTANTS ----------------------------------------------------- */

static const char sx1261_pram_version_string[] = "2D06";

/* -------------------------------------------------------------------------- */
/* --- PUBLIC TYPES --------------------------------------------------------- */

/* -------------------------------------------------------------------------- */
/* --- PUBLIC FUNCTIONS PROTOTYPES ------------------------------------------ */

int sx1261_connect(lgw_com_type_t com_type, const char *com_path);
int sx1261_disconnect(void);

int sx1261_reg_w(sx1261_op_code_t op_code, uint8_t *data, uint16_t size);
int sx1261_reg_r(sx1261_op_code_t op_code, uint8_t *data, uint16_t size);

int sx1261_load_pram(void);
int sx1261_calibrate(uint32_t freq_hz);
int sx1261_setup(void);
void sx1261_set_tcxo(bool enable); /* oeHoe: clock source (sx1261_conf.tcxo), before lgw_start() */
int sx1261_set_rx_params(uint32_t freq_hz, uint8_t bandwidth);

int sx1261_lbt_start(lgw_lbt_scan_time_t scan_time_us, int8_t threshold_dbm);
int sx1261_lbt_stop(void);
int sx1261_lbt_get_last_rssi(int16_t *rssi);

int sx1261_spectral_scan_start(uint16_t nb_scan);
int sx1261_spectral_scan_status(lgw_spectral_scan_status_t * status);
int sx1261_spectral_scan_get_results(int8_t rssi_offset, int16_t * levels_dbm, uint16_t * results);
int sx1261_spectral_scan_abort(void);

/* CAD (Channel Activity Detection) - hardware LoRa preamble detection */
typedef struct {
    bool     detected;       /* true if LoRa preamble was detected */
    int16_t  rssi_dbm;       /* instantaneous RSSI at time of CAD */
    int16_t  rssi_x10;       /* oeHoe: the same in tenths of a dB (the SX1261 measures in 0.5 dB steps) */
    uint8_t  status;         /* 0=ok, 1=timeout, 2=error */
} sx1261_cad_result_t;

/* oeHoe: CAD settings from OpenHop's SET_CAD_PARAMS. 0 means "default". */
typedef struct {
    uint8_t  sym_num;        /* cadSymbolNum code: 0x00=1, 0x01=2, 0x02=4, 0x03=8, 0x04=16 symbols */
    uint8_t  det_peak;       /* cadDetPeak; 0 = default for the SF */
    uint8_t  det_min;        /* cadDetMin; 0 = default (10) */
} sx1261_cad_params_t;

/* Runs the CAD (params may be NULL for the defaults). Afterwards the SX1261
   needs a reset and reinit (sx1261_cad_finish()); every SX1261 function that
   starts something does that first if it is still pending. */
int sx1261_cad_scan(uint32_t freq_hz, uint8_t sf, uint8_t bw, const sx1261_cad_params_t *params,
                    sx1261_cad_result_t *result, bool skip_noisefloor);
int sx1261_cad_finish(void);          /* oeHoe: GPIO reset + reinit after a CAD */
bool sx1261_cad_reset_pending(void);  /* oeHoe: a CAD ran and the reset is still to do */

/* LoRa RX (Channel E) - continuous LoRa reception on SX1261 */
int sx1261_lora_rx_configure(uint32_t freq_hz, uint8_t bw, uint8_t sf, uint8_t cr, bool boosted, uint16_t preamble);
int sx1261_lora_rx_start(void);
/* oeHoe: how its gain control is kept free after a strong signal (register 0x08A3 as ST, bit 0 of 0x08B5); before configure */
void sx1261_lora_rx_set_agc_fix(bool step_fix, bool lock_fix);
/* oeHoe: true: it is the second receiver of a channel that another radio receives too, and lets go of a packet when a stronger
   one comes over it; before configure */
void sx1261_lora_rx_set_follow(bool follow);
bool sx1261_lora_rx_comes_in(void); /* oeHoe: with follow: a packet came in at the last look or fetch */
bool sx1261_lora_rx_look(void);     /* oeHoe: with follow: a look between two fetches; false: a packet ended, fetch it */
int sx1261_lora_rx_stop(void);
int sx1261_lora_rx_fetch(struct lgw_pkt_rx_s *pkt_data, uint8_t max_pkt);
bool sx1261_lora_rx_active(void);

/**
 * @brief Read instantaneous RSSI from SX1261 (must be in RX mode)
 * @param rssi_dbm  pointer to store RSSI value in dBm
 * @return LGW_REG_SUCCESS on success, LGW_REG_ERROR on failure
 */
int sx1261_get_rssi_inst(int16_t *rssi_dbm);
int sx1261_get_rssi_inst_x10(int16_t *rssi_x10); /* oeHoe: in tenths of a dB, keeps the 0.5 dB step */

int sx1261_lora_rx_restart_light(void);

/* oeHoe: the light restart right after a packet (when the channel is almost surely free) or, with
   force, now; never during a TX window or with a CAD reset pending. 1: restarted; 0: not now (try
   again later); -1: SPI error. Used while radio B receives (loragw_sx1250_lora.c), which makes the
   SX1261 degrade after some minutes. */
int sx1261_lora_rx_restart_if_idle(bool force);

/* oeHoe: the level of a band, measured by an SX1261 without a channel (sx1261_conf.spectrum) */
#define SX1261_SPECTRUM_STEPS_MAX 512
#define SX1261_SPECTRUM_SAMPLES   2     /* GetRssiInst per step */
int sx1261_spectrum_configure(uint32_t freq_hz, uint32_t step_hz, uint16_t steps, bool boosted);
bool sx1261_spectrum_active(void);
bool sx1261_spectrum_begin(void);   /* the next step; true: call sx1261_spectrum_end() some ms later */
void sx1261_spectrum_end(void);

/**
 * @brief Inhibit/allow automatic LoRa RX restart during TX window.
 *
 * When inhibit is true, sx1261_lora_rx_restart_light() and
 * sx1261_spectral_scan_abort() will NOT restart LoRa RX,
 * keeping the SX1261 in STDBY so the FEM stays neutral for TX.
 * Channel E RX resumes immediately when inhibit is cleared.
 *
 * @param inhibit  true to block LoRa RX restart, false to allow
 */
void sx1261_set_tx_inhibit_rx(bool inhibit);
bool sx1261_get_tx_inhibit_rx(void);

#endif

/* --- EOF ------------------------------------------------------------------ */
