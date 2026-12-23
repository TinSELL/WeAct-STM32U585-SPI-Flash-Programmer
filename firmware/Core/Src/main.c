/*
 * WeAct STM32U585CIU6 USB-to-SPI Flash Programmer Firmware
 * Protocol: flashrom serprog v1 over USB CDC-ACM (ported from anikinmd/zephyr-serprog)
 * Protocol port: Copyright 2026 Mikhail Anikin (Apache-2.0).
 * Adapted clock and board initialization: Copyright (c) 2024 STMicroelectronics.
 * All rights reserved. See NOTICE.md for component terms.
 *
 * Default SPI1 Wiring (3.3V, directly compatible with NB25WD40 1.65V-3.6V):
 *   PA4 -> FLASH CS#   (Pin 1)
 *   PA5 -> FLASH SCLK  (Pin 6)
 *   PA6 -> FLASH SO    (Pin 2, MISO)
 *   PA7 -> FLASH SI    (Pin 5, MOSI)
 *   PA2 -> FLASH WP#   (Pin 3, optional helper driven HIGH 3.3V)
 *   PA3 -> FLASH HOLD# (Pin 7, optional helper driven HIGH 3.3V)
 *   GND -> FLASH VSS   (Pin 4)
 *   3V3 -> FLASH VCC   (Pin 8)
 */
#include "main.h"
#include "icache.h"
#include "memorymap.h"
#include "app_usbx_device.h"
#include "gpio.h"
#include "board.h"
#include "usb_otg.h"
#include "spi_drv.h"
#include "serprog.h"
#include <string.h>

extern UX_SLAVE_CLASS_CDC_ACM *cdc_acm;

void SystemClock_Config(void);

/* 16 KB lock-free single-producer/single-consumer ring buffer for USB CDC RX */
#define RX_RING_SIZE        16384UL
#define RX_RING_MASK        (RX_RING_SIZE - 1UL)
#define SEND_TIMEOUT_MS     3000UL

static uint8_t  g_rx_ring[RX_RING_SIZE];
static uint32_t g_rx_head = 0U;
static uint32_t g_rx_tail = 0U;
static uint8_t  g_usb_rx_pkt[64];
static uint8_t  g_feed_chunk[2048];

/* Dual-path support: Native USB CDC serprog + SWD high-speed SPI mailbox (via PWLink Lite) */
typedef struct
{
    volatile uint32_t magic;      /* 0x55355350 ("U5SP") */
    volatile uint32_t cmd;        /* 0=idle, 1=spiop, 2=set_freq, 3=pin_state, 4=serprog_loop */
    volatile int32_t  status;
    volatile uint32_t slen;
    volatile uint32_t rlen;
    volatile uint32_t actual_hz;
    uint8_t          *tx_ptr;
    uint8_t          *rx_ptr;
    uint8_t          *rsp_ptr;
    volatile uint32_t rsp_len;
} swd_spi_mailbox_t;

__attribute__((used)) swd_spi_mailbox_t g_swd_mb;
static uint8_t g_capture_mode = 0U;
static uint8_t g_cap_buf[256];

static inline uint32_t rx_ring_count(void)
{
    return (g_rx_head - g_rx_tail) & RX_RING_MASK;
}

static inline uint32_t rx_ring_free(void)
{
    return (RX_RING_SIZE - 1UL) - rx_ring_count();
}

static void rx_ring_push(const uint8_t *src, uint32_t len)
{
    for (uint32_t i = 0U; i < len; i++)
    {
        g_rx_ring[g_rx_head] = src[i];
        g_rx_head = (g_rx_head + 1UL) & RX_RING_MASK;
    }
}

static uint32_t rx_ring_pop(uint8_t *dst, uint32_t max_len)
{
    uint32_t avail = rx_ring_count();
    if (avail == 0U)
    {
        return 0U;
    }
    uint32_t n = (avail < max_len) ? avail : max_len;
    for (uint32_t i = 0U; i < n; i++)
    {
        dst[i] = g_rx_ring[g_rx_tail];
        g_rx_tail = (g_rx_tail + 1UL) & RX_RING_MASK;
    }
    return n;
}

static void usb_pump_rx(void)
{
    _ux_system_tasks_run();

    if (cdc_acm == UX_NULL)
    {
        return;
    }

    /* Up to 4 iterations so exact 64-byte packets complete READ_WAIT -> READ_START -> NEXT immediately */
    for (uint32_t step = 0U; step < 4U; step++)
    {
        if (rx_ring_free() < sizeof(g_usb_rx_pkt))
        {
            break;
        }
        ULONG actual = 0U;
        UINT st = ux_device_class_cdc_acm_read_run(cdc_acm, g_usb_rx_pkt, sizeof(g_usb_rx_pkt), &actual);
        if (st == UX_STATE_NEXT)
        {
            if (actual > 0U)
            {
                rx_ring_push(g_usb_rx_pkt, (uint32_t)actual);
            }
            _ux_system_tasks_run();
        }
        else
        {
            break;
        }
    }
}

int cdc_send_buf(const uint8_t *buf, uint32_t len)
{
    if (g_capture_mode != 0U)
    {
        uint8_t *dst = (g_swd_mb.cmd == 4U && (g_swd_mb.rsp_len + len) <= sizeof(g_cap_buf)) ? g_cap_buf : NULL;
        if (dst != NULL)
        {
            memcpy(&dst[g_swd_mb.rsp_len], buf, len);
        }
        g_swd_mb.rsp_len += len;
        return 0;
    }

    if ((len == 0U) || (cdc_acm == UX_NULL))
    {
        return (len == 0U) ? 0 : -1;
    }

    /* Ensure write state starts cleanly */
    cdc_acm->ux_device_class_cdc_acm_write_state = UX_STATE_RESET;

    ULONG actual = 0U;
    uint32_t t0 = HAL_GetTick();

    while (cdc_acm != UX_NULL)
    {
        UINT st = ux_device_class_cdc_acm_write_run(cdc_acm, (UCHAR *)(uintptr_t)buf, (ULONG)len, &actual);
        usb_pump_rx();

        if (st == UX_STATE_NEXT)
        {
            return 0;
        }
        if (st < UX_STATE_NEXT)
        {
            cdc_acm->ux_device_class_cdc_acm_write_state = UX_STATE_RESET;
            return -1;
        }
        if ((HAL_GetTick() - t0) > SEND_TIMEOUT_MS)
        {
            cdc_acm->ux_device_class_cdc_acm_write_state = UX_STATE_RESET;
            return -1;
        }
    }
    return -1;
}

int main(void)
{
    HAL_Init();
    SystemClock_Config();

    /* Enable CRS automatic trimming of HSI48 against USB 1 kHz SOF */
    __HAL_RCC_CRS_CLK_ENABLE();
    CRS->CR |= (CRS_CR_AUTOTRIMEN | CRS_CR_CEN);

    MX_GPIO_Init();
    MX_ICACHE_Init();
    board_led_init();
    board_button_init();

    spi_init();
    serprog_init();

    g_swd_mb.magic = 0x55355350UL;
    g_swd_mb.cmd = 0U;
    g_swd_mb.status = 0;
    g_swd_mb.actual_hz = spiop_get_freq();
    g_swd_mb.tx_ptr = serprog_get_tx_buf();
    g_swd_mb.rx_ptr = serprog_get_rsp_buf() + 1U;
    g_swd_mb.rsp_ptr = g_cap_buf;
    g_swd_mb.rsp_len = 0U;

    MX_USBX_Device_Init();
    MX_USB_OTG_FS_PCD_Init();

    /* Total OTG_FS FIFO = 320 words (1280 B): Rx=128w, EP0_Tx=32w, EP1_BulkIN_Tx=128w, EP2_Cmd_Tx=16w */
    HAL_PCDEx_SetRxFiFo(&hpcd_USB_OTG_FS, 0x80U);
    HAL_PCDEx_SetTxFiFo(&hpcd_USB_OTG_FS, 0U, 0x20U);
    HAL_PCDEx_SetTxFiFo(&hpcd_USB_OTG_FS, 1U, 0x80U);
    HAL_PCDEx_SetTxFiFo(&hpcd_USB_OTG_FS, 2U, 0x10U);

    _ux_dcd_stm32_initialize((ULONG)USB_OTG_FS, (ULONG)&hpcd_USB_OTG_FS);
    HAL_PCD_Start(&hpcd_USB_OTG_FS);

    uint32_t last_active_ms = HAL_GetTick();

    while (1)
    {
        usb_pump_rx();

        if (g_swd_mb.cmd != 0U)
        {
            uint32_t c = g_swd_mb.cmd;
            if (c == 1U)
            {
                g_swd_mb.status = spiop_transfer(g_swd_mb.tx_ptr, g_swd_mb.slen, g_swd_mb.rx_ptr, g_swd_mb.rlen);
            }
            else if (c == 2U)
            {
                uint32_t act = 0U;
                g_swd_mb.status = spiop_set_freq(g_swd_mb.slen, &act);
                g_swd_mb.actual_hz = act;
            }
            else if (c == 3U)
            {
                spiop_set_pin_state((uint8_t)g_swd_mb.slen);
                g_swd_mb.status = 0;
            }
            else if (c == 4U)
            {
                g_swd_mb.rsp_len = 0U;
                g_capture_mode = 1U;
                serprog_feed_bytes(g_swd_mb.tx_ptr, g_swd_mb.slen);
                g_capture_mode = 0U;
                g_swd_mb.actual_hz = spiop_get_freq();
                g_swd_mb.status = 0;
            }
            else
            {
                g_swd_mb.status = -1;
            }
            __DMB();
            g_swd_mb.cmd = 0U;
            last_active_ms = HAL_GetTick();
        }

        uint32_t n = rx_ring_pop(g_feed_chunk, sizeof(g_feed_chunk));
        if (n > 0U)
        {
            serprog_feed_bytes(g_feed_chunk, n);
            last_active_ms = HAL_GetTick();
        }
        else
        {
            serprog_poll_timeout();

            /* Gentle idle heartbeat on PC13 LED when USB CDC is enumerated and idle */
            uint32_t now = HAL_GetTick();
            if ((cdc_acm != UX_NULL) && ((now - last_active_ms) > 500U))
            {
                uint32_t phase = now % 1000U;
                board_led_set((phase < 30U) ? 1U : 0U);
            }
        }
    }
}

void SystemClock_Config(void)
{
    RCC_OscInitTypeDef RCC_OscInitStruct = {0};
    RCC_ClkInitTypeDef RCC_ClkInitStruct = {0};

    if (HAL_PWREx_ControlVoltageScaling(PWR_REGULATOR_VOLTAGE_SCALE1) != HAL_OK)
    {
        Error_Handler();
    }

    /* Primary clock config: 25 MHz HSE -> 160 MHz PLL1, plus 48 MHz HSI48 for USB */
    RCC_OscInitStruct.OscillatorType = RCC_OSCILLATORTYPE_HSI48 | RCC_OSCILLATORTYPE_HSE;
    RCC_OscInitStruct.HSEState = RCC_HSE_ON;
    RCC_OscInitStruct.HSI48State = RCC_HSI48_ON;
    RCC_OscInitStruct.PLL.PLLState = RCC_PLL_ON;
    RCC_OscInitStruct.PLL.PLLSource = RCC_PLLSOURCE_HSE;
    RCC_OscInitStruct.PLL.PLLMBOOST = RCC_PLLMBOOST_DIV2;
    RCC_OscInitStruct.PLL.PLLM = 5;
    RCC_OscInitStruct.PLL.PLLN = 64;
    RCC_OscInitStruct.PLL.PLLP = 2;
    RCC_OscInitStruct.PLL.PLLQ = 2;
    RCC_OscInitStruct.PLL.PLLR = 2;
    RCC_OscInitStruct.PLL.PLLRGE = RCC_PLLVCIRANGE_0;
    RCC_OscInitStruct.PLL.PLLFRACN = 0;

    if (HAL_RCC_OscConfig(&RCC_OscInitStruct) != HAL_OK)
    {
        /* Fallback to internal 16 MHz HSI -> 160 MHz PLL1 if HSE is absent */
        memset(&RCC_OscInitStruct, 0, sizeof(RCC_OscInitStruct));
        RCC_OscInitStruct.OscillatorType = RCC_OSCILLATORTYPE_HSI48 | RCC_OSCILLATORTYPE_HSI;
        RCC_OscInitStruct.HSI48State = RCC_HSI48_ON;
        RCC_OscInitStruct.HSIState = RCC_HSI_ON;
        RCC_OscInitStruct.HSICalibrationValue = RCC_HSICALIBRATION_DEFAULT;
        RCC_OscInitStruct.PLL.PLLState = RCC_PLL_ON;
        RCC_OscInitStruct.PLL.PLLSource = RCC_PLLSOURCE_HSI;
        RCC_OscInitStruct.PLL.PLLMBOOST = RCC_PLLMBOOST_DIV1;
        RCC_OscInitStruct.PLL.PLLM = 1;
        RCC_OscInitStruct.PLL.PLLN = 20;
        RCC_OscInitStruct.PLL.PLLP = 2;
        RCC_OscInitStruct.PLL.PLLQ = 2;
        RCC_OscInitStruct.PLL.PLLR = 2;
        RCC_OscInitStruct.PLL.PLLRGE = RCC_PLLVCIRANGE_1;
        if (HAL_RCC_OscConfig(&RCC_OscInitStruct) != HAL_OK)
        {
            Error_Handler();
        }
    }

    RCC_ClkInitStruct.ClockType = RCC_CLOCKTYPE_HCLK | RCC_CLOCKTYPE_SYSCLK |
                                  RCC_CLOCKTYPE_PCLK1 | RCC_CLOCKTYPE_PCLK2 |
                                  RCC_CLOCKTYPE_PCLK3;
    RCC_ClkInitStruct.SYSCLKSource = RCC_SYSCLKSOURCE_PLLCLK;
    RCC_ClkInitStruct.AHBCLKDivider = RCC_SYSCLK_DIV1;
    RCC_ClkInitStruct.APB1CLKDivider = RCC_HCLK_DIV1;
    RCC_ClkInitStruct.APB2CLKDivider = RCC_HCLK_DIV1;
    RCC_ClkInitStruct.APB3CLKDivider = RCC_HCLK_DIV1;

    if (HAL_RCC_ClockConfig(&RCC_ClkInitStruct, FLASH_LATENCY_4) != HAL_OK)
    {
        Error_Handler();
    }
}

void Error_Handler(void)
{
    __disable_irq();
    while (1)
    {
    }
}
