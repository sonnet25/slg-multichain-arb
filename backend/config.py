import os
from dotenv import load_dotenv

load_dotenv()


def _float_env(name: str, default: float) -> float:
    try:
        val = os.getenv(name, "").strip()
        return float(val) if val else default
    except ValueError:
        return default


def _int_env(name: str, default: int) -> int:
    try:
        val = os.getenv(name, "").strip()
        return int(val) if val else default
    except ValueError:
        return default


class Settings:
    GROQ_API_KEY: str = os.getenv("GROQ_API_KEY", "").strip()
    TELEGRAM_BOT_TOKEN: str = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    TELEGRAM_AUTHORIZED_CHAT_ID: str = os.getenv("TELEGRAM_AUTHORIZED_CHAT_ID", "").strip()
    LIFI_API_KEY: str = os.getenv("LIFI_API_KEY", "").strip()
    JUPITER_API_URL: str = os.getenv("JUPITER_API_URL", "https://quote-api.jup.ag/v6").strip().rstrip("/")

    RPC_ARBITRUM: str = os.getenv("RPC_ARBITRUM", "https://arb1.arbitrum.io/rpc").strip()
    RPC_BASE: str = os.getenv("RPC_BASE", "https://mainnet.base.org").strip()
    RPC_POLYGON: str = os.getenv("RPC_POLYGON", "https://polygon-rpc.com").strip()
    RPC_BSC: str = os.getenv("RPC_BSC", "https://bsc-dataseed.binance.org/").strip()
    RPC_OPTIMISM: str = os.getenv("RPC_OPTIMISM", "https://mainnet.optimism.io").strip()
    RPC_SOLANA: str = os.getenv("RPC_SOLANA", "https://api.mainnet-beta.solana.com").strip()
    RPC_ETHEREUM: str = os.getenv("RPC_ETHEREUM", "https://ethereum-rpc.publicnode.com").strip()

    EVM_WALLET_ADDRESS: str = os.getenv("EVM_WALLET_ADDRESS", "").strip()
    EVM_WALLET_PRIVATE_KEY: str = os.getenv("EVM_WALLET_PRIVATE_KEY", "").strip()
    SOL_WALLET_ADDRESS: str = os.getenv("SOL_WALLET_ADDRESS", "").strip()
    SOL_WALLET_PRIVATE_KEY: str = os.getenv("SOL_WALLET_PRIVATE_KEY", "").strip()

    BYBIT_API_KEY: str = os.getenv("BYBIT_API_KEY", "").strip()
    BYBIT_API_SECRET: str = os.getenv("BYBIT_API_SECRET", "").strip()

    MIN_NET_PROFIT_PCT: float = _float_env("MIN_NET_PROFIT_PCT", 0.5)
    INVESTMENT_USD: float = _float_env("INVESTMENT_USD", 200.0)
    SCAN_INTERVAL_SECONDS: int = max(15, _int_env("SCAN_INTERVAL_SECONDS", 45))
    SIGNAL_TTL_SECONDS: int = max(60, _int_env("SIGNAL_TTL_SECONDS", 300))
    MIN_POOL_LIQUIDITY_USD: float = _float_env("MIN_POOL_LIQUIDITY_USD", 25000.0)

    DB_PATH: str = os.getenv("DB_PATH", "/tmp/slg_arb.db").strip()
    PORT: int = _int_env("PORT", 8000)

    QUOTE_FALLBACK_EVM: str = "0x552008c0f6870c2f77e5cC1d2eb9bdff03e30Ea0"
    QUOTE_FALLBACK_SOL: str = "11111111111111111111111111111112"


settings = Settings()

CHAINS = {
    "arbitrum": {"name": "Arbitrum", "lifi_id": 42161, "dexscreener_id": "arbitrum", "type": "EVM", "rpc_attr": "RPC_ARBITRUM", "native_symbol": "ETH", "usdc": {"address": "0xaf88d065e77c8cC2239327C5EDb3A432268e5831", "decimals": 6}},
    "base": {"name": "Base", "lifi_id": 8453, "dexscreener_id": "base", "type": "EVM", "rpc_attr": "RPC_BASE", "native_symbol": "ETH", "usdc": {"address": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913", "decimals": 6}},
    "polygon": {"name": "Polygon", "lifi_id": 137, "dexscreener_id": "polygon", "type": "EVM", "rpc_attr": "RPC_POLYGON", "native_symbol": "POL", "usdc": {"address": "0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359", "decimals": 6}},
    "bsc": {"name": "BSC", "lifi_id": 56, "dexscreener_id": "bsc", "type": "EVM", "rpc_attr": "RPC_BSC", "native_symbol": "BNB", "usdc": {"address": "0x8AC76a51cc950d9822D68b83fE1Ad97B32Cd580d", "decimals": 18}},
    "optimism": {"name": "Optimism", "lifi_id": 10, "dexscreener_id": "optimism", "type": "EVM", "rpc_attr": "RPC_OPTIMISM", "native_symbol": "ETH", "usdc": {"address": "0x0b2C639c533813f4Aa9D7837CAf62653d097Ff85", "decimals": 6}},
    "ethereum": {"name": "Ethereum", "lifi_id": 1, "dexscreener_id": "ethereum", "type": "EVM", "rpc_attr": "RPC_ETHEREUM", "native_symbol": "ETH", "usdc": {"address": "0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48", "decimals": 6}},
    "solana": {"name": "Solana", "lifi_id": 1151111081099710, "dexscreener_id": "solana", "type": "SOL", "rpc_attr": "RPC_SOLANA", "native_symbol": "SOL", "usdc": {"address": "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", "decimals": 6}},
}

TRACKED_TOKENS = {
    "WETH": {"bybit_symbol": "ETHUSDT", "chains": {"arbitrum": {"address": "0x82aF49447D8a07e3bd95BD0d56f35241523fBab1", "decimals": 18}, "base": {"address": "0x4200000000000000000000000000000000000006", "decimals": 18}, "polygon": {"address": "0x7ceB23fD6bC0adD59E62ac25578270cFf1b9f619", "decimals": 18}, "optimism": {"address": "0x4200000000000000000000000000000000000006", "decimals": 18}, "bsc": {"address": "0x2170Ed0880ac9A755fd29B2688956BD959F933F8", "decimals": 18}, "ethereum": {"address": "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2", "decimals": 18}, "solana": {"address": "7vfCXTUXx5WJV5JADk17DUJ4ksgau7utNKj4b963voxs", "decimals": 8}}},
    "WBTC": {"bybit_symbol": "BTCUSDT", "chains": {"arbitrum": {"address": "0x2f2a2543B76A4166549F7aaB2e75Bef0aefC5B0f", "decimals": 8}, "polygon": {"address": "0x1BFD67037B42Cf73acF2047067bd4F2C47D9BfD6", "decimals": 8}, "optimism": {"address": "0x68f180fcCe6836688e9084f035309E29Bf0A2095", "decimals": 8}, "ethereum": {"address": "0x2260FAC5E5542a773Aa44fBCfeDf7C193bc2C599", "decimals": 8}, "solana": {"address": "3NZ9JMVBmGAqocybic2c7LQCJScmgsAZ6vQqTDzcqmJh", "decimals": 8}}},
    "SOL": {"bybit_symbol": "SOLUSDT", "chains": {"solana": {"address": "So11111111111111111111111111111111111111112", "decimals": 9}, "bsc": {"address": "0x570A5D26f7765Ecb712C0924E4De545B89fD43dF", "decimals": 18}}},
    "LINK": {"bybit_symbol": "LINKUSDT", "chains": {"arbitrum": {"address": "0xf97f4df75117a78c1A5a0DBb814Af92458539FB4", "decimals": 18}, "polygon": {"address": "0x53E0bca35eC356BD5ddDFebbD1Fc0fD03FaBad39", "decimals": 18}, "optimism": {"address": "0x350a791Bfc2C21F9Ed5d10980Dad2e2638ffa7f6", "decimals": 18}, "bsc": {"address": "0xF8A0BF9cF54Bb92F17374d9e9A321E6a111a51bD", "decimals": 18}, "ethereum": {"address": "0x514910771AF9Ca656af840dff83E8264EcF986CA", "decimals": 18}}},
    "UNI": {"bybit_symbol": "UNIUSDT", "chains": {"arbitrum": {"address": "0xFa7F8980b0f1E64A2062791cc3b0871572f1F7f0", "decimals": 18}, "polygon": {"address": "0xb33EaAd8d922B1083446DC23f610c2567fB5180f", "decimals": 18}, "bsc": {"address": "0xBf5140A22578168FD562DCcF235E5D43A02ce9B1", "decimals": 18}, "ethereum": {"address": "0x1f9840a85d5aF5bf1D1762F925BDADdC4201F984", "decimals": 18}}},
    "ARB": {"bybit_symbol": "ARBUSDT", "chains": {"arbitrum": {"address": "0x912CE59144191C1204E64559FE8253a0e49E6548", "decimals": 18}, "ethereum": {"address": "0xB50721BCf8d664c30412Cfbc6cf7a15145234ad1", "decimals": 18}}},
    "AAVE": {"bybit_symbol": "AAVEUSDT", "chains": {"ethereum": {"address": "0x7Fc66500c84A76Ad7e9c93437bFc5Ac33E2DDaE9", "decimals": 18}, "arbitrum": {"address": "0xba5DdD1f9d7F570dc94a51479a000E3BCE967196", "decimals": 18}, "polygon": {"address": "0xD6DF932A45C0f255f85145f286eA0b292B21C90B", "decimals": 18}, "bsc": {"address": "0xfb6115445Bff7b52FeB98650C87f44907E58f802", "decimals": 18}}},
    "PENDLE": {"bybit_symbol": "PENDLEUSDT", "chains": {"ethereum": {"address": "0x808507121B80c02388fAd14726482e061B8da827", "decimals": 18}, "arbitrum": {"address": "0x0c880f6761F1af8d9Aa9C466984b80DAb9a8c9e8", "decimals": 18}}},
    "PEPE": {"bybit_symbol": "PEPEUSDT", "chains": {"ethereum": {"address": "0x6982508145454Ce325dDbE47a25d4ec3d2311933", "decimals": 18}, "arbitrum": {"address": "0x25d887Ce7a35172C62FeBFD67a1856F20FaEbB00", "decimals": 18}, "bsc": {"address": "0x25d887Ce7a35172C62FeBFD67a1856F20FaEbB00", "decimals": 18}}},
    "CAKE": {"bybit_symbol": "CAKEUSDT", "chains": {"bsc": {"address": "0x0E09FaBB73Bd3Ade0a17ECC321fD13a19e81cE82", "decimals": 18}, "arbitrum": {"address": "0x1b896893dfc86bb67cf57767298b9073d2c1ba2c", "decimals": 18}}},
    "LDO": {"bybit_symbol": "LDOUSDT", "chains": {"ethereum": {"address": "0x5A98FcBEA516Cf06857215779Fd812CA3beF1B32", "decimals": 18}, "arbitrum": {"address": "0x13Ad51ed4F1B7e9Dc168d8a00cB3f4dDD85EfA60", "decimals": 18}}},
    "OP": {"bybit_symbol": "OPUSDT", "chains": {"optimism": {"address": "0x4200000000000000000000000000000000000042", "decimals": 18}}},
    "JUP": {"bybit_symbol": "JUPUSDT", "chains": {"solana": {"address": "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN", "decimals": 6}}},
    "BONK": {"bybit_symbol": "BONKUSDT", "chains": {"solana": {"address": "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263", "decimals": 5}}},
    "RAY": {"bybit_symbol": "RAYUSDT", "chains": {"solana": {"address": "4k3Dyjzvzp8eMZWUXbBCjEvwSkkk59S5iCNLY3QrkX6R", "decimals": 6}}},
    "ENA": {"bybit_symbol": "ENAUSDT", "chains": {"ethereum": {"address": "0x57e114B691Db790C35207b2e685D4A43181e6061", "decimals": 18}}},
}
