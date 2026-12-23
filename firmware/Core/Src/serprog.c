/*
 * Ported from anikinmd/zephyr-serprog (Copyright (c) 2026 Mikhail Anikin, Apache-2.0)
 * Enhanced for STM32U585 (64 KB SPIOP transfers, PIN_STATE, O_DELAY/O_EXEC, merged USB packets).
 */
#include "serprog.h"
#include "spi_drv.h"
#include "main.h"
#include <string.h>

#define BUSTYPE_SPI_ONLY    0x08U
#define SP_DATA_TIMEOUT_MS  1500UL
#define SP_SERBUF_REPORT    0xFFFFU
#define SP_OPBUF_REPORT     0x1000U

typedef enum
{
    SP_WAIT_CMD = 0,
    SP_WAIT_BUSTYPE,
    SP_WAIT_PIN_STATE,
    SP_WAIT_FREQ,
    SP_WAIT_DELAY,
    SP_WAIT_SPIOP_HDR,
    SP_WAIT_SPIOP_DATA
} sp_state_t;

static sp_state_t g_state = SP_WAIT_CMD;
static uint32_t   g_idx = 0U;
static uint32_t   g_slen = 0U;
static uint32_t   g_rlen = 0U;
static uint32_t   g_pending_udelay = 0U;
static uint32_t   g_last_rx_ms = 0U;
static uint8_t    g_hdr[8];

static const uint8_t g_prog_name[16] = "WeAct-U5-SerPrg";

/* 64 KB TX buffer and 64 KB + 1 ACK RX buffer in STM32U585 786 KB SRAM */
static uint8_t g_sp_tx_buf[SERPROG_MAX_SPI_LEN];
static uint8_t g_sp_rsp_buf[1UL + SERPROG_MAX_SPI_LEN];

static inline uint32_t u24_le(const uint8_t *p)
{
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16);
}

static inline uint32_t u32_le(const uint8_t *p)
{
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

static void udelay_approx(uint32_t us)
{
    if (us >= 2000U)
    {
        HAL_Delay(us / 1000U);
        us %= 1000U;
    }
    /* At 160 MHz, ~40 loop iterations per microsecond */
    volatile uint32_t loops = us * 40U;
    while (loops-- > 0U)
    {
        __NOP();
    }
}

static void supported_commands(uint8_t *bitmap)
{
    memset(bitmap, 0, 32U);
    static const uint8_t cmds[] = {
        S_CMD_NOP,
        S_CMD_Q_IFACE,
        S_CMD_Q_CMDMAP,
        S_CMD_Q_PGMNAME,
        S_CMD_Q_SERBUF,
        S_CMD_Q_BUSTYPE,
        S_CMD_Q_OPBUF,
        S_CMD_Q_WRNMAXLEN,
        S_CMD_O_INIT,
        S_CMD_O_DELAY,
        S_CMD_O_EXEC,
        S_CMD_SYNCNOP,
        S_CMD_Q_RDNMAXLEN,
        S_CMD_S_BUSTYPE,
        S_CMD_O_SPIOP,
        S_CMD_S_SPI_FREQ,
        S_CMD_S_PIN_STATE
    };
    for (size_t i = 0U; i < (sizeof(cmds) / sizeof(cmds[0])); i++)
    {
        uint8_t c = cmds[i];
        bitmap[c >> 3] |= (uint8_t)(1U << (c & 7U));
    }
}

static inline void send_byte(uint8_t b)
{
    cdc_send_buf(&b, 1U);
}

void serprog_init(void)
{
    g_state = SP_WAIT_CMD;
    g_idx = 0U;
    g_pending_udelay = 0U;
}

uint8_t *serprog_get_tx_buf(void)
{
    return g_sp_tx_buf;
}

uint8_t *serprog_get_rsp_buf(void)
{
    return g_sp_rsp_buf;
}

void serprog_poll_timeout(void)
{
    if (g_state != SP_WAIT_CMD)
    {
        uint32_t now = HAL_GetTick();
        if ((now - g_last_rx_ms) > SP_DATA_TIMEOUT_MS)
        {
            g_state = SP_WAIT_CMD;
            g_idx = 0U;
        }
    }
}

static void execute_spiop(void)
{
    if (spiop_transfer(g_sp_tx_buf, g_slen, &g_sp_rsp_buf[1], g_rlen) < 0)
    {
        send_byte(S_NAK);
    }
    else
    {
        g_sp_rsp_buf[0] = S_ACK;
        cdc_send_buf(g_sp_rsp_buf, 1U + g_rlen);
    }
    g_state = SP_WAIT_CMD;
    g_idx = 0U;
}

static void handle_cmd_byte(uint8_t cmd)
{
    uint8_t rsp[36];
    uint32_t ret_len = 1U;
    rsp[0] = S_ACK;
    g_idx = 0U;

    switch (cmd)
    {
    case S_CMD_NOP:
        break;

    case S_CMD_Q_IFACE:
        rsp[1] = 0x01U;
        rsp[2] = 0x00U;
        ret_len = 3U;
        break;

    case S_CMD_Q_CMDMAP:
        supported_commands(&rsp[1]);
        ret_len = 33U;
        break;

    case S_CMD_Q_PGMNAME:
        memcpy(&rsp[1], g_prog_name, 16U);
        ret_len = 17U;
        break;

    case S_CMD_SYNCNOP:
        rsp[0] = S_NAK;
        rsp[1] = S_ACK;
        ret_len = 2U;
        break;

    case S_CMD_Q_SERBUF:
        rsp[1] = (uint8_t)(SP_SERBUF_REPORT & 0xFFU);
        rsp[2] = (uint8_t)((SP_SERBUF_REPORT >> 8) & 0xFFU);
        ret_len = 3U;
        break;

    case S_CMD_Q_OPBUF:
        rsp[1] = (uint8_t)(SP_OPBUF_REPORT & 0xFFU);
        rsp[2] = (uint8_t)((SP_OPBUF_REPORT >> 8) & 0xFFU);
        ret_len = 3U;
        break;

    case S_CMD_Q_WRNMAXLEN:
    case S_CMD_Q_RDNMAXLEN:
        rsp[1] = (uint8_t)(SERPROG_MAX_SPI_LEN & 0xFFUL);
        rsp[2] = (uint8_t)((SERPROG_MAX_SPI_LEN >> 8) & 0xFFUL);
        rsp[3] = (uint8_t)((SERPROG_MAX_SPI_LEN >> 16) & 0xFFUL);
        ret_len = 4U;
        break;

    case S_CMD_Q_BUSTYPE:
        rsp[1] = BUSTYPE_SPI_ONLY;
        ret_len = 2U;
        break;

    case S_CMD_O_INIT:
        g_pending_udelay = 0U;
        break;

    case S_CMD_O_EXEC:
        if (g_pending_udelay > 0U)
        {
            udelay_approx(g_pending_udelay);
            g_pending_udelay = 0U;
        }
        break;

    case S_CMD_S_BUSTYPE:
        ret_len = 0U;
        g_state = SP_WAIT_BUSTYPE;
        break;

    case S_CMD_S_PIN_STATE:
        ret_len = 0U;
        g_state = SP_WAIT_PIN_STATE;
        break;

    case S_CMD_S_SPI_FREQ:
        ret_len = 0U;
        g_state = SP_WAIT_FREQ;
        break;

    case S_CMD_O_DELAY:
        ret_len = 0U;
        g_state = SP_WAIT_DELAY;
        break;

    case S_CMD_O_SPIOP:
        ret_len = 0U;
        g_state = SP_WAIT_SPIOP_HDR;
        break;

    default:
        rsp[0] = S_NAK;
        ret_len = 1U;
        break;
    }

    if (ret_len > 0U)
    {
        cdc_send_buf(rsp, ret_len);
    }
}

void serprog_feed_bytes(const uint8_t *data, uint32_t len)
{
    if (len == 0U)
    {
        return;
    }
    g_last_rx_ms = HAL_GetTick();

    uint32_t pos = 0U;
    while (pos < len)
    {
        switch (g_state)
        {
        case SP_WAIT_CMD:
            handle_cmd_byte(data[pos++]);
            break;

        case SP_WAIT_BUSTYPE:
        {
            uint8_t bt = data[pos++];
            /* Accept SPI-only or subset of SPI */
            send_byte(((bt & ~BUSTYPE_SPI_ONLY) == 0U) ? S_ACK : S_NAK);
            g_state = SP_WAIT_CMD;
            break;
        }

        case SP_WAIT_PIN_STATE:
        {
            uint8_t en = data[pos++];
            spiop_set_pin_state(en);
            send_byte(S_ACK);
            g_state = SP_WAIT_CMD;
            break;
        }

        case SP_WAIT_FREQ:
        {
            g_hdr[g_idx++] = data[pos++];
            if (g_idx == 4U)
            {
                uint32_t req_hz = u32_le(g_hdr);
                uint32_t act_hz = 0U;
                if ((req_hz == 0U) || (spiop_set_freq(req_hz, &act_hz) < 0))
                {
                    send_byte(S_NAK);
                }
                else
                {
                    uint8_t rsp[5];
                    rsp[0] = S_ACK;
                    rsp[1] = (uint8_t)(act_hz & 0xFFUL);
                    rsp[2] = (uint8_t)((act_hz >> 8) & 0xFFUL);
                    rsp[3] = (uint8_t)((act_hz >> 16) & 0xFFUL);
                    rsp[4] = (uint8_t)((act_hz >> 24) & 0xFFUL);
                    cdc_send_buf(rsp, 5U);
                }
                g_state = SP_WAIT_CMD;
                g_idx = 0U;
            }
            break;
        }

        case SP_WAIT_DELAY:
        {
            g_hdr[g_idx++] = data[pos++];
            if (g_idx == 4U)
            {
                g_pending_udelay += u32_le(g_hdr);
                send_byte(S_ACK);
                g_state = SP_WAIT_CMD;
                g_idx = 0U;
            }
            break;
        }

        case SP_WAIT_SPIOP_HDR:
        {
            g_hdr[g_idx++] = data[pos++];
            if (g_idx == 6U)
            {
                g_slen = u24_le(&g_hdr[0]);
                g_rlen = u24_le(&g_hdr[3]);
                g_idx = 0U;
                if ((g_slen > SERPROG_MAX_SPI_LEN) || (g_rlen > SERPROG_MAX_SPI_LEN))
                {
                    send_byte(S_NAK);
                    g_state = SP_WAIT_CMD;
                }
                else if (g_slen == 0U)
                {
                    execute_spiop();
                }
                else
                {
                    g_state = SP_WAIT_SPIOP_DATA;
                }
            }
            break;
        }

        case SP_WAIT_SPIOP_DATA:
        {
            uint32_t need = g_slen - g_idx;
            uint32_t avail = len - pos;
            uint32_t chunk = (avail < need) ? avail : need;
            memcpy(&g_sp_tx_buf[g_idx], &data[pos], chunk);
            g_idx += chunk;
            pos += chunk;
            if (g_idx == g_slen)
            {
                execute_spiop();
            }
            break;
        }

        default:
            g_state = SP_WAIT_CMD;
            g_idx = 0U;
            break;
        }
    }
}
