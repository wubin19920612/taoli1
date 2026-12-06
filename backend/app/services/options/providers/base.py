"""公开期权链与盘口的数据源接口。"""

from abc import ABC, abstractmethod
from collections.abc import Iterable
from zlib import compress, decompress

from pydantic import TypeAdapter

from app.models.options_put import Book, ChainSnapshot


class CacheCodec:
    """常驻缓存只保留压缩的归一化 JSON，十进制字段以字符串无损往返。"""

    def __init__(self, schema):
        self.adapter = TypeAdapter(schema)

    def pack(self, value) -> bytes:
        return compress(self.adapter.dump_json(value), level=1)

    def unpack(self, payload: bytes):
        return self.adapter.validate_json(decompress(payload))


class OptionsUpstreamError(RuntimeError):
    """公开行情不可用或响应结构异常。"""


class UnsupportedMarket(ValueError):
    """交易所或标的不在注册表中。"""


class UnknownContract(LookupError):
    """合约不属于请求标的的活跃链。"""


class OptionsMarketProvider(ABC):
    exchange: str
    underlyings: frozenset[str]

    @abstractmethod
    async def fetch_snapshot(self, underlying: str) -> ChainSnapshot:
        """拉取一次快照，允许持仓量局部缺失。"""

    @abstractmethod
    async def fetch_depth(self, symbol: str, limit: int) -> Book:
        """读取有限档位的盘口。"""

    @abstractmethod
    async def aclose(self) -> None:
        """释放数据源资源。"""


class OptionsProviderRegistry:
    def __init__(self, providers: Iterable[OptionsMarketProvider]):
        self.providers = {provider.exchange: provider for provider in providers}

    def resolve(self, exchange: str, underlying: str) -> OptionsMarketProvider:
        provider = self.providers.get(exchange.lower())
        if provider is None or underlying.upper() not in provider.underlyings:
            raise UnsupportedMarket("不支持该交易所或期权标的")
        return provider

    async def aclose(self) -> None:
        for provider in self.providers.values():
            await provider.aclose()
