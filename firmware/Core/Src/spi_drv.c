/*
 * Ported from anikinmd/zephyr-serprog (Apache-2.0) to WeAct STM32U585CIU6 SPI1
 *
 * Pinout (3.3V CMOS, directly matches Zetta NB25WD40 1.65V-3.6V SPI NOR Flash):
 *   PA4 -> FLASH CS#   (Pin 1) [Software GPIO Push-Pull, active LOW]
 *   PA5 -> FLASH SCLK  (Pin 6) [SPI1_SCK  AF5]
 *   PA6 -> FLASH SO    (Pin 2) [SPI1_MISO AF5, internal Pull-Up]
 *   PA7 -> FLASH SI    (Pin 5) [SPI1_MOSI AF5]
 *   PA2 -> FLASH WP#   (Pin 3) [Optional helper: driven HIGH 3.3V when enabled]
 *   PA3 -> FLASH HOLD# (Pin 7) [Optional helper: driven HIGH 3.3V when enabled]
 */
#include "spi_drv.h"
#include "main.h"
#include "board.h"

#define SPI_CS_PORT       GPIOA
#define SPI_CS_PIN        GPIO_PIN_4
#define SPI_SCK_PIN       GPIO_PIN_5
#define SPI_MISO_PIN      GPIO_PIN_6
#define SPI_MOSI_PIN      GPIO_PIN_7
#define SPI_WP_PIN        GPIO_PIN_2
#define SPI_HOLD_PIN      GPIO_PIN_3

#define SPI_DEFAULT_HZ    10000000UL
#define SPI_TIMEOUT_MS    1000UL

static uint32_t g_spi_mbr = 3U; /* Default: 160MHz / 16 = 10MHz */
static uint32_t g_spi_actual_hz = SPI_DEFAULT_HZ;
static uint8_t  g_pins_enabled = 0U;

static void spi1_apply_cfg(void)
{
    /* Disable SPE before touching CFG1/CFG2 */
    if ((SPI1->CR1 & SPI_CR1_SPE) != 0U)
    {
        SPI1->CR1 |= SPI_CR1_CSUSP;
        uint32_t guard = 10000U;
        while (((SPI1->SR & SPI_SR_SUSP) == 0U) && (guard-- > 0U))
        {
            __NOP();
        }
        SPI1->IFCR = 0xFFFFFFFFUL;
        SPI1->CR1 &= ~SPI_CR1_SPE;
    }

    /* Ensure internal SS is high (prevents Master Mode Fault) */
    SPI1->CR1 = SPI_CR1_SSI;
    SPI1->CR2 = 0U; /* TSIZE = 0: endless streaming transaction framed by software CS# */

    /* 8-bit data frame (DSIZE = 7), 1-byte FIFO threshold (FTHLV = 0), Master Baud Rate = g_spi_mbr */
    SPI1->CFG1 = ((g_spi_mbr & 0x7UL) << SPI_CFG1_MBR_Pos) |
                 (7UL << SPI_CFG1_DSIZE_Pos) |
                 (0UL << SPI_CFG1_FTHLV_Pos);

    /* Master, Mode 0 (CPOL=0, CPHA=0), MSB first, Full-Duplex, Software SS, keep AF IO control */
    SPI1->CFG2 = SPI_CFG2_MASTER | SPI_CFG2_SSM | SPI_CFG2_AFCNTR;
    SPI1->IFCR = 0xFFFFFFFFUL;
}

void spiop_set_pin_state(uint8_t enable)
{
    GPIO_InitTypeDef gpio = {0};
    __HAL_RCC_GPIOA_CLK_ENABLE();

    if (enable)
    {
        /* Preload CS#, WP#, HOLD# HIGH before switching to output */
        HAL_GPIO_WritePin(SPI_CS_PORT, SPI_CS_PIN | SPI_WP_PIN | SPI_HOLD_PIN, GPIO_PIN_SET);

        /* CS# on PA4 */
        gpio.Pin = SPI_CS_PIN;
        gpio.Mode = GPIO_MODE_OUTPUT_PP;
        gpio.Pull = GPIO_PULLUP;
        gpio.Speed = GPIO_SPEED_FREQ_VERY_HIGH;
        HAL_GPIO_Init(SPI_CS_PORT, &gpio);

        /* Optional WP# (PA2) and HOLD# (PA3) pulled HIGH safely */
        gpio.Pin = SPI_WP_PIN | SPI_HOLD_PIN;
        gpio.Mode = GPIO_MODE_OUTPUT_PP;
        gpio.Pull = GPIO_PULLUP;
        gpio.Speed = GPIO_SPEED_FREQ_LOW;
        HAL_GPIO_Init(SPI_CS_PORT, &gpio);

        /* SCK (PA5) and MOSI (PA7) AF5 Push-Pull */
        gpio.Pin = SPI_SCK_PIN | SPI_MOSI_PIN;
        gpio.Mode = GPIO_MODE_AF_PP;
        gpio.Pull = GPIO_PULLDOWN;
        gpio.Speed = GPIO_SPEED_FREQ_VERY_HIGH;
        gpio.Alternate = GPIO_AF5_SPI1;
        HAL_GPIO_Init(SPI_CS_PORT, &gpio);

        /* MISO (PA6) AF5 with internal Pull-Up (reads 0xFF if floating) */
        gpio.Pin = SPI_MISO_PIN;
        gpio.Mode = GPIO_MODE_AF_PP;
        gpio.Pull = GPIO_PULLUP;
        gpio.Speed = GPIO_SPEED_FREQ_VERY_HIGH;
        gpio.Alternate = GPIO_AF5_SPI1;
        HAL_GPIO_Init(SPI_CS_PORT, &gpio);

        g_pins_enabled = 1U;
    }
    else
    {
        /* Tri-state all SPI & helper lines so target board can run standalone */
        gpio.Pin = SPI_CS_PIN | SPI_SCK_PIN | SPI_MISO_PIN | SPI_MOSI_PIN | SPI_WP_PIN | SPI_HOLD_PIN;
        gpio.Mode = GPIO_MODE_INPUT;
        gpio.Pull = GPIO_NOPULL;
        HAL_GPIO_Init(SPI_CS_PORT, &gpio);

        g_pins_enabled = 0U;
    }
}

int spiop_set_freq(uint32_t req_hz, uint32_t *actual_hz)
{
    if (req_hz == 0U)
    {
        return -1;
    }

    uint32_t src_hz = HAL_RCC_GetPCLK2Freq();
    if (src_hz == 0U)
    {
        src_hz = 160000000UL;
    }

    uint32_t chosen_mbr = 7U;
    for (uint32_t mbr = 0U; mbr <= 7U; mbr++)
    {
        uint32_t baud = src_hz >> (mbr + 1U);
        if (baud <= req_hz)
        {
            chosen_mbr = mbr;
            break;
        }
    }

    g_spi_mbr = chosen_mbr;
    g_spi_actual_hz = src_hz >> (chosen_mbr + 1U);
    spi1_apply_cfg();

    if (actual_hz != NULL)
    {
        *actual_hz = g_spi_actual_hz;
    }
    return 0;
}

uint32_t spiop_get_freq(void)
{
    return g_spi_actual_hz;
}

int spi_init(void)
{
    /* Select PCLK2 (160 MHz) as SPI1 kernel clock */
    RCC->CCIPR1 &= ~RCC_CCIPR1_SPI1SEL_Msk;
    __HAL_RCC_SPI1_CLK_ENABLE();

    spiop_set_pin_state(1U);
    return spiop_set_freq(SPI_DEFAULT_HZ, NULL);
}

int spiop_transfer(const uint8_t *tx_buf, uint32_t slen, uint8_t *rx_buf, uint32_t rlen)
{
    const uint32_t total = slen + rlen;
    if (total == 0U)
    {
        return 0;
    }

    if (!g_pins_enabled)
    {
        spiop_set_pin_state(1U);
    }

    board_led_set(1U);

    /* Ensure clean FIFO state before asserting CS# */
    spi1_apply_cfg();
    SPI1->CR1 = SPI_CR1_SSI | SPI_CR1_SPE;
    SPI1->CR1 = SPI_CR1_SSI | SPI_CR1_SPE | SPI_CR1_CSTART;

    /* Assert CS# LOW */
    SPI_CS_PORT->BRR = SPI_CS_PIN;
    __NOP(); __NOP(); __NOP(); __NOP();

    volatile uint8_t *const txdr8 = (volatile uint8_t *)&SPI1->TXDR;
    volatile const uint8_t *const rxdr8 = (volatile const uint8_t *)&SPI1->RXDR;

    uint32_t tx_idx = 0U;
    uint32_t rx_idx = 0U;
    uint32_t t0 = HAL_GetTick();

    /* Keep up to 8 bytes in flight in the 16-byte hardware FIFO for zero-gap SCK streaming */
    while (rx_idx < total)
    {
        while ((tx_idx < total) && ((tx_idx - rx_idx) < 8U) && ((SPI1->SR & SPI_SR_TXP) != 0U))
        {
            *txdr8 = (tx_idx < slen) ? tx_buf[tx_idx] : 0x00U;
            tx_idx++;
        }

        if ((SPI1->SR & SPI_SR_RXP) != 0U)
        {
            uint8_t b = *rxdr8;
            if (rx_idx >= slen)
            {
                rx_buf[rx_idx - slen] = b;
            }
            rx_idx++;
        }
        else if ((HAL_GetTick() - t0) > SPI_TIMEOUT_MS)
        {
            SPI_CS_PORT->BSRR = SPI_CS_PIN;
            spi1_apply_cfg();
            board_led_set(0U);
            return -1;
        }
    }

    /* Wait for final bit shift completion before releasing CS# */
    while ((SPI1->SR & SPI_SR_TXC) == 0U)
    {
        if ((HAL_GetTick() - t0) > SPI_TIMEOUT_MS)
        {
            break;
        }
    }

    __NOP(); __NOP(); __NOP(); __NOP();
    SPI_CS_PORT->BSRR = SPI_CS_PIN;

    /* Suspend and disable SPE cleanly */
    SPI1->CR1 |= SPI_CR1_CSUSP;
    uint32_t guard = 2000U;
    while (((SPI1->SR & SPI_SR_SUSP) == 0U) && (guard-- > 0U))
    {
        __NOP();
    }
    SPI1->IFCR = 0xFFFFFFFFUL;
    SPI1->CR1 = SPI_CR1_SSI;

    board_led_set(0U);
    return 0;
}
