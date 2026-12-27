/*
 / _____)             _              | |
( (____  _____ ____ _| |_ _____  ____| |__
 \____ \| ___ |    (_   _) ___ |/ ___)  _ \
 _____) ) ____| | | || |_| ____( (___| | | |
(______/|_____)_|_|_| \__)_____)\____)_| |_|
  (C)2019 Semtech

Description:
    Host specific functions to address the LoRa concentrator registers through
    a SPI interface.
    Single-byte read/write and burst read/write.
    Could be used with multiple SPI ports in parallel (explicit file descriptor)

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

#ifndef _LORAGW_SPI_H
#define _LORAGW_SPI_H

/* -------------------------------------------------------------------------- */
/* --- DEPENDANCIES --------------------------------------------------------- */

#include <stdint.h>        /* C99 types*/

#include "config.h"    /* library configuration options (dynamically generated) */

/* -------------------------------------------------------------------------- */
/* --- PUBLIC CONSTANTS ----------------------------------------------------- */

#define LGW_SPI_SUCCESS     0
#define LGW_SPI_ERROR       -1

#define SPI_SPEED       4000000

/* -------------------------------------------------------------------------- */
/* --- PUBLIC FUNCTIONS PROTOTYPES ------------------------------------------ */

/**
@brief LoRa concentrator SPI setup (configure I/O and peripherals)
@param com_path path to the SPI device to be used to connect to the SX1302
@param spi_target_ptr pointer on a generic pointer to SPI target (implementation dependant)
@return status of register operation (LGW_SPI_SUCCESS/LGW_SPI_ERROR)
*/

int lgw_spi_open(const char * com_path, void **com_target_ptr);

/**
@brief LoRa concentrator SPI close
@param spi_target generic pointer to SPI target (implementation dependant)
@return status of register operation (LGW_SPI_SUCCESS/LGW_SPI_ERROR)
*/

int lgw_spi_close(void *com_target);

/**
@brief LoRa concentrator SPI single-byte write
@param spi_target generic pointer to SPI target (implementation dependant)
@param address 7-bit register address
@param data data byte to write
@return status of register operation (LGW_SPI_SUCCESS/LGW_SPI_ERROR)
*/
int lgw_spi_w(void *com_target, uint8_t spi_mux_target, uint16_t address, uint8_t data);

/**
@brief LoRa concentrator SPI single-byte read
@param spi_target generic pointer to SPI target (implementation dependant)
@param address 7-bit register address
@param data data byte to write
@return status of register operation (LGW_SPI_SUCCESS/LGW_SPI_ERROR)
*/
int lgw_spi_r(void *com_target, uint8_t spi_mux_target, uint16_t address, uint8_t *data);

/**
@brief LoRa concentrator SPI single-byte read-modify-write
@param spi_target generic pointer to SPI target (implementation dependant)
@param address 7-bit register address
@param offs start offset of the bits to be modified
@param leng number of bits to be modified
@param data value to be written in the selected bits
@return status of register operation (LGW_SPI_SUCCESS/LGW_SPI_ERROR)
*/
int lgw_spi_rmw(void *com_target, uint8_t spi_mux_target, uint16_t address, uint8_t offs, uint8_t leng, uint8_t data);

/**
@brief LoRa concentrator SPI burst (multiple-byte) write
@param spi_target generic pointer to SPI target (implementation dependant)
@param address 7-bit register address
@param data pointer to byte array that will be sent to the LoRa concentrator
@param size size of the transfer, in byte(s)
@return status of register operation (LGW_SPI_SUCCESS/LGW_SPI_ERROR)
*/
int lgw_spi_wb(void *com_target, uint8_t spi_mux_target, uint16_t address, const uint8_t *data, uint16_t size);

/**
@brief LoRa concentrator SPI burst (multiple-byte) read
@param spi_target generic pointer to SPI target (implementation dependant)
@param address 7-bit register address
@param data pointer to byte array that will be written from the LoRa concentrator
@param size size of the transfer, in byte(s)
@return status of register operation (LGW_SPI_SUCCESS/LGW_SPI_ERROR)
*/
int lgw_spi_rb(void *com_target, uint8_t spi_mux_target, uint16_t address, uint8_t *data, uint16_t size);

/**
 *
 **/
uint16_t lgw_spi_chunk_size(void);

/* Speed override for CAPTURE_RAM bulk reads (0 = use default SPI_SPEED) */
extern uint32_t lgw_spi_speed_override;

/* oeHoe: how a read is cut into the transfers of one SPI message.
   The SPI driver of a Raspberry Pi (spi-bcm2835) reads a transfer with the CPU
   ("polling") when it is short enough for its parameter polling_limit_us, while
   the SPI layer of Linux prepares every transfer of 96 bytes or more for DMA. On
   a Pi 4 with more than 1 GB of memory the DMA of the SPI block cannot reach all
   of it, so the kernel prepares a second buffer, and after the transfer it copies
   that one over the first. When the CPU did the reading, that copy holds the
   bytes of an earlier read: they come back without any error.
   At the default limit of 30 us no transfer is both. At the 250 us that oeHoe set
   up to 0.17.5 every transfer of 96 to 109 bytes at 4 MHz was: packets of 92 to
   105 bytes on channel G and of 93 to 106 bytes on channel E (a good CRC and the
   bytes of an older packet), and the receive buffer of the SX1302 when it held
   that many bytes.
   So a read that some limit could still let the CPU do goes in pieces too short
   for DMA. The chip select stays low in between: for the chip it is one read. */
#define LGW_SPI_DMA_MIN         96      /* spi-bcm2835 prepares transfers from here on for DMA */
#define LGW_SPI_READ_PIECE      64      /* the FIFO of its SPI block */
#define LGW_SPI_READ_DMA        1024    /* from here on one transfer: always DMA with a limit up to 576 us at 16 MHz */
#define LGW_SPI_READ_TRANSFERS  (LGW_SPI_READ_DMA / LGW_SPI_READ_PIECE)
#if (LGW_SPI_READ_DMA % LGW_SPI_READ_PIECE) != 0 || LGW_SPI_READ_PIECE >= LGW_SPI_DMA_MIN
#error "LGW_SPI_READ_TRANSFERS needs LGW_SPI_READ_DMA to be a multiple of LGW_SPI_READ_PIECE, and that piece shorter than LGW_SPI_DMA_MIN"
#endif

struct spi_ioc_transfer;

/**
@brief Fill in the transfers of a read
@param k room for LGW_SPI_READ_TRANSFERS transfers, set to 0 by the caller
@param tx bytes to send meanwhile, or NULL
@param rx where the bytes read go
@param size number of bytes
@return the number of transfers used
*/
int lgw_spi_read_transfers(struct spi_ioc_transfer *k, const uint8_t *tx, uint8_t *rx, uint32_t size);

/* oeHoe: the SPI clock of the concentrator and the side radio, from
   SX130x_conf.spi_speed_hz (default SPI_SPEED). Set it before lgw_start();
   a value outside 100 kHz to 16 MHz is ignored. */
void lgw_spi_set_speed(uint32_t hz);
uint32_t lgw_spi_get_speed(void);
#endif

/* --- EOF ------------------------------------------------------------------ */
