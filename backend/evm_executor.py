import asyncio
import hashlib
import hmac
import json
import time
from typing import Any, Dict, List, Optional
import httpx

from backend.config import CHAINS, TRACKED_TOKENS, settings
from backend.database import add_pending_close, get_pending_closes, update_pending_close, update_signal_status
from backend.telegram_bot import send_telegram_notice

EXPLORERS = {
    "arbitrum": "https://arbiscan.io/tx/",
    "base": "https://basescan.org/tx/",
    "polygon": "https://polygonscan.com/tx/",
    "bsc": "https://bscscan.com/tx/",
    "optimism": "https://optimistic.etherscan.io/tx/",
    "ethereum": "https://etherscan.io/tx/",
}

RC = [0x0000000000000001,0x0000000000008082,0x800000000000808A,0x8000000080008000,0x000000000000808B,0x0000000080000001,0x8000000080008081,0x8000000000008009,0x000000000000008A,0x0000000000000088,0x0000000080008009,0x000000008000000A,0x000000008000808B,0x800000000000008B,0x8000000000008089,0x8000000000008003,0x8000000000008002,0x8000000000000080,0x000000000000800A,0x800000008000000A,0x8000000080008081,0x8000000000008080,0x0000000080000001,0x8000000080008008]
ROT = [[0,36,3,41,18],[1,44,10,45,2],[62,6,43,15,61],[28,55,25,21,56],[27,20,39,8,14]]
M64 = 0xFFFFFFFFFFFFFFFF
P = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEFFFFFC2F
N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
GX = 0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798
GY = 0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8


def _rol64(x: int, n: int) -> int:
    return ((x << n) | (x >> (64 - n))) & M64


def keccak256(data: bytes) -> bytes:
    pad = bytearray(data) + b"\x01"
    while len(pad) % 136 != 0:
        pad.append(0)
    pad[-1] |= 0x80
    s = [[0] * 5 for _ in range(5)]
    for off in range(0, len(pad), 136):
        for i in range(17):
            s[i % 5][i // 5] ^= int.from_bytes(pad[off + i * 8:off + i * 8 + 8], "little")
        for rnd in range(24):
            C = [s[x][0] ^ s[x][1] ^ s[x][2] ^ s[x][3] ^ s[x][4] for x in range(5)]
            D = [C[(x - 1) % 5] ^ _rol64(C[(x + 1) % 5], 1) for x in range(5)]
            for x in range(5):
                for y in range(5):
                    s[x][y] ^= D[x]
            B = [[0] * 5 for _ in range(5)]
            for x in range(5):
                for y in range(5):
                    B[y][(2 * x + 3 * y) % 5] = _rol64(s[x][y], ROT[x][y])
            for x in range(5):
                for y in range(5):
                    s[x][y] = B[x][y] ^ ((~B[(x + 1) % 5][y]) & B[(x + 2) % 5][y])
            s[0][0] ^= RC[rnd]
    return b"".join(s[i % 5][i // 5].to_bytes(8, "little") for i in range(4))


def rlp_encode(item: Any) -> bytes:
    if isinstance(item, int):
        return rlp_encode(b"" if item == 0 else item.to_bytes((item.bit_length() + 7) // 8, "big"))
    if isinstance(item, (bytes, bytearray)):
        b = bytes(item)
        if len(b) == 1 and b[0] < 0x80:
            return b
        if len(b) <= 55:
            return bytes([0x80 + len(b)]) + b
        lb = len(b).to_bytes((len(b).bit_length() + 7) // 8, "big")
        return bytes([0xB7 + len(lb)]) + lb + b
    if isinstance(item, list):
        p = b"".join(rlp_encode(x) for x in item)
        if len(p) <= 55:
            return bytes([0xC0 + len(p)]) + p
        lp = len(p).to_bytes((len(p).bit_length() + 7) // 8, "big")
        return bytes([0xF7 + len(lp)]) + lp + p
    raise TypeError(type(item))


def _point_add(p1, p2):
    if p1 is None: return p2
    if p2 is None: return p1
    x1, y1 = p1; x2, y2 = p2
    if x1 == x2 and y1 != y2: return None
    m = ((3 * x1 * x1) * pow(2 * y1, P - 2, P) % P) if x1 == x2 else ((y2 - y1) * pow((x2 - x1) % P, P - 2, P) % P)
    x3 = (m * m - x1 - x2) % P
    return (x3, (m * (x1 - x3) - y1) % P)


def _point_mul(k: int, pt=(GX, GY)):
    res, add = None, pt
    while k:
        if k & 1: res = _point_add(res, add)
        add = _point_add(add, add)
        k >>= 1
    return res


def priv_to_addr(priv_hex: str) -> str:
    x, y = _point_mul(int(priv_hex.strip().removeprefix("0x"), 16))
    return "0x" + keccak256(x.to_bytes(32, "big") + y.to_bytes(32, "big"))[-20:].hex()


def sign_eip155_tx(nonce: int, gas_price: int, gas_limit: int, to_addr: str, value: int, data: bytes, chain_id: int, priv_hex: str) -> str:
    to_b = bytes.fromhex(to_addr.removeprefix("0x")) if to_addr else b""
    msg_hash = keccak256(rlp_encode([nonce, gas_price, gas_limit, to_b, value, data, chain_id, 0, 0]))
    priv = int(priv_hex.strip().removeprefix("0x"), 16)
    z, x_bytes = int.from_bytes(msg_hash, "big"), priv.to_bytes(32, "big")
    V, K = b"\x01" * 32, b"\x00" * 32
    K = hmac.new(K, V + b"\x00" + x_bytes + msg_hash, hashlib.sha256).digest()
    V = hmac.new(K, V, hashlib.sha256).digest()
    K = hmac.new(K, V + b"\x01" + x_bytes + msg_hash, hashlib.sha256).digest()
    V = hmac.new(K, V, hashlib.sha256).digest()
    while True:
        V = hmac.new(K, V, hashlib.sha256).digest()
        k = int.from_bytes(V, "big")
        if 1 <= k < N:
            R = _point_mul(k)
            r = R[0] % N
            if r != 0:
                s = (pow(k, N - 2, N) * (z + r * priv)) % N
                if s != 0:
                    rec_id = (R[1] & 1) + (2 if R[0] >= N else 0)
                    if s > N // 2:
                        s = N - s
                        rec_id ^= 1
                    v = chain_id * 2 + 35 + rec_id
                    return "0x" + rlp_encode([nonce, gas_price, gas_limit, to_b, value, data, v, r, s]).hex()
        K = hmac.new(K, V + b"\x00", hashlib.sha256).digest()
        V = hmac.new(K, V, hashlib.sha256).digest()


async def _rpc(client: httpx.AsyncClient, chain_key: str, method: str, params: list) -> Any:
    url = getattr(settings, CHAINS[chain_key]["rpc_attr"], "")
    r = await client.post(url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout=httpx.Timeout(12.0))
    res = r.json()
    if "error" in res:
        raise RuntimeError(res["error"].get("message") or str(res["error"]))
    return res.get("result")


def _pad32(hex_no_0x: str) -> str:
    return hex_no_0x.lower().rjust(64, "0")


async def get_erc20_balance(client: httpx.AsyncClient, chain_key: str, token_addr: str, owner: str) -> int:
    data = "0x70a08231" + _pad32(owner.removeprefix("0x"))
    res = await _rpc(client, chain_key, "eth_call", [{"to": token_addr, "data": data}, "latest"])
    return int(res or "0x0", 16)


async def get_erc20_allowance(client: httpx.AsyncClient, chain_key: str, token_addr: str, owner: str, spender: str) -> int:
    data = "0xdd62ed3e" + _pad32(owner.removeprefix("0x")) + _pad32(spender.removeprefix("0x"))
    res = await _rpc(client, chain_key, "eth_call", [{"to": token_addr, "data": data}, "latest"])
    return int(res or "0x0", 16)


async def sign_and_send_tx(
    client: httpx.AsyncClient, chain_key: str, to_addr: str, data_hex: str, value_wei: int,
    priv_key: str, owner: str, gas_hint: int = 0,
) -> Dict[str, Any]:
    chain_id = CHAINS[chain_key]["lifi_id"]
    nonce = int(await _rpc(client, chain_key, "eth_getTransactionCount", [owner, "pending"]), 16)
    gas_price = int(int(await _rpc(client, chain_key, "eth_gasPrice", []), 16) * 1.2)
    try:
        est = await _rpc(client, chain_key, "eth_estimateGas", [{"from": owner, "to": to_addr, "value": hex(value_wei), "data": data_hex}])
        gas_limit = int(int(est, 16) * 1.25)
    except Exception:
        gas_limit = max(int(gas_hint * 1.25), 250000)

    raw_tx = sign_eip155_tx(nonce, gas_price, gas_limit, to_addr, value_wei, bytes.fromhex(data_hex.removeprefix("0x")), chain_id, priv_key)
    tx_hash = await _rpc(client, chain_key, "eth_sendRawTransaction", [raw_tx])
    for _ in range(25):
        await asyncio.sleep(2.0)
        rcp = await _rpc(client, chain_key, "eth_getTransactionReceipt", [tx_hash])
        if rcp:
            if int(rcp.get("status", "0x0"), 16) != 1:
                return {"ok": False, "error": f"Tx reverted on-chain: {tx_hash}", "tx_hash": tx_hash}
            return {"ok": True, "tx_hash": tx_hash, "explorer": EXPLORERS.get(chain_key, "") + tx_hash}
    return {"ok": True, "tx_hash": tx_hash, "explorer": EXPLORERS.get(chain_key, "") + tx_hash, "pending": True}


async def ensure_erc20_approval(
    client: httpx.AsyncClient, chain_key: str, token_addr: str, spender: str, amount_raw: int, owner: str, priv_key: str,
) -> Optional[str]:
    if not spender or token_addr.lower() == "0xeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee":
        return None
    allow = await get_erc20_allowance(client, chain_key, token_addr, owner, spender)
    if allow >= amount_raw:
        return None
    data = "0x095ea7b3" + _pad32(spender.removeprefix("0x")) + _pad32(hex(amount_raw * 2)[2:])
    res = await sign_and_send_tx(client, chain_key, token_addr, data, 0, priv_key, owner, gas_hint=80000)
    if not res["ok"]:
        raise RuntimeError(res["error"])
    return res["tx_hash"]


async def _build_evm_swap_tx(
    client: httpx.AsyncClient, from_chain: str, to_chain: str, tok_in: str, tok_out: str, amount_raw: str, owner: str,
) -> Optional[Dict[str, Any]]:
    if from_chain == to_chain:
        try:
            r1 = await client.get(
                f"https://aggregator-api.kyberswap.com/{from_chain}/api/v1/routes",
                params={"tokenIn": tok_in, "tokenOut": tok_out, "amountIn": amount_raw},
                headers={"X-Client-Id": "slg-multichain-arb", "User-Agent": "SLG-Arb/1.0"}, timeout=httpx.Timeout(10.0),
            )
            rs = ((r1.json().get("data") or {}).get("routeSummary")) if r1.status_code == 200 else None
            if rs:
                r2 = await client.post(
                    f"https://aggregator-api.kyberswap.com/{from_chain}/api/v1/route/build",
                    json={"routeSummary": rs, "sender": owner, "recipient": owner, "slippageTolerance": 50},
                    headers={"X-Client-Id": "slg-multichain-arb", "User-Agent": "SLG-Arb/1.0"}, timeout=httpx.Timeout(10.0),
                )
                bd = (r2.json().get("data") or {}) if r2.status_code == 200 else {}
                if bd.get("data") and bd.get("routerAddress"):
                    return {"to": bd["routerAddress"], "data": bd["data"], "value": 0, "approval": bd["routerAddress"], "gas": int(bd.get("gas") or 300000)}
        except Exception:
            pass

    headers = {"Accept": "application/json"}
    if settings.LIFI_API_KEY:
        headers["x-lifi-api-key"] = settings.LIFI_API_KEY
    r = await client.get(
        "https://li.quest/v1/quote",
        params={"fromChain": str(CHAINS[from_chain]["lifi_id"]), "toChain": str(CHAINS[to_chain]["lifi_id"]), "fromToken": tok_in, "toToken": tok_out, "fromAmount": amount_raw, "fromAddress": owner, "slippage": "0.005"},
        headers=headers, timeout=httpx.Timeout(15.0),
    )
    if r.status_code == 200:
        d = r.json()
        tx = d.get("transactionRequest")
        if tx and tx.get("to") and tx.get("data"):
            val = int(tx.get("value") or "0x0", 16) if str(tx.get("value", "")).startswith("0x") else int(tx.get("value") or 0)
            gl = int(tx.get("gasLimit") or "0x0", 16) if str(tx.get("gasLimit", "")).startswith("0x") else int(tx.get("gasLimit") or 400000)
            return {"to": tx["to"], "data": tx["data"], "value": val, "approval": (d.get("estimate") or {}).get("approvalAddress"), "gas": gl}
    return None


async def execute_signal_auto(client: httpx.AsyncClient, sig: Dict[str, Any]) -> Dict[str, Any]:
    priv = settings.EVM_WALLET_PRIVATE_KEY.strip()
    if not priv:
        return {"ok": False, "status": "APPROVED", "note": "EVM_WALLET_PRIVATE_KEY not set on Render (manual mode)."}

    owner = priv_to_addr(priv)
    src_key = next((k for k, v in CHAINS.items() if v["name"] == sig["source_chain"]), None)
    dst_key = next((k for k, v in CHAINS.items() if v["name"] == sig["target_chain"]), None)
    tok_sym = sig["token_symbol"]
    if sig["source_chain"] == "Bybit CEX":
        return {"ok": False, "status": "APPROVED", "note": "Bybit->DEX leg requires Bybit Withdraw API (manual CEX buy + withdraw recommended for safety)."}
    if not src_key or CHAINS[src_key]["type"] != "EVM":
        return {"ok": False, "status": "APPROVED", "note": f"Auto-execution supports EVM source chains; {sig['source_chain']} requires manual sign."}

    usdc_cfg = CHAINS[src_key]["usdc"]
    meta = json.loads(sig.get("tx_preview_json") or "{}")
    tok_src = (TRACKED_TOKENS.get(tok_sym, {}).get("chains") or {}).get(src_key) or {"address": meta.get("tok_addr", ""), "decimals": int(meta.get("tok_decimals", 18))}
    if not tok_src.get("address"):
        return {"ok": False, "status": "APPROVED", "note": f"Token contract missing for {tok_sym}"}
    amt_usdc_raw = int(sig["investment_usd"] * (10 ** usdc_cfg["decimals"]))

    try:
        native_bal = int(await _rpc(client, src_key, "eth_getBalance", [owner, "latest"]), 16)
        usdc_bal = await get_erc20_balance(client, src_key, usdc_cfg["address"], owner)
    except Exception as exc:
        return {"ok": False, "status": "EXECUTION_FAILED", "note": f"RPC check failed: {exc}"}

    if native_bal == 0 or usdc_bal < amt_usdc_raw:
        usdc_human = usdc_bal / (10 ** usdc_cfg["decimals"])
        return {
            "ok": False, "status": "APPROVED",
            "note": f"Insufficient funds on {CHAINS[src_key]['name']} ({owner[:8]}..): USDC=${usdc_human:.2f} (need ${sig['investment_usd']:.2f}), NativeGas={native_bal/1e18:.5f}",
        }

    tx_links: List[str] = []
    portal = sig.get("bridge_portal", "")

    try:
        if "SAME-CHAIN" in portal:
            t1 = await _build_evm_swap_tx(client, src_key, src_key, usdc_cfg["address"], tok_src["address"], str(amt_usdc_raw), owner)
            if not t1:
                return {"ok": False, "status": "EXECUTION_FAILED", "note": "Could not build Leg 1 swap calldata"}
            await ensure_erc20_approval(client, src_key, usdc_cfg["address"], t1["approval"], amt_usdc_raw, owner, priv)
            r1 = await sign_and_send_tx(client, src_key, t1["to"], t1["data"], t1["value"], priv, owner, t1["gas"])
            if not r1["ok"]:
                return {"ok": False, "status": "EXECUTION_FAILED", "note": r1["error"]}
            tx_links.append(r1["explorer"])

            tok_bal = await get_erc20_balance(client, src_key, tok_src["address"], owner)
            t2 = await _build_evm_swap_tx(client, src_key, src_key, tok_src["address"], usdc_cfg["address"], str(tok_bal), owner)
            if not t2:
                return {"ok": False, "status": "EXECUTION_FAILED", "note": f"Leg 1 ok ({r1['tx_hash']}), Leg 2 build failed"}
            await ensure_erc20_approval(client, src_key, tok_src["address"], t2["approval"], tok_bal, owner, priv)
            r2 = await sign_and_send_tx(client, src_key, t2["to"], t2["data"], t2["value"], priv, owner, t2["gas"])
            if not r2["ok"]:
                return {"ok": False, "status": "EXECUTION_FAILED", "note": r2["error"]}
            tx_links.append(r2["explorer"])
            return {"ok": True, "status": "EXECUTED", "note": " | ".join(tx_links)}

        elif "BYBIT" in portal:
            t1 = await _build_evm_swap_tx(client, src_key, src_key, usdc_cfg["address"], tok_src["address"], str(amt_usdc_raw), owner)
            if not t1:
                return {"ok": False, "status": "EXECUTION_FAILED", "note": "Could not build DEX swap calldata"}
            await ensure_erc20_approval(client, src_key, usdc_cfg["address"], t1["approval"], amt_usdc_raw, owner, priv)
            r1 = await sign_and_send_tx(client, src_key, t1["to"], t1["data"], t1["value"], priv, owner, t1["gas"])
            if not r1["ok"]:
                return {"ok": False, "status": "EXECUTION_FAILED", "note": r1["error"]}
            return {"ok": True, "status": "EXECUTED", "note": f"DEX Swap Executed: {r1['explorer']} (Complete Bybit leg)"}

        else:
            if not dst_key:
                return {"ok": False, "status": "EXECUTION_FAILED", "note": "Invalid target chain"}
            t1 = await _build_evm_swap_tx(client, src_key, src_key, usdc_cfg["address"], tok_src["address"], str(amt_usdc_raw), owner)
            if not t1:
                return {"ok": False, "status": "EXECUTION_FAILED", "note": "Cross-Chain Leg 1 swap build failed"}
            await ensure_erc20_approval(client, src_key, usdc_cfg["address"], t1["approval"], amt_usdc_raw, owner, priv)
            r1 = await sign_and_send_tx(client, src_key, t1["to"], t1["data"], t1["value"], priv, owner, t1["gas"])
            if not r1["ok"]:
                return {"ok": False, "status": "EXECUTION_FAILED", "note": r1["error"]}
            tx_links.append(r1["explorer"])
            tok_bal = await get_erc20_balance(client, src_key, tok_src["address"], owner)
            tok_dst = TRACKED_TOKENS[tok_sym]["chains"][dst_key]
            pre_dst_bal = await get_erc20_balance(client, dst_key, tok_dst["address"], owner) if CHAINS[dst_key]["type"] == "EVM" else 0
            t2 = await _build_evm_swap_tx(client, src_key, dst_key, tok_src["address"], tok_dst["address"], str(tok_bal), owner)
            if not t2:
                return {"ok": False, "status": "EXECUTION_FAILED", "note": f"Leg 1 ok ({r1['explorer']}), Bridge build failed"}
            await ensure_erc20_approval(client, src_key, tok_src["address"], t2["approval"], tok_bal, owner, priv)
            r2 = await sign_and_send_tx(client, src_key, t2["to"], t2["data"], t2["value"], priv, owner, t2["gas"])
            if not r2["ok"]:
                return {"ok": False, "status": "EXECUTION_FAILED", "note": r2["error"]}
            tx_links.append(r2["explorer"])
            if CHAINS[dst_key]["type"] == "EVM":
                add_pending_close(sig["id"], dst_key, tok_sym, tok_dst["address"], str(pre_dst_bal), owner)
                return {"ok": True, "status": "EXECUTED", "note": " | ".join(tx_links) + f" | Auto-selling to USDC on {CHAINS[dst_key]['name']} on arrival"}
            return {"ok": True, "status": "EXECUTED", "note": " | ".join(tx_links)}
    except Exception as exc:
        return {"ok": False, "status": "EXECUTION_FAILED", "note": f"Execution error: {exc}"}



async def process_pending_closes(client: httpx.AsyncClient) -> None:
    priv = settings.EVM_WALLET_PRIVATE_KEY.strip()
    if not priv:
        return
    for row in get_pending_closes():
        dst_key, tok_sym = row["dst_chain_key"], row["token_symbol"]
        if time.time() > row["expires_at"]:
            update_pending_close(row["id"], "EXPIRED", note="30m bridge arrival timeout")
            await send_telegram_notice(client, f"\u26a0\ufe0f <b>Cross-Chain Close Timeout:</b> <code>{row['signal_id']}</code> ({tok_sym} on {CHAINS[dst_key]['name']}). Check wallet manually.")
            continue
        try:
            cur_bal = await get_erc20_balance(client, dst_key, row["token_addr"], row["owner"])
            arrived = cur_bal - int(row["pre_balance_raw"])
            if arrived <= 0:
                continue
            native_bal = int(await _rpc(client, dst_key, "eth_getBalance", [row["owner"], "latest"]), 16)
            if native_bal == 0:
                if row.get("note") != "NEEDS_GAS":
                    update_pending_close(row["id"], "WAITING_ARRIVAL", note="NEEDS_GAS")
                    await send_telegram_notice(client, f"\u26fd <b>Bridged {tok_sym} Arrived on {CHAINS[dst_key]['name']}!</b>\nSend $2 {CHAINS[dst_key]['native_symbol']} gas to finish auto-sell to USDC (<code>{row['signal_id']}</code>).")
                continue
            dst_usdc = CHAINS[dst_key]["usdc"]["address"]
            t3 = await _build_evm_swap_tx(client, dst_key, dst_key, row["token_addr"], dst_usdc, str(arrived), row["owner"])
            if not t3:
                continue
            await ensure_erc20_approval(client, dst_key, row["token_addr"], t3["approval"], arrived, row["owner"], priv)
            r3 = await sign_and_send_tx(client, dst_key, t3["to"], t3["data"], t3["value"], priv, row["owner"], t3["gas"])
            if r3["ok"]:
                update_pending_close(row["id"], "CLOSED", tx_hash=r3["tx_hash"], note=r3["explorer"])
                update_signal_status(row["signal_id"], "EXECUTED", execution_note=f"FULL CYCLE COMPLETE! Leg3 Exit: {r3['explorer']}")
                await send_telegram_notice(client, f"\U0001f4b0 <b>FULL CYCLE COMPLETE!</b>\n<b>ID:</b> <code>{row['signal_id']}</code>\n<b>Sold {tok_sym} \u2192 USDC on {CHAINS[dst_key]['name']}:</b>\n{r3['explorer']}")
        except Exception:
            continue
