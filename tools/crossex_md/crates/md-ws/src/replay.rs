//! Golden Frame Replay 离线回放驱动（G0 门禁：8 所确定性帧序列零差异验证）。

use crate::book::{DesiredSlot, FeedAction, FeedMachine};
use crate::venues::Venue;
use md_link::BookUpdate;
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RecordedFrame {
    pub payload: String,
    pub recv_mono_ns: u64,
    pub recv_wall_ns: i64,
    #[serde(default)]
    pub binary_hex: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct ReplayEmission {
    pub kind: String,
    pub idx: u32,
    pub slot_epoch: u32,
    pub rust_shard_epoch: u32,
    pub record_flags: u16,
    pub revision: u64,
    pub exch_ms: u64,
    pub bids: Vec<(String, String)>,
    pub asks: Vec<(String, String)>,
    pub event_kind: Option<u16>,
}

#[derive(Debug, Default)]
pub struct ReplaySummary {
    pub emissions: Vec<ReplayEmission>,
    pub sent_commands: Vec<String>,
    pub dropped_reason: Option<String>,
    pub deep_anomaly_drops: u64,
}

/// 在纯离线 Sans-IO `FeedMachine` 上确定性回放录制帧，返回全部产出记录与出站命令。
pub fn replay_venue_frames(
    venue: Venue,
    slots: Vec<DesiredSlot>,
    lighter_ids: BTreeMap<String, u64>,
    frames: &[RecordedFrame],
    auto_resub_on_gap: bool,
) -> ReplaySummary {
    let start_mono = frames.first().map(|f| f.recv_mono_ns).unwrap_or(1_000_000_000);
    let start_wall = frames
        .first()
        .map(|f| f.recv_wall_ns)
        .unwrap_or(1_700_000_000_000_000_000);
    let mut machine = FeedMachine::new(venue, 0, 1, false, start_mono, start_wall, lighter_ids);
    machine.auto_resub_on_gap = auto_resub_on_gap;
    for slot in slots {
        machine.upsert_desired(slot);
    }

    let mut summary = ReplaySummary::default();
    let init_acts = machine.sync(None, start_mono, start_wall);
    collect_actions(&mut machine, init_acts, &mut summary);

    for frame in frames {
        let acts = machine.handle_text_frame(&frame.payload, frame.recv_mono_ns, frame.recv_wall_ns);
        collect_actions(&mut machine, acts, &mut summary);
        if summary.dropped_reason.is_some() {
            break;
        }
    }
    summary.deep_anomaly_drops = machine.deep_anomaly_drops_total;
    summary
}

fn collect_actions(machine: &mut FeedMachine, actions: Vec<FeedAction>, summary: &mut ReplaySummary) {
    for act in actions {
        match act {
            FeedAction::SendText { cmd_id, text, .. } => {
                summary.sent_commands.push(text);
                if cmd_id != 0 {
                    machine.on_command_flushed(cmd_id);
                }
            }
            FeedAction::SubAck {
                idx,
                slot_epoch,
                rust_shard_epoch,
                ..
            } => {
                summary.emissions.push(ReplayEmission {
                    kind: "sub_ack".into(),
                    idx,
                    slot_epoch,
                    rust_shard_epoch,
                    record_flags: 0,
                    revision: 0,
                    exch_ms: 0,
                    bids: Vec::new(),
                    asks: Vec::new(),
                    event_kind: None,
                });
            }
            FeedAction::UnsubAck { idx, slot_epoch } => {
                summary.emissions.push(ReplayEmission {
                    kind: "unsub_ack".into(),
                    idx,
                    slot_epoch,
                    rust_shard_epoch: machine.rust_shard_epoch,
                    record_flags: 0,
                    revision: 0,
                    exch_ms: 0,
                    bids: Vec::new(),
                    asks: Vec::new(),
                    event_kind: None,
                });
            }
            FeedAction::BookUpdate(BookUpdate::Top(r)) => {
                let bids = r
                    .bids
                    .iter()
                    .map(|l| {
                        (
                            String::from_utf8_lossy(&l.px).into_owned(),
                            String::from_utf8_lossy(&l.qty).into_owned(),
                        )
                    })
                    .collect();
                let asks = r
                    .asks
                    .iter()
                    .map(|l| {
                        (
                            String::from_utf8_lossy(&l.px).into_owned(),
                            String::from_utf8_lossy(&l.qty).into_owned(),
                        )
                    })
                    .collect();
                summary.emissions.push(ReplayEmission {
                    kind: "top".into(),
                    idx: r.idx,
                    slot_epoch: r.slot_epoch,
                    rust_shard_epoch: r.rust_shard_epoch,
                    record_flags: r.record_flags,
                    revision: r.revision,
                    exch_ms: r.exch_ms,
                    bids,
                    asks,
                    event_kind: None,
                });
            }
            FeedAction::BookUpdate(BookUpdate::Touch(r)) => {
                summary.emissions.push(ReplayEmission {
                    kind: "touch".into(),
                    idx: r.idx,
                    slot_epoch: r.slot_epoch,
                    rust_shard_epoch: r.rust_shard_epoch,
                    record_flags: r.record_flags,
                    revision: r.revision,
                    exch_ms: r.exch_ms,
                    bids: Vec::new(),
                    asks: Vec::new(),
                    event_kind: None,
                });
            }
            FeedAction::SlotEvent(ev) => {
                summary.emissions.push(ReplayEmission {
                    kind: "slot_event".into(),
                    idx: ev.idx,
                    slot_epoch: ev.slot_epoch,
                    rust_shard_epoch: ev.rust_shard_epoch,
                    record_flags: ev.flags,
                    revision: 0,
                    exch_ms: ev.exch_stamp_ms,
                    bids: Vec::new(),
                    asks: Vec::new(),
                    event_kind: Some(ev.kind),
                });
            }
            FeedAction::DropConnection { reason } => {
                summary.dropped_reason = Some(reason.to_string());
            }
            FeedAction::SendPing { .. } | FeedAction::SendPong { .. } => {}
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use md_proto::{
        BOOK_FLAG_CHANGED, BOOK_FLAG_DEPTH_CHANGED, BOOK_FLAG_SNAPSHOT_RESET,
        BOOK_FLAG_TOP_PX_CHANGED, SLOT_EVENT_GAP,
    };

    fn slot(idx: u32, raw: &str) -> DesiredSlot {
        DesiredSlot {
            idx,
            raw_symbol: raw.to_string(),
            slot_epoch: 1,
            enabled: true,
        }
    }

    #[test]
    fn golden_replay_all_eight_venues_core_lifecycle() {
        let base_wall: i64 = 1_796_570_000_000_000_000;
        let base_ms: u64 = 1_796_570_000_000;
        let base_mono: u64 = 10_000_000_000;

        // 1. Binance: ACK barrier -> snapshot -> duplicate u ignored -> price update -> deep level exact
        let bn = replay_venue_frames(
            Venue::Binance,
            vec![slot(1, "BTCUSDT")],
            BTreeMap::new(),
            &[
                // Pre-ACK frame ignored
                RecordedFrame {
                    payload: format!(r#"{{"stream":"btcusdt@depth5@100ms","data":{{"s":"BTCUSDT","T":{base_ms},"u":9,"b":[["90","1"]],"a":[["110","1"]]}}}}"#),
                    recv_mono_ns: base_mono + 1_000_000,
                    recv_wall_ns: base_wall + 1_000_000,
                    binary_hex: None,
                },
                // ACK id=1
                RecordedFrame {
                    payload: r#"{"result":null,"id":1}"#.into(),
                    recv_mono_ns: base_mono + 2_000_000,
                    recv_wall_ns: base_wall + 2_000_000,
                    binary_hex: None,
                },
                // Snapshot u=10
                RecordedFrame {
                    payload: format!(r#"{{"stream":"btcusdt@depth5@100ms","data":{{"s":"BTCUSDT","T":{base_ms},"u":10,"b":[["99.0","1.500"],["98.5","2"]],"a":[["101.0","2.50"],["102.0","3"]]}}}}"#),
                    recv_mono_ns: base_mono + 3_000_000,
                    recv_wall_ns: base_wall + 3_000_000,
                    binary_hex: None,
                },
                // Duplicate u=10 ignored
                RecordedFrame {
                    payload: format!(r#"{{"stream":"btcusdt@depth5@100ms","data":{{"s":"BTCUSDT","T":{},"u":10,"b":[["99.0","1.500"]],"a":[["101.0","2.50"]]}}}}"#, base_ms + 50),
                    recv_mono_ns: base_mono + 50_000_000,
                    recv_wall_ns: base_wall + 50_000_000,
                    binary_hex: None,
                },
                // Identical top with new u=11 -> TouchRecord (BOOK_FLAG_CHANGED == 0)
                RecordedFrame {
                    payload: format!(r#"{{"stream":"btcusdt@depth5@100ms","data":{{"s":"BTCUSDT","T":{},"u":11,"b":[["99.0","1.500"],["98.5","2"]],"a":[["101.0","2.50"],["102.0","3"]]}}}}"#, base_ms + 100),
                    recv_mono_ns: base_mono + 100_000_000,
                    recv_wall_ns: base_wall + 100_000_000,
                    binary_hex: None,
                },
                // Qty change only -> TopRecord with CHANGED | DEPTH_CHANGED (NOT TOP_PX_CHANGED)
                RecordedFrame {
                    payload: format!(r#"{{"stream":"btcusdt@depth5@100ms","data":{{"s":"BTCUSDT","T":{},"u":12,"b":[["99.0","3.000"],["98.5","2"]],"a":[["101.0","2.50"],["102.0","3"]]}}}}"#, base_ms + 200),
                    recv_mono_ns: base_mono + 200_000_000,
                    recv_wall_ns: base_wall + 200_000_000,
                    binary_hex: None,
                },
            ],
            true,
        );
        assert!(bn.dropped_reason.is_none());
        assert_eq!(bn.emissions.len(), 4);
        assert_eq!(bn.emissions[0].kind, "sub_ack");
        assert_eq!(bn.emissions[1].kind, "top");
        assert_eq!(bn.emissions[1].revision, 1);
        assert_eq!(bn.emissions[1].bids[0], ("99.0".into(), "1.500".into()));
        assert_eq!(bn.emissions[2].kind, "touch");
        assert_eq!(bn.emissions[2].revision, 2);
        assert_eq!(bn.emissions[2].record_flags & BOOK_FLAG_CHANGED, 0);
        assert_eq!(bn.emissions[3].kind, "top");
        assert_eq!(bn.emissions[3].revision, 3);
        assert_eq!(
            bn.emissions[3].record_flags,
            BOOK_FLAG_CHANGED | BOOK_FLAG_DEPTH_CHANGED | BOOK_FLAG_SNAPSHOT_RESET
        );
        assert_eq!(bn.emissions[3].record_flags & BOOK_FLAG_TOP_PX_CHANGED, 0);

        // 2. Aster: missing pu triggers SLOT_EVENT_GAP
        let ast = replay_venue_frames(
            Venue::Aster,
            vec![slot(2, "ETHUSDT")],
            BTreeMap::new(),
            &[
                RecordedFrame {
                    payload: r#"{"result":null,"id":1}"#.into(),
                    recv_mono_ns: base_mono + 1_000_000,
                    recv_wall_ns: base_wall + 1_000_000,
                    binary_hex: None,
                },
                RecordedFrame {
                    payload: format!(r#"{{"stream":"ethusdt@depth5@100ms","data":{{"s":"ETHUSDT","T":{base_ms},"U":99,"u":100,"pu":98,"b":[["2500","1"]],"a":[["2501","1"]]}}}}"#),
                    recv_mono_ns: base_mono + 2_000_000,
                    recv_wall_ns: base_wall + 2_000_000,
                    binary_hex: None,
                },
                RecordedFrame {
                    payload: format!(r#"{{"stream":"ethusdt@depth5@100ms","data":{{"s":"ETHUSDT","T":{},"U":100,"u":101,"b":[["2500","2"]],"a":[["2501","1"]]}}}}"#, base_ms + 50),
                    recv_mono_ns: base_mono + 50_000_000,
                    recv_wall_ns: base_wall + 50_000_000,
                    binary_hex: None,
                },
            ],
            false,
        );
        assert_eq!(ast.emissions.last().unwrap().kind, "slot_event");
        assert_eq!(ast.emissions.last().unwrap().event_kind, Some(SLOT_EVENT_GAP));

        // 3. Bybit: pre-ACK snapshot + 2 deltas staged -> ACK publishes merged book
        let by = replay_venue_frames(
            Venue::Bybit,
            vec![slot(3, "BTCUSDT")],
            BTreeMap::new(),
            &[
                // Delta before snapshot ignored
                RecordedFrame {
                    payload: format!(r#"{{"topic":"orderbook.50.BTCUSDT","type":"delta","cts":{base_ms},"data":{{"s":"BTCUSDT","u":9,"seq":19,"b":[["99","0"]],"a":[]}}}}"#),
                    recv_mono_ns: base_mono + 1_000_000,
                    recv_wall_ns: base_wall + 1_000_000,
                    binary_hex: None,
                },
                // Snapshot staged
                RecordedFrame {
                    payload: format!(r#"{{"topic":"orderbook.50.BTCUSDT","type":"snapshot","cts":{base_ms},"data":{{"s":"BTCUSDT","u":10,"seq":20,"b":[["99","1.5"],["98","2"]],"a":[["101","2.5"],["102","3"]]}}}}"#),
                    recv_mono_ns: base_mono + 2_000_000,
                    recv_wall_ns: base_wall + 2_000_000,
                    binary_hex: None,
                },
                // Delta 11 deletes bid 99
                RecordedFrame {
                    payload: format!(r#"{{"topic":"orderbook.50.BTCUSDT","type":"delta","cts":{},"data":{{"s":"BTCUSDT","u":11,"seq":21,"b":[["99","0"]],"a":[]}}}}"#, base_ms + 10),
                    recv_mono_ns: base_mono + 10_000_000,
                    recv_wall_ns: base_wall + 10_000_000,
                    binary_hex: None,
                },
                // Delta 12 updates ask 101 -> 4
                RecordedFrame {
                    payload: format!(r#"{{"topic":"orderbook.50.BTCUSDT","type":"delta","cts":{},"data":{{"s":"BTCUSDT","u":12,"seq":22,"b":[],"a":[["101","4"]]}}}}"#, base_ms + 20),
                    recv_mono_ns: base_mono + 20_000_000,
                    recv_wall_ns: base_wall + 20_000_000,
                    binary_hex: None,
                },
                // ACK arrives -> publishes merged staged book!
                RecordedFrame {
                    payload: r#"{"op":"subscribe","success":true,"req_id":"1"}"#.into(),
                    recv_mono_ns: base_mono + 30_000_000,
                    recv_wall_ns: base_wall + 30_000_000,
                    binary_hex: None,
                },
            ],
            true,
        );
        assert_eq!(by.emissions.len(), 2);
        assert_eq!(by.emissions[0].kind, "sub_ack");
        assert_eq!(by.emissions[1].kind, "top");
        assert_eq!(by.emissions[1].bids, vec![("98".into(), "2".into())]);
        assert_eq!(
            by.emissions[1].asks,
            vec![("101".into(), "4".into()), ("102".into(), "3".into())]
        );

        // 4. Gate: full snapshot -> contiguous delta (U == last_u + 1) -> gap (U jumps)
        let gt = replay_venue_frames(
            Venue::Gate,
            vec![slot(4, "BTC_USDT")],
            BTreeMap::new(),
            &[
                RecordedFrame {
                    payload: r#"{"event":"subscribe","id":1,"channel":"futures.obu","payload":["ob.BTC_USDT.50"],"result":{"status":"success"}}"#.into(),
                    recv_mono_ns: base_mono + 1_000_000,
                    recv_wall_ns: base_wall + 1_000_000,
                    binary_hex: None,
                },
                RecordedFrame {
                    payload: format!(r#"{{"channel":"futures.obu","result":{{"s":"ob.BTC_USDT.50","t":{base_ms},"u":100,"full":true,"b":[["90","1"]],"a":[["100","2"]]}}}}"#),
                    recv_mono_ns: base_mono + 2_000_000,
                    recv_wall_ns: base_wall + 2_000_000,
                    binary_hex: None,
                },
                RecordedFrame {
                    payload: format!(r#"{{"channel":"futures.obu","event":"update","result":{{"s":"ob.BTC_USDT.50","t":{},"U":101,"u":103,"b":[["91","2"]]}}}}"#, base_ms + 10),
                    recv_mono_ns: base_mono + 10_000_000,
                    recv_wall_ns: base_wall + 10_000_000,
                    binary_hex: None,
                },
                RecordedFrame {
                    payload: format!(r#"{{"channel":"futures.obu","event":"update","result":{{"s":"ob.BTC_USDT.50","t":{},"U":105,"u":106,"b":[["92","1"]]}}}}"#, base_ms + 20),
                    recv_mono_ns: base_mono + 20_000_000,
                    recv_wall_ns: base_wall + 20_000_000,
                    binary_hex: None,
                },
            ],
            false,
        );
        assert_eq!(gt.emissions[2].bids, vec![("91".into(), "2".into()), ("90".into(), "1".into())]);
        assert_eq!(gt.emissions[3].kind, "slot_event");
        assert_eq!(gt.emissions[3].event_kind, Some(SLOT_EVENT_GAP));

        // 5. OKX (4-elem levels) & 6. Bitget (timestamp regression ignored)
        let okx = replay_venue_frames(
            Venue::Okx,
            vec![slot(5, "BTC-USDT-SWAP")],
            BTreeMap::new(),
            &[
                RecordedFrame {
                    payload: r#"{"event":"subscribe","id":"1","arg":{"channel":"books5","instId":"BTC-USDT-SWAP"}}"#.into(),
                    recv_mono_ns: base_mono + 1_000_000,
                    recv_wall_ns: base_wall + 1_000_000,
                    binary_hex: None,
                },
                RecordedFrame {
                    payload: format!(r#"{{"arg":{{"channel":"books5","instId":"BTC-USDT-SWAP"}},"data":[{{"ts":"{base_ms}","bids":[["100.1","2","0","1"]],"asks":[["100.2","3","0","2"]]}}]}}"#),
                    recv_mono_ns: base_mono + 2_000_000,
                    recv_wall_ns: base_wall + 2_000_000,
                    binary_hex: None,
                },
            ],
            true,
        );
        assert_eq!(okx.emissions[1].bids, vec![("100.1".into(), "2".into())]);

        let bg = replay_venue_frames(
            Venue::Bitget,
            vec![slot(6, "BTCUSDT")],
            BTreeMap::new(),
            &[
                RecordedFrame {
                    payload: r#"{"event":"subscribe","arg":{"channel":"books5","instId":"BTCUSDT","instType":"USDT-FUTURES"}}"#.into(),
                    recv_mono_ns: base_mono + 1_000_000,
                    recv_wall_ns: base_wall + 1_000_000,
                    binary_hex: None,
                },
                RecordedFrame {
                    payload: format!(r#"{{"arg":{{"channel":"books5","instId":"BTCUSDT","instType":"USDT-FUTURES"}},"data":[{{"ts":"{base_ms}","bids":[["100","1"]],"asks":[["101","1"]]}}]}}"#),
                    recv_mono_ns: base_mono + 2_000_000,
                    recv_wall_ns: base_wall + 2_000_000,
                    binary_hex: None,
                },
                // Older timestamp ignored
                RecordedFrame {
                    payload: format!(r#"{{"arg":{{"channel":"books5","instId":"BTCUSDT","instType":"USDT-FUTURES"}},"data":[{{"ts":"{}","bids":[["99","9"]],"asks":[["101","1"]]}}]}}"#, base_ms - 5),
                    recv_mono_ns: base_mono + 3_000_000,
                    recv_wall_ns: base_wall + 3_000_000,
                    binary_hex: None,
                },
            ],
            true,
        );
        assert_eq!(bg.emissions.len(), 2);

        // 7. Hyperliquid (l2Book fast=True, top 5 of 20)
        let hl = replay_venue_frames(
            Venue::Hyperliquid,
            vec![slot(7, "ETH")],
            BTreeMap::new(),
            &[
                RecordedFrame {
                    payload: r#"{"channel":"subscriptionResponse","data":{"method":"subscribe","subscription":{"type":"l2Book","coin":"ETH","fast":true}}}"#.into(),
                    recv_mono_ns: base_mono + 1_000_000,
                    recv_wall_ns: base_wall + 1_000_000,
                    binary_hex: None,
                },
                RecordedFrame {
                    payload: format!(r#"{{"channel":"l2Book","data":{{"coin":"ETH","time":{base_ms},"levels":[[{{"px":"2500.1","sz":"2.5","n":1}}],[{{"px":"2500.2","sz":"3.0","n":1}}]]}}}}"#),
                    recv_mono_ns: base_mono + 2_000_000,
                    recv_wall_ns: base_wall + 2_000_000,
                    binary_hex: None,
                },
            ],
            true,
        );
        assert_eq!(hl.emissions[1].bids, vec![("2500.1".into(), "2.5".into())]);
        assert_eq!(hl.emissions[1].asks, vec![("2500.2".into(), "3.0".into())]);

        // 8. Lighter (connected -> subscribe -> subscribed/order_book microsec -> update/order_book begin_nonce)
        let mut l_ids = BTreeMap::new();
        l_ids.insert("ETH".to_string(), 0u64);
        let us = base_ms * 1000;
        let lt = replay_venue_frames(
            Venue::Lighter,
            vec![slot(8, "ETH")],
            l_ids,
            &[
                RecordedFrame {
                    payload: r#"{"type":"connected"}"#.into(),
                    recv_mono_ns: base_mono + 1_000_000,
                    recv_wall_ns: base_wall + 1_000_000,
                    binary_hex: None,
                },
                RecordedFrame {
                    payload: format!(r#"{{"type":"subscribed/order_book","channel":"order_book:0","offset":100,"order_book":{{"code":0,"offset":100,"nonce":500,"last_updated_at":{us},"bids":[{{"price":"2500.00","size":"2.5"}}],"asks":[{{"price":"2500.50","size":"3.0"}}]}}}}"#),
                    recv_mono_ns: base_mono + 2_000_000,
                    recv_wall_ns: base_wall + 2_000_000,
                    binary_hex: None,
                },
                RecordedFrame {
                    payload: format!(r#"{{"type":"update/order_book","channel":"order_book:0","offset":101,"order_book":{{"offset":101,"begin_nonce":500,"nonce":501,"last_updated_at":{},"bids":[{{"price":"2500.00","size":"0"}},{{"price":"2500.20","size":"1.5"}}],"asks":[{{"price":"2500.50","size":"4.2"}}]}}}}"#, us + 100_000),
                    recv_mono_ns: base_mono + 100_000_000,
                    recv_wall_ns: base_wall + 100_000_000,
                    binary_hex: None,
                },
            ],
            true,
        );
        assert_eq!(lt.sent_commands, vec![r#"{"channel":"order_book/0","type":"subscribe"}"#]);
        assert_eq!(lt.emissions.len(), 3);
        assert_eq!(lt.emissions[0].kind, "sub_ack");
        assert_eq!(lt.emissions[1].exch_ms, base_ms);
        assert_eq!(lt.emissions[2].bids, vec![("2500.20".into(), "1.5".into())]);
        assert_eq!(lt.emissions[2].asks, vec![("2500.50".into(), "4.2".into())]);
    }

    #[test]
    fn deep_anomaly_drops_without_gap_while_top5_anomaly_triggers_gap() {
        let base_wall: i64 = 1_796_570_000_000_000_000;
        let base_ms: u64 = 1_796_570_000_000;
        let base_mono: u64 = 20_000_000_000;
        let huge_qty = format!("1.{}", "0".repeat(260)); // > 255 bytes

        // 深档（第 6 档）超 255B 字面量：仅丢档计数，不置 gap，顶 5 档完好发布
        let deep_snap = format!(
            r#"{{"topic":"orderbook.50.BTCUSDT","type":"snapshot","cts":{base_ms},"data":{{"s":"BTCUSDT","u":10,"seq":20,"b":[["100","1"],["99","1"],["98","1"],["97","1"],["96","1"],["95","{huge_qty}"]],"a":[["101","1"],["102","1"],["103","1"],["104","1"],["105","1"]]}}}}"#
        );
        let res = replay_venue_frames(
            Venue::Bybit,
            vec![slot(10, "BTCUSDT")],
            BTreeMap::new(),
            &[
                RecordedFrame {
                    payload: r#"{"op":"subscribe","success":true,"req_id":"1"}"#.into(),
                    recv_mono_ns: base_mono + 1_000_000,
                    recv_wall_ns: base_wall + 1_000_000,
                    binary_hex: None,
                },
                RecordedFrame {
                    payload: deep_snap,
                    recv_mono_ns: base_mono + 2_000_000,
                    recv_wall_ns: base_wall + 2_000_000,
                    binary_hex: None,
                },
            ],
            false,
        );
        assert_eq!(res.deep_anomaly_drops, 1);
        assert_eq!(res.emissions.len(), 2);
        assert_eq!(res.emissions[1].kind, "top");
        assert_eq!(res.emissions[1].bids.len(), 5);

        // 顶 1 档超 255B 字面量：必须 fail-closed 触发 SLOT_EVENT_GAP！
        let top_snap = format!(
            r#"{{"topic":"orderbook.50.BTCUSDT","type":"snapshot","cts":{base_ms},"data":{{"s":"BTCUSDT","u":11,"seq":21,"b":[["100","{huge_qty}"]],"a":[["101","1"]]}}}}"#
        );
        let res2 = replay_venue_frames(
            Venue::Bybit,
            vec![slot(11, "BTCUSDT")],
            BTreeMap::new(),
            &[
                RecordedFrame {
                    payload: r#"{"op":"subscribe","success":true,"req_id":"1"}"#.into(),
                    recv_mono_ns: base_mono + 1_000_000,
                    recv_wall_ns: base_wall + 1_000_000,
                    binary_hex: None,
                },
                RecordedFrame {
                    payload: top_snap,
                    recv_mono_ns: base_mono + 2_000_000,
                    recv_wall_ns: base_wall + 2_000_000,
                    binary_hex: None,
                },
            ],
            false,
        );
        assert_eq!(res2.emissions.last().unwrap().kind, "slot_event");
        assert_eq!(res2.emissions.last().unwrap().event_kind, Some(SLOT_EVENT_GAP));
    }

    #[test]
    fn watch_duplicate_ts_anomaly_and_rotation_catchup_promotion() {
        let base_wall: i64 = 1_796_570_000_000_000_000;
        let base_ms: u64 = 1_796_570_000_000;
        let base_mono: u64 = 30_000_000_000;

        let mut act = FeedMachine::new(Venue::Binance, 0, 1, false, base_mono, base_wall, BTreeMap::new());
        act.upsert_desired(slot(1, "BTCUSDT"));
        act.set_watch([1u32].into_iter().collect());
        for a in act.sync(None, base_mono, base_wall) {
            if let FeedAction::SendText { cmd_id, .. } = a {
                act.on_command_flushed(cmd_id);
            }
        }
        let _ = act.handle_text_frame(r#"{"result":null,"id":1}"#, base_mono + 1_000_000, base_wall + 1_000_000);
        let _ = act.handle_text_frame(
            &format!(r#"{{"stream":"btcusdt@depth5@100ms","data":{{"s":"BTCUSDT","T":{base_ms},"u":100,"b":[["100","1"]],"a":[["101","1"]]}}}}"#),
            base_mono + 2_000_000,
            base_wall + 2_000_000,
        );

        // 对冲 watch 键遇到重复 u=100 但交易所时间落后 5s -> 必须上报 SLOT_EVENT_TS_ANOMALY！
        let ts_acts = act.handle_text_frame(
            &format!(r#"{{"stream":"btcusdt@depth5@100ms","data":{{"s":"BTCUSDT","T":{},"u":100,"b":[["100","1"]],"a":[["101","1"]]}}}}"#, base_ms - 5000),
            base_mono + 3_000_000,
            base_wall + 3_000_000,
        );
        assert!(ts_acts.iter().any(|a| matches!(a, FeedAction::SlotEvent(ev) if ev.kind == md_proto::SLOT_EVENT_TS_ANOMALY)));

        // 22h 轮换 warming 追平校验：落后 u=99 不可晋升，追平 u=100 后原子晋升并产出 epoch=2 SUB_ACK + TopRecord
        let mut warm = FeedMachine::new(Venue::Binance, 0, 2, true, base_mono + 5_000_000, base_wall + 5_000_000, BTreeMap::new());
        warm.upsert_desired(slot(1, "BTCUSDT"));
        for a in warm.sync(None, base_mono + 5_000_000, base_wall + 5_000_000) {
            if let FeedAction::SendText { cmd_id, .. } = a {
                warm.on_command_flushed(cmd_id);
            }
        }
        let _ = warm.handle_text_frame(r#"{"result":null,"id":1}"#, base_mono + 6_000_000, base_wall + 6_000_000);
        let _ = warm.handle_text_frame(
            &format!(r#"{{"stream":"btcusdt@depth5@100ms","data":{{"s":"BTCUSDT","T":{base_ms},"u":99,"b":[["100","1"]],"a":[["101","1"]]}}}}"#),
            base_mono + 7_000_000,
            base_wall + 7_000_000,
        );
        assert!(!warm.can_promote_over(Some(&act), base_wall + 7_000_000, base_mono + 7_000_000));

        let _ = warm.handle_text_frame(
            &format!(r#"{{"stream":"btcusdt@depth5@100ms","data":{{"s":"BTCUSDT","T":{},"u":100,"b":[["100","1"]],"a":[["101","1"]]}}}}"#, base_ms + 10),
            base_mono + 10_000_000,
            base_wall + 10_000_000,
        );
        assert!(warm.can_promote_over(Some(&act), base_wall + 10_000_000, base_mono + 10_000_000));
        let promoted = warm.promote_to_active();
        assert!(promoted.iter().any(|a| matches!(a, FeedAction::SubAck { rust_shard_epoch: 2, .. })));
        assert!(promoted.iter().any(|a| matches!(a, FeedAction::BookUpdate(BookUpdate::Top(r)) if r.rust_shard_epoch == 2)));
    }

    #[test]
    fn mono_regression_emits_slot_event_gap_and_clears_view() {
        let base_wall: i64 = 1_796_570_000_000_000_000;
        let base_ms: u64 = 1_796_570_000_000;
        let base_mono: u64 = 50_000_000_000;

        let mut fm = FeedMachine::new(Venue::Binance, 0, 1, false, base_mono, base_wall, BTreeMap::new());
        fm.upsert_desired(slot(1, "BTCUSDT"));
        for a in fm.sync(None, base_mono, base_wall) {
            if let FeedAction::SendText { cmd_id, .. } = a {
                fm.on_command_flushed(cmd_id);
            }
        }
        let _ = fm.handle_text_frame(r#"{"result":null,"id":1}"#, base_mono + 1_000_000, base_wall + 1_000_000);
        let _ = fm.handle_text_frame(
            &format!(r#"{{"stream":"btcusdt@depth5@100ms","data":{{"s":"BTCUSDT","T":{base_ms},"u":100,"b":[["100","1"]],"a":[["101","1"]]}}}}"#),
            base_mono + 10_000_000,
            base_wall + 10_000_000,
        );
        assert!(fm.states.get("BTCUSDT").unwrap().view.is_some());

        // 单调钟倒退：必须发射 SLOT_EVENT_GAP（而非易被墙钟过滤的 TS_ANOMALY），并清空视图进入退订屏障。
        let acts = fm.handle_text_frame(
            &format!(r#"{{"stream":"btcusdt@depth5@100ms","data":{{"s":"BTCUSDT","T":{},"u":101,"b":[["100","2"]],"a":[["101","1"]]}}}}"#, base_ms + 10),
            base_mono + 5_000_000,
            base_wall + 11_000_000,
        );
        assert!(acts.iter().any(|a| matches!(a, FeedAction::SlotEvent(ev) if ev.kind == SLOT_EVENT_GAP)));
        assert!(!acts.iter().any(|a| matches!(a, FeedAction::SlotEvent(ev) if ev.kind == md_proto::SLOT_EVENT_TS_ANOMALY)));
        assert!(fm.states.get("BTCUSDT").unwrap().view.is_none());
        assert!(fm.states.get("BTCUSDT").unwrap().unsub_pending);
    }

    #[test]
    fn session_outbox_coalesces_p1_and_aborts_fail_closed_on_p0_overflow() {
        use crate::supervisor::{SessionOutbox, WsOutEvent};
        use md_proto::{RawLevel, SubAckMsg, TopRecord, BOOK_FLAG_CHANGED};

        let ob = SessionOutbox::new();

        // 1) 普通 P1 盘口高频连推 5000 次：源头 latest-wins 合并为 1 槽，绝不触发 abort 或丢 P0。
        for rev in 1u64..=5000 {
            let ok = ob.push_ws_event(WsOutEvent::BookUpdate(BookUpdate::Top(TopRecord {
                idx: 7,
                slot_epoch: 1,
                rust_shard_epoch: 1,
                record_flags: BOOK_FLAG_CHANGED,
                revision: rev,
                recv_mono_ns: rev * 1000,
                recv_wall_ns: 1_796_570_000_000_000_000,
                exch_ms: 1_796_570_000_000,
                exch_seq: rev,
                bids: vec![RawLevel { px: bytes::Bytes::from_static(b"100"), qty: bytes::Bytes::from_static(b"1") }],
                asks: vec![RawLevel { px: bytes::Bytes::from_static(b"101"), qty: bytes::Bytes::from_static(b"1") }],
            })));
            assert!(ok);
        }
        assert!(!ob.is_aborted());
        let drained = ob.drain_frames(9999).expect("drain p1");
        assert_eq!(drained.len(), 1);

        // 2) Watch 键第 65 帧触发独立 64-FIFO 溢出 -> 自动转 P0 SLOT_EVENT_GAP。
        ob.set_watch([9u32]);
        for rev in 1u64..=65 {
            assert!(ob.push_ws_event(WsOutEvent::BookUpdate(BookUpdate::Top(TopRecord {
                idx: 9,
                slot_epoch: 1,
                rust_shard_epoch: 1,
                record_flags: BOOK_FLAG_CHANGED,
                revision: rev,
                recv_mono_ns: rev * 1000,
                recv_wall_ns: 1_796_570_000_000_000_000,
                exch_ms: 1_796_570_000_000,
                exch_seq: rev,
                bids: vec![RawLevel { px: bytes::Bytes::from_static(b"100"), qty: bytes::Bytes::from_static(b"1") }],
                asks: vec![RawLevel { px: bytes::Bytes::from_static(b"101"), qty: bytes::Bytes::from_static(b"1") }],
            }))));
        }
        assert!(!ob.is_aborted());
        let watch_frames = ob.drain_frames(10000).expect("drain watch gap");
        assert!(watch_frames.iter().any(|f| f.header.msg_type == md_proto::MSG_SLOT_EVENT));

        // 3) P0 队列填满 256 后，第 257 条必须 fail-closed 置位 aborted（严禁静默丢弃）。
        for i in 0..md_link::P0_RING_CAP {
            let ok = ob.push_ws_event(WsOutEvent::SubAck(SubAckMsg {
                idx: i as u32,
                slot_epoch: 1,
                rust_shard_epoch: 1,
                shard_index: 0,
            }));
            assert!(ok, "p0 #{i} should succeed");
        }
        assert!(!ob.is_aborted());
        let overflowed = ob.push_ws_event(WsOutEvent::SubAck(SubAckMsg {
            idx: 999,
            slot_epoch: 1,
            rust_shard_epoch: 1,
            shard_index: 0,
        }));
        assert!(!overflowed);
        assert!(ob.is_aborted());
    }

    #[tokio::test]
    async fn supervisor_catalog_reset_preserves_second_shard_of_same_venue() {
        use crate::supervisor::{SessionOutbox, WsSupervisorConfig, WsSupervisorHandle};
        use md_proto::{CatalogEntryWire, CatalogUpsertMsg, SubscribeMsg, UnsubscribeMsg, MSG_UNSUB_ACK};

        let mut cfg = WsSupervisorConfig::default();
        // 指向不可达回环端口即可验证分片拓扑分配与 CatalogUpsert(reset=true) 保留第 2 分片（无需真实上游连接）。
        cfg.url_overrides.insert(Venue::Bitget, "ws://127.0.0.1:1".into());
        let sup = WsSupervisorHandle::spawn(cfg);
        let ob = SessionOutbox::new();
        sup.attach_session(1, std::sync::Arc::clone(&ob));

        // Bitget 分片上限 48，下发 50 个合约强制拆成 2 个分片（shard 0: 48 个, shard 1: 2 个）。
        let entries: Vec<CatalogEntryWire> = (1u32..=50)
            .map(|i| CatalogEntryWire {
                idx: i,
                key: format!("bitget|future|SYM{i}USDT"),
                exchange: "bitget".into(),
                raw_symbol: format!("SYM{i}USDT"),
            })
            .collect();
        sup.catalog_upsert(CatalogUpsertMsg {
            reset: true,
            entries: entries.clone(),
        });
        for i in 1u32..=50 {
            sup.subscribe(SubscribeMsg { idx: i, slot_epoch: 0 });
        }
        // 再次下发全量 CatalogUpsert(reset=true)：旧实现用 keep_by_venue.remove 会清空第 2 分片！
        sup.catalog_upsert(CatalogUpsertMsg {
            reset: true,
            entries,
        });
        // 验证第 2 分片的第 50 号合约仍在分片托管中，执行退订可正常收到 UnsubAck，然后清空目录关停全部。
        sup.unsubscribe(UnsubscribeMsg { idx: 50, slot_epoch: 1 });
        tokio::time::sleep(std::time::Duration::from_millis(80)).await;
        let frames = ob.drain_frames(1).expect("drain");
        assert!(
            frames.iter().any(|f| f.header.msg_type == MSG_UNSUB_ACK),
            "expected UnsubAck for 2nd-shard symbol after reset"
        );
        sup.clear_all("test_done");
    }

    #[tokio::test]
    async fn supervisor_ignores_stale_linger_clear_after_new_session_attached() {
        use crate::supervisor::{SessionOutbox, WsSupervisorConfig, WsSupervisorHandle};
        use md_proto::{CatalogEntryWire, CatalogUpsertMsg, SubscribeMsg, UnsubscribeMsg, MSG_UNSUB_ACK};

        let mut cfg = WsSupervisorConfig::default();
        cfg.url_overrides.insert(Venue::Binance, "ws://127.0.0.1:1".into());
        let sup = WsSupervisorHandle::spawn(cfg);

        // 会话 1 连接并断开进入 linger
        let ob1 = SessionOutbox::new();
        sup.attach_session(1, std::sync::Arc::clone(&ob1));
        sup.detach_session(1);

        // 会话 2 抢先建连并订阅合约，同时会话 1 的过期 linger ClearAll 迟到
        let ob2 = SessionOutbox::new();
        sup.attach_session(2, std::sync::Arc::clone(&ob2));
        sup.clear_all_if_idle(1, "stale_linger_expired");
        sup.catalog_upsert(CatalogUpsertMsg {
            reset: true,
            entries: vec![CatalogEntryWire {
                idx: 1,
                key: "binance|future|BTCUSDT".into(),
                exchange: "binance".into(),
                raw_symbol: "BTCUSDT".into(),
            }],
        });
        sup.subscribe(SubscribeMsg { idx: 1, slot_epoch: 0 });
        sup.unsubscribe(UnsubscribeMsg { idx: 1, slot_epoch: 1 });
        tokio::time::sleep(std::time::Duration::from_millis(80)).await;
        let frames = ob2.drain_frames(1).expect("drain");
        assert!(
            frames.iter().any(|f| f.header.msg_type == MSG_UNSUB_ACK),
            "stale linger clear must not wipe active session 2"
        );
        sup.clear_all("test_done");
    }

    #[test]
    fn linger_unacked_idx_rebind_gap_barrier_clear_and_warming_no_false_unsub_ack() {
        let base_wall: i64 = 1_796_570_000_000_000_000;
        let base_ms: u64 = 1_796_570_000_000;
        let base_mono: u64 = 80_000_000_000;

        // 1) 未 ACK 握手期遇到目录重排（idx 1 -> idx 42，同 slot_epoch=0）：st.idx 必须同步更新为 42，防止跨合约串槽。
        let mut fm = FeedMachine::new(Venue::Binance, 0, 1, false, base_mono, base_wall, BTreeMap::new());
        fm.upsert_desired(slot(1, "BTCUSDT"));
        for a in fm.sync(None, base_mono, base_wall) {
            if let FeedAction::SendText { cmd_id, .. } = a {
                fm.on_command_flushed(cmd_id);
            }
        }
        assert!(!fm.states["BTCUSDT"].ack);
        fm.upsert_desired(slot(42, "BTCUSDT"));
        assert_eq!(fm.states["BTCUSDT"].idx, 42);
        let ack_acts = fm.handle_text_frame(r#"{"result":null,"id":1}"#, base_mono + 1_000_000, base_wall + 1_000_000);
        assert!(ack_acts.iter().any(|a| matches!(a, FeedAction::SubAck { idx: 42, .. })));
        let book_acts = fm.handle_text_frame(
            &format!(r#"{{"stream":"btcusdt@depth5@100ms","data":{{"s":"BTCUSDT","T":{base_ms},"u":100,"b":[["100","1"]],"a":[["101","1"]]}}}}"#),
            base_mono + 2_000_000,
            base_wall + 2_000_000,
        );
        assert!(book_acts.iter().any(|a| matches!(a, FeedAction::BookUpdate(BookUpdate::Top(r)) if r.idx == 42)));

        // 2) linger 断连期间发生 gap 进入 gap_waiting_resub：新会话接管清空屏障后，以原 slot_epoch 重订立即发 SUBSCRIBE。
        let mut fm_okx = FeedMachine::new(Venue::Okx, 0, 1, false, base_mono, base_wall, BTreeMap::new());
        fm_okx.upsert_desired(slot(5, "BTC-USDT-SWAP"));
        let _ = fm_okx.sync(None, base_mono, base_wall);
        let _ = fm_okx.handle_text_frame(
            r#"{"event":"subscribe","id":"1","arg":{"channel":"books5","instId":"BTC-USDT-SWAP"}}"#,
            base_mono + 1_000_000,
            base_wall + 1_000_000,
        );
        // 触发坏帧 -> gap_waiting_resub 挂起 (idx=5, gap_ep=0)
        let _ = fm_okx.handle_text_frame(
            &format!(r#"{{"arg":{{"channel":"books5","instId":"BTC-USDT-SWAP"}},"data":[{{"ts":"{base_ms}","bids":[],"asks":[]}}]}}"#),
            base_mono + 2_000_000,
            base_wall + 2_000_000,
        );
        assert!(fm_okx.gap_waiting_resub.contains_key("BTC-USDT-SWAP"));
        // 模拟 UDS 断连进入 linger 并被新会话接管：解绑全部单槽、清空 gap 屏障，未重新认领前绝不外发任何旧 idx 事件！
        fm_okx.on_session_detached();
        assert!(fm_okx.gap_waiting_resub.is_empty());
        assert!(fm_okx.session_bound.is_empty());
        // 未绑定态即使收到书帧也不外发任何 BookUpdate/SlotEvent
        fm.on_session_detached();
        let unbound_acts = fm.handle_text_frame(
            &format!(r#"{{"stream":"btcusdt@depth5@100ms","data":{{"s":"BTCUSDT","T":{},"u":101,"b":[["102","1"]],"a":[["103","1"]]}}}}"#, base_ms + 10),
            base_mono + 3_000_000,
            base_wall + 3_000_000,
        );
        assert!(unbound_acts.is_empty(), "unbound slot during linger must suppress all outbound events");
        assert!(fm.states["BTCUSDT"].view.is_some()); // 内部暖盘口照常保持最新！
        // 孤儿禁用（mark_orphan_disabled）不得向新会话伪发旧 idx 的 UnsubAck
        fm.mark_orphan_disabled("BTCUSDT");
        let orphan_acts = fm.sync(Some(&["BTCUSDT".to_string()]), base_mono + 4_000_000, base_wall + 4_000_000);
        assert!(!orphan_acts.iter().any(|a| matches!(a, FeedAction::UnsubAck { .. })));

        // 新会话显式认领后（upsert_desired）立刻恢复重订
        fm_okx.upsert_desired(slot(5, "BTC-USDT-SWAP"));
        let resub_acts = fm_okx.sync(None, base_mono + 3_000_000, base_wall + 3_000_000);
        assert!(resub_acts.iter().any(|a| matches!(a, FeedAction::SendText { text, .. } if text.contains("subscribe"))));

        // 3) warming 连接绝不可对禁用合约伪发常规 UnsubAck（防击穿 active 退订屏障）。
        let mut warm = FeedMachine::new(Venue::Binance, 0, 2, true, base_mono, base_wall, BTreeMap::new());
        warm.upsert_desired(DesiredSlot {
            idx: 9,
            raw_symbol: "ETHUSDT".into(),
            slot_epoch: 1,
            enabled: false,
        });
        let warm_acts = warm.sync(None, base_mono, base_wall);
        assert!(
            !warm_acts.iter().any(|a| matches!(a, FeedAction::UnsubAck { .. })),
            "warming connection must never emit normal UnsubAck"
        );
    }
}
