//! 单源协议布局生成器：同时生成 Rust 常量与 tools/crossex_exec/_md_layout.py。
//! 严禁手工修改生成的 _md_layout.py，任何协议改动须统一经本文件重新生成并核对 LAYOUT_FINGERPRINT。

use std::env;
use std::fs;
use std::path::{Path, PathBuf};

struct ConstSpec {
    name: &'static str,
    ty: &'static str,
    val: &'static str,
    py_val: &'static str,
}

struct StructSpec {
    name: &'static str,
    fmt: &'static str,
    size: usize,
    fields: &'static [&'static str],
}

const CONSTS: &[ConstSpec] = &[
    ConstSpec { name: "FRAME_MAGIC", ty: "u8", val: "0xC7", py_val: "0xC7" },
    ConstSpec { name: "PROTOCOL_VERSION", ty: "u8", val: "1", py_val: "1" },
    ConstSpec { name: "TOP_LEVELS_N", ty: "usize", val: "5", py_val: "5" },
    ConstSpec { name: "MAX_DATA_PAYLOAD_LEN", ty: "u32", val: "65_536", py_val: "65536" },
    ConstSpec { name: "MAX_CTRL_PAYLOAD_LEN", ty: "u32", val: "1_048_576", py_val: "1048576" },
    ConstSpec { name: "MAX_TEE_PAYLOAD_LEN", ty: "u32", val: "1_153_434", py_val: "1153434" },
    // 帧头标志位
    ConstSpec { name: "FLAG_URGENT", ty: "u8", val: "0x01", py_val: "0x01" },
    ConstSpec { name: "FLAG_SHADOW", ty: "u8", val: "0x02", py_val: "0x02" },
    ConstSpec { name: "FLAG_BATCH_CONT", ty: "u8", val: "0x04", py_val: "0x04" },
    // 控制面消息类型 (JSON)
    ConstSpec { name: "MSG_HELLO", ty: "u8", val: "0x01", py_val: "0x01" },
    ConstSpec { name: "MSG_WELCOME", ty: "u8", val: "0x02", py_val: "0x02" },
    ConstSpec { name: "MSG_CATALOG_UPSERT", ty: "u8", val: "0x10", py_val: "0x10" },
    ConstSpec { name: "MSG_SUBSCRIBE", ty: "u8", val: "0x11", py_val: "0x11" },
    ConstSpec { name: "MSG_UNSUBSCRIBE", ty: "u8", val: "0x12", py_val: "0x12" },
    ConstSpec { name: "MSG_SET_LIGHTER_ROUTING", ty: "u8", val: "0x13", py_val: "0x13" },
    ConstSpec { name: "MSG_SET_WATCH", ty: "u8", val: "0x14", py_val: "0x14" },
    ConstSpec { name: "MSG_SENTINEL_CATALOG", ty: "u8", val: "0x20", py_val: "0x20" },
    ConstSpec { name: "MSG_SENTINEL_BASELINE", ty: "u8", val: "0x21", py_val: "0x21" },
    ConstSpec { name: "MSG_SENTINEL_HOTPARAMS", ty: "u8", val: "0x22", py_val: "0x22" },
    ConstSpec { name: "MSG_SENTINEL_RECORD_REJECT", ty: "u8", val: "0x23", py_val: "0x23" },
    ConstSpec { name: "MSG_VENUE_RATE_LIMIT", ty: "u8", val: "0x24", py_val: "0x24" },
    ConstSpec { name: "MSG_SHADOW_TICKER_TEE", ty: "u8", val: "0x25", py_val: "0x25" },
    ConstSpec { name: "MSG_SUB_ACK", ty: "u8", val: "0x30", py_val: "0x30" },
    ConstSpec { name: "MSG_UNSUB_ACK", ty: "u8", val: "0x31", py_val: "0x31" },
    ConstSpec { name: "MSG_SUB_FAIL", ty: "u8", val: "0x32", py_val: "0x32" },
    // 数据面消息类型 (Little-Endian 二进制)
    ConstSpec { name: "MSG_BOOK_BATCH", ty: "u8", val: "0x40", py_val: "0x40" },
    ConstSpec { name: "MSG_SLOT_EVENT", ty: "u8", val: "0x41", py_val: "0x41" },
    ConstSpec { name: "MSG_FEED_STATE", ty: "u8", val: "0x42", py_val: "0x42" },
    // Sentinel 推送 (JSON)
    ConstSpec { name: "MSG_SENTINEL_ROUND", ty: "u8", val: "0x50", py_val: "0x50" },
    ConstSpec { name: "MSG_SENTINEL_TEE_RESULT", ty: "u8", val: "0x51", py_val: "0x51" },
    // 会话保活与优雅断开
    ConstSpec { name: "MSG_PING", ty: "u8", val: "0x80", py_val: "0x80" },
    ConstSpec { name: "MSG_PONG", ty: "u8", val: "0x81", py_val: "0x81" },
    ConstSpec { name: "MSG_GOODBYE", ty: "u8", val: "0x8F", py_val: "0x8F" },
    // BOOK_BATCH 记录类型与变更标志
    ConstSpec { name: "RECORD_KIND_TOP", ty: "u16", val: "1", py_val: "1" },
    ConstSpec { name: "RECORD_KIND_TOUCH", ty: "u16", val: "2", py_val: "2" },
    ConstSpec { name: "BOOK_FLAG_CHANGED", ty: "u16", val: "0x0001", py_val: "0x0001" },
    ConstSpec { name: "BOOK_FLAG_DEPTH_CHANGED", ty: "u16", val: "0x0002", py_val: "0x0002" },
    ConstSpec { name: "BOOK_FLAG_SKIP_CLEAN", ty: "u16", val: "0x0004", py_val: "0x0004" },
    ConstSpec { name: "BOOK_FLAG_SKIP_TOP", ty: "u16", val: "0x0008", py_val: "0x0008" },
    ConstSpec { name: "BOOK_FLAG_SNAPSHOT_RESET", ty: "u16", val: "0x0010", py_val: "0x0010" },
    ConstSpec { name: "BOOK_FLAG_COALESCED", ty: "u16", val: "0x0020", py_val: "0x0020" },
    ConstSpec { name: "BOOK_FLAG_TOP_PX_CHANGED", ty: "u16", val: "0x0040", py_val: "0x0040" },
    // SLOT_EVENT 类型
    ConstSpec { name: "SLOT_EVENT_GAP", ty: "u16", val: "1", py_val: "1" },
    ConstSpec { name: "SLOT_EVENT_RESUB", ty: "u16", val: "2", py_val: "2" },
    ConstSpec { name: "SLOT_EVENT_TS_ANOMALY", ty: "u16", val: "3", py_val: "3" },
    ConstSpec { name: "SLOT_EVENT_DISABLED", ty: "u16", val: "4", py_val: "4" },
    ConstSpec { name: "SLOT_EVENT_SHARD_DOWN", ty: "u16", val: "5", py_val: "5" },
    // FEED_STATE 状态
    ConstSpec { name: "FEED_STATE_DOWN", ty: "u8", val: "0", py_val: "0" },
    ConstSpec { name: "FEED_STATE_CONNECTING", ty: "u8", val: "1", py_val: "1" },
    ConstSpec { name: "FEED_STATE_ACTIVE", ty: "u8", val: "2", py_val: "2" },
    ConstSpec { name: "FEED_STATE_ROTATING", ty: "u8", val: "3", py_val: "3" },
    // SHADOW_TICKER_TEE 标志
    ConstSpec { name: "TEE_FLAG_ROUND_END", ty: "u8", val: "0x01", py_val: "0x01" },
    ConstSpec { name: "TEE_FLAG_UNAVAILABLE", ty: "u8", val: "0x02", py_val: "0x02" },
    ConstSpec { name: "TEE_FLAG_RESET_ROUND", ty: "u8", val: "0x04", py_val: "0x04" },
    // 交易所编号
    ConstSpec { name: "VENUE_BINANCE", ty: "u8", val: "0", py_val: "0" },
    ConstSpec { name: "VENUE_BYBIT", ty: "u8", val: "1", py_val: "1" },
    ConstSpec { name: "VENUE_OKX", ty: "u8", val: "2", py_val: "2" },
    ConstSpec { name: "VENUE_GATE", ty: "u8", val: "3", py_val: "3" },
    ConstSpec { name: "VENUE_BITGET", ty: "u8", val: "4", py_val: "4" },
    ConstSpec { name: "VENUE_ASTER", ty: "u8", val: "5", py_val: "5" },
    ConstSpec { name: "VENUE_HYPERLIQUID", ty: "u8", val: "6", py_val: "6" },
    ConstSpec { name: "VENUE_LIGHTER", ty: "u8", val: "7", py_val: "7" },
    ConstSpec { name: "VENUE_ROUND_COMMIT", ty: "u8", val: "0xFF", py_val: "0xFF" },
];

const STRUCTS: &[StructSpec] = &[
    StructSpec {
        name: "FRAME_HEADER",
        fmt: "<IBBBBQ",
        size: 16,
        fields: &["payload_len", "magic", "version", "msg_type", "flags", "seq_or_req_id"],
    },
    StructSpec {
        name: "BATCH_HEADER",
        fmt: "<QHH4x",
        size: 16,
        fields: &["batch_mono_ns", "record_count", "batch_flags"],
    },
    StructSpec {
        name: "TOP_RECORD_HEADER",
        fmt: "<IIIHHQQqQQBB6x",
        size: 64,
        fields: &[
            "idx",
            "slot_epoch",
            "rust_shard_epoch",
            "record_kind",
            "record_flags",
            "revision",
            "recv_mono_ns",
            "recv_wall_ns",
            "exch_ms",
            "exch_seq",
            "bid_levels",
            "ask_levels",
        ],
    },
    StructSpec {
        name: "TOUCH_RECORD",
        fmt: "<IIIHHQQqQQ",
        size: 56,
        fields: &[
            "idx",
            "slot_epoch",
            "rust_shard_epoch",
            "record_kind",
            "record_flags",
            "revision",
            "recv_mono_ns",
            "recv_wall_ns",
            "exch_ms",
            "exch_seq",
        ],
    },
    StructSpec {
        name: "SLOT_EVENT",
        fmt: "<IIIHHQQ",
        size: 32,
        fields: &[
            "idx",
            "slot_epoch",
            "rust_shard_epoch",
            "kind",
            "flags",
            "exch_stamp_ms",
            "event_mono_ns",
        ],
    },
    StructSpec {
        name: "FEED_STATE",
        fmt: "<IIBB6xQQ",
        size: 32,
        fields: &[
            "shard_index",
            "rust_shard_epoch",
            "venue_id",
            "state",
            "last_rx_mono_ns",
            "last_rx_wall_ns",
        ],
    },
    StructSpec {
        name: "TEE_HEADER",
        fmt: "<QQIBBHI4x",
        size: 32,
        fields: &[
            "recv_wall_ns",
            "recv_mono_ns",
            "round_id",
            "venue_id",
            "tee_flags",
            "reserved",
            "raw_len",
        ],
    },
];

fn fnv1a_64(bytes: &[u8]) -> u64 {
    let mut hash: u64 = 0xcbf29ce484222325;
    for &b in bytes {
        hash ^= b as u64;
        hash = hash.wrapping_mul(0x100000001b3);
    }
    hash
}

fn compute_fingerprint() -> String {
    let mut canonical = String::new();
    for c in CONSTS {
        canonical.push_str(c.name);
        canonical.push('=');
        canonical.push_str(c.py_val);
        canonical.push('\n');
    }
    for s in STRUCTS {
        canonical.push_str(s.name);
        canonical.push(':');
        canonical.push_str(s.fmt);
        canonical.push(':');
        canonical.push_str(&s.size.to_string());
        canonical.push(':');
        canonical.push_str(&s.fields.join(","));
        canonical.push('\n');
    }
    format!("{:016x}", fnv1a_64(canonical.as_bytes()))
}

fn generate_rust(fingerprint: &str) -> String {
    let mut out = String::new();
    out.push_str("// @generated by md-proto/build.rs — 请勿手工编辑\n\n");
    out.push_str(&format!("pub const LAYOUT_FINGERPRINT: &str = \"{fingerprint}\";\n\n"));
    for c in CONSTS {
        out.push_str(&format!("pub const {}: {} = {};\n", c.name, c.ty, c.val));
    }
    out.push('\n');
    for s in STRUCTS {
        out.push_str(&format!(
            "pub const {}_FMT: &str = \"{}\";\n",
            s.name, s.fmt
        ));
        out.push_str(&format!(
            "pub const {}_SIZE: usize = {};\n",
            s.name, s.size
        ));
    }
    out
}

fn generate_python(fingerprint: &str) -> String {
    let mut out = String::new();
    out.push_str("\"\"\"@generated by tools/crossex_md/crates/md-proto/build.rs — DO NOT EDIT MANUALLY.\"\"\"\n");
    out.push_str("import struct\n\n");
    out.push_str(&format!("LAYOUT_FINGERPRINT = '{fingerprint}'\n\n"));
    for c in CONSTS {
        out.push_str(&format!("{} = {}\n", c.name, c.py_val));
    }
    out.push('\n');
    out.push_str("VENUE_NAME_TO_ID = {\n");
    out.push_str("    'binance': VENUE_BINANCE,\n");
    out.push_str("    'bybit': VENUE_BYBIT,\n");
    out.push_str("    'okx': VENUE_OKX,\n");
    out.push_str("    'gate': VENUE_GATE,\n");
    out.push_str("    'bitget': VENUE_BITGET,\n");
    out.push_str("    'aster': VENUE_ASTER,\n");
    out.push_str("    'hyperliquid': VENUE_HYPERLIQUID,\n");
    out.push_str("    'lighter': VENUE_LIGHTER,\n");
    out.push_str("}\n");
    out.push_str("VENUE_ID_TO_NAME = {v: k for k, v in VENUE_NAME_TO_ID.items()}\n\n");
    for s in STRUCTS {
        out.push_str(&format!("{}_FMT = '{}'\n", s.name, s.fmt));
        out.push_str(&format!("{}_SIZE = {}\n", s.name, s.size));
        out.push_str(&format!(
            "{}_STRUCT = struct.Struct({}_FMT)\n",
            s.name, s.name
        ));
        out.push_str(&format!(
            "{}_FIELDS = ({})\n",
            s.name,
            s.fields
                .iter()
                .map(|f| format!("'{f}'"))
                .collect::<Vec<_>>()
                .join(", ")
        ));
        out.push_str(&format!(
            "assert {}_STRUCT.size == {}_SIZE\n\n",
            s.name, s.name
        ));
    }
    out
}

fn find_python_layout_path(manifest_dir: &Path) -> Option<PathBuf> {
    // tools/crossex_md/crates/md-proto -> ../../../crossex_exec/_md_layout.py
    let candidate = manifest_dir
        .parent()?
        .parent()?
        .parent()?
        .join("crossex_exec")
        .join("_md_layout.py");
    if candidate.parent().map(|p| p.is_dir()).unwrap_or(false) {
        Some(candidate)
    } else {
        None
    }
}

fn main() {
    println!("cargo:rerun-if-changed=build.rs");
    println!("cargo:rerun-if-env-changed=CROSSEX_MD_LAYOUT_CHECK_ONLY");

    let fingerprint = compute_fingerprint();
    let out_dir = PathBuf::from(env::var("OUT_DIR").expect("OUT_DIR missing"));
    let rust_out = generate_rust(&fingerprint);
    fs::write(out_dir.join("layout.rs"), rust_out).expect("write layout.rs");

    let manifest_dir = PathBuf::from(env::var("CARGO_MANIFEST_DIR").expect("CARGO_MANIFEST_DIR"));
    if let Some(py_path) = find_python_layout_path(&manifest_dir) {
        println!("cargo:rerun-if-changed={}", py_path.display());
        let expected_py = generate_python(&fingerprint);
        let check_only = env::var("CROSSEX_MD_LAYOUT_CHECK_ONLY")
            .map(|v| v == "1" || v.eq_ignore_ascii_case("true"))
            .unwrap_or(false);
        let existing = fs::read_to_string(&py_path).ok();
        if existing.as_deref() != Some(expected_py.as_str()) {
            if check_only {
                panic!(
                    "_md_layout.py drift detected at {} (expected fingerprint {fingerprint})",
                    py_path.display()
                );
            }
            fs::write(&py_path, expected_py.as_bytes()).expect("write _md_layout.py");
        }
    }
}
