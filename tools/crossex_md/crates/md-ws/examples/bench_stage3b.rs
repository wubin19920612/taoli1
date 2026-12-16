//! 阶段 3B 百万帧微基准与 6+2 所 Golden Frame Replay 字节级指纹校验。
//!
//! 用法：
//! `cargo run --release -p md-ws --example bench_stage3b`

use md_link::CoalescingOutbox;
use md_ws::{DesiredSlot, FeedAction, FeedMachine, Venue};
use std::alloc::{GlobalAlloc, Layout, System};
use std::collections::BTreeMap;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::time::Instant;

struct CountingAlloc;

static TRACKING: AtomicBool = AtomicBool::new(false);
static ALLOC_CALLS: AtomicU64 = AtomicU64::new(0);
static ALLOC_BYTES: AtomicU64 = AtomicU64::new(0);

#[global_allocator]
static GLOBAL: CountingAlloc = CountingAlloc;

unsafe impl GlobalAlloc for CountingAlloc {
    unsafe fn alloc(&self, layout: Layout) -> *mut u8 {
        if TRACKING.load(Ordering::Relaxed) {
            ALLOC_CALLS.fetch_add(1, Ordering::Relaxed);
            ALLOC_BYTES.fetch_add(layout.size() as u64, Ordering::Relaxed);
        }
        System.alloc(layout)
    }

    unsafe fn dealloc(&self, ptr: *mut u8, layout: Layout) {
        System.dealloc(ptr, layout)
    }

    unsafe fn realloc(&self, ptr: *mut u8, layout: Layout, new_size: usize) -> *mut u8 {
        if TRACKING.load(Ordering::Relaxed) {
            ALLOC_CALLS.fetch_add(1, Ordering::Relaxed);
            ALLOC_BYTES.fetch_add(new_size as u64, Ordering::Relaxed);
        }
        System.realloc(ptr, layout, new_size)
    }
}

fn reset_alloc_counters() {
    ALLOC_CALLS.store(0, Ordering::SeqCst);
    ALLOC_BYTES.store(0, Ordering::SeqCst);
}

fn slot(idx: u32, raw: &str) -> DesiredSlot {
    DesiredSlot {
        idx,
        raw_symbol: raw.to_string(),
        slot_epoch: 1,
        enabled: true,
    }
}

fn flush_sync(fm: &mut FeedMachine, mono: u64, wall: i64) {
    for a in fm.sync(None, mono, wall) {
        if let FeedAction::SendText { cmd_id, .. } = a {
            if cmd_id != 0 {
                fm.on_command_flushed(cmd_id);
            }
        }
    }
}

fn build_50_levels_json(base_bid: u64, base_ask: u64) -> (String, String) {
    let mut bids = String::from("[");
    let mut asks = String::from("[");
    for i in 0..50u64 {
        if i > 0 {
            bids.push(',');
            asks.push(',');
        }
        bids.push_str(&format!(r#"["{}.50","{}.25"]"#, base_bid - i, i + 1));
        asks.push_str(&format!(r#"["{}.50","{}.75"]"#, base_ask + i, i + 1));
    }
    bids.push(']');
    asks.push(']');
    (bids, asks)
}

fn build_hl_20_levels_json(base_bid: u64, base_ask: u64, tick: u64) -> String {
    let mut bids = String::from("[");
    let mut asks = String::from("[");
    for i in 0..20u64 {
        if i > 0 {
            bids.push(',');
            asks.push(',');
        }
        let qty_b = ((i + tick) % 9) + 1;
        let qty_a = ((i + tick + 3) % 9) + 1;
        bids.push_str(&format!(
            r#"{{"px":"{}.1","sz":"{}.5","n":2}}"#,
            base_bid - i,
            qty_b
        ));
        asks.push_str(&format!(
            r#"{{"px":"{}.2","sz":"{}.5","n":3}}"#,
            base_ask + i,
            qty_a
        ));
    }
    bids.push(']');
    asks.push(']');
    format!("[{bids},{asks}]")
}

/// FNV-1a 64-bit 摘要，用于离线字节等价零差异核验。
fn fnv1a_update(mut h: u64, bytes: &[u8]) -> u64 {
    for &b in bytes {
        h ^= b as u64;
        h = h.wrapping_mul(0x1000_0000_01b3);
    }
    h
}

fn setup_machines(base_mono: u64, base_wall: i64, base_ms: u64) -> [FeedMachine; 7] {
    let (b50, a50) = build_50_levels_json(50_000, 50_001);

    // 0: Binance
    let mut bn = FeedMachine::new(Venue::Binance, 0, 1, false, base_mono, base_wall, BTreeMap::new());
    bn.upsert_desired(slot(1, "BTCUSDT"));
    flush_sync(&mut bn, base_mono, base_wall);
    let _ = bn.handle_text_frame(r#"{"result":null,"id":1}"#, base_mono + 1, base_wall + 1);

    // 1: Bybit (50-level snapshot primed)
    let mut by = FeedMachine::new(Venue::Bybit, 1, 1, false, base_mono, base_wall, BTreeMap::new());
    by.upsert_desired(slot(2, "BTCUSDT"));
    flush_sync(&mut by, base_mono, base_wall);
    let _ = by.handle_text_frame(
        r#"{"op":"subscribe","success":true,"req_id":"1"}"#,
        base_mono + 1,
        base_wall + 1,
    );
    let by_snap = format!(
        r#"{{"topic":"orderbook.50.BTCUSDT","type":"snapshot","cts":{base_ms},"data":{{"s":"BTCUSDT","u":1,"seq":10,"b":{b50},"a":{a50}}}}}"#
    );
    let _ = by.handle_text_frame(&by_snap, base_mono + 2, base_wall + 2);

    // 2: Gate (50-level snapshot primed)
    let mut gt = FeedMachine::new(Venue::Gate, 2, 1, false, base_mono, base_wall, BTreeMap::new());
    gt.upsert_desired(slot(3, "BTC_USDT"));
    flush_sync(&mut gt, base_mono, base_wall);
    let _ = gt.handle_text_frame(
        r#"{"event":"subscribe","id":1,"channel":"futures.obu","payload":["ob.BTC_USDT.50"],"result":{"status":"success"}}"#,
        base_mono + 1,
        base_wall + 1,
    );
    let gt_snap = format!(
        r#"{{"channel":"futures.obu","result":{{"s":"ob.BTC_USDT.50","t":{base_ms},"u":1,"full":true,"b":{b50},"a":{a50}}}}}"#
    );
    let _ = gt.handle_text_frame(&gt_snap, base_mono + 2, base_wall + 2);

    // 3: OKX
    let mut okx = FeedMachine::new(Venue::Okx, 3, 1, false, base_mono, base_wall, BTreeMap::new());
    okx.upsert_desired(slot(4, "BTC-USDT-SWAP"));
    flush_sync(&mut okx, base_mono, base_wall);
    let _ = okx.handle_text_frame(
        r#"{"event":"subscribe","id":"1","arg":{"channel":"books5","instId":"BTC-USDT-SWAP"}}"#,
        base_mono + 1,
        base_wall + 1,
    );

    // 4: Bitget
    let mut bg = FeedMachine::new(Venue::Bitget, 4, 1, false, base_mono, base_wall, BTreeMap::new());
    bg.upsert_desired(slot(5, "BTCUSDT"));
    flush_sync(&mut bg, base_mono, base_wall);
    let _ = bg.handle_text_frame(
        r#"{"event":"subscribe","arg":{"channel":"books5","instId":"BTCUSDT","instType":"USDT-FUTURES"}}"#,
        base_mono + 1,
        base_wall + 1,
    );

    // 5: Hyperliquid
    let mut hl = FeedMachine::new(Venue::Hyperliquid, 5, 1, false, base_mono, base_wall, BTreeMap::new());
    hl.upsert_desired(slot(6, "ETH"));
    flush_sync(&mut hl, base_mono, base_wall);
    let _ = hl.handle_text_frame(
        r#"{"channel":"subscriptionResponse","data":{"method":"subscribe","subscription":{"type":"l2Book","coin":"ETH","fast":true}}}"#,
        base_mono + 1,
        base_wall + 1,
    );

    // 6: Lighter (50-level snapshot primed)
    let mut lids = BTreeMap::new();
    lids.insert("ETH".to_string(), 0u64);
    let mut lt = FeedMachine::new(Venue::Lighter, 6, 1, false, base_mono, base_wall, lids);
    lt.upsert_desired(slot(7, "ETH"));
    let _ = lt.handle_text_frame(r#"{"type":"connected"}"#, base_mono + 1, base_wall + 1);
    let mut lb = String::from("[");
    let mut la = String::from("[");
    for i in 0..50u64 {
        if i > 0 {
            lb.push(',');
            la.push(',');
        }
        lb.push_str(&format!(r#"{{"price":"{}.00","size":"{}.5"}}"#, 2500 - i, i + 1));
        la.push_str(&format!(r#"{{"price":"{}.00","size":"{}.5"}}"#, 2501 + i, i + 1));
    }
    lb.push(']');
    la.push(']');
    let us = base_ms * 1000;
    let lt_snap = format!(
        r#"{{"type":"subscribed/order_book","channel":"order_book:0","offset":1,"order_book":{{"code":0,"offset":1,"nonce":1,"last_updated_at":{us},"bids":{lb},"asks":{la}}}}}"#
    );
    let _ = lt.handle_text_frame(&lt_snap, base_mono + 2, base_wall + 2);

    [bn, by, gt, okx, bg, hl, lt]
}

fn build_frame_corpus(base_ms: u64, per_venue: usize) -> Vec<(usize, String)> {
    // 权重贴近东京实盘：Bybit/Gate 增量 + Binance/OKX/Bitget/Hyperliquid/Lighter
    let mut frames = Vec::with_capacity(per_venue * 7);
    for i in 0..per_venue {
        let step = (i as u64) + 2;
        let ts = base_ms + step * 10;
        let q1 = (step % 9) + 1;
        let q2 = ((step + 3) % 9) + 1;

        // 0: Binance depth5
        frames.push((
            0,
            format!(
                r#"{{"stream":"btcusdt@depth5@100ms","data":{{"s":"BTCUSDT","T":{ts},"u":{step},"b":[["50000.50","{q1}.25"],["49999.50","2.50"],["49998.50","3.00"],["49997.50","4.00"],["49996.50","5.00"]],"a":[["50001.50","{q2}.75"],["50002.50","2.00"],["50003.50","3.00"],["50004.50","4.00"],["50005.50","5.00"]]}}}}"#
            ),
        ));

        // 1: Bybit delta (含修改已有档、插入临时档、删档 qty==0)
        let del_or_add = if step % 2 == 0 {
            r#"["49990.50","0"],["49989.25","1.50"]"#
        } else {
            r#"["49989.25","0"],["49990.50","11.25"]"#
        };
        frames.push((
            1,
            format!(
                r#"{{"topic":"orderbook.50.BTCUSDT","type":"delta","cts":{ts},"data":{{"s":"BTCUSDT","u":{step},"seq":{},"b":[["50000.50","{q1}.25"],{del_or_add}],"a":[["50001.50","{q2}.75"],["50010.50","0"],["50010.50","8.00"]]}}}}"#,
                10 + step
            ),
        ));

        // 2: Gate delta (含 U = prev_u + 1, qty==0 删档)
        frames.push((
            2,
            format!(
                r#"{{"channel":"futures.obu","event":"update","result":{{"s":"ob.BTC_USDT.50","t":{ts},"U":{step},"u":{step},"b":[["50000.50","{q1}.25"],{del_or_add}],"a":[["50001.50","{q2}.75"]]}}}}"#
            ),
        ));

        // 3: OKX books5 (4元素数组)
        frames.push((
            3,
            format!(
                r#"{{"arg":{{"channel":"books5","instId":"BTC-USDT-SWAP"}},"data":[{{"ts":"{ts}","bids":[["50000.5","{q1}","0","1"],["49999.5","2","0","1"],["49998.5","3","0","1"],["49997.5","4","0","1"],["49996.5","5","0","1"]],"asks":[["50001.5","{q2}","0","1"],["50002.5","2","0","1"],["50003.5","3","0","1"],["50004.5","4","0","1"],["50005.5","5","0","1"]]}}]}}"#
            ),
        ));

        // 4: Bitget books5
        frames.push((
            4,
            format!(
                r#"{{"arg":{{"channel":"books5","instId":"BTCUSDT","instType":"USDT-FUTURES"}},"data":[{{"ts":"{ts}","bids":[["50000.5","{q1}"],["49999.5","2"],["49998.5","3"],["49997.5","4"],["49996.5","5"]],"asks":[["50001.5","{q2}"],["50002.5","2"],["50003.5","3"],["50004.5","4"],["50005.5","5"]]}}]}}"#
            ),
        ));

        // 5: Hyperliquid l2Book 20 档对象数组
        let hl_lvls = build_hl_20_levels_json(2500, 2501, step);
        frames.push((
            5,
            format!(
                r#"{{"channel":"l2Book","data":{{"coin":"ETH","time":{ts},"levels":{hl_lvls}}}}}"#
            ),
        ));

        // 6: Lighter update/order_book delta (含对象键与 qty==0 删档)
        let prev_nonce = step - 1;
        let us = ts * 1000;
        let lt_b = if step % 2 == 0 {
            format!(
                r#"[{{"price":"2500.00","size":"{q1}.5"}},{{"price":"2495.00","size":"0"}},{{"price":"2494.50","size":"2.0"}}]"#
            )
        } else {
            format!(
                r#"[{{"price":"2500.00","size":"{q1}.5"}},{{"price":"2494.50","size":"0"}},{{"price":"2495.00","size":"6.5"}}]"#
            )
        };
        frames.push((
            6,
            format!(
                r#"{{"type":"update/order_book","channel":"order_book:0","offset":{step},"order_book":{{"offset":{step},"begin_nonce":{prev_nonce},"nonce":{step},"last_updated_at":{us},"bids":{lt_b},"asks":[{{"price":"2501.00","size":"{q2}.5"}}]}}}}"#
            ),
        ));
    }
    frames
}

fn main() {
    let base_wall: i64 = 1_796_570_000_000_000_000;
    let base_ms: u64 = 1_796_570_000_000;
    let base_mono: u64 = 10_000_000_000;

    // 1) Golden 字节等价指纹（7 所 × 50 帧 = 350 帧，含 outbox 批编码）
    let golden_corpus = build_frame_corpus(base_ms, 50);
    let mut golden_machines = setup_machines(base_mono, base_wall, base_ms);
    let mut golden_outbox = CoalescingOutbox::new();
    let mut wire_hash: u64 = 0xcbf2_9ce4_8422_2325;
    let mut golden_updates: u64 = 0;
    let mut golden_frames_out: u64 = 0;
    for (idx, (m_idx, payload)) in golden_corpus.iter().enumerate() {
        let mono = base_mono + ((idx as u64) + 10) * 1_000_000;
        let wall = base_wall + ((idx as i64) + 10) * 1_000_000;
        let acts = golden_machines[*m_idx].handle_text_frame(payload, mono, wall);
        for act in acts {
            if let FeedAction::BookUpdate(upd) = act {
                golden_updates += 1;
                golden_outbox.push_book_update(upd, mono).unwrap();
            }
        }
        if (idx + 1) % 7 == 0 {
            let drained = golden_outbox.drain_frames(mono).unwrap();
            for f in drained {
                golden_frames_out += 1;
                let wire = f.encode_to_bytes();
                wire_hash = fnv1a_update(wire_hash, &wire);
            }
        }
    }
    println!(
        "GOLDEN_REPLAY_DIGEST updates={golden_updates} out_frames={golden_frames_out} fnv1a=0x{wire_hash:016x}"
    );

    // 2) 百万帧微基准（预构造 7 所 × 143 轮 = 1,001 帧语料模板；为保持递增序列按批重跑 1,000 轮 = 1,001,000 帧）
    //    每轮开始前重置机器状态（不计入计时/分配），确保 100% 真实走满全部 7 所正常更新路径（0 gap / 0 duplicate）。
    let per_venue = 143usize;
    let rounds = 1_000usize;
    let corpus = build_frame_corpus(base_ms, per_venue);
    let total_frames = corpus.len() * rounds;

    // 预热
    {
        let mut warm = setup_machines(base_mono, base_wall, base_ms);
        for (i, (m_idx, payload)) in corpus.iter().enumerate() {
            let mono = base_mono + ((i as u64) + 10) * 1_000_000;
            let wall = base_wall + ((i as i64) + 10) * 1_000_000;
            let _ = warm[*m_idx].handle_text_frame(payload, mono, wall);
        }
    }

    reset_alloc_counters();
    let mut total_elapsed_ns: u128 = 0;
    let mut total_updates: u64 = 0;
    let mut total_out_bytes: u64 = 0;
    let mut outbox = CoalescingOutbox::new();

    for _ in 0..rounds {
        let mut machines = setup_machines(base_mono, base_wall, base_ms);
        let t0 = Instant::now();
        TRACKING.store(true, Ordering::SeqCst);
        for (i, (m_idx, payload)) in corpus.iter().enumerate() {
            let mono = base_mono + ((i as u64) + 10) * 1_000_000;
            let wall = base_wall + ((i as i64) + 10) * 1_000_000;
            let acts = machines[*m_idx].handle_text_frame(payload, mono, wall);
            for act in acts {
                if let FeedAction::BookUpdate(upd) = act {
                    total_updates += 1;
                    outbox.push_book_update(upd, mono).unwrap();
                }
            }
            if (i + 1) % 21 == 0 {
                let drained = outbox.drain_frames(mono).unwrap();
                for f in drained {
                    total_out_bytes += f.payload.len() as u64;
                }
            }
        }
        let drained = outbox.drain_frames(base_mono + 999_000_000_000).unwrap();
        for f in drained {
            total_out_bytes += f.payload.len() as u64;
        }
        TRACKING.store(false, Ordering::SeqCst);
        total_elapsed_ns += t0.elapsed().as_nanos();
    }

    let alloc_calls = ALLOC_CALLS.load(Ordering::SeqCst);
    let alloc_bytes = ALLOC_BYTES.load(Ordering::SeqCst);
    let elapsed_ms = (total_elapsed_ns as f64) / 1_000_000.0;
    let fps = (total_frames as f64) / ((total_elapsed_ns as f64) / 1_000_000_000.0);
    let allocs_per_frame = (alloc_calls as f64) / (total_frames as f64);
    let bytes_per_frame = (alloc_bytes as f64) / (total_frames as f64);

    println!(
        "BENCH_1M frames={total_frames} updates={total_updates} out_bytes={total_out_bytes} elapsed_ms={elapsed_ms:.2} throughput_fps={fps:.0} alloc_calls={alloc_calls} allocs_per_frame={allocs_per_frame:.2} alloc_bytes={alloc_bytes} bytes_per_frame={bytes_per_frame:.1}"
    );
}
