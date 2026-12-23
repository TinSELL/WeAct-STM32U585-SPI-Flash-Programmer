/*
 * Ported from anikinmd/zephyr-serprog (Copyright (c) 2026 Mikhail Anikin, Apache-2.0)
 * Enhanced for STM32U585 USBX CDC-ACM streaming & full flashrom serprog v1 compatibility.
 */
#ifndef SERPROG_H
#define SERPROG_H

#include <stdint.h>
#include <stddef.h>

/* Serial Flasher Protocol Specification - version 1 */
#define S_ACK               0x06U
#define S_NAK               0x15U

#define S_CMD_NOP           0x00U /* No operation */
#define S_CMD_Q_IFACE       0x01U /* Query interface version */
#define S_CMD_Q_CMDMAP      0x02U /* Query supported commands bitmap */
#define S_CMD_Q_PGMNAME     0x03U /* Query programmer name */
#define S_CMD_Q_SERBUF      0x04U /* Query Serial Buffer Size */
#define S_CMD_Q_BUSTYPE     0x05U /* Query supported bustypes */
#define S_CMD_Q_CHIPSIZE    0x06U /* Query supported chipsize */
#define S_CMD_Q_OPBUF       0x07U /* Query operation buffer size */
#define S_CMD_Q_WRNMAXLEN   0x08U /* Query Write-N maximum length */
#define S_CMD_R_BYTE        0x09U /* Read a single byte */
#define S_CMD_R_NBYTES      0x0AU /* Read n bytes */
#define S_CMD_O_INIT        0x0BU /* Initialize operation buffer */
#define S_CMD_O_WRITEB      0x0CU /* Write opbuf: Write byte with address */
#define S_CMD_O_WRITEN      0x0DU /* Write to opbuf: Write-N */
#define S_CMD_O_DELAY       0x0EU /* Write opbuf: udelay */
#define S_CMD_O_EXEC        0x0FU /* Execute operation buffer */
#define S_CMD_SYNCNOP       0x10U /* Special no-operation that returns NAK+ACK */
#define S_CMD_Q_RDNMAXLEN   0x11U /* Query read-n maximum length */
#define S_CMD_S_BUSTYPE     0x12U /* Set used bustype(s) */
#define S_CMD_O_SPIOP       0x13U /* Perform SPI operation */
#define S_CMD_S_SPI_FREQ    0x14U /* Set SPI clock frequency */
#define S_CMD_S_PIN_STATE   0x15U /* Enable/disable output drivers */

#define SERPROG_MAX_SPI_LEN 65536UL

/* Provided by USB CDC layer in main.c */
int cdc_send_buf(const uint8_t *buf, uint32_t len);

void serprog_init(void);
void serprog_feed_bytes(const uint8_t *data, uint32_t len);
void serprog_poll_timeout(void);
uint8_t *serprog_get_tx_buf(void);
uint8_t *serprog_get_rsp_buf(void);

#endif /* SERPROG_H */
