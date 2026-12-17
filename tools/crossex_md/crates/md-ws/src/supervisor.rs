//! 异步多所 WS 分片监管器：纯 `tokio-tungstenite + rustls-tls-webpki-roots`（零 OpenSSL）。
//!
//! 职责：
//! - 维护各所分片（Bitget ≤48，其余 ≤80）与全局唯一 `shard_index`；
//! - `CATALOG_UPSERT` / `SUBSCRIBE` / `UNSUBSCRIBE` / `SET_LIGHTER_ROUTING` / `SET_WATCH` 热更新；
//! - 指数退避重连、250ms `FEED_STATE` 推送、Binance/Aster 22h 轮换与 `23h-1s` 硬退；
//! - 无活跃会话且超出 linger（或收到 `GOODBYE(release=true)`）时彻底断网清零（I12）。

use crate::book::{DesiredSlot, FeedAction, FeedMachine};
use crate::venues::{validate_ws_url, Venue, WS_MESSAGE_LIMIT};
use futures_util::{SinkExt, StreamExt};
use md_link::{BookUpdate, CoalescingOutbox, OutboxError};
use md_proto::{
    clock, CatalogUpsertMsg, FeedState, Frame, SetLighterRoutingMsg, SetWatchMsg, SlotEvent,
    SubAckMsg, SubFailMsg, SubscribeMsg, TopRecord, UnsubAckMsg, UnsubscribeMsg,
    BOOK_FLAG_CHANGED, BOOK_FLAG_DEPTH_CHANGED, BOOK_FLAG_SNAPSHOT_RESET,
    BOOK_FLAG_TOP_PX_CHANGED, FEED_STATE_ACTIVE, FEED_STATE_CONNECTING, FEED_STATE_DOWN,
    FEED_STATE_ROTATING, FLAG_URGENT, MSG_SUB_ACK, MSG_SUB_FAIL, MSG_UNSUB_ACK,
    SLOT_EVENT_SHARD_DOWN,
};
use std::collections::{BTreeMap, HashMap, HashSet};
use std::sync::{
    atomic::{AtomicBool, Ordering},
    Arc, Mutex,
};
use std::time::Duration;
use tokio::net::TcpStream;
use tokio::sync::{mpsc, Notify};
use tokio_tungstenite::tungstenite::client::IntoClientRequest;
use tokio_tungstenite::tungstenite::http::header::{HeaderName, HeaderValue};
use tokio_tungstenite::tungstenite::protocol::WebSocketConfig;
use tokio_tungstenite::tungstenite::Message;
use tokio_tungstenite::{connect_async_tls_with_config, Connector, MaybeTlsStream, WebSocketStream};
use tracing::{debug, error, info, warn};

const DIAL_TIMEOUT: Duration = Duration::from_secs(5);
const DEFAULT_FEED_STATE_INTERVAL_MS: u64 = 250;

#[derive(Debug, Clone)]
pub struct WsSupervisorConfig {
    /// 可选逐所 URL 覆盖（生产仅接受 `wss://`，`ws://` 严格限于本地回环测试）。
    pub url_overrides: HashMap<Venue, String>,
    /// 可选覆盖 Binance/Aster 22h 轮换与 `23h-1s` 硬退时长（秒），仅用于离线压缩轮换演练。
    pub rotation_override_secs: Option<(u64, u64)>,
    /// `FEED_STATE` 心跳周期（毫秒，蓝图 2.2 冻结默认 250ms）。
    pub feed_state_interval_ms: u64,
}

impl Default for WsSupervisorConfig {
    fn default() -> Self {
        Self {
            url_overrides: HashMap::new(),
            rotation_override_secs: None,
            feed_state_interval_ms: DEFAULT_FEED_STATE_INTERVAL_MS,
        }
    }
}

#[derive(Debug, Clone)]
pub enum WsOutEvent {
    SubAck(SubAckMsg),
    UnsubAck(UnsubAckMsg),
    SubFail(SubFailMsg),
    BookUpdate(BookUpdate),
    SlotEvent(SlotEvent),
    FeedState(FeedState),
}

/// 单会话共享出站箱：所有 WS 分片与 Sentinel 线程直写同一 `CoalescingOutbox`。
///
/// 工程保障：
/// - P1 普通盘口在源头就地 latest-wins 合并，杜绝有界通道背压导致的静默丢帧；
/// - Watch 键进独立 64 帧 FIFO（溢出由 `CoalescingOutbox` 转 P0 `SLOT_EVENT_GAP`）；
/// - P0 紧急队列满 256 绝不静默丢弃，立即置位 `aborted` 并触发 `abort` 通知 fail-closed 断连。
pub struct SessionOutbox {
    outbox: Mutex<CoalescingOutbox>,
    wake: Notify,
    abort: Notify,
    aborted: AtomicBool,
}

impl SessionOutbox {
    pub fn new() -> Arc<Self> {
        Arc::new(Self {
            outbox: Mutex::new(CoalescingOutbox::new()),
            wake: Notify::new(),
            abort: Notify::new(),
            aborted: AtomicBool::new(false),
        })
    }

    pub fn is_aborted(&self) -> bool {
        self.aborted.load(Ordering::Acquire)
    }

    pub fn wake_notified(&self) -> tokio::sync::futures::Notified<'_> {
        self.wake.notified()
    }

    pub fn aborted_notified(&self) -> tokio::sync::futures::Notified<'_> {
        self.abort.notified()
    }

    fn trigger_abort(&self, reason: &str) {
        if !self.aborted.swap(true, Ordering::AcqRel) {
            error!(reason = reason, "session outbox fail-closed abort triggered");
        }
        self.abort.notify_one();
    }

    pub fn set_watch(&self, indices: impl IntoIterator<Item = u32>) {
        let should_wake = if let Ok(mut ob) = self.outbox.lock() {
            ob.set_watch(indices);
            ob.should_flush_immediately()
        } else {
            false
        };
        if should_wake {
            self.wake.notify_one();
        }
    }

    pub fn push_p0_frame(&self, frame: Frame) -> bool {
        if self.is_aborted() {
            return false;
        }
        let res = match self.outbox.lock() {
            Ok(mut ob) => ob.push_p0_frame(frame),
            Err(_) => {
                self.trigger_abort("outbox_lock_poisoned");
                return false;
            }
        };
        match res {
            Ok(()) => {
                self.wake.notify_one();
                true
            }
            Err(err) => {
                self.trigger_abort(&format!("p0_frame:{err}"));
                false
            }
        }
    }

    pub fn push_ws_event(&self, ev: WsOutEvent) -> bool {
        if self.is_aborted() {
            return false;
        }
        let should_wake = {
            let Ok(mut ob) = self.outbox.lock() else {
                self.trigger_abort("outbox_lock_poisoned");
                return false;
            };
            let res: Result<(), OutboxError> = match ev {
                WsOutEvent::SubAck(ack) => Frame::from_json(MSG_SUB_ACK, FLAG_URGENT, 0, &ack)
                    .map_err(OutboxError::Proto)
                    .and_then(|f| ob.push_p0_frame(f)),
                WsOutEvent::UnsubAck(ack) => Frame::from_json(MSG_UNSUB_ACK, FLAG_URGENT, 0, &ack)
                    .map_err(OutboxError::Proto)
                    .and_then(|f| ob.push_p0_frame(f)),
                WsOutEvent::SubFail(fail) => Frame::from_json(MSG_SUB_FAIL, FLAG_URGENT, 0, &fail)
                    .map_err(OutboxError::Proto)
                    .and_then(|f| ob.push_p0_frame(f)),
                WsOutEvent::SlotEvent(se) => ob.push_slot_event(se),
                WsOutEvent::BookUpdate(upd) => ob.push_book_update(upd, clock::mono_ns()),
                WsOutEvent::FeedState(fs) => {
                    ob.push_feed_state(fs);
                    Ok(())
                }
            };
            if let Err(err) = res {
                drop(ob);
                self.trigger_abort(&format!("ws_outbox:{err}"));
                return false;
            }
            ob.should_flush_immediately()
        };
        if should_wake {
            self.wake.notify_one();
        }
        true
    }

    pub fn has_any_pending(&self) -> bool {
        self.outbox
            .lock()
            .map(|ob| ob.has_any_pending())
            .unwrap_or(false)
    }

    pub fn drain_frames(&self, batch_mono_ns: u64) -> Result<Vec<Frame>, OutboxError> {
        let Ok(mut ob) = self.outbox.lock() else {
            return Err(OutboxError::P0Overflow);
        };
        ob.drain_frames(batch_mono_ns)
    }
}

enum SupervisorCmd {
    AttachSession {
        session_seq: u64,
        outbox: Arc<SessionOutbox>,
    },
    DetachSession {
        session_seq: u64,
    },
    ClearAll {
        expected_idle_seq: Option<u64>,
        reason: &'static str,
    },
    CatalogUpsert(CatalogUpsertMsg),
    Subscribe(SubscribeMsg),
    Unsubscribe(UnsubscribeMsg),
    SetLighterRouting(SetLighterRoutingMsg),
    SetWatch(SetWatchMsg),
}

enum ShardCmd {
    AttachSession(Arc<SessionOutbox>),
    DetachSession,
    UpsertDesired(DesiredSlot),
    DisableDesired { idx: u32, raw_symbol: String, slot_epoch: u32 },
    RemoveOrphaned { keep_raws: HashSet<String> },
    LighterRouting(BTreeMap<String, u64>),
    SetWatch(HashSet<u32>),
    Shutdown,
}

#[derive(Debug, Clone)]
struct CatalogEntry {
    idx: u32,
    venue: Venue,
    raw_symbol: String,
}

struct ShardHandle {
    venue: Venue,
    cmd_tx: mpsc::UnboundedSender<ShardCmd>,
    raws: HashSet<String>,
    task: tokio::task::JoinHandle<()>,
}

/// 线程安全轻量句柄，供 `crossex-md` 主会话循环发送控制指令。
#[derive(Clone)]
pub struct WsSupervisorHandle {
    cmd_tx: mpsc::UnboundedSender<SupervisorCmd>,
}

impl WsSupervisorHandle {
    pub fn spawn(cfg: WsSupervisorConfig) -> Self {
        let (cmd_tx, cmd_rx) = mpsc::unbounded_channel();
        tokio::spawn(run_supervisor(cfg, cmd_rx));
        Self { cmd_tx }
    }

    pub fn attach_session(&self, session_seq: u64, outbox: Arc<SessionOutbox>) {
        let _ = self.cmd_tx.send(SupervisorCmd::AttachSession {
            session_seq,
            outbox,
        });
    }

    pub fn detach_session(&self, session_seq: u64) {
        let _ = self
            .cmd_tx
            .send(SupervisorCmd::DetachSession { session_seq });
    }

    pub fn clear_all(&self, reason: &'static str) {
        let _ = self.cmd_tx.send(SupervisorCmd::ClearAll {
            expected_idle_seq: None,
            reason,
        });
    }

    /// 仅当当前无活跃会话且会话代际匹配 `expected_idle_seq` 时清理（消除 linger reaper TOCTOU）。
    pub fn clear_all_if_idle(&self, expected_idle_seq: u64, reason: &'static str) {
        let _ = self.cmd_tx.send(SupervisorCmd::ClearAll {
            expected_idle_seq: Some(expected_idle_seq),
            reason,
        });
    }

    pub fn catalog_upsert(&self, msg: CatalogUpsertMsg) {
        let _ = self.cmd_tx.send(SupervisorCmd::CatalogUpsert(msg));
    }

    pub fn subscribe(&self, msg: SubscribeMsg) {
        let _ = self.cmd_tx.send(SupervisorCmd::Subscribe(msg));
    }

    pub fn unsubscribe(&self, msg: UnsubscribeMsg) {
        let _ = self.cmd_tx.send(SupervisorCmd::Unsubscribe(msg));
    }

    pub fn set_lighter_routing(&self, msg: SetLighterRoutingMsg) {
        let _ = self.cmd_tx.send(SupervisorCmd::SetLighterRouting(msg));
    }

    pub fn set_watch(&self, msg: SetWatchMsg) {
        let _ = self.cmd_tx.send(SupervisorCmd::SetWatch(msg));
    }
}

fn emit_opt(outbox: &Option<Arc<SessionOutbox>>, ev: WsOutEvent) {
    if let Some(ob) = outbox {
        let _ = ob.push_ws_event(ev);
    }
}

#[allow(deprecated)]
fn build_rustls_connector() -> Connector {
    let mut roots = rustls::RootCertStore::empty();
    roots.extend(webpki_roots::TLS_SERVER_ROOTS.iter().cloned());
    let cfg = rustls::ClientConfig::builder_with_provider(Arc::new(
        rustls::crypto::ring::default_provider(),
    ))
    .with_safe_default_protocol_versions()
    .expect("rustls default protocol versions")
    .with_root_certificates(roots)
    .with_no_client_auth();
    Connector::Rustls(Arc::new(cfg))
}

async fn run_supervisor(cfg: WsSupervisorConfig, mut rx: mpsc::UnboundedReceiver<SupervisorCmd>) {
    let mut current_session: Option<Arc<SessionOutbox>> = None;
    let mut current_session_seq: u64 = 0;
    let connector = build_rustls_connector();
    let mut catalog: HashMap<u32, CatalogEntry> = HashMap::new();
    let mut shards: HashMap<u32, ShardHandle> = HashMap::new();
    let mut slot_to_shard: HashMap<(Venue, String), u32> = HashMap::new();
    let mut next_shard_index: u32 = 0;
    let mut lighter_ids: BTreeMap<String, u64> = BTreeMap::new();
    let mut watch_indices: HashSet<u32> = HashSet::new();

    while let Some(cmd) = rx.recv().await {
        match cmd {
            SupervisorCmd::AttachSession {
                session_seq,
                outbox,
            } => {
                current_session_seq = session_seq;
                current_session = Some(Arc::clone(&outbox));
                // 串行向各分片下发 AttachSession：分片先解绑旧会话全部合约与 gap 屏障，再挂载新 outbox，
                // 杜绝新目录/SUBSCRIBE 到达前旧会话合约以旧 idx 泄漏进新会话造成跨合约串槽污染。
                for sh in shards.values() {
                    let _ = sh.cmd_tx.send(ShardCmd::AttachSession(Arc::clone(&outbox)));
                }
            }
            SupervisorCmd::DetachSession { session_seq } => {
                if current_session_seq != session_seq {
                    continue;
                }
                current_session = None;
                for sh in shards.values() {
                    let _ = sh.cmd_tx.send(ShardCmd::DetachSession);
                }
            }
            SupervisorCmd::ClearAll {
                expected_idle_seq,
                reason,
            } => {
                if let Some(exp_seq) = expected_idle_seq {
                    if current_session.is_some() || current_session_seq != exp_seq {
                        debug!(
                            reason = reason,
                            expected_idle_seq = exp_seq,
                            current_session_seq = current_session_seq,
                            active = current_session.is_some(),
                            "ignoring stale linger ClearAll after new session attached"
                        );
                        continue;
                    }
                }
                current_session = None;
                for (_, sh) in shards.drain() {
                    let _ = sh.cmd_tx.send(ShardCmd::Shutdown);
                    sh.task.abort();
                }
                slot_to_shard.clear();
                catalog.clear();
                watch_indices.clear();
                info!(reason = reason, "cleared all WS shards and connections (idle/no-network)");
            }
            SupervisorCmd::CatalogUpsert(msg) => {
                if msg.reset {
                    catalog.clear();
                }
                for entry in msg.entries {
                    let Some(venue) = Venue::from_name(&entry.exchange) else {
                        warn!(exchange = %entry.exchange, idx = entry.idx, "ignoring unsupported venue in CATALOG_UPSERT");
                        continue;
                    };
                    catalog.insert(
                        entry.idx,
                        CatalogEntry {
                            idx: entry.idx,
                            venue,
                            raw_symbol: entry.raw_symbol,
                        },
                    );
                }
                if msg.reset {
                    // 清理已不在新目录中的残留分片成员（兼容 linger 窗口热重连与同所多分片）。
                    let mut keep_by_venue: HashMap<Venue, HashSet<String>> = HashMap::new();
                    for ce in catalog.values() {
                        keep_by_venue
                            .entry(ce.venue)
                            .or_default()
                            .insert(ce.raw_symbol.clone());
                    }
                    let mut empty_shards = Vec::new();
                    for (&sid, sh) in shards.iter_mut() {
                        let keep = keep_by_venue.get(&sh.venue).cloned().unwrap_or_default();
                        sh.raws.retain(|r| keep.contains(r));
                        if sh.raws.is_empty() {
                            empty_shards.push(sid);
                        } else {
                            let _ = sh.cmd_tx.send(ShardCmd::RemoveOrphaned { keep_raws: keep });
                        }
                    }
                    // 无保留合约的分片立即停机断网（满足退场 I12 与零僵尸连接）。
                    for sid in empty_shards {
                        if let Some(sh) = shards.remove(&sid) {
                            let _ = sh.cmd_tx.send(ShardCmd::Shutdown);
                            sh.task.abort();
                        }
                    }
                    slot_to_shard.retain(|(v, r), sid| {
                        shards
                            .get(sid)
                            .map(|sh| sh.venue == *v && sh.raws.contains(r))
                            .unwrap_or(false)
                    });
                }
            }
            SupervisorCmd::SetLighterRouting(msg) => {
                lighter_ids = msg.market_ids;
                for sh in shards.values() {
                    if sh.venue == Venue::Lighter {
                        let _ = sh.cmd_tx.send(ShardCmd::LighterRouting(lighter_ids.clone()));
                    }
                }
            }
            SupervisorCmd::SetWatch(msg) => {
                watch_indices = msg.indices.into_iter().collect();
                for sh in shards.values() {
                    let _ = sh.cmd_tx.send(ShardCmd::SetWatch(watch_indices.clone()));
                }
            }
            SupervisorCmd::Subscribe(msg) => {
                let Some(entry) = catalog.get(&msg.idx).cloned() else {
                    emit_opt(
                        &current_session,
                        WsOutEvent::SubFail(SubFailMsg {
                            idx: msg.idx,
                            slot_epoch: msg.slot_epoch,
                            reason: "unknown_catalog_idx".into(),
                        }),
                    );
                    continue;
                };
                let url_str = cfg
                    .url_overrides
                    .get(&entry.venue)
                    .map(String::as_str)
                    .unwrap_or_else(|| entry.venue.default_url());
                if validate_ws_url(url_str).is_err() {
                    emit_opt(
                        &current_session,
                        WsOutEvent::SubFail(SubFailMsg {
                            idx: msg.idx,
                            slot_epoch: msg.slot_epoch,
                            reason: "invalid_ws_url".into(),
                        }),
                    );
                    continue;
                }

                let shard_id = match slot_to_shard
                    .get(&(entry.venue, entry.raw_symbol.clone()))
                    .copied()
                {
                    Some(sid) if shards.contains_key(&sid) => sid,
                    _ => {
                        let limit = entry.venue.shard_limit();
                        let existing = shards
                            .iter()
                            .find(|(_, sh)| sh.venue == entry.venue && sh.raws.len() < limit)
                            .map(|(&sid, _)| sid);
                        let sid = match existing {
                            Some(sid) => sid,
                            None => {
                                let sid = next_shard_index;
                                next_shard_index = next_shard_index.wrapping_add(1);
                                let (stx, srx) = mpsc::unbounded_channel();
                                let actor_cfg = ShardActorConfig {
                                    venue: entry.venue,
                                    shard_index: sid,
                                    url: url_str.to_string(),
                                    connector: connector.clone(),
                                    initial_session: current_session.clone(),
                                    initial_lighter_ids: if entry.venue == Venue::Lighter {
                                        lighter_ids.clone()
                                    } else {
                                        BTreeMap::new()
                                    },
                                    initial_watch: watch_indices.clone(),
                                    rotation_override_secs: cfg.rotation_override_secs,
                                    feed_state_interval_ms: cfg.feed_state_interval_ms.max(20),
                                };
                                let task = tokio::spawn(run_shard_actor(actor_cfg, srx));
                                shards.insert(
                                    sid,
                                    ShardHandle {
                                        venue: entry.venue,
                                        cmd_tx: stx,
                                        raws: HashSet::new(),
                                        task,
                                    },
                                );
                                sid
                            }
                        };
                        if let Some(sh) = shards.get_mut(&sid) {
                            sh.raws.insert(entry.raw_symbol.clone());
                        }
                        slot_to_shard.insert((entry.venue, entry.raw_symbol.clone()), sid);
                        sid
                    }
                };

                if let Some(sh) = shards.get(&shard_id) {
                    let _ = sh.cmd_tx.send(ShardCmd::UpsertDesired(DesiredSlot {
                        idx: entry.idx,
                        raw_symbol: entry.raw_symbol,
                        slot_epoch: msg.slot_epoch,
                        enabled: true,
                    }));
                }
            }
            SupervisorCmd::Unsubscribe(msg) => {
                let Some(entry) = catalog.get(&msg.idx).cloned() else {
                    emit_opt(
                        &current_session,
                        WsOutEvent::UnsubAck(UnsubAckMsg {
                            idx: msg.idx,
                            slot_epoch: msg.slot_epoch,
                        }),
                    );
                    continue;
                };
                if let Some(&sid) = slot_to_shard.get(&(entry.venue, entry.raw_symbol.clone())) {
                    if let Some(sh) = shards.get(&sid) {
                        let _ = sh.cmd_tx.send(ShardCmd::DisableDesired {
                            idx: entry.idx,
                            raw_symbol: entry.raw_symbol,
                            slot_epoch: msg.slot_epoch,
                        });
                        continue;
                    }
                }
                emit_opt(
                    &current_session,
                    WsOutEvent::UnsubAck(UnsubAckMsg {
                        idx: msg.idx,
                        slot_epoch: msg.slot_epoch,
                    }),
                );
            }
        }
    }
}

struct ShardActorConfig {
    venue: Venue,
    shard_index: u32,
    url: String,
    connector: Connector,
    initial_session: Option<Arc<SessionOutbox>>,
    initial_lighter_ids: BTreeMap<String, u64>,
    initial_watch: HashSet<u32>,
    rotation_override_secs: Option<(u64, u64)>,
    feed_state_interval_ms: u64,
}

type WsStream = WebSocketStream<MaybeTlsStream<TcpStream>>;

struct LiveConn {
    machine: FeedMachine,
    writer: futures_util::stream::SplitSink<WsStream, Message>,
    reader: futures_util::stream::SplitStream<WsStream>,
}

async fn dial_ws(
    venue: Venue,
    url: &str,
    connector: Connector,
) -> Result<WsStream, String> {
    let mut req = url
        .into_client_request()
        .map_err(|e| format!("request_build:{e}"))?;
    for &(k, v) in venue.extra_headers() {
        let name = HeaderName::from_bytes(k.as_bytes()).map_err(|e| format!("hdr_name:{e}"))?;
        let val = HeaderValue::from_str(v).map_err(|e| format!("hdr_val:{e}"))?;
        req.headers_mut().insert(name, val);
    }
    let mut ws_cfg = WebSocketConfig::default();
    ws_cfg.max_message_size = Some(WS_MESSAGE_LIMIT);
    ws_cfg.max_frame_size = Some(WS_MESSAGE_LIMIT);
    let (stream, _resp) = tokio::time::timeout(
        DIAL_TIMEOUT,
        connect_async_tls_with_config(req, Some(ws_cfg), true, Some(connector)),
    )
    .await
    .map_err(|_| "dial_timeout".to_string())?
    .map_err(|e| format!("ws_connect:{e}"))?;
    Ok(stream)
}

async fn next_ws_msg(
    conn: &mut Option<LiveConn>,
) -> Option<Result<Message, tokio_tungstenite::tungstenite::Error>> {
    match conn.as_mut() {
        Some(c) => c.reader.next().await,
        None => std::future::pending().await,
    }
}

async fn run_shard_actor(
    cfg: ShardActorConfig,
    mut cmd_rx: mpsc::UnboundedReceiver<ShardCmd>,
) {
    let mut session_outbox: Option<Arc<SessionOutbox>> = cfg.initial_session;
    let mut desired: BTreeMap<String, DesiredSlot> = BTreeMap::new();
    let mut bound_raws: HashSet<String> = HashSet::new();
    let mut lighter_ids = cfg.initial_lighter_ids;
    let mut watch_indices = cfg.initial_watch;
    let mut shard_epoch: u32 = 1;
    let mut active: Option<LiveConn> = None;
    let mut warming: Option<LiveConn> = None;
    let mut failures: u32 = 0;
    let mut retry_mono_ns: u64 = 0;

    let mut tick = tokio::time::interval(Duration::from_millis(cfg.feed_state_interval_ms));
    tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);

    let rotation_schedule = cfg
        .rotation_override_secs
        .or_else(|| cfg.venue.rotation_schedule_secs(cfg.shard_index));

    loop {
        let has_enabled = desired.values().any(|d| d.enabled);

        // 空闲分片自动关闭（无活跃合约且无在途退订）
        if !has_enabled {
            if let Some(ref conn) = active {
                if conn.machine.states.is_empty() && conn.machine.pending_topics.is_empty() {
                    active = None;
                }
            }
            if let Some(ref conn) = warming {
                if conn.machine.states.is_empty() && conn.machine.pending_topics.is_empty() {
                    warming = None;
                }
            }
        }

        // 需要连接或 Binance/Aster 22h 轮换时拨号
        let now_mono = clock::mono_ns();
        let should_rotate = if let (Some(ref act), Some((rot_s, hard_s))) = (&active, rotation_schedule) {
            let age_s = now_mono.saturating_sub(act.machine.started_mono_ns) / 1_000_000_000;
            if age_s >= hard_s {
                warn!(venue = cfg.venue.as_str(), shard = cfg.shard_index, age_s, "23h-1s hard drop triggered");
                drop_active_conn(
                    &mut active,
                    &mut shard_epoch,
                    &desired,
                    &bound_raws,
                    &session_outbox,
                    cfg.venue,
                    cfg.shard_index,
                );
                false
            } else {
                age_s >= rot_s
            }
        } else {
            false
        };

        if has_enabled && (active.is_none() || should_rotate) && warming.is_none() && now_mono >= retry_mono_ns {
            let is_warm = active.is_some();
            let conn_epoch = if is_warm {
                shard_epoch.wrapping_add(1).max(1)
            } else {
                shard_epoch
            };
            emit_opt(
                &session_outbox,
                WsOutEvent::FeedState(FeedState {
                    shard_index: cfg.shard_index,
                    rust_shard_epoch: conn_epoch,
                    venue_id: cfg.venue.venue_id(),
                    state: if is_warm {
                        FEED_STATE_ROTATING
                    } else {
                        FEED_STATE_CONNECTING
                    },
                    last_rx_mono_ns: now_mono,
                    last_rx_wall_ns: clock::wall_ns().max(0) as u64,
                }),
            );
            match dial_ws(cfg.venue, &cfg.url, cfg.connector.clone()).await {
                Ok(stream) => {
                    let (writer, reader) = stream.split();
                    let t_mono = clock::mono_ns();
                    let t_wall = clock::wall_ns();
                    let mut machine = FeedMachine::new(
                        cfg.venue,
                        cfg.shard_index,
                        conn_epoch,
                        is_warm,
                        t_mono,
                        t_wall,
                        lighter_ids.clone(),
                    );
                    machine.set_watch(watch_indices.clone());
                    for d in desired.values() {
                        // warming 连接仅预热当前启用合约，避免把旧禁用槽灌入预热连接产生干扰。
                        if !is_warm || d.enabled {
                            machine.upsert_desired(d.clone());
                        }
                    }
                    // 仅保留当前会话已认领的合约绑定态（linger 未认领合约保持暖建簿但不外发旧 idx 事件）。
                    machine.set_session_bound(bound_raws.clone());
                    let init_actions = machine.sync(None, t_mono, t_wall);
                    let mut conn = LiveConn {
                        machine,
                        writer,
                        reader,
                    };
                    let drop_reason = execute_actions(&mut conn, init_actions, &session_outbox, &mut failures).await;
                    if let Some(reason) = drop_reason {
                        warn!(venue = cfg.venue.as_str(), shard = cfg.shard_index, reason, "ws init sync failed");
                        schedule_backoff(&mut failures, &mut retry_mono_ns);
                    } else {
                        info!(
                            venue = cfg.venue.as_str(),
                            shard = cfg.shard_index,
                            epoch = conn_epoch,
                            warming = is_warm,
                            "ws shard connected"
                        );
                        if is_warm {
                            warming = Some(conn);
                        } else {
                            active = Some(conn);
                            emit_opt(
                                &session_outbox,
                                WsOutEvent::FeedState(FeedState {
                                    shard_index: cfg.shard_index,
                                    rust_shard_epoch: conn_epoch,
                                    venue_id: cfg.venue.venue_id(),
                                    state: FEED_STATE_ACTIVE,
                                    last_rx_mono_ns: t_mono,
                                    last_rx_wall_ns: t_wall.max(0) as u64,
                                }),
                            );
                        }
                    }
                }
                Err(err) => {
                    warn!(venue = cfg.venue.as_str(), shard = cfg.shard_index, error = %err, "ws dial failed");
                    schedule_backoff(&mut failures, &mut retry_mono_ns);
                    emit_opt(
                        &session_outbox,
                        WsOutEvent::FeedState(FeedState {
                            shard_index: cfg.shard_index,
                            rust_shard_epoch: shard_epoch,
                            venue_id: cfg.venue.venue_id(),
                            state: FEED_STATE_DOWN,
                            last_rx_mono_ns: clock::mono_ns(),
                            last_rx_wall_ns: clock::wall_ns().max(0) as u64,
                        }),
                    );
                }
            }
        }

        tokio::select! {
            biased;
            maybe_cmd = cmd_rx.recv() => {
                let Some(cmd) = maybe_cmd else { break };
                match cmd {
                    ShardCmd::Shutdown => break,
                    ShardCmd::DetachSession => {
                        session_outbox = None;
                        bound_raws.clear();
                        if let Some(ref mut act) = active {
                            act.machine.on_session_detached();
                        }
                        if let Some(ref mut warm) = warming {
                            warm.machine.on_session_detached();
                        }
                    }
                    ShardCmd::AttachSession(ob) => {
                        // 必须先彻底解绑旧会话单槽并清空残留 gap 屏障，再挂载新 outbox，杜绝窗口期串槽污染。
                        bound_raws.clear();
                        if let Some(ref mut act) = active {
                            act.machine.on_session_detached();
                        }
                        if let Some(ref mut warm) = warming {
                            warm.machine.on_session_detached();
                        }
                        session_outbox = Some(ob);
                    }
                    ShardCmd::UpsertDesired(slot) => {
                        let raw = slot.raw_symbol.clone();
                        desired.insert(raw.clone(), slot.clone());
                        bound_raws.insert(raw.clone());
                        let t_mono = clock::mono_ns();
                        let t_wall = clock::wall_ns();
                        if let Some(ref mut act) = active {
                            // 若在 linger 热重连后重新绑定已 ACK 的同合约，立即回放 SUB_ACK 与最新完整 TopRecord。
                            let can_rebind = act.machine.states.get(&raw).map(|s| s.ack && !s.unsub_pending && s.slot_epoch == slot.slot_epoch).unwrap_or(false);
                            act.machine.upsert_desired(slot.clone());
                            if can_rebind {
                                if let Some(st) = act.machine.states.get_mut(&raw) {
                                    st.idx = slot.idx;
                                    emit_opt(&session_outbox, WsOutEvent::SubAck(SubAckMsg {
                                        idx: st.idx,
                                        slot_epoch: st.slot_epoch,
                                        rust_shard_epoch: act.machine.rust_shard_epoch,
                                        shard_index: cfg.shard_index,
                                    }));
                                    if let Some(view) = st.view.as_ref() {
                                        let (bids, asks) = view.to_raw_levels();
                                        st.sent_top_once = true;
                                        emit_opt(
                                            &session_outbox,
                                            WsOutEvent::BookUpdate(BookUpdate::Top(TopRecord {
                                                idx: st.idx,
                                                slot_epoch: st.slot_epoch,
                                                rust_shard_epoch: act.machine.rust_shard_epoch,
                                                record_flags: BOOK_FLAG_CHANGED
                                                    | BOOK_FLAG_TOP_PX_CHANGED
                                                    | BOOK_FLAG_DEPTH_CHANGED
                                                    | BOOK_FLAG_SNAPSHOT_RESET,
                                                revision: st.revision,
                                                recv_mono_ns: view.recv_mono_ns,
                                                recv_wall_ns: view.recv_wall_ns,
                                                exch_ms: view.exch_ms,
                                                exch_seq: view.exch_seq,
                                                bids,
                                                asks,
                                            })),
                                        );
                                    } else {
                                        // 尚无已建簿视图，强制下一条书帧输出完整 TopRecord 而非 TouchRecord。
                                        st.sent_top_once = false;
                                    }
                                }
                            } else {
                                let acts = act.machine.sync(Some(std::slice::from_ref(&raw)), t_mono, t_wall);
                                if let Some(reason) = execute_actions(act, acts, &session_outbox, &mut failures).await {
                                    warn!(venue = cfg.venue.as_str(), shard = cfg.shard_index, reason, "active drop on subscribe");
                                    drop_active_conn(&mut active, &mut shard_epoch, &desired, &bound_raws, &session_outbox, cfg.venue, cfg.shard_index);
                                    schedule_backoff(&mut failures, &mut retry_mono_ns);
                                }
                            }
                        }
                        if let Some(ref mut warm) = warming {
                            warm.machine.upsert_desired(slot);
                            let acts = warm.machine.sync(Some(std::slice::from_ref(&raw)), t_mono, t_wall);
                            if execute_actions(warm, acts, &session_outbox, &mut failures).await.is_some() {
                                warming = None;
                            }
                        }
                    }
                    ShardCmd::DisableDesired { idx, raw_symbol, slot_epoch } => {
                        let d = DesiredSlot {
                            idx,
                            raw_symbol: raw_symbol.clone(),
                            slot_epoch,
                            enabled: false,
                        };
                        desired.insert(raw_symbol.clone(), d.clone());
                        bound_raws.insert(raw_symbol.clone());
                        let t_mono = clock::mono_ns();
                        let t_wall = clock::wall_ns();
                        let mut handled_by_conn = false;
                        if let Some(ref mut act) = active {
                            handled_by_conn = true;
                            act.machine.upsert_desired(d.clone());
                            let acts = act.machine.sync(Some(std::slice::from_ref(&raw_symbol)), t_mono, t_wall);
                            if let Some(reason) = execute_actions(act, acts, &session_outbox, &mut failures).await {
                                warn!(venue = cfg.venue.as_str(), shard = cfg.shard_index, reason, "active drop on unsubscribe");
                                drop_active_conn(&mut active, &mut shard_epoch, &desired, &bound_raws, &session_outbox, cfg.venue, cfg.shard_index);
                                schedule_backoff(&mut failures, &mut retry_mono_ns);
                            }
                        }
                        if let Some(ref mut warm) = warming {
                            warm.machine.upsert_desired(d);
                            let acts = warm.machine.sync(Some(std::slice::from_ref(&raw_symbol)), t_mono, t_wall);
                            if execute_actions(warm, acts, &session_outbox, &mut failures).await.is_some() {
                                warming = None;
                            }
                        }
                        if !handled_by_conn {
                            emit_opt(&session_outbox, WsOutEvent::UnsubAck(UnsubAckMsg { idx, slot_epoch }));
                        }
                    }
                    ShardCmd::RemoveOrphaned { keep_raws } => {
                        let t_mono = clock::mono_ns();
                        let t_wall = clock::wall_ns();
                        let removed: Vec<String> = desired
                            .keys()
                            .filter(|r| !keep_raws.contains(*r))
                            .cloned()
                            .collect();
                        for r in &removed {
                            bound_raws.remove(r);
                            if let Some(ref mut act) = active {
                                act.machine.mark_orphan_disabled(r);
                            }
                            if let Some(ref mut warm) = warming {
                                warm.machine.mark_orphan_disabled(r);
                            }
                        }
                        if !removed.is_empty() {
                            if let Some(ref mut act) = active {
                                let acts = act.machine.sync(Some(&removed), t_mono, t_wall);
                                if execute_actions(act, acts, &session_outbox, &mut failures).await.is_some() {
                                    drop_active_conn(&mut active, &mut shard_epoch, &desired, &bound_raws, &session_outbox, cfg.venue, cfg.shard_index);
                                }
                            }
                            if let Some(ref mut warm) = warming {
                                let acts = warm.machine.sync(Some(&removed), t_mono, t_wall);
                                if execute_actions(warm, acts, &session_outbox, &mut failures).await.is_some() {
                                    warming = None;
                                }
                            }
                        }
                        for r in &removed {
                            desired.remove(r);
                        }
                    }
                    ShardCmd::LighterRouting(new_ids) => {
                        lighter_ids = new_ids;
                        let t_mono = clock::mono_ns();
                        let t_wall = clock::wall_ns();
                        if let Some(ref mut act) = active {
                            let acts = act.machine.apply_lighter_routing(&lighter_ids, t_mono, t_wall);
                            if let Some(reason) = execute_actions(act, acts, &session_outbox, &mut failures).await {
                                info!(shard = cfg.shard_index, reason, "reconnecting lighter shard on routing change");
                                drop_active_conn(&mut active, &mut shard_epoch, &desired, &bound_raws, &session_outbox, cfg.venue, cfg.shard_index);
                                retry_mono_ns = 0; // 路由变更立即重连
                            }
                        }
                        if let Some(ref mut warm) = warming {
                            let acts = warm.machine.apply_lighter_routing(&lighter_ids, t_mono, t_wall);
                            if execute_actions(warm, acts, &session_outbox, &mut failures).await.is_some() {
                                warming = None;
                            }
                        }
                    }
                    ShardCmd::SetWatch(indices) => {
                        watch_indices = indices;
                        if let Some(ref mut act) = active {
                            act.machine.set_watch(watch_indices.clone());
                        }
                        if let Some(ref mut warm) = warming {
                            warm.machine.set_watch(watch_indices.clone());
                        }
                    }
                }
            }
            maybe_msg = next_ws_msg(&mut active) => {
                // WS 帧读出瞬间立即采集双时钟（零放宽新鲜度红线）
                let recv_mono_ns = clock::mono_ns();
                let recv_wall_ns = clock::wall_ns();
                match maybe_msg {
                    Some(Ok(msg)) => {
                        if let Some(ref mut act) = active {
                            let acts = dispatch_ws_message(&mut act.machine, msg, recv_mono_ns, recv_wall_ns);
                            if let Some(reason) = execute_actions(act, acts, &session_outbox, &mut failures).await {
                                warn!(venue = cfg.venue.as_str(), shard = cfg.shard_index, reason, "active ws dropped");
                                drop_active_conn(&mut active, &mut shard_epoch, &desired, &bound_raws, &session_outbox, cfg.venue, cfg.shard_index);
                                schedule_backoff(&mut failures, &mut retry_mono_ns);
                            }
                        }
                    }
                    Some(Err(err)) => {
                        warn!(venue = cfg.venue.as_str(), shard = cfg.shard_index, error = %err, "active ws read error");
                        drop_active_conn(&mut active, &mut shard_epoch, &desired, &bound_raws, &session_outbox, cfg.venue, cfg.shard_index);
                        schedule_backoff(&mut failures, &mut retry_mono_ns);
                    }
                    None => {
                        info!(venue = cfg.venue.as_str(), shard = cfg.shard_index, "active ws peer closed");
                        drop_active_conn(&mut active, &mut shard_epoch, &desired, &bound_raws, &session_outbox, cfg.venue, cfg.shard_index);
                        schedule_backoff(&mut failures, &mut retry_mono_ns);
                    }
                }
            }
            maybe_warm = next_ws_msg(&mut warming) => {
                let recv_mono_ns = clock::mono_ns();
                let recv_wall_ns = clock::wall_ns();
                match maybe_warm {
                    Some(Ok(msg)) => {
                        let mut drop_warm = false;
                        if let Some(ref mut warm) = warming {
                            let acts = dispatch_ws_message(&mut warm.machine, msg, recv_mono_ns, recv_wall_ns);
                            if execute_actions(warm, acts, &session_outbox, &mut failures).await.is_some() {
                                drop_warm = true;
                            }
                        }
                        if drop_warm {
                            warming = None;
                            schedule_backoff(&mut failures, &mut retry_mono_ns);
                        } else if let Some(ref warm) = warming {
                            let act_ref = active.as_ref().map(|a| &a.machine);
                            if warm.machine.can_promote_over(act_ref, recv_wall_ns, recv_mono_ns) {
                                let mut promoted = warming.take().unwrap();
                                // 结算旧 active 上残留且未被 promoted 追踪的已绑定在途退订，防止 Python unsub_pending 泄漏。
                                if let Some(mut old_act) = active.take() {
                                    for ack in old_act.machine.drain_unsub_acks_on_drop() {
                                        if let FeedAction::UnsubAck { idx, slot_epoch } = ack {
                                            let tracked_in_promoted = promoted
                                                .machine
                                                .states
                                                .values()
                                                .any(|s| s.idx == idx && s.slot_epoch == slot_epoch)
                                                || promoted.machine.desired.values().any(|d| {
                                                    d.idx == idx
                                                        && d.slot_epoch == slot_epoch
                                                        && !d.enabled
                                                        && promoted
                                                            .machine
                                                            .pending_topics
                                                            .contains_key(&d.raw_symbol)
                                                });
                                            if !tracked_in_promoted {
                                                emit_opt(
                                                    &session_outbox,
                                                    WsOutEvent::UnsubAck(UnsubAckMsg {
                                                        idx,
                                                        slot_epoch,
                                                    }),
                                                );
                                            }
                                        }
                                    }
                                }
                                shard_epoch = promoted.machine.rust_shard_epoch;
                                let promote_acts = promoted.machine.promote_to_active();
                                info!(
                                    venue = cfg.venue.as_str(),
                                    shard = cfg.shard_index,
                                    new_epoch = shard_epoch,
                                    "22h rotation promoted warming connection to active"
                                );
                                emit_opt(
                                    &session_outbox,
                                    WsOutEvent::FeedState(FeedState {
                                        shard_index: cfg.shard_index,
                                        rust_shard_epoch: shard_epoch,
                                        venue_id: cfg.venue.venue_id(),
                                        state: FEED_STATE_ACTIVE,
                                        last_rx_mono_ns: promoted.machine.last_rx_mono_ns,
                                        last_rx_wall_ns: promoted.machine.last_rx_wall_ns.max(0) as u64,
                                    }),
                                );
                                let _ = execute_actions(&mut promoted, promote_acts, &session_outbox, &mut failures).await;
                                active = Some(promoted);
                            }
                        }
                    }
                    Some(Err(err)) => {
                        warn!(venue = cfg.venue.as_str(), shard = cfg.shard_index, error = %err, "warming ws error");
                        warming = None;
                        schedule_backoff(&mut failures, &mut retry_mono_ns);
                    }
                    None => {
                        warming = None;
                        schedule_backoff(&mut failures, &mut retry_mono_ns);
                    }
                }
            }
            _ = tick.tick() => {
                let t_mono = clock::mono_ns();
                let t_wall = clock::wall_ns();
                if let Some(ref mut act) = active {
                    let hb = act.machine.heartbeat(t_mono, t_wall);
                    if let Some(reason) = execute_actions(act, hb, &session_outbox, &mut failures).await {
                        warn!(venue = cfg.venue.as_str(), shard = cfg.shard_index, reason, "active ws heartbeat timeout");
                        drop_active_conn(&mut active, &mut shard_epoch, &desired, &bound_raws, &session_outbox, cfg.venue, cfg.shard_index);
                        schedule_backoff(&mut failures, &mut retry_mono_ns);
                    } else {
                        let st = if warming.is_some() {
                            FEED_STATE_ROTATING
                        } else {
                            FEED_STATE_ACTIVE
                        };
                        emit_opt(
                            &session_outbox,
                            WsOutEvent::FeedState(FeedState {
                                shard_index: cfg.shard_index,
                                rust_shard_epoch: act.machine.rust_shard_epoch,
                                venue_id: cfg.venue.venue_id(),
                                state: st,
                                last_rx_mono_ns: act.machine.last_rx_mono_ns,
                                last_rx_wall_ns: act.machine.last_rx_wall_ns.max(0) as u64,
                            }),
                        );
                    }
                }
                if let Some(ref mut warm) = warming {
                    let hb = warm.machine.heartbeat(t_mono, t_wall);
                    if execute_actions(warm, hb, &session_outbox, &mut failures).await.is_some() {
                        warming = None;
                        schedule_backoff(&mut failures, &mut retry_mono_ns);
                    }
                }
            }
        }
    }
    debug!(venue = cfg.venue.as_str(), shard = cfg.shard_index, "shard actor stopped");
}

fn dispatch_ws_message(
    machine: &mut FeedMachine,
    msg: Message,
    recv_mono_ns: u64,
    recv_wall_ns: i64,
) -> Vec<FeedAction> {
    match msg {
        Message::Text(txt) => machine.handle_text_frame(txt.as_str(), recv_mono_ns, recv_wall_ns),
        Message::Binary(bin) => machine.handle_binary_frame(&bin, recv_mono_ns, recv_wall_ns),
        Message::Ping(p) => machine.handle_ws_ping(p.to_vec(), recv_mono_ns, recv_wall_ns),
        Message::Pong(p) => {
            machine.handle_ws_pong(&p, recv_mono_ns, recv_wall_ns);
            Vec::new()
        }
        Message::Close(_) => vec![FeedAction::DropConnection {
            reason: "peer_close",
        }],
        Message::Frame(_) => Vec::new(),
    }
}

async fn execute_actions(
    conn: &mut LiveConn,
    actions: Vec<FeedAction>,
    outbox: &Option<Arc<SessionOutbox>>,
    failures: &mut u32,
) -> Option<&'static str> {
    for action in actions {
        match action {
            FeedAction::SendText { cmd_id, text, .. } => {
                if conn.writer.send(Message::Text(text.into())).await.is_err() {
                    return Some("ws_send_error");
                }
                if cmd_id != 0 {
                    conn.machine.on_command_flushed(cmd_id);
                }
            }
            FeedAction::SendPing { payload } => {
                if conn.writer.send(Message::Ping(payload.into())).await.is_err() {
                    return Some("ws_send_error");
                }
            }
            FeedAction::SendPong { payload } => {
                if conn.writer.send(Message::Pong(payload.into())).await.is_err() {
                    return Some("ws_send_error");
                }
            }
            FeedAction::SubAck {
                idx,
                slot_epoch,
                rust_shard_epoch,
                shard_index,
            } => {
                emit_opt(
                    outbox,
                    WsOutEvent::SubAck(SubAckMsg {
                        idx,
                        slot_epoch,
                        rust_shard_epoch,
                        shard_index,
                    }),
                );
            }
            FeedAction::UnsubAck { idx, slot_epoch } => {
                emit_opt(outbox, WsOutEvent::UnsubAck(UnsubAckMsg { idx, slot_epoch }));
            }
            FeedAction::BookUpdate(upd) => {
                *failures = 0;
                emit_opt(outbox, WsOutEvent::BookUpdate(upd));
            }
            FeedAction::SlotEvent(ev) => {
                emit_opt(outbox, WsOutEvent::SlotEvent(ev));
            }
            FeedAction::DropConnection { reason } => {
                return Some(reason);
            }
        }
    }
    None
}

fn drop_active_conn(
    active: &mut Option<LiveConn>,
    shard_epoch: &mut u32,
    desired: &BTreeMap<String, DesiredSlot>,
    bound_raws: &HashSet<String>,
    outbox: &Option<Arc<SessionOutbox>>,
    venue: Venue,
    shard_index: u32,
) {
    let now_mono_ns = clock::mono_ns();
    let now_wall_ns = clock::wall_ns().max(0) as u64;
    if let Some(mut old) = active.take() {
        let old_epoch = old.machine.rust_shard_epoch;
        for d in desired.values() {
            if d.enabled && bound_raws.contains(&d.raw_symbol) {
                emit_opt(
                    outbox,
                    WsOutEvent::SlotEvent(SlotEvent {
                        idx: d.idx,
                        slot_epoch: d.slot_epoch,
                        rust_shard_epoch: old_epoch,
                        kind: SLOT_EVENT_SHARD_DOWN,
                        flags: 0,
                        exch_stamp_ms: 0,
                        event_mono_ns: now_mono_ns,
                    }),
                );
            }
        }
        for ack in old.machine.drain_unsub_acks_on_drop() {
            if let FeedAction::UnsubAck { idx, slot_epoch } = ack {
                emit_opt(outbox, WsOutEvent::UnsubAck(UnsubAckMsg { idx, slot_epoch }));
            }
        }
    }
    *shard_epoch = shard_epoch.wrapping_add(1).max(1);
    emit_opt(
        outbox,
        WsOutEvent::FeedState(FeedState {
            shard_index,
            rust_shard_epoch: *shard_epoch,
            venue_id: venue.venue_id(),
            state: FEED_STATE_DOWN,
            last_rx_mono_ns: now_mono_ns,
            last_rx_wall_ns: now_wall_ns,
        }),
    );
}

fn schedule_backoff(failures: &mut u32, retry_mono_ns: &mut u64) {
    *failures = (*failures + 1).min(6);
    let delay_ms = (500u64 << (*failures)).min(30_000);
    *retry_mono_ns = clock::mono_ns().saturating_add(delay_ms * 1_000_000);
}
