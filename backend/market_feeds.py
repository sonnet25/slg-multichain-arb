import hashlib
import hmac
import time
from typing import Any, Dict, List, Optional
import httpx

from backend.config import CHAINS, TRACKED_TOKENS, settings

HTTP_TIMEOUT = httpx.Timeout(12.0, connect=6.0)


async def fetch_dexscreener_chain_pools(client: httpx.AsyncClient, chain_key: str) -> Dict[str, Dict[str, Any]]:
    chain_cfg = CHAINS[chain_key]
    ds_chain = chain_cfg["dexscreener_id"]
    addr_to_sym: Dict[str, str] = {}
    addresses: List[str] = []

    for sym, tok_cfg in TRACKED_TOKENS.items():
        if chain_key in tok_cfg["chains"]:
            addr = tok_cfg["chains"][chain_key]["address"]
            addr_to_sym[addr.lower()] = sym
            addresses.append(addr)

    if not addresses:
        return {}

    url = f"https://api.dexscreener.com/tokens/v1/{ds_chain}/{','.join(addresses)}"
    best_pools: Dict[str, Dict[str, Any]] = {}

    try:
        resp = await client.get(url, timeout=HTTP_TIMEOUT)
        if resp.status_code != 200:
            return {}
        pairs = resp.json()
        if not isinstance(pairs, list):
            return {}

        for p in pairs:
            base = p.get("baseToken") or {}
            sym = addr_to_sym.get((base.get("address") or "").lower())
            if not sym:
                continue
            liq_usd = float((p.get("liquidity") or {}).get("usd") or 0.0)
            price_usd = float(p.get("priceUsd") or 0.0)
            vol_24h = float((p.get("volume") or {}).get("h24") or 0.0)
            if price_usd <= 0 or liq_usd <= 0:
                continue
            prev = best_pools.get(sym)
            if prev is None or liq_usd > prev["liquidity_usd"]:
                best_pools[sym] = {
                    "symbol": sym,
                    "chain": chain_key,
                    "dex_id": str(p.get("dexId") or "unknown"),
                    "pair_address": str(p.get("pairAddress") or ""),
                    "quote_symbol": str((p.get("quoteToken") or {}).get("symbol") or ""),
                    "price_usd": price_usd,
                    "liquidity_usd": liq_usd,
                    "volume_24h_usd": vol_24h,
                }
    except Exception:
        return {}

    return best_pools



VALID_QUOTES = {"USDC", "USDT", "WETH", "ETH", "SOL", "WSOL", "WBNB", "BNB", "POL", "WMATIC"}

async def fetch_dexscreener_chain_multi_pools(client: httpx.AsyncClient, chain_key: str) -> Dict[str, Any]:
    chain_cfg = CHAINS[chain_key]
    ds_chain = chain_cfg["dexscreener_id"]
    addr_to_sym: Dict[str, str] = {}
    addresses: List[str] = []
    for sym, tok_cfg in TRACKED_TOKENS.items():
        if chain_key in tok_cfg["chains"]:
            addr = tok_cfg["chains"][chain_key]["address"]
            addr_to_sym[addr.lower()] = sym
            addresses.append(addr)
    if not addresses:
        return {"best": {}, "by_dex": {}}

    url = f"https://api.dexscreener.com/tokens/v1/{ds_chain}/{','.join(addresses)}"
    best_pools: Dict[str, Dict[str, Any]] = {}
    by_dex: Dict[str, Dict[str, Dict[str, Any]]] = {}
    try:
        resp = await client.get(url, timeout=HTTP_TIMEOUT)
        if resp.status_code != 200:
            return {"best": {}, "by_dex": {}}
        pairs = resp.json()
        if not isinstance(pairs, list):
            return {"best": {}, "by_dex": {}}
        for p in pairs:
            base = p.get("baseToken") or {}
            sym = addr_to_sym.get((base.get("address") or "").lower())
            if not sym:
                continue
            quote_sym = str((p.get("quoteToken") or {}).get("symbol") or "").upper()
            if quote_sym not in VALID_QUOTES:
                continue
            liq_usd = float((p.get("liquidity") or {}).get("usd") or 0.0)
            price_usd = float(p.get("priceUsd") or 0.0)
            vol_24h = float((p.get("volume") or {}).get("h24") or 0.0)
            dex_id = str(p.get("dexId") or "unknown").lower()
            if price_usd <= 0 or liq_usd < 15000 or vol_24h < 5000:
                continue
            pool_obj = {
                "symbol": sym, "chain": chain_key, "dex_id": dex_id,
                "pair_address": str(p.get("pairAddress") or ""), "quote_symbol": quote_sym,
                "price_usd": price_usd, "liquidity_usd": liq_usd, "volume_24h_usd": vol_24h,
            }
            prev = best_pools.get(sym)
            if prev is None or liq_usd > prev["liquidity_usd"]:
                best_pools[sym] = pool_obj
            sym_map = by_dex.setdefault(sym, {})
            prev_dex = sym_map.get(dex_id)
            if prev_dex is None or liq_usd > prev_dex["liquidity_usd"]:
                sym_map[dex_id] = pool_obj
    except Exception:
        return {"best": {}, "by_dex": {}}
    return {"best": best_pools, "by_dex": by_dex}

async def fetch_lifi_quote(
    client: httpx.AsyncClient,
    from_chain_id: int,
    to_chain_id: int,
    from_token: str,
    to_token: str,
    from_amount_raw: str,
    from_address: str,
    to_address: Optional[str] = None,
    slippage: float = 0.005,
) -> Optional[Dict[str, Any]]:
    import asyncio
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if settings.LIFI_API_KEY:
        headers["x-lifi-api-key"] = settings.LIFI_API_KEY

    body: Dict[str, Any] = {
        "fromChainId": from_chain_id,
        "toChainId": to_chain_id,
        "fromTokenAddress": from_token,
        "toTokenAddress": to_token,
        "fromAmount": from_amount_raw,
        "fromAddress": settings.QUOTE_FALLBACK_SOL if from_chain_id == 1151111081099710 else settings.QUOTE_FALLBACK_EVM,
        "options": {"slippage": slippage, "order": "CHEAPEST", "maxPriceImpact": 0.05},
    }

    for attempt in range(2):
        try:
            resp = await client.post("https://li.quest/v1/advanced/routes", json=body, headers=headers, timeout=HTTP_TIMEOUT)
            if resp.status_code == 429 and attempt == 0:
                await asyncio.sleep(1.2)
                continue
            if resp.status_code == 200:
                routes = resp.json().get("routes") or []
                if routes:
                    r = routes[0]
                    steps = r.get("steps") or []
                    tools = "+".join(dict.fromkeys(str(s.get("tool") or "").upper() for s in steps if s.get("tool"))) or "LI.FI"
                    fee_costs, gas_costs = [], []
                    for s in steps:
                        est = s.get("estimate") or {}
                        fee_costs.extend(est.get("feeCosts") or [])
                        gas_costs.extend(est.get("gasCosts") or [])
                    if not gas_costs and r.get("gasCostUSD"):
                        gas_costs = [{"amountUSD": str(r.get("gasCostUSD"))}]
                    to_amt = str(r.get("toAmount") or (steps[-1].get("estimate") or {}).get("toAmount") or "")
                    to_min = str(r.get("toAmountMin") or (steps[-1].get("estimate") or {}).get("toAmountMin") or to_amt)
                    if to_amt:
                        return {"tool": tools, "estimate": {"toAmount": to_amt, "toAmountMin": to_min, "feeCosts": fee_costs, "gasCosts": gas_costs}, "transactionRequest": None}
        except Exception:
            pass
        break

    sim_addr = settings.QUOTE_FALLBACK_SOL if from_chain_id == 1151111081099710 else settings.QUOTE_FALLBACK_EVM
    params: Dict[str, Any] = {
        "fromChain": str(from_chain_id), "toChain": str(to_chain_id),
        "fromToken": from_token, "toToken": to_token,
        "fromAmount": from_amount_raw, "fromAddress": sim_addr,
        "slippage": str(slippage), "order": "CHEAPEST", "maxPriceImpact": "0.05", "skipSimulation": "true",
    }
    try:
        resp = await client.get("https://li.quest/v1/quote", params=params, headers=headers, timeout=HTTP_TIMEOUT)
        if resp.status_code == 200:
            data = resp.json()
            est = data.get("estimate")
            if est and est.get("toAmount"):
                return data
    except Exception:
        pass
    return None


async def fetch_jupiter_quote(
    client: httpx.AsyncClient,
    input_mint: str,
    output_mint: str,
    amount_raw: str,
    slippage_bps: int = 50,
) -> Optional[Dict[str, Any]]:
    endpoints = [f"{settings.JUPITER_API_URL}/quote", "https://lite-api.jup.ag/swap/v1/quote"]
    params = {"inputMint": input_mint, "outputMint": output_mint, "amount": amount_raw, "slippageBps": str(slippage_bps)}

    for url in dict.fromkeys(endpoints):
        try:
            resp = await client.get(url, params=params, timeout=HTTP_TIMEOUT)
            if resp.status_code == 200:
                data = resp.json()
                if data.get("outAmount"):
                    return data
        except Exception:
            continue
    return None



async def fetch_paraswap_quote(
    client: httpx.AsyncClient,
    chain_id: int,
    token_in: str,
    token_out: str,
    dec_in: int,
    dec_out: int,
    amount_raw: str,
) -> Optional[Dict[str, Any]]:
    try:
        resp = await client.get(
            "https://api.paraswap.io/prices",
            params={
                "srcToken": token_in, "destToken": token_out, "amount": amount_raw,
                "srcDecimals": str(dec_in), "destDecimals": str(dec_out),
                "network": str(chain_id), "side": "SELL", "version": "6.2",
            },
            timeout=HTTP_TIMEOUT,
        )
        if resp.status_code != 200:
            return None
        pr = resp.json().get("priceRoute")
        return pr if pr and pr.get("destAmount") else None
    except Exception:
        return None

async def fetch_bybit_tickers(client: httpx.AsyncClient) -> Dict[str, Dict[str, float]]:
    wanted = {cfg["bybit_symbol"]: sym for sym, cfg in TRACKED_TOKENS.items() if cfg.get("bybit_symbol")}
    wanted.update({"1000PEPEUSDT": "PEPE", "1000BONKUSDT": "BONK"})
    out: Dict[str, Dict[str, float]] = {}
    try:
        resp = await client.get("https://api.bybit.com/v5/market/tickers", params={"category": "spot"}, timeout=HTTP_TIMEOUT)
        if resp.status_code != 200:
            return out
        for item in (resp.json().get("result") or {}).get("list") or []:
            bsym = str(item.get("symbol") or "")
            if bsym in wanted:
                div = 1000.0 if bsym.startswith("1000") else 1.0
                bid = float(item.get("bid1Price") or 0.0) / div
                ask = float(item.get("ask1Price") or 0.0) / div
                last = float(item.get("lastPrice") or 0.0) / div
                if bid > 0 and ask > 0:
                    out[wanted[bsym]] = {"bid": bid, "ask": ask, "last": last, "mid": (bid + ask) / 2.0, "symbol": bsym}
    except Exception:
        pass
    return out


async def fetch_bybit_usdt_balance(client: httpx.AsyncClient) -> Optional[float]:
    if not settings.BYBIT_API_KEY or not settings.BYBIT_API_SECRET:
        return None
    ts = str(int(time.time() * 1000))
    recv_window = "5000"
    query = "accountType=UNIFIED&coin=USDT"
    payload = f"{ts}{settings.BYBIT_API_KEY}{recv_window}{query}"
    sig = hmac.new(settings.BYBIT_API_SECRET.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    headers = {
        "X-BAPI-API-KEY": settings.BYBIT_API_KEY, "X-BAPI-SIGN": sig,
        "X-BAPI-SIGN-TYPE": "2", "X-BAPI-TIMESTAMP": ts, "X-BAPI-RECV-WINDOW": recv_window,
    }
    try:
        resp = await client.get(f"https://api.bybit.com/v5/account/wallet-balance?{query}", headers=headers, timeout=HTTP_TIMEOUT)
        if resp.status_code != 200:
            return None
        acct_list = ((resp.json().get("result") or {}).get("list")) or []
        if not acct_list:
            return None
        for c in acct_list[0].get("coin") or []:
            if c.get("coin") == "USDT":
                return float(c.get("walletBalance") or 0.0)
    except Exception:
        return None
    return None


async def check_rpc_health(client: httpx.AsyncClient) -> Dict[str, Any]:
    results: Dict[str, Any] = {}
    for key, cfg in CHAINS.items():
        rpc_url = getattr(settings, cfg["rpc_attr"], "")
        if not rpc_url or "YOUR_KEY" in rpc_url:
            results[key] = {"chain": cfg["name"], "status": "RPC_NOT_CONFIGURED", "latency_ms": None, "gas_gwei": None, "wallet_native": None}
            continue
        t0 = time.perf_counter()
        try:
            if cfg["type"] == "EVM":
                r = await client.post(rpc_url, json={"jsonrpc": "2.0", "id": 1, "method": "eth_gasPrice", "params": []}, timeout=httpx.Timeout(5.0))
                latency = round((time.perf_counter() - t0) * 1000, 1)
                gas_wei = int(r.json().get("result", "0x0"), 16)
                bal_native = None
                if settings.EVM_WALLET_ADDRESS:
                    br = await client.post(rpc_url, json={"jsonrpc": "2.0", "id": 2, "method": "eth_getBalance", "params": [settings.EVM_WALLET_ADDRESS, "latest"]}, timeout=httpx.Timeout(5.0))
                    bal_native = round(int(br.json().get("result", "0x0"), 16) / 1e18, 6)
                results[key] = {
                    "chain": cfg["name"], "status": "ONLINE" if gas_wei > 0 else "DEGRADED",
                    "latency_ms": latency, "gas_gwei": round(gas_wei / 1e9, 4),
                    "wallet_native": bal_native, "native_symbol": cfg["native_symbol"],
                }
            else:
                r = await client.post(rpc_url, json={"jsonrpc": "2.0", "id": 1, "method": "getSlot", "params": []}, timeout=httpx.Timeout(5.0))
                latency = round((time.perf_counter() - t0) * 1000, 1)
                slot = r.json().get("result")
                bal_sol = None
                if settings.SOL_WALLET_ADDRESS:
                    br = await client.post(rpc_url, json={"jsonrpc": "2.0", "id": 2, "method": "getBalance", "params": [settings.SOL_WALLET_ADDRESS]}, timeout=httpx.Timeout(5.0))
                    bal_sol = round((((br.json().get("result") or {}).get("value")) or 0) / 1e9, 6)
                results[key] = {
                    "chain": cfg["name"], "status": "ONLINE" if slot else "DEGRADED",
                    "latency_ms": latency, "slot": slot, "wallet_native": bal_sol, "native_symbol": "SOL",
                }
        except Exception as exc:
            results[key] = {"chain": cfg["name"], "status": f"ERROR ({type(exc).__name__})", "latency_ms": None, "gas_gwei": None, "wallet_native": None}
    return results
