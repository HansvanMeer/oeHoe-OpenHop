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

/* -------------------------------------------------------------------------- */
/* --- DEPENDANCIES --------------------------------------------------------- */

/* oeHoe: clock_gettime() under -std=c99, as the other HAL files that need POSIX do */
#if __STDC_VERSION__ >= 199901L
    #define _XOPEN_SOURCE 600
#else
    #define _XOPEN_SOURCE 500
#endif

#include <stdint.h>     /* C99 types */
#include <stdio.h>      /* printf fprintf */
#include <string.h>     /* strncmp */
#include <fcntl.h>      /* open */
#include <unistd.h>     /* write, close */
#include <time.h>       /* clock_gettime (oeHoe) */

#include "loragw_sx1261.h"
#include "loragw_spi.h"
#include "loragw_com.h"
#include "loragw_aux.h"
#include "loragw_reg.h"
#include "loragw_hal.h"

#include "sx1261_com.h"

#include "sx1261_pram.var"

/* -------------------------------------------------------------------------- */
/* --- PRIVATE MACROS ------------------------------------------------------- */

#define ARRAY_SIZE(a) (sizeof(a) / sizeof((a)[0]))
#if DEBUG_LBT == 1
    #define DEBUG_MSG(str)                fprintf(stdout, str)
    #define DEBUG_PRINTF(fmt, args...)    fprintf(stdout,"%s:%d: "fmt, __FUNCTION__, __LINE__, args)
    #define CHECK_NULL(a)                if(a==NULL){fprintf(stderr,"%s:%d: ERROR: NULL POINTER AS ARGUMENT\n", __FUNCTION__, __LINE__);return LGW_REG_ERROR;}
#else
    #define DEBUG_MSG(str)
    #define DEBUG_PRINTF(fmt, args...)
    #define CHECK_NULL(a)                if(a==NULL){return LGW_REG_ERROR;}
#endif

#define CHECK_ERR(a)                    if(a==-1){return LGW_REG_ERROR;}

#define DEBUG_SX1261_GET_STATUS 0

/* -------------------------------------------------------------------------- */
/* --- PRIVATE CONSTANTS ---------------------------------------------------- */

#define SX1261_PRAM_VERSION_FULL_SIZE 16 /* 15 bytes + terminating char */

/* SX126x IRQ bit masks (standard from datasheet) */
#define SX1261_IRQ_TX_DONE              0x0001  /* bit 0 */
#define SX1261_IRQ_RX_DONE              0x0002  /* bit 1 */
#define SX1261_IRQ_PREAMBLE_DETECTED    0x0004  /* bit 2 */
#define SX1261_IRQ_SYNC_WORD_VALID      0x0008  /* bit 3 (FSK only) */
#define SX1261_IRQ_HEADER_VALID         0x0010  /* bit 4 */
#define SX1261_IRQ_HEADER_ERR           0x0020  /* bit 5 */
#define SX1261_IRQ_CRC_ERR              0x0040  /* bit 6 */
#define SX1261_IRQ_TIMEOUT              0x0200  /* bit 9 */

/* oeHoe: the IRQs of the LoRa RX (channel E), the same at every start: RxDone, a header error and a CRC
   error. The chip only flags an IRQ that is in this mask (SetDioIrqParams), so without the header error
   the recovery in sx1261_lora_rx_fetch() never sees one. Up to 0.17.4 configure and start set 0x0056
   (PreambleDetected and HeaderValid instead of HeaderErr) and only the light restart set 0x0062.
   DIO1 gets only RxDone. */
#define SX1261_LORA_RX_IRQ_MASK         (SX1261_IRQ_RX_DONE | SX1261_IRQ_HEADER_ERR | SX1261_IRQ_CRC_ERR)
#define SX1261_LORA_RX_DIO1_MASK        SX1261_IRQ_RX_DONE

/* oeHoe: a stronger packet over the one that comes in (sx1261_conf.lora_rx.follow, see sx1261_follow_step()). The IRQs that
   say that a packet comes in are only in the mask with follow. */
#define SX1261_FOLLOW_MASK              (SX1261_IRQ_PREAMBLE_DETECTED | SX1261_IRQ_HEADER_VALID)
#define SX1261_FOLLOW_RISE              8       /* the level rose this much, in steps of 0.5 dB (4 dB) ... */
#define SX1261_FOLLOW_LAST              2       /* ... at this many looks in a row ... */
#define SX1261_FOLLOW_BEFORE_MIN        3       /* ... against the median of the looks before: at least and at most this many */
#define SX1261_FOLLOW_BEFORE_MAX        8
#define SX1261_FOLLOW_PREAMBLE_MIN      16      /* the shortest and the longest preamble in use, in symbols */
#define SX1261_FOLLOW_PREAMBLE_MAX      32
#define SX1261_FOLLOW_BEGAN_MS          25.0    /* the stronger packet began this long before or after the jump at most ... */
#define SX1261_FOLLOW_LATE_MS           15.0    /* ... and is read this long after its end at most */
#define SX1261_FOLLOW_MISSES            20      /* this many jumps in a row without the stronger packet ... */
#define SX1261_FOLLOW_REST_S            600.0   /* ... and for this long it holds on to what it receives */
#define SX1261_NO_LEVEL                 0xFE    /* GetRssiInst from here on: no level yet (right after SetRx) */
#define SX1261_SPECTRUM_PAUSE_S         1.0     /* the level of a band: the next try this long after an SPI error */

/* SX126x LoRa sync word registers */
#define SX1261_REG_LORA_SYNC_WORD_MSB   0x0740
#define SX1261_REG_LORA_SYNC_WORD_LSB   0x0741

/* SX126x workaround registers */
#define SX1261_REG_BW500_WORKAROUND     0x0889  /* BW < 500 kHz optimization (datasheet 15.1) */
#define SX1261_REG_IQ_POLARITY          0x0736  /* IQ polarity fix (datasheet 15.4) */
/* oeHoe: bits 6 to 4: the coding rate in the header of the last packet (Semtech, sx126x_get_lora_params_from_header) */
#define SX1261_REG_HEADER_CR            0x0749
/* oeHoe: the RX gain lives in register 0x08AC (0x94 power saving,
   0x96 boosted). The register written before, 0x029F, is the retention list. */
#define SX1261_REG_RX_GAIN              0x08AC
#define SX1261_RX_GAIN_POWER_SAVING     0x94
#define SX1261_RX_GAIN_BOOSTED          0x96
/* oeHoe: not in the datasheet; what they do is at set_agc_fix() in loragw_sx1250_lora.c. */
#define SX1261_REG_AGC_CFG              0x08A3
#define SX1261_AGC_CFG_DEFAULT          0x20
#define SX1261_REG_AGC_LOCK             0x08B5

/* SetDIO3AsTCXOCtrl opcode (not in original sx1261_defs.h enum) */
#define SX1261_OP_SET_DIO3_AS_TCXO_CTRL 0x97

/* -------------------------------------------------------------------------- */
/* --- PRIVATE VARIABLES ---------------------------------------------------- */

/* LoRa RX (Channel E) state */
static bool sx1261_lora_rx_enabled = false;
static uint32_t sx1261_lora_rx_freq = 0;
static uint8_t sx1261_lora_rx_bw = 0;
static uint8_t sx1261_lora_rx_sf = 0;
static uint8_t sx1261_lora_rx_cr = 0;
static bool sx1261_lora_rx_boosted = true; /* default: boosted LNA for max sensitivity */
static uint16_t sx1261_lora_rx_preamble = 16; /* oeHoe: symbols the receiver looks for, see sx1261_write_rx_packet_params() */
static bool sx1261_lora_rx_agc_step_fix = false; /* oeHoe: see sx1261_write_rx_gain() */
static bool sx1261_lora_rx_agc_lock_fix = false;

/* oeHoe: clock source of the SX1261 (sx1261_conf.tcxo, set before lgw_start).
   false: a crystal or an always-running clock; that is the state the chip is in
   after every reset, so also after the GPIO reset that ends each CAD.
   true: a TCXO powered through DIO3; it is then switched on again after every
   reset as well.
   Without this, sx1261_lora_rx_start() always put the chip in TCXO mode at
   start-up. On the SenseCAP M1 every leave of STDBY_RC then waits 5 ms for the
   TCXO, longer than the fixed 1 ms the SPI layer waits instead of reading BUSY;
   commands got lost and the first CAD after every start never finished. */
static bool sx1261_tcxo = false;

/* oeHoe: a CAD ran and its GPIO reset plus reinit (sx1261_cad_finish())
   is still to do. Set by sx1261_cad_scan(); every function that starts
   something on the SX1261 does the reset first while this is set. */
static bool sx1261_cad_reset_needed = false;

/* oeHoe: the image calibration of the SX1261 holds for one frequency band, and a reset undoes
   it: after the GPIO reset that ends each CAD the chip is calibrated for its default band, not
   necessarily the band of channel E. Set by sx1261_cad_finish(); sx1261_lora_rx_restart_light()
   then calibrates again for the frequency of channel E. That runs after the transmission (or
   after a busy CAD), so the time between CAD and TX does not grow. */
static bool sx1261_image_cal_needed = false;

/* TX inhibit flag: when true, prevents automatic LoRa RX restart.
   Used during the CAD → lgw_send window to keep the SX1261 in STDBY
   so the FEM stays in a neutral state and doesn't route to LNA (RX path)
   which would prevent the SX1302 PA from activating for TX.
   Channel E RX resumes immediately after lgw_send completes. */
static volatile bool sx1261_tx_inhibit_rx = false;
static double sx1261_last_packet_at = 0; /* oeHoe: CLOCK_MONOTONIC of the last fetched LoRa RX packet */
/* oeHoe: the chip is in the LoRa RX, so its RxDone is that of a packet of channel E (LBT and the spectral scan run in FSK) */
static bool sx1261_lora_rx_on = false;
/* oeHoe: a packet that had just come in when the LoRa RX stopped; the next sx1261_lora_rx_fetch() gives it */
static struct lgw_pkt_rx_s sx1261_held_packet;
static bool sx1261_holds_packet = false;
static uint32_t sx1261_held_packets = 0;
static uint32_t sx1261_header_errors = 0; /* oeHoe: header errors (IRQ bit 5, without RxDone) since the start */
/* oeHoe: deferred RX restart flag — set when spectral scan abort finds
   tx_inhibit active. Checked and cleared when tx_inhibit is released. */
static volatile bool sx1261_deferred_rx_restart = false;

/* oeHoe: the LoRa RX as the second receiver of a channel, see sx1261_follow_step() */
static struct {
    bool on;                /* sx1261_conf.lora_rx.follow */
    bool comes_in;          /* the last look saw a packet that comes in */
    double preamble_since;  /* CLOCK_MONOTONIC: since when the chip flags its preamble, or its header (0: not) */
    double header_since;
    uint8_t level[SX1261_FOLLOW_BEFORE_MAX + SX1261_FOLLOW_LAST]; /* GetRssiInst at the last looks, the oldest first */
    int levels;
    double jumped_at;       /* the last jump, until the next packet ended (0: none) */
    double jump_from, jump_to; /* the level before and after it (dBm) */
    int misses;             /* jumps in a row without the stronger packet */
    double rest_until;
    uint32_t jumps, stronger, holds, lonely; /* since the start: for the DIAG line */
} sx1261_follow;

/* oeHoe: the level of a band (sx1261_conf.spectrum), see sx1261_spectrum_begin() */
static struct {
    bool on;
    uint32_t freq_hz;       /* the middle of the first step */
    uint32_t step_hz;
    uint16_t steps, step;
    bool ready;             /* the chip is set up for it: not after a CAD or a measurement in FSK */
    bool measuring;         /* it receives on this step; a TX or a CAD breaks that off, and then the step comes again */
    double began;           /* CLOCK_MONOTONIC: this sweep of the band */
    double pause_until;     /* no step before this, after an SPI error */
    uint8_t level[SX1261_SPECTRUM_SAMPLES * SX1261_SPECTRUM_STEPS_MAX]; /* GetRssiInst (-2 x dBm) */
} sx1261_spectrum;

/* Last measured LBT RSSI (dBm). Updated in sx1261_lbt_start() after the
   scan period. Readable via sx1261_lbt_get_last_rssi(). */
static int16_t sx1261_lbt_last_rssi = -128;

/* -------------------------------------------------------------------------- */
/* --- PRIVATE FUNCTIONS ---------------------------------------------------- */

static int sx1261_read_rx_packet(struct lgw_pkt_rx_s *pkt_data, uint16_t irq_status);
static int sx1261_lora_rx_restart(bool quiet);

/* oeHoe: CLOCK_MONOTONIC in seconds. */
static double sx1261_seconds(void) {
    struct timespec ts;

    clock_gettime(CLOCK_MONOTONIC, &ts);
    return ts.tv_sec + ts.tv_nsec / 1e9;
}

/* oeHoe: LowDataRateOptimize as the datasheet asks it (symbol time
   above 16.38 ms), the same in configure, start and the light restart. */
static uint8_t sx1261_ldro(uint8_t bw, uint8_t sf) {
    return ((bw == BW_62K5HZ && sf >= 10) || (bw == BW_125KHZ && sf >= 11) ||
            (bw == BW_250KHZ && sf >= 12)) ? 1 : 0;
}

/* oeHoe: read one register. */
static int sx1261_read_register(uint16_t addr, uint8_t *value) {
    uint8_t rb[4] = {(uint8_t)(addr >> 8), (uint8_t)addr, 0x00, 0x00};
    int err = sx1261_reg_r(SX1261_READ_REGISTER, rb, 4);

    *value = rb[3];
    return err;
}

/* oeHoe: write a register back as (value AND keep) OR set, and read it again, as change_register() does for channel G.
   A line with ERROR, which goes to the log of oeHoe, says when that did not work: the first time and then every 100th,
   because this runs at every start of the RX. Returns whether it was written: a failed read afterwards does not undo that,
   and may not keep the RX from starting. */
static int sx1261_change_register(uint16_t addr, uint8_t keep, uint8_t set) {
    static uint32_t errors = 0;
    uint8_t was = 0, is = 0;
    uint8_t buff[3] = {(uint8_t)(addr >> 8), (uint8_t)addr, 0x00};
    int err = sx1261_read_register(addr, &was), back;
    uint8_t want = (uint8_t)((was & keep) | set);

    buff[2] = want;
    if (err == LGW_REG_SUCCESS) err = sx1261_reg_w(SX1261_WRITE_REGISTER, buff, 3);
    back = err == LGW_REG_SUCCESS ? sx1261_read_register(addr, &is) : err;
    if (back == LGW_REG_SUCCESS && is == want) return err;
    errors++;
    if (errors == 1 || errors % 100 == 0) {
        const char *times = errors == 1 ? "time" : "times";
        if (err != LGW_REG_SUCCESS)
            printf("ERROR: SX1261 (channel E): register 0x%04X could not be set (SPI error; %u %s since the start)\n",
                   addr, errors, times);
        else if (back != LGW_REG_SUCCESS)
            printf("ERROR: SX1261 (channel E): register 0x%04X was set, but could not be read back (SPI error; %u %s "
                   "since the start)\n", addr, errors, times);
        else
            printf("ERROR: SX1261 (channel E): register 0x%04X reads 0x%02X, not 0x%02X (%u %s since the start)\n",
                   addr, is, want, errors, times);
    }
    return err;
}

/* oeHoe: RX gain of the LoRa RX (channel E) from lora_rx.boosted, and then its gain control kept free after a
   strong signal (lora_rx.agc_step_fix, lora_rx.agc_lock_fix), the same in configure, start and the light restart.
   Without its RX gain the RX does not start: it would hear less without any sign of it, and the check in
   sx1261_lora_rx_fetch() starts it again. A register of its gain control that cannot be set does not keep the RX off:
   sx1261_change_register() says so in the log (second opinions on 0.18.0). */
static int sx1261_write_rx_gain(void) {
    uint8_t buff[3] = {(uint8_t)(SX1261_REG_RX_GAIN >> 8), (uint8_t)SX1261_REG_RX_GAIN,
                       sx1261_lora_rx_boosted ? SX1261_RX_GAIN_BOOSTED : SX1261_RX_GAIN_POWER_SAVING};
    int err = sx1261_reg_w(SX1261_WRITE_REGISTER, buff, 3);

    if (err == LGW_REG_SUCCESS && sx1261_lora_rx_agc_step_fix) (void)sx1261_change_register(SX1261_REG_AGC_CFG, 0x01, 0x00);
    if (err == LGW_REG_SUCCESS && sx1261_lora_rx_agc_lock_fix) (void)sx1261_change_register(SX1261_REG_AGC_LOCK, 0xFF, 0x01);
    return err;
}

/* oeHoe: FSK, for the level that LBT, the spectral scan and the CAD measure, with the gain control as the chip starts
   with it: that is how ST has it for FSK. sx1261_write_rx_gain() sets it for LoRa again. From here on an RxDone is no
   packet of channel E: without the TX inhibit, sx1261_spectral_scan_abort() has just started the LoRa RX once more. */
static int sx1261_set_packet_type_fsk(void) {
    uint8_t type[1] = {0x00};
    uint8_t agc[3] = {(uint8_t)(SX1261_REG_AGC_CFG >> 8), (uint8_t)SX1261_REG_AGC_CFG, SX1261_AGC_CFG_DEFAULT};
    int err;

    sx1261_lora_rx_on = false;
    sx1261_spectrum.ready = sx1261_spectrum.measuring = false;
    err = sx1261_reg_w(SX1261_SET_PACKET_TYPE, type, 1);
    if (err == LGW_REG_SUCCESS && sx1261_lora_rx_agc_step_fix) err = sx1261_reg_w(SX1261_WRITE_REGISTER, agc, 3);
    return err;
}

/* oeHoe: packet parameters of the LoRa RX (channel E), the same in configure, start and the light
   restart: the preamble to look for (lora_rx.preamble), explicit header, up to 255 bytes, CRC on,
   standard IQ. Up to 0.17.5 the light restart looked for a preamble of 8 symbols, configure and start
   for 16. After the first header error, CAD or TX the receiver was on 8, and then it missed strong packets
   with a preamble of 16: 14 of 63 on a SenseCAP M1, against 0 of 37 when it looked for 16 (packets with a
   preamble of 32 came in either way; 24-12-2026). The datasheet asks for the preamble of the sender, or the
   longest one when it can vary, because the chip starts looking again and again (6.1.1.1). */
static int sx1261_write_rx_packet_params(void) {
    uint8_t buff[6];

    buff[0] = (uint8_t)(sx1261_lora_rx_preamble >> 8);
    buff[1] = (uint8_t)(sx1261_lora_rx_preamble >> 0);
    buff[2] = 0x00; /* header type: explicit */
    buff[3] = 0xFF; /* payload length: up to 255 bytes */
    buff[4] = 0x01; /* CRC on */
    buff[5] = 0x00; /* standard IQ */
    return sx1261_reg_w(SX1261_SET_PACKET_PARAMS, buff, 6);
}

/* oeHoe: IRQ mask of the LoRa RX (channel E, SX1261_LORA_RX_IRQ_MASK),
   the same in configure, start and the light restart. With follow also the IRQs of a packet that comes in. */
static int sx1261_write_rx_irq_mask(void) {
    uint8_t buff[8];
    uint16_t mask = SX1261_LORA_RX_IRQ_MASK | (sx1261_follow.on ? SX1261_FOLLOW_MASK : 0);

    buff[0] = (mask >> 8) & 0xFF;                      /* IrqMask */
    buff[1] = (mask >> 0) & 0xFF;
    buff[2] = (SX1261_LORA_RX_DIO1_MASK >> 8) & 0xFF;  /* DIO1 */
    buff[3] = (SX1261_LORA_RX_DIO1_MASK >> 0) & 0xFF;
    buff[4] = 0x00; buff[5] = 0x00;                     /* DIO2: none */
    buff[6] = 0x00; buff[7] = 0x00;                     /* DIO3: none */
    return sx1261_reg_w(SX1261_SET_DIO_IRQ_PARAMS, buff, 8);
}

/* oeHoe: power the TCXO through DIO3 (1.7 V, 5 ms start-up), only on boards
   that have one (sx1261_conf.tcxo). */
static void sx1261_tcxo_on(void) {
    uint8_t buff[4];
    uint32_t tcxo_timeout = (uint32_t)(5.0 / 0.015625);

    if (!sx1261_tcxo) {
        return;
    }
    buff[0] = 0x01;
    buff[1] = (uint8_t)((tcxo_timeout >> 16) & 0xFF);
    buff[2] = (uint8_t)((tcxo_timeout >> 8) & 0xFF);
    buff[3] = (uint8_t)((tcxo_timeout >> 0) & 0xFF);
    sx1261_reg_w(SX1261_OP_SET_DIO3_AS_TCXO_CTRL, buff, 4);
    wait_ms(2); /* TCXO settle (was 5ms, datasheet <1ms) */
}

/* -------------------------------------------------------------------------- */
/* --- oeHoe: A STRONGER PACKET OVER THE ONE THAT COMES IN ------------------- */

/* The SX1261 holds on to the packet it receives, also when a stronger one comes over it: at the end the first has a CRC
   error, and the second was never seen. As the second receiver of a channel that radio B receives too (sx1261_conf.lora_rx.follow)
   it lets go of the first one instead and starts to receive again, in time for the preamble of the stronger one. Radio B holds on
   to the first, should that one come through after all. So together they have more of the packets that are on the air at the
   same time. While a packet comes in the level is read every 5 to 6 ms, by the fetch and by lora_pkt_fwd between two fetches. */

/* Another reception: what was seen of the last one says nothing about it. */
static void sx1261_follow_forget(void) {
    sx1261_follow.comes_in = false;
    sx1261_follow.preamble_since = sx1261_follow.header_since = 0;
    sx1261_follow.levels = 0;
}

/* Something else takes the chip (a TX, a CAD): whether the last jump gave the stronger packet stays unknown. */
static void sx1261_follow_break(void) {
    sx1261_follow_forget();
    if (sx1261_follow.jumped_at != 0) {
        sx1261_follow.jumped_at = 0;
        if (sx1261_follow.misses > 0) sx1261_follow.misses--;
    }
}

/* SetRx: continuous reception. From here on an RxDone is a packet of channel E. */
static int sx1261_lora_rx_receive(void) {
    uint8_t buff[3] = {0xFF, 0xFF, 0xFF};
    int err = sx1261_reg_w(SX1261_SET_RX, buff, 3);

    if (err == LGW_REG_SUCCESS) {
        sx1261_lora_rx_on = true;
        sx1261_follow_forget();
    }
    return err;
}

static double sx1261_lora_rx_symbol_ms(void) {
    return (double)(1 << sx1261_lora_rx_sf) / (62.5 * (1 << (sx1261_lora_rx_bw - BW_62K5HZ)));
}

/* The time on the air of a packet with the settings of the LoRa RX (ms). */
static double sx1261_lora_rx_airtime_ms(uint8_t cr, uint16_t preamble, uint8_t size) {
    return lora_packet_time_on_air(sx1261_lora_rx_bw, sx1261_lora_rx_sf, cr, preamble, false, false, size, NULL, NULL, NULL) / 1000.0;
}

/* The longest a packet can take (ms). */
static double sx1261_lora_rx_longest_ms(void) {
    uint16_t preamble = sx1261_lora_rx_preamble > SX1261_FOLLOW_PREAMBLE_MAX ? sx1261_lora_rx_preamble : SX1261_FOLLOW_PREAMBLE_MAX;

    return sx1261_lora_rx_airtime_ms(CR_LORA_4_8, preamble, 255);
}

/* The coding rate that the sender of the last packet used (1 to 4 for 4/5 to 4/8), from its header; when the chip does not say,
   that of the settings. */
static uint8_t sx1261_header_cr(void) {
    uint8_t value = 0, cr;

    if (sx1261_read_register(SX1261_REG_HEADER_CR, &value) != LGW_REG_SUCCESS) return sx1261_lora_rx_cr;
    cr = (value >> 4) & 0x07;
    return cr >= 1 && cr <= 4 ? cr : sx1261_lora_rx_cr;
}

/* Whether a packet comes in: its header came, or its preamble did and the header can still follow. The chip also flags a
   preamble on noise, and a flag stays: when nothing followed it is cleared, so that the next preamble is seen. */
static bool sx1261_follow_comes_in(uint16_t irq_status, double now) {
    uint8_t buff[2] = {(SX1261_FOLLOW_MASK >> 8) & 0xFF, (SX1261_FOLLOW_MASK >> 0) & 0xFF};
    double *since, longest_ms;

    if (irq_status & SX1261_IRQ_HEADER_VALID) {
        since = &sx1261_follow.header_since;
        longest_ms = sx1261_lora_rx_longest_ms();
    } else if (irq_status & SX1261_IRQ_PREAMBLE_DETECTED) {
        uint16_t preamble = sx1261_lora_rx_preamble > SX1261_FOLLOW_PREAMBLE_MAX ? sx1261_lora_rx_preamble : SX1261_FOLLOW_PREAMBLE_MAX;
        since = &sx1261_follow.preamble_since;
        longest_ms = (preamble + 4.25 + 8 + 4) * sx1261_lora_rx_symbol_ms(); /* the sync word, the header, and 4 to spare */
    } else {
        return false;
    }
    if (*since == 0) *since = now;
    if ((now - *since) * 1000.0 <= longest_ms) return true;
    sx1261_reg_w(SX1261_CLR_IRQ_STATUS, buff, 2);
    sx1261_follow.lonely++;
    return false;
}

/* The first packet after a jump ended (header_error: only its header came, and that was broken). It is the stronger one when it
   began at the jump, also when it has an error; a packet that began later is another transmission. When it began follows
   from its end and its time on the air, counted with the preamble of the settings, while the sender may use a shorter or a longer one. */
static void sx1261_follow_judge(bool header_error, bool crc_ok, uint8_t cr, uint8_t size) {
    double symbol_ms = sx1261_lora_rx_symbol_ms(), after_ms, began_ms, early_ms, late_ms;
    int preamble = sx1261_lora_rx_preamble;
    bool stronger;

    if (sx1261_follow.jumped_at == 0) return;
    after_ms = (sx1261_seconds() - sx1261_follow.jumped_at) * 1000.0;
    sx1261_follow.jumped_at = 0;
    if (after_ms > sx1261_lora_rx_longest_ms() + SX1261_FOLLOW_LATE_MS) return;
    began_ms = after_ms - (header_error ? (preamble + 4.25 + 8) * symbol_ms : sx1261_lora_rx_airtime_ms(cr, preamble, size));
    early_ms = (preamble > SX1261_FOLLOW_PREAMBLE_MIN ? preamble - SX1261_FOLLOW_PREAMBLE_MIN : 0) * symbol_ms + SX1261_FOLLOW_BEGAN_MS;
    late_ms = (preamble < SX1261_FOLLOW_PREAMBLE_MAX ? SX1261_FOLLOW_PREAMBLE_MAX - preamble : 0) * symbol_ms + SX1261_FOLLOW_BEGAN_MS
            + SX1261_FOLLOW_LATE_MS;
    stronger = began_ms >= -early_ms && began_ms <= late_ms;
    if (stronger) {
        sx1261_follow.misses = 0;
        if (crc_ok) sx1261_follow.stronger++;
    }
    printf("SX1261-FOLLOW: from=%.1f to=%.1f then=%s began_ms=%.0f stronger=%d jumps=%u\n", sx1261_follow.jump_from,
           sx1261_follow.jump_to, header_error ? "header-error" : crc_ok ? "packet" : "crc-error", began_ms, stronger,
           sx1261_follow.jumps);
}

/* Let go of the packet that comes in, and receive again. */
static void sx1261_follow_jump(double now) {
    uint8_t buff[3] = {(uint8_t)SX1261_STDBY_XOSC, 0x00, 0x00};
    uint16_t irq_status = 0;
    bool known;

    if (sx1261_reg_w(SX1261_SET_STANDBY, buff, 1) != LGW_REG_SUCCESS) return; /* it still receives */
    buff[0] = 0x00;
    known = sx1261_reg_r(SX1261_GET_IRQ_STATUS, buff, 3) == LGW_REG_SUCCESS;
    if (known) irq_status = (uint16_t)((buff[1] << 8) | buff[2]);
    if (irq_status & SX1261_IRQ_RX_DONE) {
        /* the first one ended after all, since the look: the next fetch gives it (reading it clears the flags) */
        if (sx1261_read_rx_packet(&sx1261_held_packet, irq_status) == 1) {
            sx1261_holds_packet = true;
            sx1261_held_packets++;
        }
    } else if (known) { /* else the flags stay: with them the next fetch finds a packet that did end */
        if (irq_status & SX1261_IRQ_HEADER_ERR) { /* as in sx1261_lora_rx_fetch() */
            sx1261_header_errors++;
            sx1261_follow_judge(true, false, 0, 0);
        }
        buff[0] = (SX1261_IRQ_ALL >> 8) & 0xFF;
        buff[1] = (SX1261_IRQ_ALL >> 0) & 0xFF;
        sx1261_reg_w(SX1261_CLR_IRQ_STATUS, buff, 2);
    }
    /* the settings of its gain control belong before every reception (see sx1261_write_rx_gain()); the rest stays in standby */
    if (sx1261_lora_rx_agc_step_fix || sx1261_lora_rx_agc_lock_fix) (void)sx1261_write_rx_gain();
    /* after an SPI error at once the light restart; when that fails too, the check in sx1261_lora_rx_fetch() tries again */
    if (sx1261_lora_rx_receive() != LGW_REG_SUCCESS && sx1261_lora_rx_restart(true) != LGW_REG_SUCCESS) return;
    if (!known || (irq_status & SX1261_LORA_RX_IRQ_MASK)) return; /* nothing was let go of, or nobody knows */
    sx1261_follow.jumped_at = now;
    sx1261_follow.jumps++;
    sx1261_follow.misses++; /* until the stronger packet came in: sx1261_follow_judge() */
}

/* One look, with the flags just read (none of a reception that ended): the level of the packet that comes in, and a jump when
   it rose. When jump after jump gives no stronger packet, something else makes the level rise: then it holds on for a while. */
static void sx1261_follow_step(uint16_t irq_status) {
    double now = sx1261_seconds();
    uint8_t buff[2] = {0x00, 0x00}, before[SX1261_FOLLOW_BEFORE_MAX], *level = sx1261_follow.level;
    int i, j, n, weakest = 0;
    double from, to;

    sx1261_follow.comes_in = sx1261_follow_comes_in(irq_status, now);
    if (!sx1261_follow.comes_in) {
        sx1261_follow_forget();
        return;
    }
    if (sx1261_reg_r(SX1261_GET_RSSI_INST, buff, 2) != LGW_REG_SUCCESS || buff[1] >= SX1261_NO_LEVEL) return;
    if (sx1261_follow.levels == (int)ARRAY_SIZE(sx1261_follow.level)) {
        memmove(level, level + 1, --sx1261_follow.levels);
    }
    level[sx1261_follow.levels++] = buff[1];
    n = sx1261_follow.levels - SX1261_FOLLOW_LAST;
    if (n < SX1261_FOLLOW_BEFORE_MIN) return;
    for (i = 0; i < n; i++) { /* the levels before the last looks, in order: for their median */
        for (j = i; j > 0 && before[j - 1] > level[i]; j--) before[j] = before[j - 1];
        before[j] = level[i];
    }
    for (i = n; i < sx1261_follow.levels; i++) {
        if (level[i] > weakest) weakest = level[i]; /* -2 x dBm: the largest is the weakest */
    }
    if (before[(n - 1) / 2] + before[n / 2] - 2 * weakest < 2 * SX1261_FOLLOW_RISE) return;
    from = -(before[(n - 1) / 2] + before[n / 2]) / 4.0;
    to = -weakest / 2.0;
    sx1261_follow.levels = 0; /* the next rise counts from the level of now */
    if (sx1261_follow.misses >= SX1261_FOLLOW_MISSES) {
        sx1261_follow.misses = 0;
        sx1261_follow.rest_until = now + SX1261_FOLLOW_REST_S;
        printf("WARNING: SX1261 LoRa RX (mirror): let go of a packet %d times in a row without a stronger one after it: something "
               "else makes the level rise, so for %.0f minutes it holds on to what it receives\n", SX1261_FOLLOW_MISSES,
               SX1261_FOLLOW_REST_S / 60.0);
    }
    if (now < sx1261_follow.rest_until) {
        sx1261_follow.holds++;
        return;
    }
    sx1261_follow_jump(now);
    if (sx1261_follow.jumped_at == now) {
        sx1261_follow.jump_from = from;
        sx1261_follow.jump_to = to;
    }
}

/* oeHoe: clock source, from sx1261_conf.tcxo; call before lgw_start(). */
void sx1261_set_tcxo(bool enable) {
    sx1261_tcxo = enable;
}

int sx1261_pram_get_version(char * version_str) {
    uint8_t buff[3 + SX1261_PRAM_VERSION_FULL_SIZE] = { 0 };
    int x;

    /* Check input parameter */
    CHECK_NULL(version_str);

    /* Get version string (15 bytes) at address 0x320 */
    buff[0] = 0x03;
    buff[1] = 0x20;
    buff[2] = 0x00; /* status */
    x = sx1261_reg_r(SX1261_READ_REGISTER, buff, 18);
    if (x != LGW_REG_SUCCESS) {
        printf("ERROR: failed to read SX1261 PRAM version\n");
        return x;
    }

    /* Return full PRAM version string */
    buff[18] = '\0';
    /* oeHoe: the caller's buffer is char[SX1261_PRAM_VERSION_FULL_SIZE]
       (16 bytes); writing version_str[16] was one byte past its end. Copy 15
       characters and terminate inside the buffer. */
    strncpy(version_str, (char*)(buff + 3), SX1261_PRAM_VERSION_FULL_SIZE - 1);
    version_str[SX1261_PRAM_VERSION_FULL_SIZE - 1] = '\0';

    return LGW_REG_SUCCESS;
}

/* ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~ */

int sx1261_get_status(uint8_t * status) {
    uint8_t buff[1];

    buff[0] = 0x00;
    sx1261_reg_r(SX1261_GET_STATUS, buff, 1);

    *status = buff[0] & 0x7E; /* ignore bit 0 & 7 */

    DEBUG_PRINTF("SX1261: %s: get_status: 0x%02X (0x%02X)\n", __FUNCTION__, *status, buff[0]);

    return LGW_REG_SUCCESS;
}

/* ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~ */

int sx1261_check_status(uint8_t expected_status) {
    int err;
    uint8_t status;

    err = sx1261_get_status(&status);
    if (err != LGW_REG_SUCCESS) {
        printf("ERROR: %s: failed to get status\n", __FUNCTION__);
        return LGW_REG_ERROR;
    }

    if (status != expected_status) {
        printf("ERROR: %s: SX1261 status is not as expected: got:0x%02X expected:0x%02X\n", __FUNCTION__, status, expected_status);
        return LGW_REG_ERROR;
    }

    return LGW_REG_SUCCESS;
}

/* ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~ */

const char * get_scan_status_str(const lgw_spectral_scan_status_t status) {
    switch (status) {
        case LGW_SPECTRAL_SCAN_STATUS_NONE:
            return "LGW_SPECTRAL_SCAN_STATUS_NONE";
        case LGW_SPECTRAL_SCAN_STATUS_ON_GOING:
            return "LGW_SPECTRAL_SCAN_STATUS_ON_GOING";
        case LGW_SPECTRAL_SCAN_STATUS_ABORTED:
            return "LGW_SPECTRAL_SCAN_STATUS_ABORTED";
        case LGW_SPECTRAL_SCAN_STATUS_COMPLETED:
            return "LGW_SPECTRAL_SCAN_STATUS_COMPLETED";
        default:
            return "LGW_SPECTRAL_SCAN_STATUS_UNKNOWN";
    }
}

/* -------------------------------------------------------------------------- */
/* --- PUBLIC FUNCTIONS DEFINITION ------------------------------------------ */

int sx1261_connect(lgw_com_type_t com_type, const char *com_path) {
    if (com_type == LGW_COM_SPI && com_path == NULL) {
        printf("ERROR: %s: unspecified COM path to connect to sx1261 radio\n", __FUNCTION__);
        return LGW_REG_ERROR;
    }
    return sx1261_com_open(com_type, com_path);
}

/* ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~ */

int sx1261_disconnect(void) {
    return sx1261_com_close();
}

/* ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~ */

int sx1261_reg_w(sx1261_op_code_t op_code, uint8_t *data, uint16_t size) {
    int com_stat;

    /* checking input parameters */
    CHECK_NULL(data);

    com_stat = sx1261_com_w(op_code, data, size);
    if (com_stat != LGW_COM_SUCCESS) {
        printf("ERROR: COM ERROR DURING SX1261 RADIO REGISTER WRITE\n");
        return LGW_REG_ERROR;
    } else {
        return LGW_REG_SUCCESS;
    }
}

/* ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~ */

int sx1261_reg_r(sx1261_op_code_t op_code, uint8_t *data, uint16_t size) {
    int com_stat;

    /* checking input parameters */
    CHECK_NULL(data);

    com_stat = sx1261_com_r(op_code, data, size);
    if (com_stat != LGW_COM_SUCCESS) {
        printf("ERROR: COM ERROR DURING SX1261 RADIO REGISTER READ\n");
        return LGW_REG_ERROR;
    } else {
        return LGW_REG_SUCCESS;
    }
}

/* ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~ */

int sx1261_load_pram(void) {
    int i, err;
    uint8_t buff[32];
    char pram_version[SX1261_PRAM_VERSION_FULL_SIZE];

    /* Bulk PRAM buffer: 2 bytes address + 386*4 bytes data = 1546 bytes */
    static uint8_t pram_bulk[2 + PRAM_COUNT * 4];
    static int pram_bulk_ready = 0;

    /* Pre-build the bulk buffer once (start address + all PRAM data MSB-first) */
    if (!pram_bulk_ready) {
        pram_bulk[0] = 0x80; /* Start address MSB: 0x8000 */
        pram_bulk[1] = 0x00; /* Start address LSB */
        for (i = 0; i < (int)PRAM_COUNT; i++) {
            uint32_t val = pram[i];
            pram_bulk[2 + i*4 + 0] = (val >> 24) & 0xFF;
            pram_bulk[2 + i*4 + 1] = (val >> 16) & 0xFF;
            pram_bulk[2 + i*4 + 2] = (val >>  8) & 0xFF;
            pram_bulk[2 + i*4 + 3] = (val >>  0) & 0xFF;
        }
        pram_bulk_ready = 1;
    }

    /* Set Radio in Standby mode */
    buff[0] = (uint8_t)SX1261_STDBY_RC;
    sx1261_reg_w(SX1261_SET_STANDBY, buff, 1);

    /* Check status */
    err = sx1261_check_status(SX1261_STATUS_MODE_STBY_RC | SX1261_STATUS_READY);
    if (err != LGW_REG_SUCCESS) {
        printf("ERROR: %s: SX1261 status error\n", __FUNCTION__);
        return -1;
    }

    err = sx1261_pram_get_version(pram_version);
    if (err != LGW_REG_SUCCESS) {
        printf("ERROR: %s: SX1261 failed to get pram version\n", __FUNCTION__);
        return -1;
    }
    printf("SX1261: PRAM version: %s\n", pram_version);

    /* Enable patch update */
    buff[0] = 0x06;
    buff[1] = 0x10;
    buff[2] = 0x10;
    err = sx1261_reg_w(SX1261_WRITE_REGISTER, buff, 3);
    CHECK_ERR(err);

    /* Load patch — single bulk SPI write instead of 386 individual writes */
    err = sx1261_reg_w(SX1261_WRITE_REGISTER, pram_bulk, 2 + PRAM_COUNT * 4);
    CHECK_ERR(err);

    /* Disable patch update */
    buff[0] = 0x06;
    buff[1] = 0x10;
    buff[2] = 0x00;
    err = sx1261_reg_w(SX1261_WRITE_REGISTER, buff, 3);
    CHECK_ERR(err);

    /* Update pram */
    buff[0] = 0;
    err = sx1261_reg_w(0xd9, buff, 0);
    CHECK_ERR(err);

    err = sx1261_pram_get_version(pram_version);
    if (err != LGW_REG_SUCCESS) {
        printf("ERROR: %s: SX1261 failed to get pram version\n", __FUNCTION__);
        return -1;
    }
    printf("SX1261: PRAM version: %s\n", pram_version);

    /* Check PRAM version (only last 4 bytes) */
    if (strncmp(pram_version + 11, sx1261_pram_version_string, 4) != 0) {
        printf("ERROR: SX1261 PRAM version mismatch (got:%s expected:%s)\n", pram_version + 11, sx1261_pram_version_string);
        return -1;
    }

    return 0;
}

/* ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~ */

/* oeHoe: the CalibrateImage bytes for the band of a frequency (SX126x datasheet, image
   calibration, in steps of 4 MHz). True for the bands of the datasheet; for another frequency
   the band from 4 MHz below to 4 MHz above it, and false. */
static bool sx1261_image_cal_bytes(uint32_t freq_hz, uint8_t cal[2]) {
    if ((freq_hz > 430E6) && (freq_hz < 440E6)) {
        cal[0] = 0x6B;
        cal[1] = 0x6F;
    } else if ((freq_hz > 470E6) && (freq_hz < 510E6)) {
        cal[0] = 0x75;
        cal[1] = 0x81;
    } else if ((freq_hz > 779E6) && (freq_hz < 787E6)) {
        cal[0] = 0xC1;
        cal[1] = 0xC5;
    } else if ((freq_hz > 863E6) && (freq_hz < 870E6)) {
        cal[0] = 0xD7;
        cal[1] = 0xDB;
    } else if ((freq_hz > 902E6) && (freq_hz < 928E6)) {
        cal[0] = 0xE1;
        cal[1] = 0xE9;
    } else {
        cal[0] = (uint8_t)(freq_hz / 4000000U - 1U);
        cal[1] = (uint8_t)((freq_hz + 3999999U) / 4000000U + 1U);
        return false;
    }
    return true;
}

/* oeHoe: how long an image calibration from STDBY_RC may keep the chip busy: on a board with a
   TCXO first its start (5 ms, see sx1261_tcxo_on()), then the calibration itself (datasheet:
   at most 3.5 ms). The SPI layer does not read BUSY, so the next command has to wait for it. */
static void sx1261_wait_image_cal(void) {
    wait_ms(sx1261_tcxo ? 10 : 5);
}

/* oeHoe: true when the chip reports an image calibration error (GetDeviceErrors, bit 4). */
static bool sx1261_image_cal_failed(void) {
    uint8_t buff[3] = { 0x00, 0x00, 0x00 };
    if (sx1261_reg_r(SX1261_GET_DEVICE_ERRORS, buff, 3) != LGW_REG_SUCCESS) {
        return false; /* unknown; the caller reports only a known error */
    }
    return TAKE_N_BITS_FROM(buff[2], 4, 1) != 0;
}

/* oeHoe: clear the error flags (ClearDeviceErrors), so that a check after a calibration sees
   only what that calibration did. */
static void sx1261_clear_device_errors(void) {
    uint8_t buff[2] = { 0x00, 0x00 };
    sx1261_reg_w(SX1261_CLR_DEVICE_ERRORS, buff, 2);
}

/* oeHoe: on a board with a TCXO the chip calibrates without a clock after every reset (the TCXO
   only gets power after SetDIO3AsTcxoCtrl), so that calibration fails. As in Semtech's reference
   driver: DIO3 first, then a calibration of all blocks, in STDBY_RC. Nothing to do with a
   crystal (sx1261_conf.tcxo false, as on every board profile now). */
static void sx1261_tcxo_calibrate(void) {
    uint8_t buff[1];

    if (!sx1261_tcxo) {
        return;
    }
    sx1261_tcxo_on();
    sx1261_clear_device_errors();
    buff[0] = 0x7F;
    sx1261_reg_w(SX1261_CALIBRATE, buff, 1);
    wait_ms(10); /* the start of the TCXO (5 ms) plus the calibration (datasheet: at most 3.5 ms) */
}

int sx1261_calibrate(uint32_t freq_hz) {
    int err = LGW_REG_SUCCESS;
    uint8_t buff[16];

    buff[0] = 0x00;
    err = sx1261_reg_r(SX1261_GET_STATUS, buff, 1);
    CHECK_ERR(err);

    /* Run calibration */
    if (!sx1261_image_cal_bytes(freq_hz, buff)) {
        printf("ERROR: failed to calibrate sx1261 radio, frequency range not supported (%u)\n", freq_hz);
        return LGW_REG_ERROR;
    }
    /* oeHoe: with a TCXO first DIO3 and all blocks (here the TCXO was not on yet); then clear the
       error flags, so that the check below sees only the image calibration */
    sx1261_tcxo_calibrate();
    sx1261_clear_device_errors();
    err = sx1261_reg_w(SX1261_CALIBRATE_IMAGE, buff, 2);
    CHECK_ERR(err);

    /* Wait for calibration to complete */
    sx1261_wait_image_cal(); /* oeHoe: was 4 ms (was 10ms, datasheet max 3.5ms), without the start of a TCXO */

    buff[0] = 0x00;
    buff[1] = 0x00;
    buff[2] = 0x00;
    err = sx1261_reg_r(SX1261_GET_DEVICE_ERRORS, buff, 3);
    CHECK_ERR(err);
    if (TAKE_N_BITS_FROM(buff[2], 4, 1) != 0) {
        printf("ERROR: sx1261 Image Calibration Error\n");
        return LGW_REG_ERROR;
    }

    return err;
}

/* ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~ */

int sx1261_setup(void) {
    int err;
    uint8_t buff[32];

    sx1261_spectrum.ready = sx1261_spectrum.measuring = false; /* oeHoe */

    /* Set Radio in Standby mode */
    buff[0] = (uint8_t)SX1261_STDBY_RC;
    err = sx1261_reg_w(SX1261_SET_STANDBY, buff, 1);
    CHECK_ERR(err);

    /* Check radio status */
    err = sx1261_check_status(SX1261_STATUS_MODE_STBY_RC | SX1261_STATUS_READY);
    CHECK_ERR(err);

    /* Set Buffer Base address */
    buff[0] = 0x80;
    buff[1] = 0x80;
    err = sx1261_reg_w(SX1261_SET_BUFFER_BASE_ADDRESS, buff, 2);
    CHECK_ERR(err);

    /* sensi adjust */
    buff[0] = 0x08;
    buff[1] = 0xAC;
    buff[2] = 0xCB;
    err = sx1261_reg_w(SX1261_WRITE_REGISTER, buff, 3);
    CHECK_ERR(err);

    DEBUG_MSG("SX1261: setup for LBT / Spectral Scan done\n");

    return LGW_REG_SUCCESS;
}

/* ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~ */

int sx1261_set_rx_params(uint32_t freq_hz, uint8_t bandwidth) {
    /* oeHoe: first the reset that an earlier CAD still needs */
    if (sx1261_cad_reset_needed) {
        sx1261_cad_finish();
    }
    int err;
    uint8_t buff[16];
    int32_t freq_reg;
    uint8_t fsk_bw_reg;
    /* performances variables */
    struct timeval tm;

    /* Record function start time */
    _meas_time_start(&tm);

    /* Stop LoRa RX if active (will be restarted after LBT/scan completes) */
    if (sx1261_lora_rx_enabled) {
        sx1261_lora_rx_stop();
    }

    /* Set SPI write bulk mode to optimize speed on USB */
    err = sx1261_com_set_write_mode(LGW_COM_WRITE_MODE_BULK);
    CHECK_ERR(err);

    /* Disable any on-going spectral scan to free the sx1261 radio for LBT */
    err = sx1261_spectral_scan_abort();
    CHECK_ERR(err);

    /* Set FS */
    err = sx1261_reg_w(SX1261_SET_FS, buff, 0);
    CHECK_ERR(err);

#if DEBUG_SX1261_GET_STATUS /* need to disable spi bulk mode if enable this check */
    /* Check radio status */
    err = sx1261_check_status(SX1261_STATUS_MODE_FS | SX1261_STATUS_READY);
    CHECK_ERR(err);
#endif

    /* Set frequency */
    freq_reg = SX1261_FREQ_TO_REG(freq_hz);
    buff[0] = (uint8_t)(freq_reg >> 24);
    buff[1] = (uint8_t)(freq_reg >> 16);
    buff[2] = (uint8_t)(freq_reg >> 8);
    buff[3] = (uint8_t)(freq_reg >> 0);
    err = sx1261_reg_w(SX1261_SET_RF_FREQUENCY, buff, 4);
    CHECK_ERR(err);

    /* Configure RSSI averaging window */
    buff[0] = 0x08;
    buff[1] = 0x9B;
    buff[2] = 0x05 << 2;
    err = sx1261_reg_w(SX1261_WRITE_REGISTER, buff, 3);
    CHECK_ERR(err);

    /* Set PacketType (oeHoe: and the gain control for FSK) */
    err = sx1261_set_packet_type_fsk();
    CHECK_ERR(err);

    /* Set GFSK bandwidth - the GFSK RX BW is set to ~2x the LoRa BW
       to ensure the RSSI measurement covers the full LoRa channel */
    switch (bandwidth) {
        case BW_62K5HZ:
            fsk_bw_reg = 0x0B; /* RX_BW_117300 Hz - covers 62.5 kHz LoRa channel */
            break;
        case BW_125KHZ:
            fsk_bw_reg = 0x0A; /* RX_BW_234300 Hz - covers 125 kHz LoRa channel */
            break;
        case BW_250KHZ:
            fsk_bw_reg = 0x09; /* RX_BW_467000 Hz - covers 250 kHz LoRa channel */
            break;
        default:
            printf("ERROR: %s: Cannot configure sx1261 for bandwidth %u\n", __FUNCTION__, bandwidth);
            return LGW_REG_ERROR;
    }

    /* Set modulation params for FSK */
    buff[0] = 0;    // BR
    buff[1] = 0x14; // BR
    buff[2] = 0x00; // BR
    buff[3] = 0x00; // Gaussian BT disabled
    buff[4] = fsk_bw_reg;
    buff[5] = 0x02; // FDEV
    buff[6] = 0xE9; // FDEV
    buff[7] = 0x0F; // FDEV
    err = sx1261_reg_w(SX1261_SET_MODULATION_PARAMS, buff, 8);
    CHECK_ERR(err);

    /* Set packet params for FSK */
    buff[0] = 0x00; /* Preamble length MSB */
    buff[1] = 0x20; /* Preamble length LSB 32 bits*/
    buff[2] = 0x05; /* Preamble detector lenght 16 bits */
    buff[3] = 0x20; /* SyncWordLength 32 bits*/
    buff[4] = 0x00; /* AddrComp disabled */
    buff[5] = 0x01; /* PacketType variable size */
    buff[6] = 0xff; /* PayloadLength 255 bytes */
    buff[7] = 0x00; /* CRCType 1 Byte */
    buff[8] = 0x00; /* Whitening disabled*/
    err = sx1261_reg_w(SX1261_SET_PACKET_PARAMS, buff, 9);
    CHECK_ERR(err);

    /* Set Radio in Rx continuous mode */
    buff[0] = 0xFF;
    buff[1] = 0xFF;
    buff[2] = 0xFF;
    err = sx1261_reg_w(SX1261_SET_RX, buff, 3);
    CHECK_ERR(err);

    /* Flush write (USB BULK mode) */
    err = sx1261_com_flush();
    if (err != 0) {
        printf("ERROR: %s: Failed to flush sx1261 SPI\n", __FUNCTION__);
        return -1;
    }

    /* Setting back to SINGLE BULK write mode */
    err = sx1261_com_set_write_mode(LGW_COM_WRITE_MODE_SINGLE);
    CHECK_ERR(err);

#if DEBUG_SX1261_GET_STATUS
    /* Check radio status */
    err = sx1261_check_status(SX1261_STATUS_MODE_RX | SX1261_STATUS_READY);
    CHECK_ERR(err);
#endif

    DEBUG_PRINTF("SX1261: RX params set to %u Hz (bw:0x%02X)\n", freq_hz, bandwidth);

    _meas_time_stop(4, tm, __FUNCTION__);

    return LGW_REG_SUCCESS;
}

/* ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~ */

int sx1261_lbt_start(lgw_lbt_scan_time_t scan_time_us, int8_t threshold_dbm) {
    /* oeHoe: first the reset that an earlier CAD still needs */
    if (sx1261_cad_reset_needed) {
        sx1261_cad_finish();
    }
    int err;
    uint8_t buff[16];
    uint16_t nb_scan;
    uint8_t threshold_reg = -2 * threshold_dbm;
    /* performances variables */
    struct timeval tm;

    /* Record function start time */
    _meas_time_start(&tm);

    switch (scan_time_us) {
        case LGW_LBT_SCAN_TIME_128_US:
            nb_scan = 24;
            break;
        case LGW_LBT_SCAN_TIME_5000_US:
            nb_scan = 715;
            break;
        default:
            printf("ERROR: wrong scan_time_us value\n");
            return -1;
    }

#if DEBUG_SX1261_GET_STATUS
    /* Check radio status */
    err = sx1261_check_status(SX1261_STATUS_MODE_RX | SX1261_STATUS_READY);
    CHECK_ERR(err);
#endif

    /* ---- Pre-LBT noise floor RSSI (while SX1261 is in FSK RX) ---- */
    /* Read RSSI BEFORE starting the carrier sense scan, because after the
       scan completes the SX1261 may be in an undefined state where
       GetRssiInst returns sentinel values (-128/-127). */
    sx1261_lbt_last_rssi = -128;
    wait_ms(1); /* let FSK RX RSSI settle */
    err = sx1261_get_rssi_inst(&sx1261_lbt_last_rssi);
    if (err == LGW_REG_SUCCESS && sx1261_lbt_last_rssi > -128) {
        printf("INFO: [LBT] pre-scan RSSI: %d dBm (threshold: %d dBm)\n",
               sx1261_lbt_last_rssi, threshold_dbm);
    }

    /* Configure and start LBT carrier sense scan */
    buff[0] = 11; // intervall_rssi_read (10 => 7.68 usec,11 => 8.2 usec, 12 => 8.68 usec)
    buff[1] = (nb_scan >> 8) & 0xFF;
    buff[2] = (nb_scan >> 0) & 0xFF;
    buff[3] = threshold_reg;
    buff[4] = 1; // gpioId
    err = sx1261_reg_w(0x9a, buff, 5);
    CHECK_ERR(err);

    /* Wait for Scan Time before TX trigger request */
    wait_us((uint16_t)scan_time_us);

    DEBUG_PRINTF("SX1261: LBT started: scan time = %uus, threshold = %ddBm\n", (uint16_t)scan_time_us, threshold_dbm);

    _meas_time_stop(4, tm, __FUNCTION__);

    return LGW_REG_SUCCESS;

}


/* ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~ */

int sx1261_lbt_stop(void) {
    int err;
    uint8_t buff[16];
    /* performances variables */
    struct timeval tm;

    /* Record function start time */
    _meas_time_start(&tm);

    /* Disable LBT */
    buff[0] = 0x08;
    buff[1] = 0x9B;
    buff[2] = 0x00;
    err = sx1261_reg_w(SX1261_WRITE_REGISTER, buff, 3);
    CHECK_ERR(err);

    /* Set FS */
    err = sx1261_reg_w(SX1261_SET_FS, buff, 0);
    CHECK_ERR(err);

    DEBUG_MSG("SX1261: LBT stopped\n");

    _meas_time_stop(4, tm, __FUNCTION__);

    /* Restart LoRa RX if it was configured and not inhibited by TX */
    if (sx1261_lora_rx_enabled && !sx1261_tx_inhibit_rx) {
        printf("SX1261: Restarting LoRa RX after LBT (light)\n");
        sx1261_lora_rx_restart_light();
    } else if (sx1261_lora_rx_enabled && sx1261_tx_inhibit_rx) {
        /* TX inhibit active — defer RX restart until inhibit clears */
        printf("SX1261: Deferred LoRa RX restart (TX inhibit active)\n");
        sx1261_deferred_rx_restart = true;
    }

    return LGW_REG_SUCCESS;
}

/* ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~ */

int sx1261_lbt_get_last_rssi(int16_t *rssi) {
    if (rssi == NULL) {
        return -1;
    }
    *rssi = sx1261_lbt_last_rssi;
    return 0;
}


int sx1261_spectral_scan_start(uint16_t nb_scan) {
    /* oeHoe: first the reset that an earlier CAD still needs */
    if (sx1261_cad_reset_needed) {
        sx1261_cad_finish();
    }
    int err;
    uint8_t buff[4]; /* 66 bytes for spectral scan results + 2 bytes register address + 1 dummy byte for reading */
    /* performances variables */
    struct timeval tm;

    /* Record function start time */
    _meas_time_start(&tm);

    /* Start spectral scan */
    buff[0] = (nb_scan >> 8) & 0xFF; /* nb_scan MSB */
    buff[1] = (nb_scan >> 0) & 0xFF; /* nb_scan LSB */
    buff[2] = 11; /* interval between scans - 8.2 us */
    /* Write exactly 3 bytes: nb_scan[15:0] + interval.
     * Using 9 here overruns buff[4] and corrupts stack state. */
    err = sx1261_reg_w(0x9b, buff, 3);
    CHECK_ERR(err);

    DEBUG_MSG("INFO: Spectral Scan started...\n");

    _meas_time_stop(4, tm, __FUNCTION__);

    return LGW_REG_SUCCESS;
}

/* ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~ */

int sx1261_spectral_scan_get_results(int8_t rssi_offset, int16_t * levels_dbm, uint16_t * results) {
    int err, i;
    uint8_t buff[69]; /* 66 bytes for spectral scan results + 2 bytes register address + 1 dummy byte for reading */
    /* performances variables */
    struct timeval tm;

    /* Record function start time */
    _meas_time_start(&tm);

    /* Check input parameters */
    CHECK_NULL(levels_dbm);
    CHECK_NULL(results);

    /* Get the results (66 bytes) */
    buff[0] = 0x04;
    buff[1] = 0x01;
    buff[2] = 0x00; /* dummy */
    for (i = 3; i < (66 + 3) ; i++) {
        buff[i] = 0x00;
    }
    err = sx1261_reg_r(SX1261_READ_REGISTER, buff, 66 + 3);
    CHECK_ERR(err);

    /* Copy the results in the given buffers */
    /* The number of points measured ABOVE each threshold */
    for (i = 0; i < 32; i++) {
        levels_dbm[i] = -i*4 + rssi_offset;
        results[i] = (uint16_t)((buff[3 + i*2] << 8) | buff[3 + i*2 + 1]);
    }
    /* The number of points measured BELOW the lower threshold */
    levels_dbm[32] = -31*4 + rssi_offset;
    results[32] = (uint16_t)((buff[3 + 32*2] << 8) + buff[3 + 32*2 + 1]);

    _meas_time_stop(4, tm, __FUNCTION__);

    return LGW_REG_SUCCESS;
}

/* ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~ */

int sx1261_spectral_scan_status(lgw_spectral_scan_status_t * status) {
    int err;
    uint8_t buff[16];
    /* performances variables */
    struct timeval tm;

    CHECK_NULL(status);

    /* Record function start time */
    _meas_time_start(&tm);

    /* Get status */
    buff[0] = 0x07;
    buff[1] = 0xCD;
    buff[2] = 0x00; /* dummy */
    buff[3] = 0x00; /* read value holder */
    err = sx1261_reg_r(SX1261_READ_REGISTER, buff, 4);
    CHECK_ERR(err);

    switch (buff[3]) {
        case 0x00:
            *status = LGW_SPECTRAL_SCAN_STATUS_NONE;
            break;
        case 0x0F:
            *status = LGW_SPECTRAL_SCAN_STATUS_ON_GOING;
            break;
        case 0xF0:
            *status = LGW_SPECTRAL_SCAN_STATUS_ABORTED;
            break;
        case 0xFF:
            *status = LGW_SPECTRAL_SCAN_STATUS_COMPLETED;
            break;
        default:
            *status = LGW_SPECTRAL_SCAN_STATUS_UNKNOWN;
            break;
    }

    DEBUG_PRINTF("INFO: %s: %s\n", __FUNCTION__, get_scan_status_str(*status));

    _meas_time_stop(4, tm, __FUNCTION__);

    return LGW_REG_SUCCESS;
}


/* ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~ */

/**
 * @brief Lightweight LoRa RX restart after spectral scan.
 *
 * After a spectral scan, the SX1261 is in FSK mode but TCXO, DC-DC, and
 * calibration are still valid. This function only switches back to LoRa mode
 * and reconfigures modulation/packet params, avoiding the heavy 22ms+
 * re-initialization that would block the capture thread.
 *
 * Total execution time: ~3-5ms (no wait_ms calls).
 *
 * oeHoe: quiet leaves out the lines of its own, also the ERROR line of a failure.
 * sx1261_lora_rx_fetch() restarts the RX after a header error or a stall and reports that itself
 * (a header error the first time and then every 100th); with these two lines each, a burst of header
 * errors still filled the log (second opinion on 0.17.5). The other callers use
 * sx1261_lora_rx_restart_light().
 */
static int sx1261_lora_rx_restart(bool quiet) {
    /* oeHoe: first the reset that an earlier CAD still needs */
    if (sx1261_cad_reset_needed) {
        sx1261_cad_finish();
    }
    int err;
    uint8_t buff[16];
    int32_t freq_reg;

    if (!sx1261_lora_rx_enabled) {
        return LGW_REG_SUCCESS; /* nothing to restart */
    }

    if (sx1261_tx_inhibit_rx) {
        if (!quiet) printf("SX1261: LoRa RX restart INHIBITED (TX in progress)\n");
        return LGW_REG_SUCCESS; /* TX window active, don't restart RX */
    }

    if (!quiet) printf("SX1261: LoRa RX light restart (post-scan)\n");

    /* oeHoe: after a reset, first the image calibration for the band of channel E again
       (see sx1261_image_cal_needed), in STDBY_RC; with a TCXO first all blocks (see
       sx1261_tcxo_calibrate()). It has to finish before the commands below: on SPI every command
       goes out at once (the bulk mode below is only for USB). If it cannot be written, the RX
       starts all the same: a calibration for another band is better than no reception, and the
       flag stays, so the next restart tries again. Errors are reported the first time and then
       every 100th time (lora_pkt_fwd output with ERROR goes to the oeHoe log). */
    if (sx1261_image_cal_needed) {
        static uint32_t image_cals = 0;
        static uint32_t image_cal_errors = 0;
        uint8_t cal[2];
        bool in_band = sx1261_image_cal_bytes(sx1261_lora_rx_freq, cal);
        const char *band = in_band ? "" : " (outside the bands of the datasheet: calculated)";
        buff[0] = (uint8_t)SX1261_STDBY_RC;
        err = sx1261_reg_w(SX1261_SET_STANDBY, buff, 1);
        if (err == LGW_REG_SUCCESS) {
            sx1261_tcxo_calibrate();
            sx1261_clear_device_errors();
            err = sx1261_reg_w(SX1261_CALIBRATE_IMAGE, cal, 2);
        }
        if (err == LGW_REG_SUCCESS) {
            sx1261_wait_image_cal();
            sx1261_image_cal_needed = false;
            image_cals += 1;
            if (sx1261_image_cal_failed()) {
                image_cal_errors += 1;
                if ((image_cal_errors == 1) || (image_cal_errors % 100 == 0)) {
                    printf("ERROR: SX1261 image calibration 0x%02X 0x%02X for %u Hz%s: device error (%u times)\n",
                           cal[0], cal[1], sx1261_lora_rx_freq, band, image_cal_errors);
                }
            } else if ((image_cals == 1) || (image_cals % 100 == 0)) {
                printf("SX1261: image calibration 0x%02X 0x%02X for %u Hz%s after a reset (%u times)\n",
                       cal[0], cal[1], sx1261_lora_rx_freq, band, image_cals);
            }
        } else {
            image_cal_errors += 1;
            if ((image_cal_errors == 1) || (image_cal_errors % 100 == 0)) {
                printf("ERROR: SX1261 image calibration failed (SPI), RX started without it (%u times)\n",
                       image_cal_errors);
            }
        }
    }

    /* Use bulk write mode for speed */
    err = sx1261_com_set_write_mode(LGW_COM_WRITE_MODE_BULK);
    if (err != LGW_REG_SUCCESS) return err;

    /* Step 1: Set Standby XOSC (crystal already running from scan) */
    buff[0] = 0x01; /* STDBY_XOSC */
    err = sx1261_reg_w(SX1261_SET_STANDBY, buff, 1);
    if (err != LGW_REG_SUCCESS) goto cleanup;
    /* oeHoe: from STDBY_RC (after a reset, a calibration or sx1261_lora_rx_stop()) a TCXO has to
       start first (5 ms, see sx1261_tcxo_on()); the SPI layer does not read BUSY, so without this
       the commands below could get lost. A crystal starts within the 1 ms the SPI layer waits. */
    if (sx1261_tcxo) {
        wait_ms(6);
    }

    /* Step 2: Set packet type to LoRa (was FSK during scan) */
    buff[0] = 0x01; /* LoRa */
    err = sx1261_reg_w(SX1261_SET_PACKET_TYPE, buff, 1);
    if (err != LGW_REG_SUCCESS) goto cleanup;

    /* Step 3: Set RF frequency */
    freq_reg = SX1261_FREQ_TO_REG(sx1261_lora_rx_freq);
    buff[0] = (uint8_t)(freq_reg >> 24);
    buff[1] = (uint8_t)(freq_reg >> 16);
    buff[2] = (uint8_t)(freq_reg >> 8);
    buff[3] = (uint8_t)(freq_reg >> 0);
    err = sx1261_reg_w(SX1261_SET_RF_FREQUENCY, buff, 4);
    if (err != LGW_REG_SUCCESS) goto cleanup;

    /* Step 4: Set modulation params (SF, BW, CR, LowDataRateOpt) */
    buff[0] = sx1261_lora_rx_sf;  /* SF */
    buff[1] = sx1261_lora_rx_bw;  /* BW */
    buff[2] = sx1261_lora_rx_cr;  /* CR */
    buff[3] = sx1261_ldro(sx1261_lora_rx_bw, sx1261_lora_rx_sf); /* oeHoe: was always off */
    err = sx1261_reg_w(SX1261_SET_MODULATION_PARAMS, buff, 4);
    if (err != LGW_REG_SUCCESS) goto cleanup;

    /* Step 5: Set packet params (oeHoe: as at the first start; the preamble was 8 here) */
    err = sx1261_write_rx_packet_params();
    if (err != LGW_REG_SUCCESS) goto cleanup;

    /* Step 6: Set sync word for LoRa */
    buff[0] = 0x07; buff[1] = 0x40;
    buff[2] = 0x14;
    err = sx1261_reg_w(SX1261_WRITE_REGISTER, buff, 3);
    if (err != LGW_REG_SUCCESS) goto cleanup;

    buff[0] = 0x07; buff[1] = 0x41;   /* oeHoe: SX1261_REG_LORA_SYNC_WORD_LSB, was 0x0744 */
    buff[2] = 0x24;
    err = sx1261_reg_w(SX1261_WRITE_REGISTER, buff, 3);
    if (err != LGW_REG_SUCCESS) goto cleanup;

    /* Step 7: IQ polarity fix (required for standard IQ) */
    {
        uint8_t rb[4];
        rb[0] = 0x07; rb[1] = 0x36; rb[2] = 0x00;
        err = sx1261_reg_r(SX1261_READ_REGISTER, rb, 4);
        if (err != LGW_REG_SUCCESS) goto cleanup;
        buff[0] = 0x07; buff[1] = 0x36;
        buff[2] = rb[3] | 0x04;  /* Set bit 2 for standard IQ */
        err = sx1261_reg_w(SX1261_WRITE_REGISTER, buff, 3);
        if (err != LGW_REG_SUCCESS) goto cleanup;
    }

    /* Step 8: LNA RX gain (oeHoe: from lora_rx.boosted; was always 0x96) and its gain control */
    err = sx1261_write_rx_gain();
    if (err != LGW_REG_SUCCESS) goto cleanup;

    /* Step 9: Set buffer base address */
    buff[0] = 0x00; buff[1] = 0x00;
    err = sx1261_reg_w(SX1261_SET_BUFFER_BASE_ADDRESS, buff, 2);
    if (err != LGW_REG_SUCCESS) goto cleanup;

    /* Step 10: Set DIO/IRQ params - RxDone, header error, CRC error (oeHoe: as at the first start) */
    err = sx1261_write_rx_irq_mask();
    if (err != LGW_REG_SUCCESS) goto cleanup;

    /* Step 11: Clear all IRQs */
    buff[0] = 0xFF; buff[1] = 0xFF;
    err = sx1261_reg_w(SX1261_CLR_IRQ_STATUS, buff, 2);
    if (err != LGW_REG_SUCCESS) goto cleanup;

    /* Flush bulk writes */
    err = sx1261_com_flush();
    if (err != LGW_REG_SUCCESS) goto cleanup;

    /* Step 12: Start continuous RX (single write, not bulk) */
    err = sx1261_com_set_write_mode(LGW_COM_WRITE_MODE_SINGLE);
    if (err != LGW_REG_SUCCESS) return err;

    err = sx1261_lora_rx_receive();
    if (err != LGW_REG_SUCCESS) return err;

    if (!quiet) printf("SX1261: LoRa RX light restart complete\n"); /* oeHoe: no full calibration; the image calibration after a reset is above */
    return LGW_REG_SUCCESS;

cleanup:
    sx1261_com_set_write_mode(LGW_COM_WRITE_MODE_SINGLE);
    if (!quiet) printf("ERROR: sx1261_lora_rx_restart_light failed\n");
    return LGW_REG_ERROR;
}

int sx1261_lora_rx_restart_light(void) {
    /* oeHoe: still in the LoRa RX (a spectral scan that was not running, or sx1261_restart_s): first a packet that is in */
    if (sx1261_lora_rx_on && !sx1261_tx_inhibit_rx) {
        sx1261_lora_rx_stop();
    }
    return sx1261_lora_rx_restart(false);
}

/* ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~ */

int sx1261_spectral_scan_abort(void) {
    int err;
    uint8_t buff[16];
    /* performances variables */
    struct timeval tm;

    /* Record function start time */
    _meas_time_start(&tm);

    /* Disable LBT */
    buff[0] = 0x08;
    buff[1] = 0x9B;
    buff[2] = 0x00;
    err = sx1261_reg_w(SX1261_WRITE_REGISTER, buff, 3);
    CHECK_ERR(err);

    DEBUG_MSG("SX1261: spectral scan aborted\n");

    _meas_time_stop(4, tm, __FUNCTION__);

    /* Restart LoRa RX if it was configured and not inhibited by TX */
    if (sx1261_lora_rx_enabled && !sx1261_tx_inhibit_rx) {
        printf("SX1261: Restarting LoRa RX after spectral scan abort\n");
        sx1261_lora_rx_restart_light();
    } else if (sx1261_lora_rx_enabled && sx1261_tx_inhibit_rx) {
        /* TX inhibit active — defer RX restart until inhibit clears */
        sx1261_deferred_rx_restart = true;
    }

    return LGW_REG_SUCCESS;
}


/* ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~ */

/**
 * @brief Perform a single hardware LoRa CAD (Channel Activity Detection) scan
 *        on the SX1261 radio.
 *
 * Temporarily reconfigures the SX1261 from FSK/spectral-scan mode to LoRa mode,
 * performs a CAD check at the specified frequency/SF/BW, reads the result,
 * then returns the SX1261 to standby.
 *
 * The caller is responsible for holding mx_concent during the entire call.
 *
 * @param freq_hz         Channel center frequency in Hz
 * @param sf              Spreading factor (7-12)
 * @param bw              Bandwidth: 0=125kHz, 1=250kHz, 2=500kHz, 3=62.5kHz
 * @param params          CAD settings from OpenHop (SET_CAD_PARAMS), or NULL
 *                        for the defaults (4 symbols, peak by SF, min 10)
 * @param result          Pointer to result struct (filled on return)
 * @param skip_noisefloor When true, skip Phase 2 (FSK RX noisefloor measurement).
 *                        Phase 1 and Phase 3 always run.
 *                        result->rssi_dbm will be left at -128 (no measurement).
 * @return LGW_REG_SUCCESS on success, LGW_REG_ERROR on failure
 *
 * oeHoe: the GPIO reset and reinit that a CAD needs afterwards (Phase 5)
 * is no longer part of this function: the caller first answers, then calls
 * sx1261_cad_finish(). Until then sx1261_cad_reset_pending() is true, and each
 * SX1261 function that starts something does the reset first.
 */
int sx1261_cad_scan(uint32_t freq_hz, uint8_t sf, uint8_t bw, const sx1261_cad_params_t *params,
                    sx1261_cad_result_t *result, bool skip_noisefloor) {
    int err;
    uint8_t buff[16];
    int32_t freq_reg;
    uint8_t bw_reg;
    uint8_t cad_det_peak;
    uint8_t cad_det_min = 10;
    uint8_t cad_sym_code = 0x02; /* 4 symbols (oeHoe) */
    uint16_t irq_status = 0;
    int timeout_cnt = 0;
    int cad_timeout_ms = 100; /* oeHoe: set from SF and BW below */
    struct timeval tm, t0, t1;
    double ms_abort, ms_fsk_rssi, ms_setup, ms_cad, ms_total;

    /* Check input parameters */
    if (result == NULL) {
        printf("ERROR: %s: result pointer is NULL\n", __FUNCTION__);
        return LGW_REG_ERROR;
    }
    if (sf < 7 || sf > 12) {
        printf("ERROR: %s: invalid SF %u (must be 7-12)\n", __FUNCTION__, sf);
        return LGW_REG_ERROR;
    }

    /* Initialize result */
    result->detected = false;
    result->rssi_dbm = -128;
    result->rssi_x10 = -1280;
    result->status = 2; /* error until proven otherwise */
    ms_abort = ms_fsk_rssi = ms_setup = ms_cad = 0.0;

    /* oeHoe: an earlier CAD still needs its reset; do that first */
    if (sx1261_cad_reset_needed) {
        sx1261_cad_finish();
    }

    _meas_time_start(&tm);

    /* Stop LoRa RX if active */
    if (sx1261_lora_rx_enabled) {
        sx1261_lora_rx_stop();
    }
    sx1261_spectrum.ready = sx1261_spectrum.measuring = false; /* oeHoe: the CAD takes the chip */

    /* Map BW parameter to SX126x register value */
    switch (bw) {
        case 0: bw_reg = 0x04; break;  /* 125 kHz */
        case 1: bw_reg = 0x05; break;  /* 250 kHz */
        case 2: bw_reg = 0x06; break;  /* 500 kHz */
        case 3: bw_reg = 0x03; break;  /* 62.5 kHz */
        default:
            printf("ERROR: %s: invalid BW %u\n", __FUNCTION__, bw);
            return LGW_REG_ERROR;
    }

    /* CAD detection peak based on SF (SX126x datasheet) */
    switch (sf) {
        case 7:  cad_det_peak = 22; break;
        case 8:  cad_det_peak = 22; break;
        case 9:  cad_det_peak = 23; break;
        case 10: cad_det_peak = 24; break;
        case 11: cad_det_peak = 25; break;
        case 12: cad_det_peak = 26; break;
        default: cad_det_peak = 22; break;
    }

    /* oeHoe: thresholds and symbol count from OpenHop (SET_CAD_PARAMS),
       for example from its CAD calibration; 0 keeps the default. */
    if (params != NULL) {
        if (params->sym_num <= 0x04) {
            cad_sym_code = params->sym_num;
        }
        if (params->det_peak != 0) {
            cad_det_peak = params->det_peak;
        }
        if (params->det_min != 0) {
            cad_det_min = params->det_min;
        }
    }

    /* ============ Phase 1: Abort spectral scan + standby ============ */
    gettimeofday(&t0, NULL);

    err = sx1261_spectral_scan_abort();
    if (err != LGW_REG_SUCCESS) {
        printf("ERROR: %s: failed to abort spectral scan\n", __FUNCTION__);
        result->status = 2;
        goto cad_done;
    }

    wait_ms(2); /* CRITICAL: race condition fix between abort and standby */

    buff[0] = SX1261_STDBY_RC;
    err = sx1261_reg_w(SX1261_SET_STANDBY, buff, 1);
    if (err != LGW_REG_SUCCESS) {
        printf("ERROR: %s: failed to set standby\n", __FUNCTION__);
        result->status = 2;
        goto cad_done;
    }

    gettimeofday(&t1, NULL);
    ms_abort = (t1.tv_sec - t0.tv_sec) * 1000.0 + (t1.tv_usec - t0.tv_usec) / 1000.0;

    /* ============ Phase 2: Pre-TX noise floor measurement via FSK RX ============ */
    /* When skip_noisefloor is true, skip this ~15ms measurement entirely.
     * result->rssi_dbm stays at the init value (-128) so the caller can detect
     * that no measurement was taken and use the value from the first scan. */
    if (!skip_noisefloor) {
        /* The SX1261 GetRssiInst command only returns valid RSSI when the radio
         * is actively receiving.  In STDBY_RC (post-CAD) it always reads -128.
         * Solution: briefly enter FSK continuous-RX on the target frequency,
         * read the instantaneous RSSI, then return to standby before
         * configuring LoRa for the actual CAD scan.
         * This mirrors the FSK-RX pattern used by sx1261_set_rx_params(). */
        gettimeofday(&t0, NULL);
        {
            int16_t _tx_noisefloor = -128;
            uint8_t fsk_bw_reg;

            /* Map CAD BW to FSK RX bandwidth (~2x LoRa BW for full coverage) */
            switch (bw) {
                case 3:  fsk_bw_reg = 0x0B; break; /* 62.5 kHz LoRa -> 117.3 kHz FSK */
                case 0:  fsk_bw_reg = 0x0A; break; /* 125 kHz LoRa  -> 234.3 kHz FSK */
                case 1:  fsk_bw_reg = 0x09; break; /* 250 kHz LoRa  -> 467.0 kHz FSK */
                case 2:  fsk_bw_reg = 0x09; break; /* 500 kHz LoRa  -> 467.0 kHz FSK */
                default: fsk_bw_reg = 0x0A; break;
            }

            /* 1. Set frequency synthesis mode */
            err = sx1261_reg_w(SX1261_SET_FS, buff, 0);
            if (err != LGW_REG_SUCCESS) {
                printf("WARNING: [CAD] TX noisefloor FSK: SetFS failed\n");
                goto skip_fsk_rssi;
            }

            /* 2. Set RF frequency (same as the CAD target) */
            freq_reg = SX1261_FREQ_TO_REG(freq_hz);
            buff[0] = (uint8_t)(freq_reg >> 24);
            buff[1] = (uint8_t)(freq_reg >> 16);
            buff[2] = (uint8_t)(freq_reg >> 8);
            buff[3] = (uint8_t)(freq_reg >> 0);
            err = sx1261_reg_w(SX1261_SET_RF_FREQUENCY, buff, 4);
            if (err != LGW_REG_SUCCESS) {
                printf("WARNING: [CAD] TX noisefloor FSK: SetRfFrequency failed\n");
                goto skip_fsk_rssi;
            }

            /* 3. Configure RSSI averaging window (same as LBT) */
            buff[0] = 0x08;
            buff[1] = 0x9B;
            buff[2] = 0x05 << 2;
            err = sx1261_reg_w(SX1261_WRITE_REGISTER, buff, 3);
            if (err != LGW_REG_SUCCESS) {
                printf("WARNING: [CAD] TX noisefloor FSK: WriteRegister (RSSI avg) failed\n");
                goto skip_fsk_rssi;
            }

            /* 4. Set packet type to FSK (oeHoe: and the gain control for FSK) */
            err = sx1261_set_packet_type_fsk();
            if (err != LGW_REG_SUCCESS) {
                printf("WARNING: [CAD] TX noisefloor FSK: SetPacketType failed\n");
                goto skip_fsk_rssi;
            }

            /* 5. Set FSK modulation parameters (same as LBT) */
            buff[0] = 0x00;        /* BR MSB */
            buff[1] = 0x14;        /* BR */
            buff[2] = 0x00;        /* BR LSB */
            buff[3] = 0x00;        /* Gaussian BT disabled */
            buff[4] = fsk_bw_reg;  /* RX bandwidth */
            buff[5] = 0x02;        /* FDEV MSB */
            buff[6] = 0xE9;        /* FDEV */
            buff[7] = 0x0F;        /* FDEV LSB */
            err = sx1261_reg_w(SX1261_SET_MODULATION_PARAMS, buff, 8);
            if (err != LGW_REG_SUCCESS) {
                printf("WARNING: [CAD] TX noisefloor FSK: SetModulationParams failed\n");
                goto skip_fsk_rssi;
            }

            /* 6. Set FSK packet parameters (same as LBT) */
            buff[0] = 0x00;  /* Preamble length MSB */
            buff[1] = 0x20;  /* Preamble length LSB: 32 bits */
            buff[2] = 0x05;  /* Preamble detector length: 16 bits */
            buff[3] = 0x20;  /* SyncWord length: 32 bits */
            buff[4] = 0x00;  /* AddrComp: disabled */
            buff[5] = 0x01;  /* PacketType: variable size */
            buff[6] = 0xFF;  /* PayloadLength: 255 bytes */
            buff[7] = 0x00;  /* CRCType: 1 byte */
            buff[8] = 0x00;  /* Whitening: disabled */
            err = sx1261_reg_w(SX1261_SET_PACKET_PARAMS, buff, 9);
            if (err != LGW_REG_SUCCESS) {
                printf("WARNING: [CAD] TX noisefloor FSK: SetPacketParams failed\n");
                goto skip_fsk_rssi;
            }

            /* 7. Enter continuous RX mode */
            buff[0] = 0xFF;
            buff[1] = 0xFF;
            buff[2] = 0xFF;
            err = sx1261_reg_w(SX1261_SET_RX, buff, 3);
            if (err != LGW_REG_SUCCESS) {
                printf("WARNING: [CAD] TX noisefloor FSK: SetRx failed\n");
                goto skip_fsk_rssi;
            }

            /* 8. Wait for RSSI to settle (1ms is sufficient per datasheet) */
            wait_ms(1);

            /* 9. Read instantaneous RSSI (oeHoe: in tenths, the half dB stays) */
            int16_t _tx_noisefloor_x10 = -1280;
            err = sx1261_get_rssi_inst_x10(&_tx_noisefloor_x10);
            _tx_noisefloor = (int16_t)(_tx_noisefloor_x10 / 10);
            if (err == LGW_REG_SUCCESS && _tx_noisefloor > -128) {
                result->rssi_dbm = _tx_noisefloor;
                result->rssi_x10 = _tx_noisefloor_x10;
                printf("INFO: [CAD] TX noisefloor: %.1f dBm (FSK-RX)\n", _tx_noisefloor_x10 / 10.0);
            } else {
                printf("WARNING: [CAD] TX noisefloor FSK RSSI read returned %d dBm (err=%d)\n",
                       _tx_noisefloor, err);
            }

    skip_fsk_rssi:
            /* 10. Return to standby before LoRa CAD configuration */
            buff[0] = SX1261_STDBY_RC;
            sx1261_reg_w(SX1261_SET_STANDBY, buff, 1);
        }

        gettimeofday(&t1, NULL);
        ms_fsk_rssi = (t1.tv_sec - t0.tv_sec) * 1000.0 + (t1.tv_usec - t0.tv_usec) / 1000.0;
    } else {
        /* Noisefloor skipped (skip_noisefloor=true) — result->rssi_dbm remains at -128 */
        ms_fsk_rssi = 0.0;
    }

    /* ============ Phase 3: Configure LoRa registers for CAD ============ */
    gettimeofday(&t0, NULL);

    /* Step 1: Set LoRa packet type */
    buff[0] = 0x01; /* PACKET_TYPE_LORA */
    err = sx1261_reg_w(SX1261_SET_PACKET_TYPE, buff, 1);
    if (err != LGW_REG_SUCCESS) {
        printf("ERROR: %s: failed to set packet type\n", __FUNCTION__);
        result->status = 2;
        goto cad_done;
    }

    /* Step 2: Set RF frequency */
    freq_reg = SX1261_FREQ_TO_REG(freq_hz);
    buff[0] = (uint8_t)(freq_reg >> 24);
    buff[1] = (uint8_t)(freq_reg >> 16);
    buff[2] = (uint8_t)(freq_reg >> 8);
    buff[3] = (uint8_t)(freq_reg >> 0);
    err = sx1261_reg_w(SX1261_SET_RF_FREQUENCY, buff, 4);
    if (err != LGW_REG_SUCCESS) {
        printf("ERROR: %s: failed to set frequency\n", __FUNCTION__);
        result->status = 2;
        goto cad_done;
    }

    /* Step 3: Set modulation parameters */
    buff[0] = sf;      /* SF */
    buff[1] = bw_reg;  /* BW */
    buff[2] = 0x01;    /* CR 4/5 */
    buff[3] = 0x00;    /* Low data rate optimize off */
    err = sx1261_reg_w(SX1261_SET_MODULATION_PARAMS, buff, 4);
    if (err != LGW_REG_SUCCESS) {
        printf("ERROR: %s: failed to set modulation params\n", __FUNCTION__);
        result->status = 2;
        goto cad_done;
    }

    /* Step 4: Set CAD parameters */
    buff[0] = cad_sym_code;    /* cadSymbolNum (0x00=1, 0x01=2, 0x02=4, 0x03=8, 0x04=16); default 4 (oeHoe) */
    buff[1] = cad_det_peak;    /* cadDetPeak */
    buff[2] = cad_det_min;     /* cadDetMin */
    buff[3] = 0x00;            /* cadExitMode: STDBY after CAD */
    buff[4] = 0x00;            /* cadTimeout (MSB) */
    buff[5] = 0x00;            /* cadTimeout */
    buff[6] = 0x00;            /* cadTimeout (LSB) */
    err = sx1261_reg_w(SX1261_SET_CAD_PARAMS, buff, 7);
    if (err != LGW_REG_SUCCESS) {
        printf("ERROR: %s: failed to set CAD params\n", __FUNCTION__);
        result->status = 2;
        goto cad_done;
    }

    /* Step 5: Clear IRQ status (always — need clean IRQ state) */
    buff[0] = (SX1261_IRQ_ALL >> 8) & 0xFF;
    buff[1] = (SX1261_IRQ_ALL >> 0) & 0xFF;
    err = sx1261_reg_w(SX1261_CLR_IRQ_STATUS, buff, 2);
    if (err != LGW_REG_SUCCESS) {
        printf("ERROR: %s: failed to clear IRQ\n", __FUNCTION__);
        result->status = 2;
        goto cad_done;
    }

    /* Step 6: Set DIO IRQ params (always — need IRQ configured) */
    buff[0] = ((SX1261_IRQ_CAD_DONE | SX1261_IRQ_CAD_DETECTED) >> 8) & 0xFF;
    buff[1] = ((SX1261_IRQ_CAD_DONE | SX1261_IRQ_CAD_DETECTED) >> 0) & 0xFF;
    buff[2] = 0x00; buff[3] = 0x00;
    buff[4] = 0x00; buff[5] = 0x00;
    buff[6] = 0x00; buff[7] = 0x00;
    err = sx1261_reg_w(SX1261_SET_DIO_IRQ_PARAMS, buff, 8);
    if (err != LGW_REG_SUCCESS) {
        printf("ERROR: %s: failed to set DIO IRQ params\n", __FUNCTION__);
        result->status = 2;
        goto cad_done;
    }

    gettimeofday(&t1, NULL);
    ms_setup = (t1.tv_sec - t0.tv_sec) * 1000.0 + (t1.tv_usec - t0.tv_usec) / 1000.0;

    /* ============ Phase 4: Execute CAD scan ============ */
    gettimeofday(&t0, NULL);

    buff[0] = 0x00; /* dummy byte */
    err = sx1261_reg_w(SX1261_SET_CAD, buff, 0);
    if (err != LGW_REG_SUCCESS) {
        printf("ERROR: %s: failed to start CAD\n", __FUNCTION__);
        result->status = 2;
        goto cad_done;
    }

    /* Poll IRQ status until CadDone (with timeout).
       oeHoe: the time-out follows from SF and BW: the CAD symbols
       plus one symbol for processing, and 20 ms margin, at least 30 ms. The fixed
       100 ms was too short from SF11 at 62.5 kHz and needlessly long at SF7. */
    {
        uint32_t bw_hz = (bw_reg == 0x03) ? 62500 : (bw_reg == 0x04) ? 125000 : (bw_reg == 0x05) ? 250000 : 500000;
        uint32_t t_sym_us = ((uint32_t)1 << sf) * 1000000UL / bw_hz;
        uint32_t cad_symbols = (uint32_t)1 << cad_sym_code; /* 1, 2, 4, 8 or 16 */
        cad_timeout_ms = (int)(((cad_symbols + 1) * t_sym_us) / 1000) + 20;
        if (cad_timeout_ms < 30) {
            cad_timeout_ms = 30;
        }
    }
    timeout_cnt = 0;
    while (timeout_cnt < cad_timeout_ms) {
        buff[0] = 0x00;
        buff[1] = 0x00;
        buff[2] = 0x00;
        err = sx1261_reg_r(SX1261_GET_IRQ_STATUS, buff, 3);
        if (err != LGW_REG_SUCCESS) {
            printf("ERROR: %s: failed to get IRQ status\n", __FUNCTION__);
            result->status = 2;
            goto cad_done;
        }

        irq_status = ((uint16_t)buff[1] << 8) | (uint16_t)buff[2];

        if (irq_status & SX1261_IRQ_CAD_DONE) {
            result->detected = (irq_status & SX1261_IRQ_CAD_DETECTED) ? true : false;
            result->status = 0; /* success */

            /* Clear IRQ flags */
            buff[0] = (SX1261_IRQ_ALL >> 8) & 0xFF;
            buff[1] = (SX1261_IRQ_ALL >> 0) & 0xFF;
            sx1261_reg_w(SX1261_CLR_IRQ_STATUS, buff, 2);
            break;
        }

        wait_ms(1);
        timeout_cnt++;
    }

    if (timeout_cnt >= cad_timeout_ms) {
        /* oeHoe: report the state of the chip with the time-out (chip mode and
           command status from GetStatus, the flags from GetDeviceErrors), so a
           time-out can be traced; the reset below starts from a clean state. */
        uint8_t st[1] = { 0x00 };
        uint8_t de[3] = { 0x00, 0x00, 0x00 };
        sx1261_reg_r(SX1261_GET_STATUS, st, 1);
        sx1261_reg_r(SX1261_GET_DEVICE_ERRORS, de, 3);
        printf("WARNING: %s: CAD timeout after %dms on freq=%uHz SF%u (status 0x%02X, irq 0x%04X, device errors 0x%04X)\n",
               __FUNCTION__, timeout_cnt, freq_hz, sf, st[0], irq_status, ((uint16_t)de[1] << 8) | de[2]);
        result->status = 1; /* timeout */
    }

    /* NOTE: Old post-CAD RSSI read removed — it always returned -128/-127
     * because GetRssiInst requires active RX mode.  The pre-TX FSK-RX
     * measurement (Phase 2) now provides a reliable TX noise floor reading. */


    gettimeofday(&t1, NULL);
    ms_cad = (t1.tv_sec - t0.tv_sec) * 1000.0 + (t1.tv_usec - t0.tv_usec) / 1000.0;

cad_done:
    /* oeHoe: after a CAD the SX1261 needs a GPIO reset and a reinit
       (Phase 5, sx1261_cad_finish()). The caller does that after it has
       answered, so the answer to OpenHop does not wait for it. */
    sx1261_cad_reset_needed = true;

    ms_total = ms_abort + ms_fsk_rssi + ms_setup + ms_cad;

    /* ============ Detailed timing log ============ */
    printf("INFO: [CAD] freq=%uHz SF%u BW%u detected=%d tx_nf=%ddBm status=%d | "
           "abort=%.1fms fsk_rssi=%.1fms setup=%.1fms cad=%.1fms(%dpolls) TOTAL=%.1fms\n",
           freq_hz, sf, bw, result->detected, result->rssi_dbm, result->status,
           ms_abort, ms_fsk_rssi, ms_setup, ms_cad, timeout_cnt, ms_total);

    _meas_time_stop(4, tm, __FUNCTION__);
    return LGW_REG_SUCCESS;
}

/* ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~ */

bool sx1261_cad_reset_pending(void) {
    return sx1261_cad_reset_needed;
}

/**
 * @brief Phase 5 of a CAD: GPIO reset + full reinit (with FAST bulk PRAM load).
 *
 * After CAD, the SX1261 LoRa mode corrupts its internal state and PRAM.
 * A GPIO reset clears the hardware completely. The PRAM firmware patch is
 * then reloaded using an optimized bulk SPI write (~5ms vs ~430ms).
 * oeHoe: split off from sx1261_cad_scan(), so the CAD result can be
 * answered first. Takes about 22 ms on the SenseCAP M1. The caller holds
 * mx_concent, as for the scan. Does nothing when no CAD is pending.
 *
 * @return LGW_REG_SUCCESS, or LGW_REG_ERROR when the GPIO reset failed
 */
int sx1261_cad_finish(void) {
    int err;
    int status = LGW_REG_SUCCESS;
    struct timeval t0, t1;

    if (!sx1261_cad_reset_needed) {
        return LGW_REG_SUCCESS;
    }
    sx1261_cad_reset_needed = false; /* also on failure: retrying every call would not help */
    gettimeofday(&t0, NULL);

    /* Step 1: GPIO reset SX1261 via sysfs (path configured via lgw_set_gpio_paths()
     * from global_conf.json `gpio_paths.sx1261_reset`, defaults to SenseCAP M1
     * mapping GPIO517 = BCM5 + GPIO base offset 512). */
    {
        int fd;
        const struct lgw_gpio_paths_s *paths = lgw_get_gpio_paths();
        const char *gpio_path = paths->sx1261_reset;

        fd = open(gpio_path, O_WRONLY);
        if (fd < 0) {
            printf("ERROR: [CAD] cannot open %s for GPIO reset\n", gpio_path);
            status = LGW_REG_ERROR; /* oeHoe: SX1261 not reset */
        } else {
            /* oeHoe: check both writes instead of ignoring them.
               Both writes are always attempted, with the original timing, so
               a failed first write cannot leave the chip held in reset. */
            ssize_t w_low, w_high;
            w_low = write(fd, "0", 1);
            wait_ms(1); /* Reset pulse 1ms (min 100us per datasheet) */
            w_high = write(fd, "1", 1);
            close(fd);
            wait_ms(3); /* Post-reset settle: 3ms (datasheet typ 2ms) */
            if ((w_low != 1) || (w_high != 1)) {
                printf("ERROR: [CAD] SX1261 GPIO reset failed: write to %s did not succeed\n", gpio_path);
                status = LGW_REG_ERROR; /* oeHoe: SX1261 not reset */
            }
        }
    }

    /* Step 2: Full reinit — PRAM load (fast bulk) + calibrate + setup */
    err = sx1261_load_pram();
    if (err != LGW_REG_SUCCESS) {
        printf("WARNING: [CAD] post-reset PRAM load failed\n");
    }

    /* oeHoe: the image calibration for the band of channel E follows in
       sx1261_lora_rx_restart_light(), after the TX: not here, between CAD and TX. */
    sx1261_image_cal_needed = true;

    err = sx1261_setup();
    if (err != LGW_REG_SUCCESS) {
        printf("WARNING: [CAD] post-reset setup failed\n");
    }

    /* oeHoe: the reset also cleared the TCXO setting; a board whose SX1261 runs
       on a TCXO gets it back here, a board with a crystal stays as it is. */
    sx1261_tcxo_on();

    gettimeofday(&t1, NULL);
    printf("INFO: [CAD] SX1261 reset after CAD: %.1fms%s\n",
           (t1.tv_sec - t0.tv_sec) * 1000.0 + (t1.tv_usec - t0.tv_usec) / 1000.0,
           (status == LGW_REG_SUCCESS) ? "" : " (GPIO reset failed)");
    return status;
}

/* -------------------------------------------------------------------------- */
/* --- SX1261 LoRa RX (Channel E) FUNCTIONS --------------------------------- */
/* -------------------------------------------------------------------------- */

/* oeHoe: before sx1261_lora_rx_configure() */
void sx1261_lora_rx_set_agc_fix(bool step_fix, bool lock_fix) {
    sx1261_lora_rx_agc_step_fix = step_fix;
    sx1261_lora_rx_agc_lock_fix = lock_fix;
}

/* oeHoe: before sx1261_lora_rx_configure() */
void sx1261_lora_rx_set_follow(bool follow) {
    memset(&sx1261_follow, 0, sizeof sx1261_follow);
    sx1261_follow.on = follow;
}

/* oeHoe: whether a packet came in at the last look: then lora_pkt_fwd looks again before the next fetch */
bool sx1261_lora_rx_comes_in(void) {
    return sx1261_follow.comes_in;
}

/* oeHoe: a look at the packet that comes in, between two fetches; false when it ended: then a fetch reads it. The caller holds
   mx_concent. */
bool sx1261_lora_rx_look(void) {
    uint8_t buff[3] = {0x00, 0x00, 0x00};
    uint16_t irq_status;

    if (!sx1261_follow.on || !sx1261_lora_rx_on || sx1261_tx_inhibit_rx || sx1261_cad_reset_needed) return true;
    if (sx1261_reg_r(SX1261_GET_IRQ_STATUS, buff, 3) != LGW_REG_SUCCESS) return true;
    irq_status = (uint16_t)((buff[1] << 8) | buff[2]);
    if (irq_status & SX1261_LORA_RX_IRQ_MASK) return false;
    sx1261_follow_step(irq_status);
    return !sx1261_holds_packet;
}

/**
 * @brief Configure SX1261 for continuous LoRa RX reception (Channel E).
 *
 * Sets up the SX1261 radio for LoRa packet reception at the specified
 * frequency, bandwidth, spreading factor and coding rate. This configures
 * all necessary registers including workarounds from the datasheet.
 *
 * @param freq_hz  Center frequency in Hz
 * @param bw       Bandwidth (BW_62K5HZ=0x03, BW_125KHZ=0x04, etc)
 * @param sf       Spreading factor (7-12)
 * @param cr       Coding rate (1=4/5, 2=4/6, 3=4/7, 4=4/8)
 * @param boosted  RX gain: boosted or power saving (oeHoe)
 * @param preamble Preamble to look for, in symbols: at least that of the senders (oeHoe)
 * @return LGW_REG_SUCCESS on success, LGW_REG_ERROR on failure
 */
int sx1261_lora_rx_configure(uint32_t freq_hz, uint8_t bw, uint8_t sf, uint8_t cr, bool boosted, uint16_t preamble) {
    /* oeHoe: first the reset that an earlier CAD still needs */
    if (sx1261_cad_reset_needed) {
        sx1261_cad_finish();
    }
    int err;
    uint8_t buff[16];
    int32_t freq_reg;
    uint8_t bw_reg;
    uint8_t ldo;
    uint8_t iq_reg_val;

    printf("SX1261: Configuring LoRa RX - freq=%uHz BW=0x%02X SF%u CR%u\n", freq_hz, bw, sf, cr);

    /* Validate parameters */
    if (sf < 7 || sf > 12) {
        printf("ERROR: %s: invalid SF %u (must be 7-12)\n", __FUNCTION__, sf);
        return LGW_REG_ERROR;
    }
    if (cr < 1 || cr > 4) {
        printf("ERROR: %s: invalid CR %u (must be 1-4)\n", __FUNCTION__, cr);
        return LGW_REG_ERROR;
    }

    /* Map HAL BW defines to SX126x register values */
    switch (bw) {
        case BW_62K5HZ:  bw_reg = 0x03; break;
        case BW_125KHZ:  bw_reg = 0x04; break;
        case BW_250KHZ:  bw_reg = 0x05; break;
        case BW_500KHZ:  bw_reg = 0x06; break;
        default:
            printf("ERROR: %s: unsupported BW 0x%02X\n", __FUNCTION__, bw);
            return LGW_REG_ERROR;
    }

    /* Determine if Low Data Rate Optimize is needed */
    /* LDRO is needed when symbol time > 16.38ms */
    /* For BW=62.5kHz: SF>=10 needs LDRO; BW=125kHz: SF>=11; BW=250kHz: SF>=12 */
    ldo = 0;
    if (bw == BW_62K5HZ && sf >= 10) ldo = 1;
    else if (bw == BW_125KHZ && sf >= 11) ldo = 1;
    else if (bw == BW_250KHZ && sf >= 12) ldo = 1;

    /* Store config in static vars */
    sx1261_lora_rx_freq = freq_hz;
    sx1261_lora_rx_bw = bw;
    sx1261_lora_rx_sf = sf;
    sx1261_lora_rx_cr = cr;
    sx1261_lora_rx_boosted = boosted;
    sx1261_lora_rx_preamble = (preamble < 6) ? 6 : preamble;

    /* --- Step 1: Go to Standby --- */
    buff[0] = (uint8_t)SX1261_STDBY_RC;
    err = sx1261_reg_w(SX1261_SET_STANDBY, buff, 1);
    if (err != LGW_REG_SUCCESS) {
        printf("ERROR: %s: failed to set standby\n", __FUNCTION__);
        return LGW_REG_ERROR;
    }

    /* --- Step 2: Set Packet Type to LoRa --- */
    buff[0] = 0x01; /* PACKET_TYPE_LORA */
    err = sx1261_reg_w(SX1261_SET_PACKET_TYPE, buff, 1);
    if (err != LGW_REG_SUCCESS) {
        printf("ERROR: %s: failed to set packet type LoRa\n", __FUNCTION__);
        return LGW_REG_ERROR;
    }

    /* --- Step 3: Set RF Frequency --- */
    freq_reg = SX1261_FREQ_TO_REG(freq_hz);
    buff[0] = (uint8_t)(freq_reg >> 24);
    buff[1] = (uint8_t)(freq_reg >> 16);
    buff[2] = (uint8_t)(freq_reg >> 8);
    buff[3] = (uint8_t)(freq_reg >> 0);
    err = sx1261_reg_w(SX1261_SET_RF_FREQUENCY, buff, 4);
    if (err != LGW_REG_SUCCESS) {
        printf("ERROR: %s: failed to set RF frequency\n", __FUNCTION__);
        return LGW_REG_ERROR;
    }

    /* --- Step 4: Set Buffer Base Address (TX=0, RX=0) --- */
    buff[0] = 0x00; /* TX base address */
    buff[1] = 0x00; /* RX base address */
    err = sx1261_reg_w(SX1261_SET_BUFFER_BASE_ADDRESS, buff, 2);
    if (err != LGW_REG_SUCCESS) {
        printf("ERROR: %s: failed to set buffer base address\n", __FUNCTION__);
        return LGW_REG_ERROR;
    }

    /* --- Step 5: Set LoRa Modulation Parameters --- */
    /* SF, BW, CR, LowDataRateOptimize */
    buff[0] = sf;       /* Spreading Factor */
    buff[1] = bw_reg;   /* Bandwidth */
    buff[2] = cr;       /* CodingRate (1=CR4/5, 2=CR4/6, 3=CR4/7, 4=CR4/8) */
    buff[3] = ldo;      /* LowDataRateOptimize */
    err = sx1261_reg_w(SX1261_SET_MODULATION_PARAMS, buff, 4);
    if (err != LGW_REG_SUCCESS) {
        printf("ERROR: %s: failed to set LoRa modulation params\n", __FUNCTION__);
        return LGW_REG_ERROR;
    }

    /* --- Step 5b: BW < 500 kHz workaround (datasheet section 15.1) --- */
    /* MUST be written AFTER SetModulationParams as that command overwrites 0x0889 */
    if (bw_reg != 0x06) { /* not 500 kHz */
        buff[0] = (SX1261_REG_BW500_WORKAROUND >> 8) & 0xFF;
        buff[1] = (SX1261_REG_BW500_WORKAROUND >> 0) & 0xFF;
        buff[2] = 0x00; /* optimization value for BW < 500 kHz */
        err = sx1261_reg_w(SX1261_WRITE_REGISTER, buff, 3);
        if (err != LGW_REG_SUCCESS) {
            printf("ERROR: %s: failed to write BW workaround register\n", __FUNCTION__);
            return LGW_REG_ERROR;
        }
        printf("SX1261: BW<500kHz workaround applied (reg 0x0889 = 0x00)\n");
    }

    /* --- Step 6: Set LoRa Packet Parameters (oeHoe: the same at every start of the RX) --- */
    err = sx1261_write_rx_packet_params();
    if (err != LGW_REG_SUCCESS) {
        printf("ERROR: %s: failed to set LoRa packet params\n", __FUNCTION__);
        return LGW_REG_ERROR;
    }

    /* --- Step 7: Set LoRa Sync Word (private network: 0x1424) --- */
    /* Register 0x0740 = MSB, 0x0741 = LSB */
    buff[0] = (SX1261_REG_LORA_SYNC_WORD_MSB >> 8) & 0xFF;
    buff[1] = (SX1261_REG_LORA_SYNC_WORD_MSB >> 0) & 0xFF;
    buff[2] = 0x14; /* Sync word MSB (private network) */
    err = sx1261_reg_w(SX1261_WRITE_REGISTER, buff, 3);
    if (err != LGW_REG_SUCCESS) {
        printf("ERROR: %s: failed to write sync word MSB\n", __FUNCTION__);
        return LGW_REG_ERROR;
    }
    buff[0] = (SX1261_REG_LORA_SYNC_WORD_LSB >> 8) & 0xFF;
    buff[1] = (SX1261_REG_LORA_SYNC_WORD_LSB >> 0) & 0xFF;
    buff[2] = 0x24; /* Sync word LSB (private network) */
    err = sx1261_reg_w(SX1261_WRITE_REGISTER, buff, 3);
    if (err != LGW_REG_SUCCESS) {
        printf("ERROR: %s: failed to write sync word LSB\n", __FUNCTION__);
        return LGW_REG_ERROR;
    }
    printf("SX1261: LoRa sync word set to 0x1424 (private network)\n");

    /* --- Step 8: IQ polarity fix (datasheet section 15.4) --- */
    /* Read register 0x0736, set bit 2 for standard IQ (non-inverted) */
    buff[0] = (SX1261_REG_IQ_POLARITY >> 8) & 0xFF;
    buff[1] = (SX1261_REG_IQ_POLARITY >> 0) & 0xFF;
    buff[2] = 0x00; /* dummy byte for read */
    buff[3] = 0x00; /* read value placeholder */
    err = sx1261_reg_r(SX1261_READ_REGISTER, buff, 4);
    if (err != LGW_REG_SUCCESS) {
        printf("ERROR: %s: failed to read IQ polarity register\n", __FUNCTION__);
        return LGW_REG_ERROR;
    }
    iq_reg_val = buff[3];
    /* For standard IQ (non-inverted): set bit 2 */
    iq_reg_val |= 0x04;
    buff[0] = (SX1261_REG_IQ_POLARITY >> 8) & 0xFF;
    buff[1] = (SX1261_REG_IQ_POLARITY >> 0) & 0xFF;
    buff[2] = iq_reg_val;
    err = sx1261_reg_w(SX1261_WRITE_REGISTER, buff, 3);
    if (err != LGW_REG_SUCCESS) {
        printf("ERROR: %s: failed to write IQ polarity register\n", __FUNCTION__);
        return LGW_REG_ERROR;
    }
    printf("SX1261: IQ polarity fix applied (reg 0x0736 = 0x%02X)\n", iq_reg_val);

    /* --- Step 9: Set LNA RX gain (boosted or power-saving) --- */
    /* oeHoe: register 0x08AC, 0x96 boosted, 0x94 power saving */
    err = sx1261_write_rx_gain();
    if (err != LGW_REG_SUCCESS) {
        printf("ERROR: %s: failed to set LNA RX gain\n", __FUNCTION__);
        return LGW_REG_ERROR;
    }
    printf("SX1261: LNA RX gain set to %s (reg 0x08AC = 0x%02X)\n", boosted ? "BOOSTED" : "POWER-SAVING",
           boosted ? SX1261_RX_GAIN_BOOSTED : SX1261_RX_GAIN_POWER_SAVING);

    /* --- Step 10: Set DIO IRQ Parameters for LoRa RX (oeHoe: with the header error) --- */
    err = sx1261_write_rx_irq_mask();
    if (err != LGW_REG_SUCCESS) {
        printf("ERROR: %s: failed to set DIO IRQ params\n", __FUNCTION__);
        return LGW_REG_ERROR;
    }

    /* Mark LoRa RX as enabled (but not yet started) */
    sx1261_lora_rx_enabled = true;

    sx1261_lora_rx_on = false; /* oeHoe: a new start, without a packet of before it */
    sx1261_holds_packet = false;

    printf("SX1261: LoRa RX configured - freq=%uHz BW=0x%02X SF%u CR%u LDRO=%u preamble=%u\n",
           freq_hz, bw, sf, cr, ldo, sx1261_lora_rx_preamble);

    return LGW_REG_SUCCESS;
}

/* ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~ */

/**
 * @brief Enter continuous LoRa RX mode on SX1261.
 *
 * Clears any pending IRQ flags and starts continuous RX reception.
 * Must be called after sx1261_lora_rx_configure().
 *
 * @return LGW_REG_SUCCESS on success, LGW_REG_ERROR on failure
 */
int sx1261_lora_rx_start(void) {
    /* oeHoe: first the reset that an earlier CAD still needs */
    if (sx1261_cad_reset_needed) {
        sx1261_cad_finish();
    }
    int err;
    uint8_t buff[16];

    if (!sx1261_lora_rx_enabled) {
        printf("WARNING: %s: LoRa RX not configured, cannot start\n", __FUNCTION__);
        return LGW_REG_ERROR;
    }

    /* Go to standby RC first (required for calibration) */
    buff[0] = (uint8_t)SX1261_STDBY_RC;
    err = sx1261_reg_w(SX1261_SET_STANDBY, buff, 1);
    if (err != LGW_REG_SUCCESS) {
        printf("ERROR: %s: failed to set standby\n", __FUNCTION__);
        return LGW_REG_ERROR;
    }
    wait_ms(1);

    /* Re-enable TCXO via DIO3 (1.7V, 5ms timeout), oeHoe: only on boards with a
       TCXO (sx1261_conf.tcxo); see sx1261_tcxo above */
    sx1261_tcxo_on();

    /* Full block calibration in STBY_RC */
    buff[0] = 0x7F;
    sx1261_reg_w(SX1261_CALIBRATE, buff, 1);
    /* Full calibrate (was 10ms, datasheet max 3.5ms); oeHoe: plus the start of a TCXO, or the
       image calibration below may come while the chip is still busy */
    wait_ms(sx1261_tcxo ? 10 : 4);

    /* Image calibration for the band of channel E (oeHoe: was always 863-870 MHz, also on
       a board for 915 MHz). The error flags are cleared first, so that the check sees only this
       calibration (the full calibration above may have left a flag). */
    {
        bool in_band = sx1261_image_cal_bytes(sx1261_lora_rx_freq, buff);
        const char *band = in_band ? "" : " (outside the bands of the datasheet: calculated)";
        sx1261_clear_device_errors();
        err = sx1261_reg_w(SX1261_CALIBRATE_IMAGE, buff, 2);
        sx1261_wait_image_cal(); /* was 2 ms */
        sx1261_image_cal_needed = (err != LGW_REG_SUCCESS); /* if not, the next light restart tries again */
        if (err != LGW_REG_SUCCESS) {
            printf("ERROR: SX1261 image calibration 0x%02X 0x%02X for %u Hz%s: SPI write failed\n",
                   buff[0], buff[1], sx1261_lora_rx_freq, band);
        } else if (sx1261_image_cal_failed()) {
            printf("ERROR: SX1261 image calibration 0x%02X 0x%02X for %u Hz%s: device error\n",
                   buff[0], buff[1], sx1261_lora_rx_freq, band);
        } else {
            printf("SX1261: image calibration 0x%02X 0x%02X for %u Hz%s\n", buff[0], buff[1], sx1261_lora_rx_freq, band);
        }
    }

    /* Switch to STBY_XOSC */
    buff[0] = (uint8_t)SX1261_STDBY_XOSC;
    sx1261_reg_w(SX1261_SET_STANDBY, buff, 1);
    wait_ms(1);

    /* DC-DC regulator */
    buff[0] = 0x01;
    sx1261_reg_w(SX1261_SET_REGULATORMODE, buff, 1);

    /* oeHoe: no "sensitivity adjust" 0x08AC = 0xCB here any more.
       That is Semtech's value for LBT and spectral scan (sx1261_setup still
       writes it); for the LoRa RX the gain is set below from lora_rx.boosted. */

    /* Reconfigure modulation params (they may have been changed by LBT/CAD) */
    {
        int32_t freq_reg;
        uint8_t bw_reg, ldo;

        /* Set Packet Type to LoRa */
        buff[0] = 0x01; /* PACKET_TYPE_LORA */
        err = sx1261_reg_w(SX1261_SET_PACKET_TYPE, buff, 1);
        if (err != LGW_REG_SUCCESS) {
            printf("ERROR: %s: failed to set packet type\n", __FUNCTION__);
            return LGW_REG_ERROR;
        }

        /* Set RF Frequency */
        freq_reg = SX1261_FREQ_TO_REG(sx1261_lora_rx_freq);
        buff[0] = (uint8_t)(freq_reg >> 24);
        buff[1] = (uint8_t)(freq_reg >> 16);
        buff[2] = (uint8_t)(freq_reg >> 8);
        buff[3] = (uint8_t)(freq_reg >> 0);
        err = sx1261_reg_w(SX1261_SET_RF_FREQUENCY, buff, 4);
        if (err != LGW_REG_SUCCESS) {
            printf("ERROR: %s: failed to set frequency\n", __FUNCTION__);
            return LGW_REG_ERROR;
        }

        /* Map BW */
        switch (sx1261_lora_rx_bw) {
            case BW_62K5HZ:  bw_reg = 0x03; break;
            case BW_125KHZ:  bw_reg = 0x04; break;
            case BW_250KHZ:  bw_reg = 0x05; break;
            case BW_500KHZ:  bw_reg = 0x06; break;
            default: bw_reg = 0x03; break;
        }

        /* Determine LDRO */
        ldo = 0;
        if (sx1261_lora_rx_bw == BW_62K5HZ && sx1261_lora_rx_sf >= 10) ldo = 1;
        else if (sx1261_lora_rx_bw == BW_125KHZ && sx1261_lora_rx_sf >= 11) ldo = 1;
        else if (sx1261_lora_rx_bw == BW_250KHZ && sx1261_lora_rx_sf >= 12) ldo = 1;

        /* Set Modulation Params */
        buff[0] = sx1261_lora_rx_sf;
        buff[1] = bw_reg;
        buff[2] = sx1261_lora_rx_cr;
        buff[3] = ldo;
        err = sx1261_reg_w(SX1261_SET_MODULATION_PARAMS, buff, 4);
        if (err != LGW_REG_SUCCESS) {
            printf("ERROR: %s: failed to set modulation params\n", __FUNCTION__);
            return LGW_REG_ERROR;
        }

        /* BW < 500 kHz workaround - MUST be after SetModulationParams */
        if (bw_reg != 0x06) {
            buff[0] = (SX1261_REG_BW500_WORKAROUND >> 8) & 0xFF;
            buff[1] = (SX1261_REG_BW500_WORKAROUND >> 0) & 0xFF;
            buff[2] = 0x00;
            err = sx1261_reg_w(SX1261_WRITE_REGISTER, buff, 3);
            if (err != LGW_REG_SUCCESS) {
                printf("ERROR: %s: failed to write BW workaround\n", __FUNCTION__);
                return LGW_REG_ERROR;
            }
        }

        /* Set Packet Params (oeHoe: the same at every start of the RX) */
        err = sx1261_write_rx_packet_params();
        if (err != LGW_REG_SUCCESS) {
            printf("ERROR: %s: failed to set packet params\n", __FUNCTION__);
            return LGW_REG_ERROR;
        }

        /* Sync word */
        buff[0] = (SX1261_REG_LORA_SYNC_WORD_MSB >> 8) & 0xFF;
        buff[1] = (SX1261_REG_LORA_SYNC_WORD_MSB >> 0) & 0xFF;
        buff[2] = 0x14;
        sx1261_reg_w(SX1261_WRITE_REGISTER, buff, 3);
        buff[0] = (SX1261_REG_LORA_SYNC_WORD_LSB >> 8) & 0xFF;
        buff[1] = (SX1261_REG_LORA_SYNC_WORD_LSB >> 0) & 0xFF;
        buff[2] = 0x24;
        sx1261_reg_w(SX1261_WRITE_REGISTER, buff, 3);

        /* IQ polarity fix */
        buff[0] = (SX1261_REG_IQ_POLARITY >> 8) & 0xFF;
        buff[1] = (SX1261_REG_IQ_POLARITY >> 0) & 0xFF;
        buff[2] = 0x00;
        buff[3] = 0x00;
        sx1261_reg_r(SX1261_READ_REGISTER, buff, 4);
        buff[0] = (SX1261_REG_IQ_POLARITY >> 8) & 0xFF;
        buff[1] = (SX1261_REG_IQ_POLARITY >> 0) & 0xFF;
        buff[2] = buff[3] | 0x04; /* set bit 2 for standard IQ */
        sx1261_reg_w(SX1261_WRITE_REGISTER, buff, 3);

        /* LNA RX gain (boosted or power-saving, from initial configure; oeHoe). Without it the RX does not start:
           the check in sx1261_lora_rx_fetch() then starts it again, as for the IRQ mask below. */
        err = sx1261_write_rx_gain();
        if (err != LGW_REG_SUCCESS) {
            printf("ERROR: %s: failed to set the RX gain\n", __FUNCTION__);
            return LGW_REG_ERROR;
        }

        /* Set IRQ mask (oeHoe: with the header error; without a mask the chip flags nothing, not even
           RxDone, so stop here: the check in sx1261_lora_rx_fetch() then finds the chip out of RX and
           starts it again) */
        err = sx1261_write_rx_irq_mask();
        if (err != LGW_REG_SUCCESS) {
            printf("ERROR: %s: failed to set DIO IRQ params\n", __FUNCTION__);
            return LGW_REG_ERROR;
        }

        /* Set RX buffer base address */
        buff[0] = 0x00;
        buff[1] = 0x00;
        sx1261_reg_w(SX1261_SET_BUFFER_BASE_ADDRESS, buff, 2);
    }

    /* Clear all pending IRQ flags */
    buff[0] = (SX1261_IRQ_ALL >> 8) & 0xFF;
    buff[1] = (SX1261_IRQ_ALL >> 0) & 0xFF;
    err = sx1261_reg_w(SX1261_CLR_IRQ_STATUS, buff, 2);
    if (err != LGW_REG_SUCCESS) {
        printf("ERROR: %s: failed to clear IRQ status\n", __FUNCTION__);
        return LGW_REG_ERROR;
    }

    /* Enter continuous RX mode (timeout = 0xFFFFFF) */
    err = sx1261_lora_rx_receive();
    if (err != LGW_REG_SUCCESS) {
        printf("ERROR: %s: failed to enter RX mode\n", __FUNCTION__);
        return LGW_REG_ERROR;
    }

    printf("SX1261: LoRa RX started - continuous mode on %uHz\n", sx1261_lora_rx_freq);

    return LGW_REG_SUCCESS;
}

/* ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~ */

/**
 * @brief Stop LoRa RX and go to standby.
 *
 * Does NOT clear the sx1261_lora_rx_enabled flag - the config is preserved
 * so LoRa RX can be restarted after LBT/CAD/spectral scan operations.
 *
 * oeHoe: a packet that ended since the last fetch is read here and given by the next one. A CAD, LBT and a
 * restart of the RX clear the flags of the chip or reset it, so up to 0.17.5 they lost such a packet (after a
 * transmission alone the next fetch still found it; on channel G not, see sx1250_lora_rx_tx_begin()). Only
 * after the standby: then nothing comes in any more. When that fails, the next stop tries again.
 *
 * @return LGW_REG_SUCCESS on success, LGW_REG_ERROR on failure
 */
int sx1261_lora_rx_stop(void) {
    int err;
    uint8_t buff[4];

    /* Go to standby */
    buff[0] = (uint8_t)SX1261_STDBY_RC;
    err = sx1261_reg_w(SX1261_SET_STANDBY, buff, 1);
    if (err != LGW_REG_SUCCESS) {
        printf("ERROR: %s: failed to set standby\n", __FUNCTION__);
        return LGW_REG_ERROR;
    }

    if (sx1261_lora_rx_on && !sx1261_holds_packet) {
        memset(buff, 0, sizeof buff);
        if (sx1261_reg_r(SX1261_GET_IRQ_STATUS, buff, 3) == LGW_REG_SUCCESS && (buff[2] & SX1261_IRQ_RX_DONE)
                && sx1261_read_rx_packet(&sx1261_held_packet, (uint16_t)((buff[1] << 8) | buff[2])) == 1) {
            sx1261_holds_packet = true;
            sx1261_held_packets++;
        }
    }
    sx1261_lora_rx_on = false;
    sx1261_follow_break();
    sx1261_spectrum.ready = sx1261_spectrum.measuring = false;

    DEBUG_MSG("SX1261: LoRa RX stopped (standby)\n");

    return LGW_REG_SUCCESS;
}

/* ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~ */

/**
 * @brief Check for and read received LoRa packets from SX1261.
 *
 * Polls the SX1261 IRQ status. If RxDone is asserted, reads the packet
 * from the radio buffer and fills in the lgw_pkt_rx_s structure.
 *
 * @param pkt_data  Pointer to array of packet structures to fill
 * @param max_pkt   Maximum number of packets to read
 * @return Number of packets found (0 or 1), or -1 on error
 */
int sx1261_lora_rx_fetch(struct lgw_pkt_rx_s *pkt_data, uint8_t max_pkt) {
    int err;
    uint8_t buff[3];
    uint16_t irq_status;
    static uint32_t fetch_count = 0;
    static uint32_t last_nonzero_irq = 0;
    static uint8_t not_rx_checks = 0;  /* oeHoe: checks in a row that found the chip out of RX */
    static uint32_t rx_stalls = 0;     /* oeHoe: how often the LoRa RX had stopped and was restarted */
    int chip_mode = -1;                /* oeHoe: read every 100th call (about once a second); -1: not read */
    uint16_t comes_in = 0;             /* oeHoe: the flags of a packet that comes in; only with follow */

    if (pkt_data == NULL || max_pkt == 0) {
        return 0;
    }
    if (sx1261_holds_packet) { /* oeHoe: kept by sx1261_lora_rx_stop() */
        pkt_data[0] = sx1261_held_packet;
        sx1261_holds_packet = false;
        return 1;
    }

    fetch_count++;

    /* Read IRQ status */
    buff[0] = 0x00;
    buff[1] = 0x00;
    buff[2] = 0x00;
    err = sx1261_reg_r(SX1261_GET_IRQ_STATUS, buff, 3);
    if (err != LGW_REG_SUCCESS) {
        if (fetch_count % 100 == 0) printf("SX1261-DBG: fetch #%u SPI read error\n", fetch_count);
        return -1;
    }
    irq_status = ((uint16_t)buff[1] << 8) | (uint16_t)buff[2];
    if (sx1261_follow.on) { /* oeHoe: below only what a reception that ended flags */
        comes_in = irq_status & SX1261_FOLLOW_MASK;
        irq_status &= (uint16_t)~SX1261_FOLLOW_MASK;
    }

    /* Debug: log every 100th call + any non-zero IRQ */
    if (fetch_count % 100 == 0) {
        /* Also read chip mode */
        uint8_t stat_buf[2] = {0, 0};
        if (sx1261_reg_r(SX1261_GET_STATUS, stat_buf, 1) == LGW_REG_SUCCESS) {
            chip_mode = (stat_buf[0] >> 4) & 0x07;
        }
        printf("SX1261-DBG: fetch #%u irq=0x%04X mode=%d last_nonzero=#%u\n",
               fetch_count, irq_status, chip_mode, last_nonzero_irq);
        if (fetch_count % 1000 == 0) {
            /* oeHoe: about every 10 s the error flags of the chip (bit 6: the PLL lost its lock,
               bit 5: the crystal did not start), the RSSI of this moment and the RX gain register,
               so that the log of a silence shows whether the receiver hears anything at all. And the
               two registers of its gain control (see sx1261_write_rx_gain()). */
            uint8_t e[3] = {0, 0, 0};
            uint8_t r[2] = {0, 0};
            uint8_t g[4] = {0x08, 0xAC, 0x00, 0x00};
            uint8_t a[4] = {(uint8_t)(SX1261_REG_AGC_CFG >> 8), (uint8_t)SX1261_REG_AGC_CFG, 0x00, 0x00};
            uint8_t l[4] = {(uint8_t)(SX1261_REG_AGC_LOCK >> 8), (uint8_t)SX1261_REG_AGC_LOCK, 0x00, 0x00};
            int e_err = sx1261_reg_r(SX1261_GET_DEVICE_ERRORS, e, 3);
            int r_err = sx1261_reg_r(SX1261_GET_RSSI_INST, r, 2);
            int g_err = sx1261_reg_r(SX1261_READ_REGISTER, g, 4);
            int a_err = sx1261_reg_r(SX1261_READ_REGISTER, a, 4);
            int l_err = sx1261_reg_r(SX1261_READ_REGISTER, l, 4);
            char follow[96] = "";
            if (sx1261_follow.on) {
                snprintf(follow, sizeof follow, " jumps=%u stronger=%u holds=%u lonely=%u", sx1261_follow.jumps,
                         sx1261_follow.stronger, sx1261_follow.holds, sx1261_follow.lonely);
            }
            printf("SX1261-DIAG: fetch #%u mode=%d errors=0x%04X%s rssi_inst=%.1f dBm%s rx_gain=0x%02X%s "
                   "agc_cfg=0x%02X%s agc_lock=0x%02X%s header_errors=%u held=%u%s\n",
                   fetch_count, chip_mode,
                   (unsigned)((e[1] << 8) | e[2]), (e_err == LGW_REG_SUCCESS) ? "" : " (read failed)",
                   -r[1] / 2.0, (r_err == LGW_REG_SUCCESS) ? "" : " (read failed)",
                   g[3], (g_err == LGW_REG_SUCCESS) ? "" : " (read failed)",
                   a[3], (a_err == LGW_REG_SUCCESS) ? "" : " (read failed)",
                   l[3], (l_err == LGW_REG_SUCCESS) ? "" : " (read failed)", sx1261_header_errors, sx1261_held_packets,
                   follow);
        }
    }
    if (irq_status != 0) {
        last_nonzero_irq = fetch_count;
        /* oeHoe: the bits of the SX126x (datasheet table 13-29); "sync" was read from bit 1 (RxDone),
           and the header error was not shown at all */
        printf("SX1261-DBG: fetch #%u IRQ=0x%04X (preamble=%d sync=%d hdr=%d hdr_err=%d rxdone=%d crc=%d)\n",
               fetch_count, irq_status,
               (irq_status >> 2) & 1, (irq_status >> 3) & 1,
               (irq_status >> 4) & 1, (irq_status >> 5) & 1,
               (irq_status >> 1) & 1, (irq_status >> 6) & 1);
    }

    /* oeHoe: a header error (bit 5) comes without RxDone. The flags were only cleared together with a
       packet, so a header error stayed set until the next one. Clear the flags and start the RX again;
       the packet with the broken header is lost anyway. (Header errors came with most silences of the
       side radio, but as a sign of them: its noise had gone up about 20 dB, see radio_1 in hal_config.)
       The line says what actually happened: during a TX or CAD the RX is left to that code, which
       starts it again afterwards; a failed step is an ERROR line (first time, then every 100th). */
    if ((irq_status & SX1261_IRQ_HEADER_ERR) && !(irq_status & SX1261_IRQ_RX_DONE)) {
        static uint32_t recovery_errors = 0;
        bool cleared;
        const char *rx;
        bool failed;
        sx1261_header_errors++;
        sx1261_follow_judge(true, false, 0, 0);
        buff[0] = (SX1261_IRQ_ALL >> 8) & 0xFF;
        buff[1] = (SX1261_IRQ_ALL >> 0) & 0xFF;
        cleared = (sx1261_reg_w(SX1261_CLR_IRQ_STATUS, buff, 2) == LGW_REG_SUCCESS);
        failed = !cleared;
        if (!sx1261_lora_rx_enabled) {
            rx = "the LoRa RX is off";
        } else if (sx1261_tx_inhibit_rx || sx1261_cad_reset_needed) {
            rx = "RX starts again after the TX or CAD";
        } else if (sx1261_lora_rx_restart(true) == LGW_REG_SUCCESS) {
            rx = "RX started again";
        } else {
            rx = "starting the RX again failed";
            failed = true;
        }
        if (failed) {
            recovery_errors++;
            if ((recovery_errors == 1) || (recovery_errors % 100 == 0)) {
                printf("ERROR: SX1261 LoRa RX: header error (%u %s since the start); %s and %s (recovery failed %u %s)\n",
                       sx1261_header_errors, (sx1261_header_errors == 1) ? "time" : "times",
                       cleared ? "flags cleared" : "clearing the flags failed", rx,
                       recovery_errors, (recovery_errors == 1) ? "time" : "times");
            }
        } else if ((sx1261_header_errors == 1) || (sx1261_header_errors % 100 == 0)) {
            printf("WARNING: SX1261 LoRa RX: header error (%u %s since the start); flags cleared and %s\n",
                   sx1261_header_errors, (sx1261_header_errors == 1) ? "time" : "times", rx);
        }
        return 0;
    }

    /* Check if RxDone is asserted */
    if (!(irq_status & SX1261_IRQ_RX_DONE)) {
        /* oeHoe: other flags without RxDone stayed set until the next packet, and the debug line
           above came at every call. With the mask of the LoRa RX that can only be a CRC error, which
           the datasheet gives together with RxDone. Clear exactly the flags that were read, so that an
           RxDone that comes in the meantime stays; but not during a TX or CAD, which use the chip
           themselves and start the RX again afterwards. A line the first time and then every 100th
           (second opinion on 0.17.5). */
        if (irq_status != 0 && sx1261_lora_rx_enabled && !sx1261_tx_inhibit_rx && !sx1261_cad_reset_needed) {
            static uint32_t other_irqs = 0;
            bool cleared;
            other_irqs++;
            buff[0] = (irq_status >> 8) & 0xFF;
            buff[1] = (irq_status >> 0) & 0xFF;
            cleared = (sx1261_reg_w(SX1261_CLR_IRQ_STATUS, buff, 2) == LGW_REG_SUCCESS);
            if ((other_irqs == 1) || (other_irqs % 100 == 0)) {
                printf("%s: SX1261 LoRa RX: IRQ 0x%04X without RxDone or a header error (%u %s since the start); %s\n",
                       cleared ? "WARNING" : "ERROR", irq_status, other_irqs, (other_irqs == 1) ? "time" : "times",
                       cleared ? "flags cleared" : "clearing the flags failed");
            }
        }
        /* oeHoe: the LoRa RX runs continuously, so outside a TX and a CAD the chip is in
           RX (mode 5). Twice in a row in standby (2, 3) or FS (4) means it stopped
           receiving: say so in the log (an ERROR line, which oeHoe logs as a warning)
           and start it again, instead of staying deaf until the next CAD or TX. */
        if (chip_mode >= 0) {
            if (sx1261_lora_rx_enabled && !sx1261_tx_inhibit_rx && !sx1261_cad_reset_needed
                    && chip_mode >= 2 && chip_mode <= 4) {
                if (++not_rx_checks >= 2) {
                    bool restarted;
                    not_rx_checks = 0;
                    rx_stalls++;
                    restarted = (sx1261_lora_rx_restart(true) == LGW_REG_SUCCESS);
                    /* oeHoe: the line says whether the restart worked; if not, the next check tries again */
                    printf("ERROR: SX1261 LoRa RX had stopped (chip mode %d, IRQ 0x%04X; %u %s since the start); %s\n",
                           chip_mode, irq_status, rx_stalls, rx_stalls == 1 ? "time" : "times",
                           restarted ? "restarted" : "restart failed");
                }
            } else {
                not_rx_checks = 0;
            }
        }
        if (sx1261_follow.on && irq_status == 0 && sx1261_lora_rx_on && !sx1261_tx_inhibit_rx && !sx1261_cad_reset_needed) {
            sx1261_follow_step(comes_in);
        }
        return 0; /* No packet received */
    }

    return sx1261_read_rx_packet(pkt_data, irq_status);
}

/* oeHoe: the packet in the buffer of the chip, whose flags read irq_status (with RxDone), was the second half of
   sx1261_lora_rx_fetch(); then its flags are cleared. The chip keeps the packet until the next one comes in, also in
   standby. Returns 1, or 0 without a packet. */
static int sx1261_read_rx_packet(struct lgw_pkt_rx_s *pkt_data, uint16_t irq_status) {
    int err;
    uint8_t buff[260]; /* max payload 255 + header bytes */
    uint8_t payload_len;
    uint8_t rx_start_buf_ptr;
    int8_t snr_pkt;
    uint8_t rssi_pkt;
    uint32_t timestamp;

    /* Get current timestamp from SX1302 counter */
    err = lgw_get_instcnt(&timestamp);
    if (err != LGW_HAL_SUCCESS) {
        timestamp = 0; /* fallback if timestamp unavailable */
    }

    /* Get RX buffer status: payload length and buffer pointer */
    buff[0] = 0x00; /* status */
    buff[1] = 0x00; /* payloadLengthRx */
    buff[2] = 0x00; /* rxStartBufferPointer */
    err = sx1261_reg_r(SX1261_GET_RX_BUFFER_STATUS, buff, 3);
    if (err != LGW_REG_SUCCESS) {
        printf("ERROR: %s: failed to get RX buffer status\n", __FUNCTION__);
        goto cleanup;
    }
    payload_len = buff[1];
    rx_start_buf_ptr = buff[2];

    if (payload_len == 0 || payload_len > 255) {
        printf("WARNING: %s: invalid payload length %u, discarding\n", __FUNCTION__, payload_len);
        err = LGW_REG_ERROR; /* oeHoe: no packet; before, the caller got one with the contents of an earlier one */
        goto cleanup;
    }

    /* Read payload from buffer */
    /* ReadBuffer command: offset byte + status byte + payload */
    buff[0] = rx_start_buf_ptr; /* offset */
    buff[1] = 0x00;             /* status (NOP) */
    memset(&buff[2], 0, payload_len);
    err = sx1261_reg_r(SX1261_READ_BUFFER, buff, 2 + payload_len);
    if (err != LGW_REG_SUCCESS) {
        printf("ERROR: %s: failed to read RX buffer\n", __FUNCTION__);
        goto cleanup;
    }

    /* Get packet status: RSSI and SNR */
    {
        uint8_t pkt_status[4] = {0};
        /* GetPacketStatus returns: status, rssiPkt, snrPkt, signalRssiPkt */
        err = sx1261_reg_r(SX1261_GET_PACKET_STATUS, pkt_status, 4);
        if (err != LGW_REG_SUCCESS) {
            printf("ERROR: %s: failed to get packet status\n", __FUNCTION__);
            goto cleanup;
        }
        rssi_pkt = pkt_status[1];    /* RssiPkt: -rssi/2 dBm */
        snr_pkt = (int8_t)pkt_status[2]; /* SnrPkt: snr/4 dB (signed) */
    }

    /* Fill in the packet structure */
    memset(&pkt_data[0], 0, sizeof(struct lgw_pkt_rx_s));
    pkt_data[0].freq_hz = sx1261_lora_rx_freq;
    pkt_data[0].if_chain = 9;       /* Special marker for Channel E (SX1261 LoRa RX) */
    pkt_data[0].rf_chain = 1;       /* SX1261 is on radio_1 path */
    pkt_data[0].modulation = MOD_LORA;
    pkt_data[0].bandwidth = sx1261_lora_rx_bw;
    pkt_data[0].datarate = sx1261_lora_rx_sf;
    pkt_data[0].coderate = sx1261_header_cr(); /* oeHoe: that of the sender; was that of the settings */
    pkt_data[0].rssic = -(int16_t)rssi_pkt / 2;
    pkt_data[0].rssis = pkt_data[0].rssic; /* same for SX1261 */
    pkt_data[0].snr = (float)snr_pkt / 4.0;
    pkt_data[0].snr_min = pkt_data[0].snr;
    pkt_data[0].snr_max = pkt_data[0].snr;
    pkt_data[0].count_us = timestamp;
    pkt_data[0].size = payload_len;
    pkt_data[0].crc = 0; /* CRC value not directly available from SX1261 */

    /* Determine CRC status from IRQ flags */
    if (irq_status & SX1261_IRQ_CRC_ERR) {
        pkt_data[0].status = STAT_CRC_BAD;
    } else {
        pkt_data[0].status = STAT_CRC_OK;
    }

    /* Copy payload data (skip offset and status bytes) */
    memcpy(pkt_data[0].payload, &buff[2], payload_len);
    {
        /* oeHoe: for sx1261_lora_rx_restart_if_idle() */
        sx1261_last_packet_at = sx1261_seconds();
        sx1261_follow_judge(false, pkt_data[0].status == STAT_CRC_OK, pkt_data[0].coderate, payload_len);
    }

    printf("SX1261: LoRa RX packet received - %u bytes, RSSI=%.1f dBm, SNR=%.1f dB, CRC=%s\n",
           payload_len, (double)pkt_data[0].rssic, (double)pkt_data[0].snr,
           (pkt_data[0].status == STAT_CRC_OK) ? "OK" : "BAD");

cleanup:
    sx1261_follow_forget(); /* oeHoe: its flags go too, and the next packet is another one */

    /* Clear all IRQ flags */
    buff[0] = (SX1261_IRQ_ALL >> 8) & 0xFF;
    buff[1] = (SX1261_IRQ_ALL >> 0) & 0xFF;
    sx1261_reg_w(SX1261_CLR_IRQ_STATUS, buff, 2);

    /* Return 1 if we got a valid packet, 0 otherwise */
    if (err != LGW_REG_SUCCESS) {
        return 0;
    }
    return 1;
}

/* ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~ */

/**
 * @brief Check if LoRa RX is currently enabled/configured.
 *
 * @return true if LoRa RX has been configured and is active
 */
bool sx1261_lora_rx_active(void) {
    return sx1261_lora_rx_enabled;
}


/* ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~ */

/**
 * @brief Read instantaneous RSSI from SX1261.
 *
 * The SX1261 must be in RX mode (GFSK or LoRa) for this to return a valid value.
 * Uses the GetRssiInst command (0x15) which returns the current RSSI in -dBm/2 format.
 *
 * @param rssi_dbm  pointer to store the RSSI value in dBm (negative integer)
 * @return LGW_REG_SUCCESS on success, LGW_REG_ERROR on failure
 */
int sx1261_get_rssi_inst(int16_t *rssi_dbm) {
    int err;
    uint8_t buff[2];

    if (rssi_dbm == NULL) {
        printf("ERROR: %s: NULL pointer\n", __FUNCTION__);
        return LGW_REG_ERROR;
    }

    /* GetRssiInst command: opcode 0x15, returns 1 status byte + 1 RSSI byte */
    buff[0] = 0x00; /* dummy byte for status */
    buff[1] = 0x00; /* RSSI value holder */
    err = sx1261_reg_r(SX1261_GET_RSSI_INST, buff, 2);
    if (err != LGW_REG_SUCCESS) {
        printf("ERROR: %s: failed to read RSSI\n", __FUNCTION__);
        return LGW_REG_ERROR;
    }

    /* RSSI in dBm = -RssiInst/2 */
    *rssi_dbm = -(int16_t)buff[1] / 2;

    return LGW_REG_SUCCESS;
}

/* oeHoe: the same reading in tenths of a dB. RssiInst counts in 0.5 dB steps;
   the integer division above drops the half, this keeps it (-RssiInst * 5). */
int sx1261_get_rssi_inst_x10(int16_t *rssi_x10) {
    int err;
    uint8_t buff[2];

    if (rssi_x10 == NULL) {
        printf("ERROR: %s: NULL pointer\n", __FUNCTION__);
        return LGW_REG_ERROR;
    }
    buff[0] = 0x00;
    buff[1] = 0x00;
    err = sx1261_reg_r(SX1261_GET_RSSI_INST, buff, 2);
    if (err != LGW_REG_SUCCESS) {
        printf("ERROR: %s: failed to read RSSI\n", __FUNCTION__);
        return LGW_REG_ERROR;
    }
    *rssi_x10 = (int16_t)(-(int16_t)buff[1] * 5);
    return LGW_REG_SUCCESS;
}


/* ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~ */

/**
 * @brief Set the TX inhibit flag to prevent LoRa RX restart during TX.
 *
 * When set to true, sx1261_lora_rx_restart_light() and
 * sx1261_spectral_scan_abort() will NOT restart LoRa RX.
 * This keeps the SX1261 in STDBY so the FEM stays neutral
 * and allows the SX1302 PA to activate for TX.
 *
 * @param inhibit  true to inhibit, false to allow
 */
int sx1261_lora_rx_restart_if_idle(bool force) {
    /* oeHoe: the LoRa RX of the SX1261 reports only RxDone, header and CRC errors (SX1261_LORA_RX_IRQ_MASK),
       so it cannot tell that a packet is coming in. Right after a packet it is almost surely free:
       restart then, or when the caller has waited long enough (force). A pending CAD reset or a TX
       window is left to the code that owns it. */
    double now;

    if (!sx1261_lora_rx_enabled || sx1261_tx_inhibit_rx || sx1261_cad_reset_needed) {
        return 0;
    }
    now = sx1261_seconds();
    if (!force && (sx1261_last_packet_at == 0 || now - sx1261_last_packet_at > 0.1)) {
        return 0;
    }
    return (sx1261_lora_rx_restart_light() == LGW_REG_SUCCESS) ? 1 : -1;
}

/* -------------------------------------------------------------------------- */
/* --- oeHoe: THE LEVEL OF A BAND --------------------------------------------- */

/* An SX1261 without a channel to receive can measure the level of a band (sx1261_conf.spectrum): steps next to each other, over
   and over. A step is a LoRa RX of 62.5 kHz with the RX gain of channel E, and without any IRQ, so that no packet is reported. lora_pkt_fwd
   takes one step between two fetches: sx1261_spectrum_begin(), some ms without mx_concent in which the level settles, and
   sx1261_spectrum_end(). Every sweep of the band is one line on stdout, which oeHoe reads. */

static int sx1261_spectrum_setup(void) {
    uint8_t buff[8];
    int err;

    buff[0] = (uint8_t)SX1261_STDBY_RC;
    err = sx1261_reg_w(SX1261_SET_STANDBY, buff, 1);
    if (err != LGW_REG_SUCCESS) return err;
    if (sx1261_image_cal_needed) { /* after the reset of a CAD, for the band of this measurement */
        (void)sx1261_image_cal_bytes(sx1261_spectrum.freq_hz + sx1261_spectrum.steps / 2 * sx1261_spectrum.step_hz, buff);
        sx1261_tcxo_calibrate();
        sx1261_clear_device_errors();
        err = sx1261_reg_w(SX1261_CALIBRATE_IMAGE, buff, 2);
        if (err != LGW_REG_SUCCESS) return err;
        sx1261_wait_image_cal();
        sx1261_image_cal_needed = false;
    }
    buff[0] = (uint8_t)SX1261_STDBY_XOSC;
    err = sx1261_reg_w(SX1261_SET_STANDBY, buff, 1);
    if (err != LGW_REG_SUCCESS) return err;
    if (sx1261_tcxo) wait_ms(6); /* its start, see sx1261_lora_rx_restart() */
    buff[0] = 0x01; /* PACKET_TYPE_LORA */
    err = sx1261_reg_w(SX1261_SET_PACKET_TYPE, buff, 1);
    if (err != LGW_REG_SUCCESS) return err;
    buff[0] = 7;    /* SF7: the level does not depend on it */
    buff[1] = 0x03; /* 62.5 kHz */
    buff[2] = 1;    /* CR 4/5 */
    buff[3] = 0;    /* no LowDataRateOptimize */
    err = sx1261_reg_w(SX1261_SET_MODULATION_PARAMS, buff, 4);
    if (err != LGW_REG_SUCCESS) return err;
    buff[0] = (SX1261_REG_BW500_WORKAROUND >> 8) & 0xFF;
    buff[1] = (SX1261_REG_BW500_WORKAROUND >> 0) & 0xFF;
    buff[2] = 0x00; /* BW < 500 kHz */
    err = sx1261_reg_w(SX1261_WRITE_REGISTER, buff, 3);
    if (err == LGW_REG_SUCCESS) err = sx1261_write_rx_packet_params();
    if (err == LGW_REG_SUCCESS) err = sx1261_write_rx_gain();
    if (err != LGW_REG_SUCCESS) return err;
    memset(buff, 0, sizeof buff); /* no IRQ at all */
    err = sx1261_reg_w(SX1261_SET_DIO_IRQ_PARAMS, buff, 8);
    if (err != LGW_REG_SUCCESS) return err;
    buff[0] = (SX1261_IRQ_ALL >> 8) & 0xFF;
    buff[1] = (SX1261_IRQ_ALL >> 0) & 0xFF;
    return sx1261_reg_w(SX1261_CLR_IRQ_STATUS, buff, 2);
}

/* Steps of step_hz from freq_hz, the middle of the first one, in one band of the image calibration. Before the first step the chip
   has the calibration of lgw_start(). */
int sx1261_spectrum_configure(uint32_t freq_hz, uint32_t step_hz, uint16_t steps, bool boosted) {
    memset(&sx1261_spectrum, 0, sizeof sx1261_spectrum);
    if (freq_hz == 0 || step_hz == 0 || steps == 0 || steps > SX1261_SPECTRUM_STEPS_MAX) {
        printf("ERROR: %s: %u steps of %u Hz from %u Hz (at most %d steps)\n", __FUNCTION__, steps, step_hz, freq_hz,
               SX1261_SPECTRUM_STEPS_MAX);
        return LGW_REG_ERROR;
    }
    sx1261_lora_rx_boosted = boosted;
    sx1261_spectrum.freq_hz = freq_hz;
    sx1261_spectrum.step_hz = step_hz;
    sx1261_spectrum.steps = steps;
    sx1261_spectrum.on = true;
    printf("SX1261: measures the level of a band: %u steps of %u Hz from %u Hz\n", steps, step_hz, freq_hz);
    return LGW_REG_SUCCESS;
}

bool sx1261_spectrum_active(void) {
    return sx1261_spectrum.on;
}

/* The chip receives on the next step of the band; true: sx1261_spectrum_end() reads its level some ms later. Not during a TX. The
   caller holds mx_concent, for both. */
bool sx1261_spectrum_begin(void) {
    static uint32_t errors = 0;
    uint32_t freq_hz = sx1261_spectrum.freq_hz + sx1261_spectrum.step * sx1261_spectrum.step_hz;
    int32_t freq_reg = SX1261_FREQ_TO_REG(freq_hz);
    uint8_t buff[4];
    int err;

    if (!sx1261_spectrum.on || sx1261_tx_inhibit_rx || sx1261_seconds() < sx1261_spectrum.pause_until) return false;
    if (sx1261_cad_reset_needed) sx1261_cad_finish();
    if (sx1261_spectrum.step == 0) sx1261_spectrum.began = sx1261_seconds();
    err = sx1261_spectrum.ready ? LGW_REG_SUCCESS : sx1261_spectrum_setup();
    buff[0] = (uint8_t)SX1261_STDBY_XOSC;
    if (err == LGW_REG_SUCCESS) err = sx1261_reg_w(SX1261_SET_STANDBY, buff, 1);
    buff[0] = (uint8_t)(freq_reg >> 24);
    buff[1] = (uint8_t)(freq_reg >> 16);
    buff[2] = (uint8_t)(freq_reg >> 8);
    buff[3] = (uint8_t)(freq_reg >> 0);
    if (err == LGW_REG_SUCCESS) err = sx1261_reg_w(SX1261_SET_RF_FREQUENCY, buff, 4);
    buff[0] = buff[1] = buff[2] = 0xFF; /* continuous */
    if (err == LGW_REG_SUCCESS) err = sx1261_reg_w(SX1261_SET_RX, buff, 3);
    sx1261_spectrum.ready = sx1261_spectrum.measuring = err == LGW_REG_SUCCESS;
    if (err != LGW_REG_SUCCESS) {
        sx1261_spectrum.pause_until = sx1261_seconds() + SX1261_SPECTRUM_PAUSE_S;
        errors++;
        if (errors == 1 || errors % 100 == 0) {
            printf("ERROR: SX1261: the level of the band could not be measured (SPI error; %u %s since the start)\n", errors,
                   errors == 1 ? "time" : "times");
        }
    }
    return sx1261_spectrum.measuring;
}

void sx1261_spectrum_end(void) {
    static char hex[2 * SX1261_SPECTRUM_SAMPLES * SX1261_SPECTRUM_STEPS_MAX + 1];
    uint8_t buff[2];
    int i, at = SX1261_SPECTRUM_SAMPLES * sx1261_spectrum.step;

    if (!sx1261_spectrum.measuring) return; /* a TX or a CAD took the chip meanwhile: this step comes again */
    sx1261_spectrum.measuring = false;
    for (i = 0; i < SX1261_SPECTRUM_SAMPLES; i++) {
        buff[0] = buff[1] = 0x00;
        sx1261_spectrum.level[at + i] = sx1261_reg_r(SX1261_GET_RSSI_INST, buff, 2) == LGW_REG_SUCCESS ? buff[1] : 0xFF;
    }
    if (++sx1261_spectrum.step < sx1261_spectrum.steps) return;
    sx1261_spectrum.step = 0;
    for (i = 0; i < SX1261_SPECTRUM_SAMPLES * sx1261_spectrum.steps; i++) {
        snprintf(&hex[2 * i], 3, "%02X", sx1261_spectrum.level[i]);
    }
    printf("SX1261-SPECTRUM: from=%u step=%u steps=%u samples=%d ms=%.0f data=%s\n", sx1261_spectrum.freq_hz,
           sx1261_spectrum.step_hz, sx1261_spectrum.steps, SX1261_SPECTRUM_SAMPLES,
           (sx1261_seconds() - sx1261_spectrum.began) * 1000.0, hex);
}

/* ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~ */

void sx1261_set_tx_inhibit_rx(bool inhibit) {
    sx1261_tx_inhibit_rx = inhibit;
    /* oeHoe: when TX inhibit is released and a deferred RX restart is
       pending, restart LoRa RX immediately to minimize RX downtime. */
    if (!inhibit && sx1261_deferred_rx_restart && sx1261_lora_rx_enabled) {
        sx1261_deferred_rx_restart = false;
        printf("SX1261: Deferred LoRa RX restart after TX inhibit cleared\n");
        sx1261_lora_rx_restart_light();
    } else if (!inhibit) {
        sx1261_deferred_rx_restart = false;
    }
}

/**
 * @brief Get the current TX inhibit flag state.
 * @return true if LoRa RX restart is currently inhibited
 */
bool sx1261_get_tx_inhibit_rx(void) {
    return sx1261_tx_inhibit_rx;
}

/* --- EOF ------------------------------------------------------------------ */
