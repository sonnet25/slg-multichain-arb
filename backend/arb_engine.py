import asyncio
import json
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple
import httpx

from backend.config import CHAINS, TRACKED_TOKENS, settings
from backend.database import (
    get_signal, get_signals, has_active_pending_for_route,
    insert_scanned_routes, log_invalidation, update_signal_status, upsert_signal,
)
from backend.groq_ai import validate_route_with_groq
from backend.market_feeds import (
    check_rpc_health, fetch_bybit_tickers, fetch_dexscreener_chain_pools,
    fetch_jupiter_quote, fetch_lifi_quote,
)
from backend.telegram_bot import (
    remove_inline_buttons, send_invalidation_alert, send_telegram_notice, send_telegram_signal,
)

ENGINE_STATE: Dict[str, Any] = {
    "stage": "IDLE", "stage_detail": "Waiting for next scan cycle", "cycle_id": None,
    "last_scan_at": None, "next_scan_at": None, "scan_duration_sec": 0.0,
    "chains_online": 0, "routes_evaluated": 0, "signals_emitted": 0, "signals_invalidated": 0,
    "bybit_enabled": False, "wallet_evm_configured": False, "wallet_sol_configured": False, "last_error": None,
}
_SCAN_LOCK = asyncio.Lock()


def _wallet_for_chain(chain_key: str) -> str:
    if CHAINS[chain_key]["type"] == "SOL":
        return settings.SOL_WALLET_ADDRESS or settings.QUOTE_FALLBACK_SOL
    return settings.EVM_WALLET_ADDRESS or settings.QUOTE_FALLBACK_EVM


def _sum_lifi_costs(estimate: Dict[str, Any]) -> Tuple[float, float]:
    fee_usd = sum(float(f.get("amountUSD") or 0.0) for f in (estimate.get("feeCosts") or []))
    gas_usd = sum(float(g.get("amountUSD") or 0.0) for g in (estimate.get("gasCosts") or []))
    return round(fee_usd, 4), round(gas_usd, 4)


def _fail_route(
    pair: str, src_name: str, dst_name: str, src_dex: str, bridge: str, dst_dex: str,
    path: str, inv: float, gross: float, src_liq: float, dst_liq: float, verdict: str, reason: str,
) -> Dict[str, Any]:
    return {
        "ok": False, "pair": pair, "source_chain": src_name, "target_chain": dst_name,
        "source_dex": src_dex, "bridge_portal": bridge, "target_dex": dst_dex,
        "route_path": path, "investment_usd": inv, "gross_spread_pct": round(gross, 3),
        "swap_fee_usd": 0.0, "bridge_fee_usd": 0.0, "gas_fee_usd": 0.0, "slippage_usd": 0.0,
        "total_fees_usd": 0.0, "net_profit_usd": 0.0, "net_profit_pct": 0.0,
        "source_liq_usd": src_liq, "target_liq_usd": dst_liq, "liquidity_ok": False,
        "verdict": verdict, "reason": reason,
    }


async def _quote_swap_leg(
    client: httpx.AsyncClient, chain_key: str, tok_in: str, tok_out: str,
    dec_out: int, amount_raw: str, wallet: str, fallback_dex: str, usd_notional: float,
) -> Optional[Dict[str, Any]]:
    if chain_key == "solana":
        jup = await fetch_jupiter_quote(client, tok_in, tok_out, amount_raw, slippage_bps=50)
        if not jup:
            return None
        out_raw = str(jup["outAmount"])
        out_human = int(out_raw) / (10 ** dec_out)
        ref_usd = out_human if dec_out == 6 else usd_notional
        impact = abs(float(jup.get("priceImpactPct") or 0.0))
        return {
            "out_raw": out_raw, "out_human": out_human, "dex": "JUPITER",
            "swap_fee_usd": round(ref_usd * 0.0025, 4), "gas_fee_usd": 0.02,
            "slip_usd": round(ref_usd * max(impact, 0.002), 4), "has_tx": True,
        }

    cfg = CHAINS[chain_key]
    q = await fetch_lifi_quote(client, cfg["lifi_id"], cfg["lifi_id"], tok_in, tok_out, amount_raw, wallet)
    if not q:
        return None
    est = q["estimate"]
    out_raw = str(est["toAmount"])
    out_human = int(out_raw) / (10 ** dec_out)
    ref_usd = out_human if tok_out.lower() == cfg["usdc"]["address"].lower() else usd_notional
    swap_fee, gas_fee = _sum_lifi_costs(est)
    min_out = int(est.get("toAmountMin") or out_raw)
    slip_ratio = max(0.0, (int(out_raw) - min_out) / max(1, int(out_raw)))
    return {
        "out_raw": out_raw, "out_human": out_human, "dex": str(q.get("tool") or fallback_dex).upper(),
        "swap_fee_usd": swap_fee, "gas_fee_usd": gas_fee,
        "slip_usd": round(ref_usd * min(slip_ratio, 0.015), 4), "has_tx": q.get("transactionRequest") is not None,
    }


async def evaluate_full_cycle_route(
    client: httpx.AsyncClient, token_symbol: str, src_chain: str, dst_chain: str,
    src_pool: Dict[str, Any], dst_pool: Dict[str, Any], investment_usd: float,
) -> Dict[str, Any]:
    src_cfg, dst_cfg = CHAINS[src_chain], CHAINS[dst_chain]
    tok_src = TRACKED_TOKENS[token_symbol]["chains"][src_chain]
    tok_dst = TRACKED_TOKENS[token_symbol]["chains"][dst_chain]
    src_wallet, dst_wallet = _wallet_for_chain(src_chain), _wallet_for_chain(dst_chain)

    gross_spread_pct = ((dst_pool["price_usd"] - src_pool["price_usd"]) / src_pool["price_usd"]) * 100.0
    min_liq = max(settings.MIN_POOL_LIQUIDITY_USD, investment_usd * 50.0)
    src_liq, dst_liq = float(src_pool["liquidity_usd"]), float(dst_pool["liquidity_usd"])
    pair = f"{token_symbol}/USDC"
    base_path = (
        f"[{src_cfg['name']} / {src_wallet[:6]}..{src_wallet[-4:]}] -> "
        f"[{src_pool['dex_id'].upper()}] -> [LI.FI BRIDGE] -> "
        f"[{dst_cfg['name']} / {dst_wallet[:6]}..{dst_wallet[-4:]}] -> [{dst_pool['dex_id'].upper()}]"
    )

    if src_liq < min_liq or dst_liq < min_liq:
        return _fail_route(
            pair, src_cfg["name"], dst_cfg["name"], src_pool["dex_id"].upper(), "SKIPPED",
            dst_pool["dex_id"].upper(), base_path, investment_usd, gross_spread_pct, src_liq, dst_liq,
            "LIQUIDITY_REJECTED", f"Pool liquidity < ${min_liq:,.0f} (Src: ${src_liq:,.0f}, Dst: ${dst_liq:,.0f})",
        )

    usdc_in_raw = str(int(investment_usd * (10 ** src_cfg["usdc"]["decimals"])))
    leg1 = await _quote_swap_leg(
        client, src_chain, src_cfg["usdc"]["address"], tok_src["address"],
        tok_src["decimals"], usdc_in_raw, src_wallet, src_pool["dex_id"].upper(), investment_usd,
    )
    if not leg1:
        return _fail_route(
            pair, src_cfg["name"], dst_cfg["name"], src_pool["dex_id"].upper(), "UNQUOTED",
            dst_pool["dex_id"].upper(), base_path, investment_usd, gross_spread_pct, src_liq, dst_liq,
            "QUOTE_FAILED", f"Leg 1 swap quote unavailable on {src_cfg['name']}",
        )

    q2 = await fetch_lifi_quote(
        client, src_cfg["lifi_id"], dst_cfg["lifi_id"], tok_src["address"],
        tok_dst["address"], leg1["out_raw"], src_wallet, to_address=dst_wallet,
    )
    if not q2:
        return _fail_route(
            pair, src_cfg["name"], dst_cfg["name"], leg1["dex"], "NO_BRIDGE_LIQUIDITY",
            dst_pool["dex_id"].upper(), base_path, investment_usd, gross_spread_pct, src_liq, dst_liq,
            "BRIDGE_UNAVAILABLE", f"No active bridge liquidity {src_cfg['name']} -> {dst_cfg['name']}",
        )

    est2 = q2["estimate"]
    bridge_portal = str(q2.get("tool") or "LI.FI").upper()
    leg2_raw = str(est2["toAmount"])
    bridge_fee_usd, leg2_gas = _sum_lifi_costs(est2)
    min2 = int(est2.get("toAmountMin") or leg2_raw)
    leg2_slip = round(investment_usd * min(max(0.0, (int(leg2_raw) - min2) / max(1, int(leg2_raw))), 0.015), 4)

    leg3 = await _quote_swap_leg(
        client, dst_chain, tok_dst["address"], dst_cfg["usdc"]["address"],
        dst_cfg["usdc"]["decimals"], leg2_raw, dst_wallet, dst_pool["dex_id"].upper(), investment_usd,
    )
    if not leg3:
        return _fail_route(
            pair, src_cfg["name"], dst_cfg["name"], leg1["dex"], bridge_portal,
            dst_pool["dex_id"].upper(), base_path, investment_usd, gross_spread_pct, src_liq, dst_liq,
            "QUOTE_FAILED", f"Leg 3 exit swap quote unavailable on {dst_cfg['name']}",
        )

    swap_fee_usd = round(leg1["swap_fee_usd"] + leg3["swap_fee_usd"], 4)
    gas_fee_usd = round(leg1["gas_fee_usd"] + leg2_gas + leg3["gas_fee_usd"], 4)
    slippage_usd = round(leg1["slip_usd"] + leg2_slip + leg3["slip_usd"], 4)
    total_fees_usd = round(swap_fee_usd + bridge_fee_usd + gas_fee_usd + slippage_usd, 4)

    net_out_usd = leg3["out_human"] - gas_fee_usd - (slippage_usd * 0.5)
    net_profit_usd = round(net_out_usd - investment_usd, 4)
    net_profit_pct = round((net_profit_usd / investment_usd) * 100.0, 3)
    qualified = net_profit_pct >= settings.MIN_NET_PROFIT_PCT

    full_path = (
        f"[{src_cfg['name']} / {src_wallet[:6]}..{src_wallet[-4:]}] -> "
        f"[{leg1['dex']}] -> [{bridge_portal}] -> "
        f"[{dst_cfg['name']} / {dst_wallet[:6]}..{dst_wallet[-4:]}] -> [{leg3['dex']}]"
    )
    return {
        "ok": True, "qualified": qualified, "token_symbol": token_symbol, "pair": pair,
        "source_chain": src_cfg["name"], "target_chain": dst_cfg["name"],
        "source_dex": leg1["dex"], "bridge_portal": bridge_portal, "target_dex": leg3["dex"],
        "route_path": full_path, "investment_usd": investment_usd,
        "gross_spread_pct": round(gross_spread_pct, 3), "swap_fee_usd": swap_fee_usd,
        "bridge_fee_usd": round(bridge_fee_usd, 4), "gas_fee_usd": gas_fee_usd,
        "slippage_usd": slippage_usd, "total_fees_usd": total_fees_usd,
        "net_profit_usd": net_profit_usd, "net_profit_pct": net_profit_pct,
        "source_liq_usd": round(src_liq, 2), "bridge_liq_status": f"VERIFIED ({bridge_portal})",
        "target_liq_usd": round(dst_liq, 2), "liquidity_ok": True,
        "verdict": "QUALIFIED" if qualified else "BELOW_THRESHOLD",
        "reason": "" if qualified else f"Net profit {net_profit_pct:.2f}% < {settings.MIN_NET_PROFIT_PCT:.2f}% min",
        "tx_preview": {"leg1_swap": leg1["has_tx"], "leg2_bridge": q2.get("transactionRequest") is not None, "leg3_swap": leg3["has_tx"]},
    }


async def revalidate_pending_signals(
    client: httpx.AsyncClient,
    chain_pools: Dict[str, Dict[str, Dict[str, Any]]],
) -> int:
    pending = get_signals(limit=50, status="PENDING_APPROVAL")
    invalidated_count = 0
    now = time.time()

    for sig in pending:
        reason: Optional[str] = None
        if now > sig["expires_at"]:
            reason = f"Opportunity expired (> {settings.SIGNAL_TTL_SECONDS}s TTL)"
        else:
            src_key = next((k for k, v in CHAINS.items() if v["name"] == sig["source_chain"]), None)
            dst_key = next((k for k, v in CHAINS.items() if v["name"] == sig["target_chain"]), None)
            tok = sig["token_symbol"]

            if not src_key or not dst_key:
                reason = "Chain configuration unavailable"
            else:
                src_pool = (chain_pools.get(src_key) or {}).get(tok)
                dst_pool = (chain_pools.get(dst_key) or {}).get(tok)
                if not src_pool or not dst_pool:
                    reason = "Live DEX pool feed unavailable on re-validation"
                else:
                    recheck = await evaluate_full_cycle_route(
                        client, tok, src_key, dst_key, src_pool, dst_pool, sig["investment_usd"]
                    )
                    if not recheck.get("liquidity_ok"):
                        reason = recheck.get("reason") or "Pool/bridge liquidity dropped below safety minimum"
                    elif recheck["net_profit_pct"] < settings.MIN_NET_PROFIT_PCT:
                        reason = (
                            f"Spread/Fee shift: Net Profit dropped to {recheck['net_profit_pct']:.2f}% "
                            f"(min {settings.MIN_NET_PROFIT_PCT:.2f}%) | Fees: ${recheck['total_fees_usd']:.2f}"
                        )

        if reason:
            update_signal_status(sig["id"], "INVALIDATED", invalidation_reason=reason)
            log_invalidation(sig["id"], sig["pair"], sig["route_path"], reason, sig["net_profit_pct"])
            await send_invalidation_alert(client, sig, reason)
            invalidated_count += 1

    return invalidated_count


async def execute_hitl_approval(client: httpx.AsyncClient, signal_id: str, actor: str) -> Dict[str, Any]:
    sig = get_signal(signal_id)
    if not sig:
        return {"ok": False, "error": "Signal not found"}
    if sig["status"] != "PENDING_APPROVAL":
        return {"ok": False, "error": f"Signal already {sig['status']}"}

    if time.time() > sig["expires_at"]:
        reason = "Expired before HITL approval"
        update_signal_status(signal_id, "INVALIDATED", invalidation_reason=reason)
        log_invalidation(signal_id, sig["pair"], sig["route_path"], reason, sig["net_profit_pct"])
        await send_invalidation_alert(client, sig, reason)
        return {"ok": False, "error": reason}

    src_key = next((k for k, v in CHAINS.items() if v["name"] == sig["source_chain"]), None)
    dst_key = next((k for k, v in CHAINS.items() if v["name"] == sig["target_chain"]), None)
    if src_key and dst_key:
        pools = await asyncio.gather(
            fetch_dexscreener_chain_pools(client, src_key),
            fetch_dexscreener_chain_pools(client, dst_key),
        )
        src_pool = pools[0].get(sig["token_symbol"])
        dst_pool = pools[1].get(sig["token_symbol"])
        if src_pool and dst_pool:
            recheck = await evaluate_full_cycle_route(
                client, sig["token_symbol"], src_key, dst_key, src_pool, dst_pool, sig["investment_usd"]
            )
            if not recheck.get("liquidity_ok") or recheck["net_profit_pct"] < settings.MIN_NET_PROFIT_PCT:
                reason = recheck.get("reason") or "Setup no longer profitable on final execution check"
                update_signal_status(signal_id, "INVALIDATED", invalidation_reason=reason)
                log_invalidation(signal_id, sig["pair"], sig["route_path"], reason, recheck["net_profit_pct"])
                await send_invalidation_alert(client, sig, reason)
                return {"ok": False, "error": reason}

    note = (
        f"Approved by {actor}. Verified Li.Fi/Jupiter route payloads ready for "
        f"{'wallet execution' if settings.EVM_WALLET_ADDRESS else 'manual execution'}."
    )
    update_signal_status(signal_id, "APPROVED", execution_note=note)
    await remove_inline_buttons(client, sig.get("tg_msg_id"))
    await send_telegram_notice(
        client,
        f"\u2705 <b>SIGNAL APPROVED ({actor})</b>\n"
        f"<b>ID:</b> <code>{signal_id}</code> | <b>{sig['pair']}</b>\n"
        f"<b>Est. Net Profit:</b> +${sig['net_profit_usd']:.2f} (+{sig['net_profit_pct']:.2f}%)\n"
        f"<i>{note}</i>",
    )
    return {"ok": True, "status": "APPROVED", "note": note}


async def execute_hitl_rejection(client: httpx.AsyncClient, signal_id: str, actor: str) -> Dict[str, Any]:
    sig = get_signal(signal_id)
    if not sig:
        return {"ok": False, "error": "Signal not found"}
    if sig["status"] != "PENDING_APPROVAL":
        return {"ok": False, "error": f"Signal already {sig['status']}"}

    note = f"Rejected by {actor}"
    update_signal_status(signal_id, "REJECTED", execution_note=note)
    await remove_inline_buttons(client, sig.get("tg_msg_id"))
    await send_telegram_notice(
        client, f"\u274c <b>SIGNAL REJECTED ({actor})</b>: <code>{signal_id}</code> ({sig['pair']})"
    )
    return {"ok": True, "status": "REJECTED"}


async def run_scan_cycle() -> Dict[str, Any]:
    if _SCAN_LOCK.locked():
        return {"ok": False, "message": "Scan already in progress"}

    async with _SCAN_LOCK:
        t0 = time.perf_counter()
        cycle_id = uuid.uuid4().hex[:8].upper()
        ENGINE_STATE["cycle_id"] = cycle_id
        ENGINE_STATE["last_error"] = None
        ENGINE_STATE["bybit_enabled"] = bool(settings.BYBIT_API_KEY)
        ENGINE_STATE["wallet_evm_configured"] = bool(settings.EVM_WALLET_ADDRESS)
        ENGINE_STATE["wallet_sol_configured"] = bool(settings.SOL_WALLET_ADDRESS)

        async with httpx.AsyncClient() as client:
            try:
                ENGINE_STATE["stage"] = "SCANNING CHAINS"
                ENGINE_STATE["stage_detail"] = "Querying DexScreener pools, RPC health & Bybit Spot across 7 chains"

                chain_keys = list(CHAINS.keys())
                pool_tasks = [fetch_dexscreener_chain_pools(client, ck) for ck in chain_keys]
                pool_results, rpc_health, bybit_tickers = await asyncio.gather(
                    asyncio.gather(*pool_tasks), check_rpc_health(client), fetch_bybit_tickers(client),
                )

                chain_pools: Dict[str, Dict[str, Dict[str, Any]]] = dict(zip(chain_keys, pool_results))
                ENGINE_STATE["chains_online"] = sum(1 for v in rpc_health.values() if v.get("status") == "ONLINE")

                inval_count = await revalidate_pending_signals(client, chain_pools)
                ENGINE_STATE["signals_invalidated"] += inval_count

                candidates: List[Tuple[float, str, str, str, Dict[str, Any], Dict[str, Any]]] = []
                for sym, tok_cfg in TRACKED_TOKENS.items():
                    avail = [ck for ck in tok_cfg["chains"] if sym in (chain_pools.get(ck) or {})]
                    for src_ck in avail:
                        for dst_ck in avail:
                            if src_ck == dst_ck:
                                continue
                            src_p, dst_p = chain_pools[src_ck][sym], chain_pools[dst_ck][sym]
                            raw_spread = ((dst_p["price_usd"] - src_p["price_usd"]) / src_p["price_usd"]) * 100.0
                            if 0.40 <= raw_spread <= 25.0:
                                candidates.append((raw_spread, sym, src_ck, dst_ck, src_p, dst_p))

                candidates.sort(key=lambda x: x[0], reverse=True)
                top_candidates = candidates[:5]

                ENGINE_STATE["stage"] = "LIQUIDITY & FEE CHECK"
                ENGINE_STATE["stage_detail"] = f"Quoting {len(top_candidates)} live routes via LI.FI & Jupiter"

                evaluated_rows: List[Dict[str, Any]] = []
                qualified_routes: List[Dict[str, Any]] = []
                for _, sym, src_ck, dst_ck, src_p, dst_p in top_candidates:
                    await asyncio.sleep(0.35)
                    res = await evaluate_full_cycle_route(
                        client, sym, src_ck, dst_ck, src_p, dst_p, settings.INVESTMENT_USD
                    )
                    res["cycle_id"] = cycle_id
                    evaluated_rows.append(res)
                    if res.get("ok") and res.get("qualified"):
                        qualified_routes.append(res)

                if not evaluated_rows and candidates:
                    for raw_s, sym, src_ck, dst_ck, src_p, dst_p in candidates[:4]:
                        evaluated_rows.append({
                            "cycle_id": cycle_id, "pair": f"{sym}/USDC",
                            "source_chain": CHAINS[src_ck]["name"], "target_chain": CHAINS[dst_ck]["name"],
                            "source_dex": src_p["dex_id"].upper(), "bridge_portal": "MONITORED",
                            "target_dex": dst_p["dex_id"].upper(),
                            "route_path": f"{CHAINS[src_ck]['name']} -> {CHAINS[dst_ck]['name']}",
                            "investment_usd": settings.INVESTMENT_USD, "gross_spread_pct": round(raw_s, 3),
                            "swap_fee_usd": 0.0, "bridge_fee_usd": 0.0, "gas_fee_usd": 0.0,
                            "slippage_usd": 0.0, "total_fees_usd": 0.0, "net_profit_usd": 0.0,
                            "net_profit_pct": 0.0, "source_liq_usd": src_p["liquidity_usd"],
                            "target_liq_usd": dst_p["liquidity_usd"], "liquidity_ok": True,
                            "verdict": "BELOW_THRESHOLD", "reason": "Gross spread below quote threshold",
                        })

                insert_scanned_routes(evaluated_rows)
                ENGINE_STATE["routes_evaluated"] += len(evaluated_rows)

                emitted_now = 0
                for q in qualified_routes:
                    if has_active_pending_for_route(q["pair"], q["source_chain"], q["target_chain"]):
                        continue
                    ENGINE_STATE["stage"] = "GROQ AI VALIDATING"
                    ENGINE_STATE["stage_detail"] = f"Assessing MEV, bridge & slippage risk for {q['pair']}"
                    verdict = await validate_route_with_groq(
                        client, q["pair"], q["route_path"], q["investment_usd"],
                        q["gross_spread_pct"], q["total_fees_usd"], q["net_profit_usd"],
                        q["net_profit_pct"], q["source_liq_usd"], q["target_liq_usd"], q["bridge_portal"],
                    )
                    now = time.time()
                    sig_id = f"SLG-{uuid.uuid4().hex[:6].upper()}"
                    signal_obj = {
                        "id": sig_id, "pair": q["pair"], "token_symbol": q["token_symbol"],
                        "source_chain": q["source_chain"], "target_chain": q["target_chain"],
                        "source_dex": q["source_dex"], "bridge_portal": q["bridge_portal"],
                        "target_dex": q["target_dex"], "route_path": q["route_path"],
                        "investment_usd": q["investment_usd"], "gross_spread_pct": q["gross_spread_pct"],
                        "swap_fee_usd": q["swap_fee_usd"], "bridge_fee_usd": q["bridge_fee_usd"],
                        "gas_fee_usd": q["gas_fee_usd"], "slippage_usd": q["slippage_usd"],
                        "total_fees_usd": q["total_fees_usd"], "net_profit_usd": q["net_profit_usd"],
                        "net_profit_pct": q["net_profit_pct"], "source_liq_usd": q["source_liq_usd"],
                        "bridge_liq_status": q["bridge_liq_status"], "target_liq_usd": q["target_liq_usd"],
                        "liquidity_status": "VERIFIED", "groq_verdict": verdict,
                        "tx_preview_json": json.dumps(q.get("tx_preview") or {}),
                        "status": "PENDING_APPROVAL", "tg_msg_id": None,
                        "invalidation_reason": None, "execution_note": "Awaiting HITL approval",
                        "created_at": now, "updated_at": now, "expires_at": now + settings.SIGNAL_TTL_SECONDS,
                    }
                    ENGINE_STATE["stage"] = "SENT TO TELEGRAM"
                    ENGINE_STATE["stage_detail"] = f"Dispatching {sig_id} ({q['pair']}) to Telegram HITL"
                    signal_obj["tg_msg_id"] = await send_telegram_signal(client, signal_obj)
                    upsert_signal(signal_obj)
                    emitted_now += 1
                    ENGINE_STATE["signals_emitted"] += 1

                pending_after = get_signals(limit=10, status="PENDING_APPROVAL")
                if emitted_now > 0 or pending_after:
                    ENGINE_STATE["stage"] = "SENT TO TELEGRAM"
                    ENGINE_STATE["stage_detail"] = f"{len(pending_after)} signal(s) awaiting HITL approval"
                elif inval_count > 0:
                    ENGINE_STATE["stage"] = "INVALIDATED / RETURNED"
                    ENGINE_STATE["stage_detail"] = f"{inval_count} stale setup(s) auto-invalidated"
                else:
                    ENGINE_STATE["stage"] = "SCANNING CHAINS"
                    ENGINE_STATE["stage_detail"] = (
                        f"Cycle {cycle_id} complete: {len(evaluated_rows)} routes checked, "
                        f"min net profit {settings.MIN_NET_PROFIT_PCT:.1f}%"
                    )

                now_ts = time.time()
                ENGINE_STATE["last_scan_at"] = now_ts
                ENGINE_STATE["next_scan_at"] = now_ts + settings.SCAN_INTERVAL_SECONDS
                ENGINE_STATE["scan_duration_sec"] = round(time.perf_counter() - t0, 2)
                return {
                    "ok": True, "cycle_id": cycle_id, "routes_evaluated": len(evaluated_rows),
                    "signals_emitted": emitted_now, "signals_invalidated": inval_count,
                    "bybit_pairs_live": len(bybit_tickers),
                }
            except Exception as exc:
                ENGINE_STATE["last_error"] = str(exc)
                ENGINE_STATE["stage"] = "SCANNING CHAINS"
                ENGINE_STATE["stage_detail"] = f"Recovered from scan error: {exc}"
                return {"ok": False, "error": str(exc)}
