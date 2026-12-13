import os
import asyncio
import contextlib
import time
import httpx
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from backend.arb_engine import (
    ENGINE_STATE, execute_hitl_approval, execute_hitl_rejection, run_scan_cycle,
)
from backend.config import settings
from backend.database import (
    get_invalidation_logs, get_recent_opportunities, get_signals, init_db,
)
from backend.market_feeds import check_rpc_health, fetch_bybit_usdt_balance
from backend.telegram_bot import answer_callback_query, send_telegram_notice

_BG_TASK = None
_CLOSER_TASK = None


async def _closer_loop() -> None:
    from backend.evm_executor import process_pending_closes
    await asyncio.sleep(5)
    while True:
        try:
            async with httpx.AsyncClient() as client:
                await process_pending_closes(client)
        except Exception:
            pass
        await asyncio.sleep(15)



async def _background_scanner() -> None:
    await asyncio.sleep(2)
    while True:
        await run_scan_cycle()
        await asyncio.sleep(settings.SCAN_INTERVAL_SECONDS)


@contextlib.asynccontextmanager
async def lifespan(app: Starlette):
    global _BG_TASK, _CLOSER_TASK
    init_db()
    _BG_TASK = asyncio.create_task(_background_scanner())
    _CLOSER_TASK = asyncio.create_task(_closer_loop())
    try:
        yield
    finally:
        for t in (_BG_TASK, _CLOSER_TASK):
            if t:
                t.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await t


async def health(request: Request) -> JSONResponse:
    return JSONResponse({
        "status": "ok", "service": "slg-multichain-arb", "db": "connected",
        "engine_stage": ENGINE_STATE["stage"], "last_scan_at": ENGINE_STATE["last_scan_at"],
        "timestamp": time.time(),
    })


async def api_engine_state(request: Request) -> JSONResponse:
    pending = get_signals(limit=10, status="PENDING_APPROVAL")
    approved = get_signals(limit=5, status="APPROVED")
    return JSONResponse({
        **ENGINE_STATE,
        "pending_count": len(pending), "approved_count": len(approved),
        "min_net_profit_pct": settings.MIN_NET_PROFIT_PCT,
        "investment_usd": settings.INVESTMENT_USD,
        "scan_interval_seconds": settings.SCAN_INTERVAL_SECONDS,
        "server_time": time.time(),
    })


async def api_opportunities(request: Request) -> JSONResponse:
    limit = int(request.query_params.get("limit", "35"))
    return JSONResponse({"opportunities": get_recent_opportunities(limit=limit)})


async def api_signals(request: Request) -> JSONResponse:
    limit = int(request.query_params.get("limit", "30"))
    status = request.query_params.get("status")
    return JSONResponse({
        "signals": get_signals(limit=limit, status=status),
        "invalidations": get_invalidation_logs(limit=20),
    })


async def api_trigger_scan(request: Request) -> JSONResponse:
    return JSONResponse(await run_scan_cycle())


async def api_approve_signal(request: Request) -> JSONResponse:
    signal_id = request.path_params["signal_id"]
    async with httpx.AsyncClient() as client:
        res = await execute_hitl_approval(client, signal_id, actor="Dashboard")
    if res.get("ok"):
        ENGINE_STATE["stage"] = "EXECUTING / APPROVED"
        ENGINE_STATE["stage_detail"] = f"Signal {signal_id} approved & verified for execution"
    return JSONResponse(res, status_code=200 if res.get("ok") else 400)


async def api_reject_signal(request: Request) -> JSONResponse:
    signal_id = request.path_params["signal_id"]
    async with httpx.AsyncClient() as client:
        res = await execute_hitl_rejection(client, signal_id, actor="Dashboard")
    if res.get("ok"):
        ENGINE_STATE["stage"] = "INVALIDATED / RETURNED"
        ENGINE_STATE["stage_detail"] = f"Signal {signal_id} rejected by operator"
    return JSONResponse(res, status_code=200 if res.get("ok") else 400)


async def api_liquidity_status(request: Request) -> JSONResponse:
    async with httpx.AsyncClient() as client:
        rpc_health, bybit_bal = await asyncio.gather(
            check_rpc_health(client), fetch_bybit_usdt_balance(client),
        )
    return JSONResponse({
        "rpc_chains": rpc_health, "bybit_usdt_balance": bybit_bal,
        "evm_wallet": settings.EVM_WALLET_ADDRESS or "Not Configured",
        "sol_wallet": settings.SOL_WALLET_ADDRESS or "Not Configured",
        "min_pool_liquidity_usd": settings.MIN_POOL_LIQUIDITY_USD,
        "invalidations": get_invalidation_logs(limit=15),
    })


async def telegram_webhook(request: Request) -> JSONResponse:
    try:
        update = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "Invalid JSON"}, status_code=400)

    async with httpx.AsyncClient() as client:
        cb = update.get("callback_query")
        if cb:
            chat_id = str((cb.get("message") or {}).get("chat", {}).get("id") or "")
            if settings.TELEGRAM_AUTHORIZED_CHAT_ID and chat_id != str(settings.TELEGRAM_AUTHORIZED_CHAT_ID):
                await answer_callback_query(client, cb["id"], "Unauthorized chat")
                return JSONResponse({"ok": True})

            data = str(cb.get("data") or "")
            if data.startswith("approve:"):
                sig_id = data.split(":", 1)[1]
                res = await execute_hitl_approval(client, sig_id, actor="Telegram")
                if res.get("ok"):
                    ENGINE_STATE["stage"] = "EXECUTING / APPROVED"
                    ENGINE_STATE["stage_detail"] = f"Signal {sig_id} approved via Telegram"
                    await answer_callback_query(client, cb["id"], f"Approved {sig_id}")
                else:
                    await answer_callback_query(client, cb["id"], f"Invalidated: {res.get('error')}")
            elif data.startswith("reject:"):
                sig_id = data.split(":", 1)[1]
                await execute_hitl_rejection(client, sig_id, actor="Telegram")
                ENGINE_STATE["stage"] = "INVALIDATED / RETURNED"
                ENGINE_STATE["stage_detail"] = f"Signal {sig_id} rejected via Telegram"
                await answer_callback_query(client, cb["id"], f"Rejected {sig_id}")
            return JSONResponse({"ok": True})

        msg = update.get("message")
        if msg:
            chat_id = str((msg.get("chat") or {}).get("id") or "")
            if settings.TELEGRAM_AUTHORIZED_CHAT_ID and chat_id != str(settings.TELEGRAM_AUTHORIZED_CHAT_ID):
                return JSONResponse({"ok": True})

            text = (msg.get("text") or "").strip().lower()
            if text.startswith("/scan"):
                await send_telegram_notice(client, "\u26a1 Triggering live multi-chain arbitrage scan...")
                res = await run_scan_cycle()
                await send_telegram_notice(
                    client,
                    f"\u2705 Scan {res.get('cycle_id', '')} finished: "
                    f"{res.get('routes_evaluated', 0)} routes quoted, "
                    f"{res.get('signals_emitted', 0)} signal(s) emitted.",
                )
            elif text.startswith("/status"):
                await send_telegram_notice(
                    client,
                    f"\U0001f310 <b>SLG Engine Status</b>\n"
                    f"Stage: <b>{ENGINE_STATE['stage']}</b>\n"
                    f"Chains Online: {ENGINE_STATE['chains_online']}\n"
                    f"Routes Evaluated: {ENGINE_STATE['routes_evaluated']}\n"
                    f"Signals Emitted: {ENGINE_STATE['signals_emitted']}\n"
                    f"Invalidated: {ENGINE_STATE['signals_invalidated']}",
                )
            elif text.startswith("/pending"):
                pending = get_signals(limit=10, status="PENDING_APPROVAL")
                if not pending:
                    await send_telegram_notice(client, "No pending signals awaiting approval.")
                else:
                    summary = "\n".join(
                        f"\u2022 <code>{p['id']}</code> | {p['pair']} | +{p['net_profit_pct']:.2f}%"
                        for p in pending
                    )
                    await send_telegram_notice(client, f"<b>Pending Signals:</b>\n{summary}")

    return JSONResponse({"ok": True})



async def api_telegram_check(request: Request) -> JSONResponse:
    if not settings.TELEGRAM_BOT_TOKEN:
        return JSONResponse({"ok": False, "error": "TELEGRAM_BOT_TOKEN not set in Render Environment"})
    base = f"https://api.telegram.org/bot{settings.TELEGRAM_BOT_TOKEN}"
    hook_url = f"{os.getenv('RENDER_EXTERNAL_URL', 'https://slg-multichain-arb-backend.onrender.com').rstrip('/')}/api/telegram/webhook"
    async with httpx.AsyncClient() as client:
        me = (await client.get(f"{base}/getMe", timeout=8.0)).json()
        set_res = (await client.post(f"{base}/setWebhook", json={"url": hook_url, "allowed_updates": ["message", "callback_query"]}, timeout=8.0)).json()
        info = (await client.get(f"{base}/getWebhookInfo", timeout=8.0)).json()
        test_msg = None
        if settings.TELEGRAM_AUTHORIZED_CHAT_ID:
            test_msg = (await client.post(f"{base}/sendMessage", json={"chat_id": settings.TELEGRAM_AUTHORIZED_CHAT_ID, "text": "\u2705 SLG Bot Connected! Send /status"}, timeout=8.0)).json()
    return JSONResponse({
        "bot_token_valid": bool(me.get("ok")),
        "bot_username": (me.get("result") or {}).get("username"),
        "chat_id_set": bool(settings.TELEGRAM_AUTHORIZED_CHAT_ID),
        "webhook_set_ok": bool(set_res.get("ok")),
        "webhook_info": info.get("result"),
        "test_message_ok": test_msg.get("ok") if test_msg else False,
        "test_message_error": test_msg.get("description") if test_msg and not test_msg.get("ok") else None,
    })


async def api_debug_quote(request: Request) -> JSONResponse:
    from backend.market_feeds import fetch_kyberswap_quote, fetch_paraswap_quote, fetch_lifi_quote
    usdc = "0xaf88d065e77c8cC2239327C5EDb3A432268e5831"
    pendle = "0x0c880f6761F1af8d9Aa9C466984b80DAb9a8c9e8"
    async with httpx.AsyncClient() as client:
        ks = await fetch_kyberswap_quote(client, "arbitrum", usdc, pendle, "200000000")
        ps = await fetch_paraswap_quote(client, 42161, usdc, pendle, 6, 18, "200000000")
        lf = await fetch_lifi_quote(client, 42161, 42161, usdc, pendle, "200000000", "0x552008c0f6870c2f77e5cC1d2eb9bdff03e30Ea0")
    return JSONResponse({
        "kyberswap_ok": bool(ks), "paraswap_ok": bool(ps), "lifi_ok": bool(lf),
        "kyberswap_out": (ks or {}).get("amountOut"), "paraswap_out": (ps or {}).get("destAmount"),
        "lifi_out": ((lf or {}).get("estimate") or {}).get("toAmount"),
    })

routes = [
    Route("/", health, methods=["GET"]),
    Route("/health", health, methods=["GET"]),
    Route("/api/engine-state", api_engine_state, methods=["GET"]),
    Route("/api/opportunities", api_opportunities, methods=["GET"]),
    Route("/api/signals", api_signals, methods=["GET"]),
    Route("/api/scan", api_trigger_scan, methods=["POST"]),
    Route("/api/signals/{signal_id}/approve", api_approve_signal, methods=["POST"]),
    Route("/api/signals/{signal_id}/reject", api_reject_signal, methods=["POST"]),
    Route("/api/liquidity-status", api_liquidity_status, methods=["GET"]),
    Route("/api/telegram/webhook", telegram_webhook, methods=["POST"]),
    Route("/api/telegram/check", api_telegram_check, methods=["GET"]),
    Route("/api/debug-quote", api_debug_quote, methods=["GET"]),
]

middleware = [Middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])]
app = Starlette(routes=routes, middleware=middleware, lifespan=lifespan)
