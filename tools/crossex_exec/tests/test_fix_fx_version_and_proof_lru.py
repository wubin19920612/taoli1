"""回归与对抗单测：set_fx_bounds 同边界续期保地板 + _no_future_after 线程安全有界 LRU。"""
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tools.fill_sim.core import Market, Spec
from tools.crossex_exec import storage as storage_mod
from tools.crossex_exec.engine import Engine
from tools.crossex_exec.policy import Instrument
from tools.crossex_exec.storage import (
    Store,
    _ProofMap,
    _WINDOW_PROOF_LIMIT,
    _clear_window_proofs,
    _proven_window_since,
    _remember_window_proof,
    _window_proven,
)
from tools.crossex_exec.trigger_bus import CandidateBus


def _inst(exchange: str, base: str, quote: str) -> Instrument:
    raw = f"{base}{quote}" if exchange != "hyperliquid" else base
    sym = f"{exchange.upper()}_FUTURE_{base}_{quote}"
    return Instrument(
        Market(exchange, "future", raw),
        Spec(base, quote, "0.01", "0.01", "0.01", "1"),
        sym,
        "0.01",
    )


def _fx_rows(now: float, lo: str = "0.9998", hi: str = "1.0001"):
    return [
        dict(venue="okx", base="USDC", quote="USDT", market_type="spot", symbol="USDC-USDT",
             bid=lo, ask=hi, at=now - 1, received_at=now - 0.5),
        dict(venue="bitget", base="USDC", quote="USDT", market_type="spot", symbol="USDCUSDT",
             bid=lo, ask=hi, at=now - 1, received_at=now - 0.5),
        dict(venue="bybit", base="USDC", quote="USDT", market_type="spot", symbol="USDCUSDT",
             bid=lo, ask=hi, at=now - 1, received_at=now - 0.5),
    ]


class FxVersionRenewalTests(unittest.TestCase):
    def test_fx_renewal_same_bounds_preserves_version_floors_and_bounds_cache(self):
        now = 10000.0
        buy = _inst("binance", "ETH", "USDT")
        sell = _inst("hyperliquid", "ETH", "USDC")
        pair = (buy.market.key, sell.market.key)
        bus = CandidateBus(enter_bps=5.0)
        bus.set_allowed_edges({pair})
        bus.compile([buy, sell])

        v1 = bus.set_fx_bounds("USDC", 0.9998, 1.0001, now + 60.0)
        bus.set_pair_floors({pair: (0.0020, now + 15.0, True, v1)}, now=now, fx_version=v1)
        bus._bounds_cache[pair] = ("sentinel",)

        # 相同 (lo, hi) 且到期单调续期：不递增 _fx_version、不清空 _bounds_cache、地板持续有效。
        v2 = bus.set_fx_bounds("USDC", 0.9998, 1.0001, now + 65.0)
        self.assertEqual(v2, v1)
        self.assertEqual(bus._fx_bounds["USDC"], (0.9998, 1.0001, now + 65.0))
        self.assertIn(pair, bus._bounds_cache)
        self.assertTrue(bus._valid_floor(bus._pair_floors[pair], now + 5.0, bus._fx_version))
        self.assertEqual(bus.floor_metrics(now + 5.0)["valid"], 1)

    def test_fx_bounds_change_shrunk_expiry_and_clear_invalidate_floors(self):
        now = 10000.0
        buy = _inst("binance", "ETH", "USDT")
        sell = _inst("hyperliquid", "ETH", "USDC")
        pair = (buy.market.key, sell.market.key)
        bus = CandidateBus(enter_bps=5.0)
        bus.set_allowed_edges({pair})
        bus.compile([buy, sell])

        v1 = bus.set_fx_bounds("USDC", 0.9998, 1.0001, now + 60.0)
        bus.set_pair_floors({pair: (0.0020, now + 15.0, True, v1)}, now=now, fx_version=v1)
        bus._bounds_cache[pair] = ("sentinel",)

        # 1) 缩短 expires_at 必须递增版本并失效旧地板。
        v2 = bus.set_fx_bounds("USDC", 0.9998, 1.0001, now + 50.0)
        self.assertEqual(v2, v1 + 1)
        self.assertEqual(bus._bounds_cache, {})
        self.assertFalse(bus._valid_floor(bus._pair_floors[pair], now + 1.0, bus._fx_version))

        # 2) 改动 lo/hi 必须递增版本并失效旧地板。
        bus.set_pair_floors({pair: (0.0020, now + 15.0, True, v2)}, now=now, fx_version=v2)
        bus._bounds_cache[pair] = ("sentinel2",)
        v3 = bus.set_fx_bounds("USDC", 0.9997, 1.0001, now + 70.0)
        self.assertEqual(v3, v2 + 1)
        self.assertEqual(bus._bounds_cache, {})
        self.assertFalse(bus._valid_floor(bus._pair_floors[pair], now + 1.0, bus._fx_version))

        # 3) clear_fx_bounds 后恢复同边界必须重新递增版本。
        bus.clear_fx_bounds("USDC")
        self.assertEqual(bus._fx_version, v3 + 1)
        v4 = bus.set_fx_bounds("USDC", 0.9997, 1.0001, now + 80.0)
        self.assertEqual(v4, v3 + 2)

    def test_expired_fx_renewed_mid_update_still_emits_candidate(self):
        # 复现审计边界：旧 FX 已过期，fast_snap update() 刚取完快照时并发以相同 (lo, hi) 续期，
        # 不得提前返回漏发跨币候选。
        buy = _inst("binance", "ETH", "USDT")
        sell = _inst("hyperliquid", "ETH", "USDC")
        pair = (buy.market.key, sell.market.key)
        bus = CandidateBus(enter_bps=5.0)
        bus.set_allowed_edges({pair})
        bus.compile([buy, sell])
        v1 = bus.set_fx_bounds("USDC", 1.0, 1.0, 99.0)

        class RenewingSnap(dict):
            renewed = False

            def get(self, k, default=None):
                if not self.renewed:
                    self.renewed = True
                    v2 = bus.set_fx_bounds("USDC", 1.0, 1.0, 159.0)
                    assert v2 == v1
                return super().get(k, default)

        def make_entry(inst, px):
            return (inst, SimpleNamespace(received_at=100.0, bids=[(px, 1)], asks=[(px + 1, 1)]), 1, 1, 100000)

        snap = RenewingSnap({buy.market.key: make_entry(buy, 99), sell.market.key: make_entry(sell, 103)})
        bus.update(
            buy.market.key, 100.0, None, 100.0,
            fast_snap=snap,
            token_factory=lambda epochs, ats, revs: SimpleNamespace(epochs=epochs, received_at=ats, revisions=revs),
        )
        self.assertIn(pair, bus._pending)

    def test_relaxed_replay_with_expired_fx_renewed_mid_update_retries_and_emits(self):
        # 复现 R2 审计边界：地板放松触发 _relaxed 重放时旧 FX 过期，期间并发同价续期必须重算不漏发。
        buy = _inst("binance", "ETH", "USDT")
        sell = _inst("hyperliquid", "ETH", "USDC")
        pair = (buy.market.key, sell.market.key)
        bus = CandidateBus(enter_bps=5.0)
        bus.set_allowed_edges({pair})
        bus.compile([buy, sell])
        v1 = bus.set_fx_bounds("USDC", 1.0, 1.0, 99.0)

        calls = [0]
        def reader(legs, at, max_skew_ms=500):
            calls[0] += 1
            return (
                [SimpleNamespace(bids=[(99, 1)], asks=[(100, 1)], received_at=at),
                 SimpleNamespace(bids=[(103, 1)], asks=[(104, 1)], received_at=at)],
                SimpleNamespace(epochs=((pair[0], 1, 0), (pair[1], 1, 0)), revisions=(1, 1), received_at=(at, at)),
            )

        orig_mult = bus._fx_multiplier
        renewed = [False]
        def mult_once_expired(a, b, at, fx_map):
            res = orig_mult(a, b, at, fx_map)
            if res is None and not renewed[0]:
                renewed[0] = True
                assert bus.set_fx_bounds("USDC", 1.0, 1.0, 159.0) == v1
            return res

        with patch.object(bus, "_fx_multiplier", side_effect=mult_once_expired):
            bus.update(
                pair[0], 100.0, reader, 100.0,
                _relaxed=(pair, bus._edges, v1, bus._pair_floors, None, bus._pair_activity_gen.get(pair, 0)),
            )
        self.assertEqual(calls[0], 1)
        self.assertIn(pair, bus._pending)

    def test_sync_bus_fx_repeated_5s_refreshes_keep_cross_quote_floors_valid(self):
        clock = [20000.0]
        buy = _inst("binance", "ETH", "USDT")
        sell = _inst("hyperliquid", "ETH", "USDC")
        pair = (buy.market.key, sell.market.key)
        bus = CandidateBus(enter_bps=5.0)
        bus.set_allowed_edges({pair})
        bus.compile([buy, sell])

        with tempfile.TemporaryDirectory() as tmp, Store(Path(tmp) / "eng.db") as store:
            market = SimpleNamespace(mapping={buy.market.key: buy, sell.market.key: sell}, clock=lambda: clock[0])
            accounts = SimpleNamespace(cross=SimpleNamespace(), bitget=SimpleNamespace())
            eng = Engine(store, market, accounts, clock=lambda: clock[0])
            eng.ws_books = SimpleNamespace(bus=bus)
            key = eng._v2_baseline_key(buy.base, (buy, sell))
            entry = SimpleNamespace(
                stats=dict(ready=True, blocked=False, first_at=clock[0] - 300, latest_at=clock[0], baseline_bps="70"),
                since=clock[0] - 21600,
                until=clock[0],
                no_future=True,
                reversed_stats=None,
                context=__import__("tools.crossex_exec.baseline_cache", fromlist=["arithmetic_context"]).arithmetic_context(),
                revision=store.baseline_revision(key),
            )
            with patch.object(eng.baseline._cache, "get", side_effect=lambda k: entry if k == key else None):
                snap1 = dict(captured_at=clock[0], equity="500", positions={}, notionals={}, liabilities=[],
                             external_fx={"USDC": _fx_rows(clock[0], "0.9998", "1.0001")})
                eng.account_cache.publish(snap1)
                eng.sync_bus_fx()
                eng.refresh_pair_floors()
                v_init = bus._fx_version
                self.assertEqual(bus.floor_metrics(clock[0])["valid"], 1)

                # 模拟 15s 地板 TTL 内连续两次 5s 账户刷新（USDC 汇率边界不变，仅时间推进）：
                # 即使尚未重跑 refresh_pair_floors()，fx_version 不自增且现有跨币地板持续有效。
                for _ in range(2):
                    clock[0] += 5.0
                    entry.stats["latest_at"] = clock[0]
                    entry.until = clock[0]
                    snap_next = dict(snap1, captured_at=clock[0],
                                     external_fx={"USDC": _fx_rows(clock[0], "0.9998", "1.0001")})
                    eng.account_cache.publish(snap_next)
                    eng.sync_bus_fx()
                    self.assertEqual(bus._fx_version, v_init)
                    self.assertEqual(bus.floor_metrics(clock[0])["valid"], 1)

                # 到达 15s 地板 TTL 后平滑续期地板，仍不递增 fx_version。
                clock[0] += 5.0
                entry.stats["latest_at"] = clock[0]
                entry.until = clock[0]
                snap_15 = dict(snap1, captured_at=clock[0],
                               external_fx={"USDC": _fx_rows(clock[0], "0.9998", "1.0001")})
                eng.account_cache.publish(snap_15)
                eng.sync_bus_fx()
                eng.refresh_pair_floors()
                self.assertEqual(bus._fx_version, v_init)
                self.assertEqual(bus.floor_metrics(clock[0])["valid"], 1)

                # 汇率边界真正移动 1 tick：必须立即递增 fx_version 并使旧地板失效。
                clock[0] += 1.0
                snap_moved = dict(snap1, captured_at=clock[0],
                                  external_fx={"USDC": _fx_rows(clock[0], "0.9997", "1.0001")})
                eng.account_cache.publish(snap_moved)
                eng.sync_bus_fx()
                self.assertEqual(bus._fx_version, v_init + 1)
                self.assertEqual(bus.floor_metrics(clock[0])["valid"], 0)


class WindowProofLruTests(unittest.TestCase):
    def test_retains_keys_past_old_4096_cliff_and_evicts_oldest_cold_only(self):
        proofs = {}
        self.assertGreaterEqual(_WINDOW_PROOF_LIMIT, 16384)
        for i in range(5000):
            _remember_window_proof(proofs, f"k{i}", (1, 0, None), 100.0, 200.0)
        self.assertEqual(len(proofs), 5000)
        self.assertIn("k0", proofs)
        self.assertIn("k4999", proofs)

        # 验证小容量下按 LRU 逐条淘汰最老冷键，命中过的热键（无论 _window_proven 还是 _proven_window_since）不被淘汰。
        small = _ProofMap()
        with patch.object(storage_mod, "_WINDOW_PROOF_LIMIT", 8):
            for i in range(8):
                _remember_window_proof(small, f"k{i}", (1, 0, None), 100.0, 200.0)
            hot = SimpleNamespace(since=100.0, until=200.0, revision=(1, 0, None))
            self.assertTrue(_window_proven(small, "k0", hot))
            holder = SimpleNamespace(_no_future_after=small)
            self.assertEqual(_proven_window_since(holder, "k1", (1, 0, None), 200.0), 100.0)
            _remember_window_proof(small, "k8", (1, 0, None), 100.0, 200.0)
            _remember_window_proof(small, "k9", (1, 0, None), 100.0, 200.0)
            self.assertEqual(len(small), 8)
            self.assertIn("k0", small)
            self.assertIn("k1", small)
            self.assertNotIn("k2", small)
            self.assertNotIn("k3", small)
            # 无序相等兼容：与普通 dict 比较不受 LRU 顺序影响，且与非 dict 比较 != 为 True。
            self.assertEqual(small, dict(reversed(list(small.items()))))
            self.assertNotEqual(small, None)
            self.assertNotEqual(small, 123)

    def test_concurrent_proof_read_write_evict_clear_has_no_race(self):
        proofs = _ProofMap()
        holder = SimpleNamespace(_no_future_after=proofs)
        errors = []

        def worker(tid: int):
            try:
                for step in range(800):
                    key = f"k{(tid * 97 + step) % 64}"
                    rev = (step % 5, 0, None)
                    _remember_window_proof(proofs, key, rev, 100.0, 200.0 + (step % 3))
                    prev = SimpleNamespace(since=100.0, until=200.0 + (step % 3), revision=rev)
                    _window_proven(proofs, key, prev)
                    _proven_window_since(holder, key, rev, 200.0 + (step % 3))
                    if step % 250 == 0:
                        _clear_window_proofs(proofs)
            except BaseException as exc:
                errors.append(exc)

        with patch.object(storage_mod, "_WINDOW_PROOF_LIMIT", 32):
            threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=15)
                self.assertFalse(t.is_alive())
        self.assertEqual(errors, [])
        self.assertLessEqual(len(proofs), 32)


if __name__ == "__main__":
    unittest.main()
