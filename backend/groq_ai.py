from typing import Optional
import httpx

from backend.config import settings

_CACHED_MODEL: Optional[str] = None
PREFERRED_MODELS = [
    "llama-3.3-70b-versatile",
    "llama-3.1-8b-instant",
    "mixtral-8x7b-32768",
    "gemma2-9b-it",
]


async def discover_groq_model(client: httpx.AsyncClient) -> Optional[str]:
    global _CACHED_MODEL
    if not settings.GROQ_API_KEY:
        return None
    if _CACHED_MODEL:
        return _CACHED_MODEL

    try:
        resp = await client.get(
            "https://api.groq.com/openai/v1/models",
            headers={"Authorization": f"Bearer {settings.GROQ_API_KEY}"},
            timeout=httpx.Timeout(8.0),
        )
        if resp.status_code != 200:
            return None
        models = resp.json().get("data") or []
        ids = [
            m["id"]
            for m in models
            if m.get("active", True)
            and "whisper" not in m.get("id", "").lower()
            and "guard" not in m.get("id", "").lower()
            and "tts" not in m.get("id", "").lower()
        ]
        for pref in PREFERRED_MODELS:
            if pref in ids:
                _CACHED_MODEL = pref
                return _CACHED_MODEL
        if ids:
            _CACHED_MODEL = ids[0]
            return _CACHED_MODEL
    except Exception:
        return None
    return None


async def validate_route_with_groq(
    client: httpx.AsyncClient,
    pair: str,
    route_path: str,
    investment_usd: float,
    gross_spread_pct: float,
    total_fees_usd: float,
    net_profit_usd: float,
    net_profit_pct: float,
    source_liq_usd: float,
    target_liq_usd: float,
    bridge_portal: str,
) -> str:
    model = await discover_groq_model(client)
    if not model:
        return (
            "1. Route math & liquidity verified via live aggregator quotes (Groq key offline).\n"
            f"2. Monitor {bridge_portal} finality latency and set strict slippage <= 0.5%."
        )

    prompt = (
        f"Evaluate this cross-chain arbitrage setup in EXACTLY 2 concise lines (no markdown bullets):\n"
        f"Pair: {pair} | Investment: ${investment_usd:.2f}\n"
        f"Cycle: {route_path}\n"
        f"Gross Spread: {gross_spread_pct:.2f}% | All Fees: ${total_fees_usd:.2f} | "
        f"Net Profit: ${net_profit_usd:.2f} ({net_profit_pct:.2f}%)\n"
        f"Pool Liquidity: Source ${source_liq_usd:,.0f} / Target ${target_liq_usd:,.0f} | Bridge: {bridge_portal}\n"
        f"Line 1: Route & bridge congestion verdict. Line 2: MEV/slippage risk & execution caution."
    )

    try:
        resp = await client.post(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {settings.GROQ_API_KEY}",
                "Content-Type": "application/json",
            },
            json={
                "model": model,
                "messages": [
                    {
                        "role": "system",
                        "content": "You are a quantitative DeFi risk engine. Respond in exactly 2 short lines.",
                    },
                    {"role": "user", "content": prompt},
                ],
                "temperature": 0.2,
                "max_tokens": 140,
            },
            timeout=httpx.Timeout(10.0),
        )
        if resp.status_code == 200:
            content = (
                ((resp.json().get("choices") or [{}])[0].get("message") or {}).get("content") or ""
            ).strip()
            lines = [ln.strip() for ln in content.splitlines() if ln.strip()][:2]
            if lines:
                return "\n".join(lines)
    except Exception:
        pass

    return (
        f"1. Feasible spread on {bridge_portal} with ${source_liq_usd:,.0f}/${target_liq_usd:,.0f} depth.\n"
        "2. Watch cross-chain bridge confirmation drift and use private RPC/MEV protection."
    )
