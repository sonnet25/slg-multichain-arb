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
    fetch_dexscreener_chain_multi_pools, fetch_dynamic_boosted_by_chain, fetch_jupiter_quote,
    fetch_kyberswap_quote, fetch_lifi_quote, fetch_paraswap_quote,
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
    dec_in = cfg["usdc"]["decimals"] if tok_in.lower() == cfg["usdc"]["address"].lower() else 18
    ps = await fetch_paraswap_quote(client, cfg["lifi_id"], tok_in, tok_out, dec_in, dec_out, amount_raw)
    if ps:
        out_raw = str(ps["destAmount"])
        out_human = int(out_raw) / (10 ** dec_out)
        ref_usd = out_human if tok_out.lower() == cfg["usdc"]["address"].lower() else usd_notional
        return {
            "out_raw": out_raw, "out_human": out_human, "dex": "PARASWAP",
            "swap_fee_usd": round(ref_usd * 0.002, 4), "gas_fee_usd": round(float(ps.get("gasCostUSD") or 0.05), 4),
            "slip_usd": round(ref_usd * 0.003, 4), "has_tx": True,
        }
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


async def _erc20_decimals(client: httpx.AsyncClient, chain_key: str, token_addr: str) -> int:
    if CHAINS[chain_key]["type"] != "EVM":
        return 6
    try:
        url = getattr(settings, CHAINS[chain_key]["rpc_attr"], "")
        r = await client.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "eth_call", "params": [{"to": token_addr, "data": "0x313ce567"}, "latest"]}, timeout=httpx.Timeout(4.0))
        val = int(r.json().get("result") or "0x12", 16)
        return val if 0 < val <= 18 else 18
    except Exception:
        return 18


async def evaluate_same_chain_multidex(
    client: httpx.AsyncClient, token_symbol: str, chain_key: str,
    src_pool: Dict[str, Any], dst_pool: Dict[str, Any], investment_usd: float,
) -> Dict[str, Any]:
    cfg = CHAINS[chain_key]
    tok_cfg = (TRACKED_TOKENS.get(token_symbol, {}).get("chains") or {}).get(chain_key)
    tok_addr = tok_cfg["address"] if tok_cfg else src_pool["address"]
    tok_dec = tok_cfg["decimals"] if tok_cfg else await _erc20_decimals(client, chain_key, tok_addr)
    wallet = _wallet_for_chain(chain_key)
    src_liq, dst_liq = float(src_pool["liquidity_usd"]), float(dst_pool["liquidity_usd"])
    gross_pct = ((dst_pool["price_usd"] - src_pool["price_usd"]) / src_pool["price_usd"]) * 100.0
    src_dex, dst_dex = src_pool["dex_id"].upper(), dst_pool["dex_id"].upper()
    path = f"[{cfg['name']} / {wallet[:6]}..{wallet[-4:]}] -> [{src_dex}] -> [SAME-CHAIN] -> [{dst_dex}]"

    usdc_raw = str(int(investment_usd * (10 ** cfg["usdc"]["decimals"])))
    leg1 = await _quote_swap_leg(client, chain_key, cfg["usdc"]["address"], tok_addr, tok_dec, usdc_raw, wallet, src_dex, investment_usd)
    if not leg1:
        return _fail_route(f"{token_symbol}/USDC", cfg["name"], cfg["name"], src_dex, "SAME-CHAIN", dst_dex, path, investment_usd, gross_pct, src_liq, dst_liq, "QUOTE_FAILED", "No aggregator route")
    gas_fee = round(leg1["gas_fee_usd"] * 2.0, 4)
    swap_fee = round(investment_usd * 0.002, 4)
    slip_usd = round(investment_usd * ((investment_usd / max(1.0, src_liq)) + (investment_usd / max(1.0, dst_liq)) + 0.0005), 4)
    total_fees = round(swap_fee + gas_fee + slip_usd, 4)
    net_profit_usd = round((investment_usd * (gross_pct / 100.0)) - total_fees, 4)
    net_profit_pct = round((net_profit_usd / investment_usd) * 100.0, 3)
    qualified = net_profit_pct >= settings.MIN_NET_PROFIT_PCT

    return {
        "ok": True, "qualified": qualified, "token_symbol": token_symbol, "pair": f"{token_symbol}/USDC",
        "source_chain": cfg["name"], "target_chain": cfg["name"],
        "source_dex": src_dex, "bridge_portal": "SAME-CHAIN ($0 FEE)", "target_dex": dst_dex,
        "route_path": path, "investment_usd": investment_usd, "gross_spread_pct": round(gross_pct, 3),
        "swap_fee_usd": swap_fee, "bridge_fee_usd": 0.0, "gas_fee_usd": gas_fee, "slippage_usd": slip_usd,
        "total_fees_usd": total_fees, "net_profit_usd": net_profit_usd, "net_profit_pct": net_profit_pct,
        "source_liq_usd": round(src_liq, 2), "bridge_liq_status": "SAME-CHAIN ATOMIC",
        "target_liq_usd": round(dst_liq, 2), "liquidity_ok": True,
        "verdict": "QUALIFIED" if qualified else "BELOW_THRESHOLD",
        "reason": "" if qualified else f"Net {net_profit_pct:.2f}% < {settings.MIN_NET_PROFIT_PCT:.2f}%",
        "tx_preview": {"tok_addr": tok_addr, "tok_decimals": tok_dec},
    }


async def evaluate_cex_dex_route(
    client: httpx.AsyncClient, token_symbol: str, chain_key: str,
    dex_pool: Dict[str, Any], bybit_tick: Dict[str, float], investment_usd: float,
) -> Dict[str, Any]:
    cfg = CHAINS[chain_key]
    tok = TRACKED_TOKENS[token_symbol]["chains"][chain_key]
    wallet = _wallet_for_chain(chain_key)
    dex_liq, dex_px = float(dex_pool["liquidity_usd"]), float(dex_pool["price_usd"])
    buy_dex_side = bybit_tick["bid"] > dex_px

    if buy_dex_side:
        gross_pct = ((bybit_tick["bid"] - dex_px) / dex_px) * 100.0
        usdc_raw = str(int(investment_usd * (10 ** cfg["usdc"]["decimals"])))
        leg1 = await _quote_swap_leg(client, chain_key, cfg["usdc"]["address"], tok["address"], tok["decimals"], usdc_raw, wallet, dex_pool["dex_id"].upper(), investment_usd)
        if not leg1:
            return _fail_route(f"{token_symbol}/USDC", cfg["name"], "Bybit", dex_pool["dex_id"].upper(), "BYBIT DEPOSIT", "BYBIT SPOT", f"{cfg['name']} -> Bybit", investment_usd, gross_pct, dex_liq, 500000.0, "QUOTE_FAILED", "DEX quote failed")
        gross_out = leg1["out_human"] * bybit_tick["bid"]
        cex_fee = round(gross_out * 0.001, 4)
        gas_fee = round(leg1["gas_fee_usd"] * 2.0, 4)
        drift_usd = round(investment_usd * 0.0005, 4)
        net_out = gross_out - cex_fee - gas_fee - drift_usd
        swap_fee_info = leg1["swap_fee_usd"]
        src_c, dst_c, src_d, br, dst_d = cfg["name"], "Bybit CEX", leg1["dex"], "BYBIT DEPOSIT", "BYBIT SPOT"
    else:
        gross_pct = ((dex_px - bybit_tick["ask"]) / bybit_tick["ask"]) * 100.0
        toks_bought = (investment_usd * 0.999) / bybit_tick["ask"]
        tok_raw = str(int(toks_bought * (10 ** tok["decimals"])))
        leg2 = await _quote_swap_leg(client, chain_key, tok["address"], cfg["usdc"]["address"], cfg["usdc"]["decimals"], tok_raw, wallet, dex_pool["dex_id"].upper(), investment_usd)
        if not leg2:
            return _fail_route(f"{token_symbol}/USDC", "Bybit", cfg["name"], "BYBIT SPOT", "BYBIT WITHDRAW", dex_pool["dex_id"].upper(), f"Bybit -> {cfg['name']}", investment_usd, gross_pct, 500000.0, dex_liq, "QUOTE_FAILED", "DEX exit quote failed")
        cex_fee = round(investment_usd * 0.001, 4)
        wd_fee = 2.5 if chain_key == "ethereum" else 0.50
        gas_fee = round(leg2["gas_fee_usd"] + wd_fee, 4)
        drift_usd = round(investment_usd * 0.0005, 4)
        net_out = leg2["out_human"] - gas_fee - drift_usd
        swap_fee_info = leg2["swap_fee_usd"]
        src_c, dst_c, src_d, br, dst_d = "Bybit CEX", cfg["name"], "BYBIT SPOT", "BYBIT WITHDRAW", leg2["dex"]

    total_fees = round(cex_fee + gas_fee + drift_usd, 4)
    net_profit_usd = round(net_out - investment_usd, 4)
    net_profit_pct = round((net_profit_usd / investment_usd) * 100.0, 3)
    qualified = net_profit_pct >= settings.MIN_NET_PROFIT_PCT
    path = f"[{src_c}] -> [{src_d}] -> [{br}] -> [{dst_c}] -> [{dst_d}]"
    return {
        "ok": True, "qualified": qualified, "token_symbol": token_symbol, "pair": f"{token_symbol}/USDC",
        "source_chain": src_c, "target_chain": dst_c, "source_dex": src_d, "bridge_portal": br, "target_dex": dst_d,
        "route_path": path, "investment_usd": investment_usd, "gross_spread_pct": round(gross_pct, 3),
        "swap_fee_usd": round(swap_fee_info + cex_fee, 4), "bridge_fee_usd": 0.0, "gas_fee_usd": gas_fee, "slippage_usd": drift_usd,
        "total_fees_usd": round(total_fees + swap_fee_info, 4), "net_profit_usd": net_profit_usd, "net_profit_pct": net_profit_pct,
        "source_liq_usd": round(dex_liq, 2), "bridge_liq_status": "CEX-DEX DIRECT",
        "target_liq_usd": 500000.0, "liquidity_ok": True,
        "verdict": "QUALIFIED" if qualified else "BELOW_THRESHOLD",
        "reason": "" if qualified else f"Net {net_profit_pct:.2f}% < {settings.MIN_NET_PROFIT_PCT:.2f}%",
        "tx_preview": {"tok_addr": tok["address"], "tok_decimals": tok["decimals"]},
    }


async def revalidate_pending_signals(client: httpx.AsyncClient, chain_pools: Dict[str, Dict[str, Dict[str, Any]]]) -> int:
    pending = get_signals(limit=50, status="PENDING_APPROVAL")
    invalidated_count = 0
    now = time.time()
    for sig in pending:
        reason: Optional[str] = None
        if now > sig["expires_at"]:
            reason = f"Opportunity expired (> {settings.SIGNAL_TTL_SECONDS}s TTL)"
        elif "SAME-CHAIN" not in sig.get("bridge_portal", "") and "BYBIT" not in sig.get("bridge_portal", ""):
            src_key = next((k for k, v in CHAINS.items() if v["name"] == sig["source_chain"]), None)
            dst_key = next((k for k, v in CHAINS.items() if v["name"] == sig["target_chain"]), None)
            tok = sig["token_symbol"]
            if src_key and dst_key:
                sp, dp = (chain_pools.get(src_key) or {}).get(tok), (chain_pools.get(dst_key) or {}).get(tok)
                if not sp or not dp:
                    reason = "Live DEX pool unavailable"
                else:
                    rc = await evaluate_full_cycle_route(client, tok, src_key, dst_key, sp, dp, sig["investment_usd"])
                    if not rc.get("liquidity_ok") or rc["net_profit_pct"] < settings.MIN_NET_PROFIT_PCT:
                        reason = rc.get("reason") or f"Net Profit dropped to {rc['net_profit_pct']:.2f}%"
        if reason:
            update_signal_status(sig["id"], "INVALIDATED", invalidation_reason=reason)
            log_invalidation(sig["id"], sig["pair"], sig["route_path"], reason, sig["net_profit_pct"])
            await send_invalidation_alert(client, sig, reason)
            invalidated_count += 1
    return invalidated_count


async def execute_hitl_approval(client: httpx.AsyncClient, signal_id: str, actor: str) -> Dict[str, Any]:
    from backend.evm_executor import execute_signal_auto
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

    exec_res = await execute_signal_auto(client, sig)
    final_status = exec_res.get("status", "APPROVED")
    note = f"[{actor}] {exec_res.get('note', '')}"
    update_signal_status(signal_id, final_status, execution_note=note)
    await remove_inline_buttons(client, sig.get("tg_msg_id"))
    icon = "\U0001f680" if final_status == "EXECUTED" else "\u2705"
    await send_telegram_notice(
        client,
        f"{icon} <b>SIGNAL {final_status} ({actor})</b>\n"
        f"<b>ID:</b> <code>{signal_id}</code> | <b>{sig['pair']}</b>\n"
        f"<b>Est. Net:</b> +${sig['net_profit_usd']:.2f} (+{sig['net_profit_pct']:.2f}%)\n"
        f"<b>Details:</b> {exec_res.get('note', '')}",
    )
    return {"ok": True, "status": final_status, "note": note}


async def execute_hitl_rejection(client: httpx.AsyncClient, signal_id: str, actor: str) -> Dict[str, Any]:
    sig = get_signal(signal_id)
    if not sig:
        return {"ok": False, "error": "Signal not found"}
    if sig["status"] != "PENDING_APPROVAL":
        return {"ok": False, "error": f"Signal already {sig['status']}"}
    update_signal_status(signal_id, "REJECTED", execution_note=f"Rejected by {actor}")
    await remove_inline_buttons(client, sig.get("tg_msg_id"))
    await send_telegram_notice(client, f"❌ <b>SIGNAL REJECTED ({actor})</b>: <code>{signal_id}</code> ({sig['pair']})")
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
                ENGINE_STATE["stage_detail"] = "Scanning 16+ Dynamic Trending Tokens across Multi-DEX, Bybit & Bridges"

                chain_keys = list(CHAINS.keys())
                boosted_map = await fetch_dynamic_boosted_by_chain(client)
                multi_res, rpc_health, bybit_tickers = await asyncio.gather(
                    asyncio.gather(*(fetch_dexscreener_chain_multi_pools(client, ck, boosted_map.get(ck)) for ck in chain_keys)),
                    check_rpc_health(client), fetch_bybit_tickers(client),
                )

                chain_pools = {ck: res["best"] for ck, res in zip(chain_keys, multi_res)}
                by_dex_pools = {ck: res["by_dex"] for ck, res in zip(chain_keys, multi_res)}
                ENGINE_STATE["chains_online"] = sum(1 for v in rpc_health.values() if v.get("status") == "ONLINE")

                inval_count = await revalidate_pending_signals(client, chain_pools)
                ENGINE_STATE["signals_invalidated"] += inval_count

                min_liq = max(settings.MIN_POOL_LIQUIDITY_USD, settings.INVESTMENT_USD * 50.0)
                same_cands, cex_cands, cross_cands = [], [], []
                bridge_tokens = {"WETH", "WBTC"}
                bridge_evm = {"arbitrum", "base", "optimism", "polygon", "ethereum"}

                for ck in chain_keys:
                    for sym, dex_map in by_dex_pools[ck].items():
                        pools = [p for p in dex_map.values() if p["liquidity_usd"] >= min_liq and p["volume_24h_usd"] >= 20000]
                        for sp in pools:
                            for dp in pools:
                                if sp["dex_id"] != dp["dex_id"]:
                                    g = ((dp["price_usd"] - sp["price_usd"]) / sp["price_usd"]) * 100.0
                                    if 0.45 <= g <= 8.0:
                                        same_cands.append((g, sym, ck, sp, dp))

                for sym, tok_cfg in TRACKED_TOKENS.items():
                    bt = bybit_tickers.get(sym)
                    if bt:
                        for ck in tok_cfg["chains"]:
                            dp = (chain_pools.get(ck) or {}).get(sym)
                            if dp and dp["liquidity_usd"] >= min_liq and dp["volume_24h_usd"] >= 15000:
                                g = max(((bt["bid"] - dp["price_usd"]) / dp["price_usd"]) * 100.0, ((dp["price_usd"] - bt["ask"]) / bt["ask"]) * 100.0)
                                if 0.35 <= g <= 10.0:
                                    cex_cands.append((g, sym, ck, dp, bt))
                    if sym in bridge_tokens:
                        avail = [ck for ck in tok_cfg["chains"] if ck in bridge_evm and sym in (chain_pools.get(ck) or {})]
                        for sc in avail:
                            for dc in avail:
                                if sc != dc:
                                    sp, dp = chain_pools[sc][sym], chain_pools[dc][sym]
                                    g = ((dp["price_usd"] - sp["price_usd"]) / sp["price_usd"]) * 100.0
                                    if 0.60 <= g <= 12.0:
                                        cross_cands.append((g, sym, sc, dc, sp, dp))

                same_cands.sort(key=lambda x: x[0], reverse=True)
                cex_cands.sort(key=lambda x: x[0], reverse=True)
                cross_cands.sort(key=lambda x: x[0], reverse=True)

                ENGINE_STATE["stage"] = "LIQUIDITY & FEE CHECK"
                ENGINE_STATE["stage_detail"] = f"Quoting {len(same_cands[:5])} Same-Chain, {len(cex_cands[:4])} CEX-DEX, {len(cross_cands[:3])} Bridge"

                evaluated_rows, qualified_routes = [], []
                for _, sym, ck, sp, dp in same_cands[:5]:
                    res = await evaluate_same_chain_multidex(client, sym, ck, sp, dp, settings.INVESTMENT_USD)
                    res["cycle_id"] = cycle_id; evaluated_rows.append(res)
                    if res.get("ok") and res.get("qualified"): qualified_routes.append(res)

                for _, sym, ck, dp, bt in cex_cands[:4]:
                    await asyncio.sleep(0.2)
                    res = await evaluate_cex_dex_route(client, sym, ck, dp, bt, settings.INVESTMENT_USD)
                    res["cycle_id"] = cycle_id; evaluated_rows.append(res)
                    if res.get("ok") and res.get("qualified"): qualified_routes.append(res)

                for _, sym, sc, dc, sp, dp in cross_cands[:3]:
                    await asyncio.sleep(0.3)
                    res = await evaluate_full_cycle_route(client, sym, sc, dc, sp, dp, settings.INVESTMENT_USD)
                    res["cycle_id"] = cycle_id; evaluated_rows.append(res)
                    if res.get("ok") and res.get("qualified"): qualified_routes.append(res)

                insert_scanned_routes(evaluated_rows)
                ENGINE_STATE["routes_evaluated"] += len(evaluated_rows)

                emitted_now = 0
                for q in qualified_routes:
                    if has_active_pending_for_route(q["pair"], q["source_chain"], q["target_chain"]):
                        continue
                    ENGINE_STATE["stage"] = "GROQ AI VALIDATING"
                    ENGINE_STATE["stage_detail"] = f"Assessing MEV & slippage risk for {q['pair']}"
                    verdict = await validate_route_with_groq(
                        client, q["pair"], q["route_path"], q["investment_usd"], q["gross_spread_pct"],
                        q["total_fees_usd"], q["net_profit_usd"], q["net_profit_pct"],
                        q["source_liq_usd"], q["target_liq_usd"], q["bridge_portal"],
                    )
                    now = time.time()
                    sig_id = f"SLG-{uuid.uuid4().hex[:6].upper()}"
                    sig_obj = {
                        "id": sig_id, "pair": q["pair"], "token_symbol": q["token_symbol"],
                        "source_chain": q["source_chain"], "target_chain": q["target_chain"],
                        "source_dex": q["source_dex"], "bridge_portal": q["bridge_portal"], "target_dex": q["target_dex"],
                        "route_path": q["route_path"], "investment_usd": q["investment_usd"],
                        "gross_spread_pct": q["gross_spread_pct"], "swap_fee_usd": q["swap_fee_usd"],
                        "bridge_fee_usd": q["bridge_fee_usd"], "gas_fee_usd": q["gas_fee_usd"],
                        "slippage_usd": q["slippage_usd"], "total_fees_usd": q["total_fees_usd"],
                        "net_profit_usd": q["net_profit_usd"], "net_profit_pct": q["net_profit_pct"],
                        "source_liq_usd": q["source_liq_usd"], "bridge_liq_status": q["bridge_liq_status"],
                        "target_liq_usd": q["target_liq_usd"], "liquidity_status": "VERIFIED",
                        "groq_verdict": verdict, "tx_preview_json": json.dumps(q.get("tx_preview") or {}), "status": "PENDING_APPROVAL",
                        "tg_msg_id": None, "invalidation_reason": None, "execution_note": "Awaiting HITL approval",
                        "created_at": now, "updated_at": now, "expires_at": now + settings.SIGNAL_TTL_SECONDS,
                    }
                    ENGINE_STATE["stage"] = "SENT TO TELEGRAM"
                    ENGINE_STATE["stage_detail"] = f"Dispatching {sig_id} ({q['pair']}) to Telegram"
                    sig_obj["tg_msg_id"] = await send_telegram_signal(client, sig_obj)
                    upsert_signal(sig_obj)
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
                    ENGINE_STATE["stage_detail"] = f"Cycle {cycle_id}: {len(evaluated_rows)} routes (V3 Dynamic), min {settings.MIN_NET_PROFIT_PCT:.2f}%"

                now_ts = time.time()
                ENGINE_STATE["last_scan_at"] = now_ts
                ENGINE_STATE["next_scan_at"] = now_ts + settings.SCAN_INTERVAL_SECONDS
                ENGINE_STATE["scan_duration_sec"] = round(time.perf_counter() - t0, 2)
                return {"ok": True, "cycle_id": cycle_id, "routes_evaluated": len(evaluated_rows), "signals_emitted": emitted_now}
            except Exception as exc:
                ENGINE_STATE["last_error"] = str(exc)
                ENGINE_STATE["stage"] = "SCANNING CHAINS"
                ENGINE_STATE["stage_detail"] = f"Recovered: {exc}"
                return {"ok": False, "error": str(exc)}
