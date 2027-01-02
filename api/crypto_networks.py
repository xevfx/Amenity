from dataclasses import dataclass

from discord import app_commands


@dataclass(frozen=True)
class CryptoNetwork:
    value: str
    name: str


CRYPTO_NETWORKS: tuple[CryptoNetwork, ...] = (
    CryptoNetwork("btc", "Bitcoin"),
    CryptoNetwork("eth", "Ethereum"),
    CryptoNetwork("ltc", "Litecoin"),
    CryptoNetwork("sol", "Solana"),
    CryptoNetwork("doge", "Dogecoin"),
    CryptoNetwork("bch", "Bitcoin Cash"),
    CryptoNetwork("xrp", "XRP"),
    CryptoNetwork("ada", "Cardano"),
    CryptoNetwork("dot", "Polkadot"),
    CryptoNetwork("trx", "TRON"),
    CryptoNetwork("bnb", "BNB Smart Chain"),
    CryptoNetwork("matic", "Polygon"),
    CryptoNetwork("avax", "Avalanche"),
    CryptoNetwork("atom", "Cosmos"),
    CryptoNetwork("xmr", "Monero"),
    CryptoNetwork("zec", "Zcash"),
    CryptoNetwork("dash", "Dash"),
    CryptoNetwork("xno", "Nano"),
    CryptoNetwork("usdt-erc20", "USDT (ERC-20)"),
    CryptoNetwork("usdt-trc20", "USDT (TRC-20)"),
    CryptoNetwork("usdc-erc20", "USDC (ERC-20)"),
)

CRYPTO_NETWORK_BY_VALUE = {network.value: network for network in CRYPTO_NETWORKS}
CRYPTO_NETWORK_CHOICES = [
    app_commands.Choice(name=network.name, value=network.value)
    for network in CRYPTO_NETWORKS
]
