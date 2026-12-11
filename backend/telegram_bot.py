from typing import Any, Dict, Optional
import httpx

from backend.config import settings


def _tg_url(method: str) -> str:
    return f"https://api.telegram.org/bot{settings.TELEGRAM_BOT_TOKEN}/{method}"


def format_signal_card(sig: Dict[str, Any]) -> str:
    return (
        f"\U0001f6a8 <b>SLG MULTI-CHAIN ARBITRAGE SIGNAL</b>\n"
        f"<b>Signal ID:</b> <code>{sig['id']}</code>\n"
        f"<b>Pair:</b> {sig['pair']} | <b>Size:</b> ${sig['investment_usd']:.2f}\n\n"
        f"<b>Complete Cycle Path:</b>\n"
        f"<code>{sig['route_path']}</code>\n\n"
        f"<b>Profit &amp; Fee Breakdown:</b>\n"
        f"\u2022 Gross Spread: <b>+{sig['gross_spread_pct']:.2f}%</b>\n"
        f"\u2022 Swap Fees (Src+Dst): -${sig['swap_fee_usd']:.2f}\n"
        f"\u2022 Bridge Fee ({sig['bridge_portal']}): -${sig['bridge_fee_usd']:.2f}\n"
        f"\u2022 Gas Fees (Src+Dst): -${sig['gas_fee_usd']:.2f}\n"
        f"\u2022 Est. Slippage: -${sig['slippage_usd']:.2f}\n"
        f"\u2022 <b>Total Costs:</b> -${sig['total_fees_usd']:.2f}\n"
        f"\U0001f4b0 <b>NET PROFIT: +${sig['net_profit_usd']:.2f} (+{sig['net_profit_pct']:.2f}%)</b>\n\n"
        f"<b>Full-Cycle Liquidity Verification:</b>\n"
        f"\u2705 Source Pool: ${sig['source_liq_usd']:,.0f} | Bridge: {sig['bridge_liq_status']} | Target Pool: ${sig['target_liq_usd']:,.0f}\n\n"
        f"\U0001f916 <b>Groq AI Risk Verdict:</b>\n"
        f"<i>{sig['groq_verdict']}</i>\n\n"
        f"<b>HITL Execution Instructions:</b>\n"
        f"1. Approve below within 5 mins while quotes hold.\n"
        f"2. Swap USDC \u2192 {sig['token_symbol']} on {sig['source_dex']} ({sig['source_chain']}).\n"
        f"3. Bridge {sig['token_symbol']} via {sig['bridge_portal']} \u2192 {sig['target_chain']}.\n"
        f"4. Swap {sig['token_symbol']} \u2192 USDC on {sig['target_dex']}."
    )


async def send_telegram_signal(client: httpx.AsyncClient, sig: Dict[str, Any]) -> Optional[int]:
    if not settings.TELEGRAM_BOT_TOKEN or not settings.TELEGRAM_AUTHORIZED_CHAT_ID:
        return None

    payload = {
        "chat_id": settings.TELEGRAM_AUTHORIZED_CHAT_ID,
        "text": format_signal_card(sig),
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
        "reply_markup": {
            "inline_keyboard": [
                [
                    {"text": "\u2705 APPROVE", "callback_data": f"approve:{sig['id']}"},
                    {"text": "\u274c REJECT", "callback_data": f"reject:{sig['id']}"},
                ]
            ]
        },
    }

    try:
        resp = await client.post(_tg_url("sendMessage"), json=payload, timeout=httpx.Timeout(10.0))
        data = resp.json()
        if data.get("ok"):
            return int(data["result"]["message_id"])
    except Exception:
        pass
    return None


async def remove_inline_buttons(client: httpx.AsyncClient, msg_id: Optional[int]) -> None:
    if not msg_id or not settings.TELEGRAM_BOT_TOKEN or not settings.TELEGRAM_AUTHORIZED_CHAT_ID:
        return
    try:
        await client.post(
            _tg_url("editMessageReplyMarkup"),
            json={
                "chat_id": settings.TELEGRAM_AUTHORIZED_CHAT_ID,
                "message_id": msg_id,
                "reply_markup": {"inline_keyboard": []},
            },
            timeout=httpx.Timeout(8.0),
        )
    except Exception:
        pass


async def send_invalidation_alert(
    client: httpx.AsyncClient, sig: Dict[str, Any], reason: str
) -> None:
    await remove_inline_buttons(client, sig.get("tg_msg_id"))
    if not settings.TELEGRAM_BOT_TOKEN or not settings.TELEGRAM_AUTHORIZED_CHAT_ID:
        return

    text = (
        f"\u26a0\ufe0f <b>ARBITRAGE SETUP INVALIDATED</b>\n"
        f"<b>Signal ID:</b> <code>{sig['id']}</code>\n"
        f"<b>Pair:</b> {sig['pair']} | <b>Size:</b> ${sig['investment_usd']:.2f}\n"
        f"<b>Path:</b> <code>{sig['route_path']}</code>\n"
        f"<b>Reason:</b> {reason}\n"
        f"<i>Inline execution buttons have been locked to prevent trapped or unprofitable trades.</i>"
    )
    try:
        await client.post(
            _tg_url("sendMessage"),
            json={"chat_id": settings.TELEGRAM_AUTHORIZED_CHAT_ID, "text": text, "parse_mode": "HTML"},
            timeout=httpx.Timeout(8.0),
        )
    except Exception:
        pass


async def send_telegram_notice(client: httpx.AsyncClient, text: str) -> None:
    if not settings.TELEGRAM_BOT_TOKEN or not settings.TELEGRAM_AUTHORIZED_CHAT_ID:
        return
    try:
        await client.post(
            _tg_url("sendMessage"),
            json={"chat_id": settings.TELEGRAM_AUTHORIZED_CHAT_ID, "text": text, "parse_mode": "HTML"},
            timeout=httpx.Timeout(8.0),
        )
    except Exception:
        pass


async def answer_callback_query(client: httpx.AsyncClient, callback_id: str, text: str) -> None:
    if not settings.TELEGRAM_BOT_TOKEN:
        return
    try:
        await client.post(
            _tg_url("answerCallbackQuery"),
            json={"callback_query_id": callback_id, "text": text, "show_alert": False},
            timeout=httpx.Timeout(6.0),
        )
    except Exception:
        pass
