/*
 * Ported from anikinmd/zephyr-serprog (Apache-2.0) to STM32U585 hardware SPI1
 */
#ifndef SPI_DRV_H
#define SPI_DRV_H

#include <stdint.h>
#include <stddef.h>

int spi_init(void);
int spiop_transfer(const uint8_t *tx_buf, uint32_t slen, uint8_t *rx_buf, uint32_t rlen);
int spiop_set_freq(uint32_t req_hz, uint32_t *actual_hz);
void spiop_set_pin_state(uint8_t enable);
uint32_t spiop_get_freq(void);

#endif /* SPI_DRV_H */
