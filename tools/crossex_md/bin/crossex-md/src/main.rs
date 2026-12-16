//! `crossex-md` 独立行情与 Sentinel 粗筛 Sidecar（MVP-1 Sentinel + MVP-2 8 所 WS 盘口引擎）。
//!
//! 严格工程红线：
//! - 零私钥、零 SQLite、零 OpenSSL；
//! - 无活跃会话且不在 linger 窗口时不出网；
//! - 单活跃会话 + `SO_PEERCRED` UID 强验权；
//! - P0 队列溢出或协议违约立即 fail-closed 断开会话。

#[cfg(unix)]
mod daemon {
    use md_link::{
        handle_ping, parse_goodbye, read_frame, resolve_p1_flush_interval_ms, server_handshake,
        server::unix::{
            bind_uds_listener, configure_stream_buffers, resolve_uid_by_username, verify_peer_uid,
        },
        write_frame, LinkError, OutboxError, P1_FLUSH_INTERVAL_ENV,
    };
    use md_proto::{
        clock, CatalogUpsertMsg, Frame, SentinelBaselineMsg, SentinelCatalogMsg,
        SentinelHotParamsMsg, SentinelRecordRejectMsg, SentinelRoundMsg, SetLighterRoutingMsg,
        SetWatchMsg, SubscribeMsg, TeeHeader, UnsubscribeMsg, VenueRateLimitMsg, FLAG_URGENT,
        MSG_CATALOG_UPSERT, MSG_GOODBYE, MSG_PING, MSG_SENTINEL_BASELINE, MSG_SENTINEL_CATALOG,
        MSG_SENTINEL_HOTPARAMS, MSG_SENTINEL_RECORD_REJECT, MSG_SENTINEL_ROUND,
        MSG_SENTINEL_TEE_RESULT, MSG_SET_LIGHTER_ROUTING, MSG_SET_WATCH, MSG_SHADOW_TICKER_TEE,
        MSG_SUBSCRIBE, MSG_UNSUBSCRIBE, MSG_VENUE_RATE_LIMIT, TEE_HEADER_SIZE,
    };
    use md_sentinel::{SentinelEngine, TeeRoundBuffer, TickerPoller, VenueRateLimiter};
    use md_ws::{validate_ws_url, SessionOutbox, Venue, WsSupervisorConfig, WsSupervisorHandle};
    use sd_notify::NotifyState;
    use std::collections::HashMap;
    use std::path::PathBuf;
    use std::sync::{
        atomic::{AtomicBool, Ordering},
        Arc, Mutex,
    };
    use std::time::Duration;
    use tokio::io::AsyncWriteExt;
    use tokio::net::UnixStream;
    use tokio::sync::Notify;
    use tracing::{error, info, warn};

    #[derive(Debug, Clone)]
    pub struct Config {
        pub socket_path: PathBuf,
        pub socket_mode: u32,
        pub expected_peer_uid: u32,
        pub linger_secs: u64,
        pub p1_flush_ms: u64,
        pub ws_cfg: WsSupervisorConfig,
    }

    pub fn parse_args() -> Result<Config, String> {
        let mut socket_path = PathBuf::from("/run/crossex-md/md.sock");
        let mut socket_mode: u32 = 0o660;
        let mut peer_uid: Option<u32> = None;
        let mut peer_user: Option<String> = None;
        let mut linger_secs: u64 = 15;
        let mut url_overrides: HashMap<Venue, String> = HashMap::new();
        let mut rotation_override_secs: Option<(u64, u64)> = None;
        let mut feed_state_interval_ms: u64 = 250;

        let mut args = std::env::args().skip(1);
        while let Some(arg) = args.next() {
            match arg.as_str() {
                "--socket" => {
                    let v = args.next().ok_or("missing --socket value")?;
                    socket_path = PathBuf::from(v);
                }
                "--socket-mode" => {
                    let v = args.next().ok_or("missing --socket-mode value")?;
                    socket_mode = u32::from_str_radix(v.trim_start_matches("0o"), 8)
                        .map_err(|_| format!("invalid --socket-mode: {v}"))?;
                }
                "--peer-uid" => {
                    let v = args.next().ok_or("missing --peer-uid value")?;
                    peer_uid = Some(v.parse::<u32>().map_err(|_| format!("invalid --peer-uid: {v}"))?);
                }
                "--peer-user" => {
                    let v = args.next().ok_or("missing --peer-user value")?;
                    peer_user = Some(v);
                }
                "--linger-secs" => {
                    let v = args.next().ok_or("missing --linger-secs value")?;
                    linger_secs = v.parse::<u64>().map_err(|_| format!("invalid --linger-secs: {v}"))?;
                }
                "--ws-url" => {
                    let v = args.next().ok_or("missing --ws-url value")?;
                    let (venue_s, url_s) = v
                        .split_once('=')
                        .ok_or_else(|| format!("invalid --ws-url (expected venue=url): {v}"))?;
                    let venue = Venue::from_name(venue_s)
                        .ok_or_else(|| format!("unsupported --ws-url venue: {venue_s}"))?;
                    validate_ws_url(url_s)
                        .map_err(|e| format!("invalid --ws-url target for {venue_s}: {e}"))?;
                    url_overrides.insert(venue, url_s.to_string());
                }
                "--ws-rotation-secs" => {
                    let v = args.next().ok_or("missing --ws-rotation-secs value")?;
                    let (rot_s, hard_s) = v
                        .split_once(',')
                        .ok_or_else(|| format!("invalid --ws-rotation-secs (expected rot,hard): {v}"))?;
                    let rot = rot_s.parse::<u64>().map_err(|_| format!("invalid rot secs: {rot_s}"))?;
                    let hard = hard_s.parse::<u64>().map_err(|_| format!("invalid hard secs: {hard_s}"))?;
                    if rot == 0 || hard <= rot {
                        return Err("invalid --ws-rotation-secs ordering".into());
                    }
                    rotation_override_secs = Some((rot, hard));
                }
                "--ws-feed-state-ms" => {
                    let v = args.next().ok_or("missing --ws-feed-state-ms value")?;
                    feed_state_interval_ms = v
                        .parse::<u64>()
                        .map_err(|_| format!("invalid --ws-feed-state-ms: {v}"))?
                        .max(20);
                }
                "--help" | "-h" => {
                    println!(
                        "crossex-md [--socket PATH] [--socket-mode OCTAL] [--peer-uid UID | --peer-user USER] [--linger-secs N] [--ws-url VENUE=URL] [--ws-rotation-secs ROT,HARD] [--ws-feed-state-ms MS]"
                    );
                    std::process::exit(0);
                }
                other => return Err(format!("unknown argument: {other}")),
            }
        }

        let expected_peer_uid = match (peer_uid, peer_user) {
            (Some(uid), _) => uid,
            (None, Some(user)) => resolve_uid_by_username(&user)
                .map_err(|e| format!("failed to resolve --peer-user {user}: {e}"))?,
            (None, None) => rustix::process::getuid().as_raw(),
        };

        let (p1_flush_ms, invalid_p1_env) = resolve_p1_flush_interval_ms();
        if let Some(bad) = invalid_p1_env {
            warn!(
                env = P1_FLUSH_INTERVAL_ENV,
                raw = %bad,
                effective_ms = p1_flush_ms,
                "invalid CROSSEX_MD_P1_FLUSH_MS (expected 1..=10); falling back to default"
            );
        }

        Ok(Config {
            socket_path,
            socket_mode,
            expected_peer_uid,
            linger_secs,
            p1_flush_ms,
            ws_cfg: WsSupervisorConfig {
                url_overrides,
                rotation_override_secs,
                feed_state_interval_ms,
            },
        })
    }

    struct SessionLifecycle {
        active: bool,
        session_seq: u64,
        linger_deadline_ns: Option<u64>,
    }

    struct SharedState {
        engine: Mutex<SentinelEngine>,
        limiter: Mutex<VenueRateLimiter>,
        ws: WsSupervisorHandle,
        session_outbox: Mutex<Option<Arc<SessionOutbox>>>,
        lifecycle: Mutex<SessionLifecycle>,
        session_active: AtomicBool,
        shutdown: AtomicBool,
        poll_wake: Notify,
        linger_reset: Notify,
    }

    impl SharedState {
        fn new(ws: WsSupervisorHandle) -> Self {
            Self {
                engine: Mutex::new(SentinelEngine::new()),
                limiter: Mutex::new(VenueRateLimiter::new()),
                ws,
                session_outbox: Mutex::new(None),
                lifecycle: Mutex::new(SessionLifecycle {
                    active: false,
                    session_seq: 0,
                    linger_deadline_ns: None,
                }),
                session_active: AtomicBool::new(false),
                shutdown: AtomicBool::new(false),
                poll_wake: Notify::new(),
                linger_reset: Notify::new(),
            }
        }

        /// P0 紧急出站：直写会话共享 `SessionOutbox`；满 4096 绝不静默丢帧，立即触发 fail-closed 断连。
        fn send_p0_if_connected(&self, frame: Frame) {
            let ob_opt = self.session_outbox.lock().ok().and_then(|g| g.clone());
            if let Some(ob) = ob_opt {
                let _ = ob.push_p0_frame(frame);
            }
        }

        fn clear_engine_locked(&self) {
            if let Ok(mut eng) = self.engine.lock() {
                eng.has_plan = false;
                eng.hot.paused = true;
                eng.hot.open_gate_allowed = false;
                eng.instruments_by_key.clear();
                eng.baseline_states.clear();
            }
        }

        fn begin_session(&self, outbox: Arc<SessionOutbox>) -> u64 {
            let seq = {
                let mut lc = self
                    .lifecycle
                    .lock()
                    .unwrap_or_else(|e| e.into_inner());
                lc.session_seq = lc.session_seq.wrapping_add(1).max(1);
                lc.active = true;
                lc.linger_deadline_ns = None;
                let seq = lc.session_seq;
                if let Ok(mut eng) = self.engine.lock() {
                    // 新会话开启时重置同步代际，允许重连后的客户端从新 control_revision/plan_gen 全量重放。
                    eng.reset_sync_epoch();
                }
                if let Ok(mut guard) = self.session_outbox.lock() {
                    *guard = Some(Arc::clone(&outbox));
                }
                self.session_active.store(true, Ordering::Release);
                self.ws.attach_session(seq, outbox);
                seq
            };
            self.linger_reset.notify_one();
            self.poll_wake.notify_one();
            seq
        }

        fn end_session(&self, session_seq: u64, released_explicitly: bool, linger_secs: u64) {
            let entered_linger = {
                let mut lc = self
                    .lifecycle
                    .lock()
                    .unwrap_or_else(|e| e.into_inner());
                if lc.session_seq != session_seq {
                    return;
                }
                lc.active = false;
                self.session_active.store(false, Ordering::Release);
                if let Ok(mut guard) = self.session_outbox.lock() {
                    *guard = None;
                }
                self.ws.detach_session(session_seq);
                if released_explicitly || linger_secs == 0 {
                    lc.linger_deadline_ns = None;
                    self.clear_engine_locked();
                    self.ws.clear_all("goodbye_release");
                    info!(reason = "goodbye_release", "cleared sentinel and WS runtime state (idle/no-network)");
                    false
                } else {
                    let dl_ns =
                        clock::mono_ns().saturating_add(linger_secs.saturating_mul(1_000_000_000));
                    lc.linger_deadline_ns = Some(dl_ns);
                    true
                }
            };
            self.poll_wake.notify_one();
            if entered_linger {
                self.linger_reset.notify_one();
                info!(linger_secs = linger_secs, "session ended; entered linger window");
            }
        }

        fn expire_linger_if_due(&self, now_ns: u64) -> Option<u64> {
            let mut lc = self
                .lifecycle
                .lock()
                .unwrap_or_else(|e| e.into_inner());
            let dl_ns = lc.linger_deadline_ns?;
            if lc.active {
                lc.linger_deadline_ns = None;
                return None;
            }
            if now_ns < dl_ns {
                return Some(dl_ns - now_ns);
            }
            lc.linger_deadline_ns = None;
            let seq = lc.session_seq;
            self.clear_engine_locked();
            self.ws.clear_all_if_idle(seq, "linger_expired");
            drop(lc);
            self.poll_wake.notify_one();
            info!(reason = "linger_expired", session_seq = seq, "cleared sentinel and WS runtime state (idle/no-network)");
            None
        }
    }

    async fn run_watchdog(shared: Arc<SharedState>) {
        let mut tick = tokio::time::interval(Duration::from_millis(1500));
        loop {
            tick.tick().await;
            if shared.shutdown.load(Ordering::Acquire) {
                break;
            }
            let _ = sd_notify::notify(false, &[NotifyState::Watchdog]);
        }
    }

    async fn run_linger_reaper(shared: Arc<SharedState>) {
        loop {
            if shared.shutdown.load(Ordering::Acquire) {
                break;
            }
            match shared.expire_linger_if_due(clock::mono_ns()) {
                None => {
                    shared.linger_reset.notified().await;
                }
                Some(rem_ns) => {
                    let wait = Duration::from_nanos(rem_ns);
                    tokio::select! {
                        _ = tokio::time::sleep(wait) => {}
                        _ = shared.linger_reset.notified() => {}
                    }
                }
            }
        }
    }

    const MIN_POLL_GAP_NS: u64 = 10_000_000;

    /// 绝对节拍守卫：确保两轮 Sentinel 轮询起点间距 >= interval_s，且连续轮询至少保留 10ms 喘息，
    /// 彻底杜绝任何控制面热参刷新（poll_wake）打断休眠制造超频轮询风暴。
    fn sentinel_poll_wait_ns(
        last_started_ns: Option<u64>,
        last_finished_ns: Option<u64>,
        now_ns: u64,
        interval_s: f64,
    ) -> Option<u64> {
        let last_start = last_started_ns?;
        let interval_ns = if interval_s.is_finite() && interval_s > 0.0 {
            clock::secs_to_ns(interval_s).max(MIN_POLL_GAP_NS)
        } else {
            1_000_000_000
        };
        let mut earliest_ns = last_start.saturating_add(interval_ns);
        if let Some(last_finish) = last_finished_ns {
            earliest_ns = earliest_ns.max(last_finish.saturating_add(MIN_POLL_GAP_NS));
        }
        if now_ns < earliest_ns {
            Some(earliest_ns - now_ns)
        } else {
            None
        }
    }

    async fn run_sentinel_poller(shared: Arc<SharedState>, poller: Arc<TickerPoller>) {
        let mut last_poll_started_ns: Option<u64> = None;
        let mut last_poll_finished_ns: Option<u64> = None;
        loop {
            if shared.shutdown.load(Ordering::Acquire) {
                break;
            }
            // 先零分配读取轻量标量，若空闲或尚未到节拍截止点则直接休眠，避免无效克隆全市场符号表。
            let cadence_state = {
                if !shared.session_active.load(Ordering::Acquire) {
                    None
                } else if let Ok(eng) = shared.engine.lock() {
                    if eng.can_scan() && !eng.hot.tee_mode {
                        Some(eng.hot.interval_s)
                    } else {
                        None
                    }
                } else {
                    None
                }
            };

            let Some(interval_s) = cadence_state else {
                shared.poll_wake.notified().await;
                continue;
            };

            let now_ns = clock::mono_ns();
            if let Some(wait_ns) =
                sentinel_poll_wait_ns(last_poll_started_ns, last_poll_finished_ns, now_ns, interval_s)
            {
                tokio::select! {
                    _ = tokio::time::sleep(Duration::from_nanos(wait_ns)) => {}
                    _ = shared.poll_wake.notified() => {}
                }
                continue;
            }

            let snapshot = {
                if !shared.session_active.load(Ordering::Acquire) {
                    None
                } else if let Ok(eng) = shared.engine.lock() {
                    if eng.can_scan() && !eng.hot.tee_mode {
                        Some((
                            eng.hot.plan_gen,
                            eng.hot.open_gate_gen,
                            eng.hot.control_revision,
                            eng.local_gate_epoch,
                            eng.hot.excluded_exchanges.clone(),
                            eng.raw_symbol_map_by_venue(),
                        ))
                    } else {
                        None
                    }
                } else {
                    None
                }
            };

            let Some((plan_gen, gate_gen, ctrl_rev, gate_epoch, excluded, sym_maps)) = snapshot else {
                continue;
            };

            let started_ns = clock::mono_ns();
            last_poll_started_ns = Some(started_ns);
            let round = poller.poll_round(&shared.limiter, &sym_maps, &excluded).await;

            // 先立刻发送所有 429/418 P0 联锁通知
            for rl in round.rate_limits {
                if let Ok(frame) = Frame::from_json(MSG_VENUE_RATE_LIMIT, FLAG_URGENT, 0, &rl) {
                    shared.send_p0_if_connected(frame);
                }
            }

            // 严格复核 plan_gen、gate_gen 与 control_revision，防止跨同 gen 门禁关闭/暂停窗口误发旧轮次
            let scan_wall_ns = clock::wall_ns();
            let scan_mono_ns = clock::mono_ns();
            let round_msg_opt = if shared.session_active.load(Ordering::Acquire) {
                if let Ok(mut eng) = shared.engine.lock() {
                    if eng.can_scan()
                        && !eng.hot.tee_mode
                        && eng.hot.plan_gen == plan_gen
                        && eng.hot.open_gate_gen == gate_gen
                        && eng.hot.control_revision == ctrl_rev
                        && eng.local_gate_epoch == gate_epoch
                    {
                        let outcome = eng.scan(
                            &round.quotes,
                            clock::wall_ns_to_secs(scan_wall_ns),
                            clock::ns_to_secs(scan_mono_ns),
                        );
                        Some(SentinelRoundMsg {
                            plan_gen: outcome.plan_gen,
                            open_gate_gen: outcome.open_gate_gen,
                            control_revision: outcome.control_revision,
                            scan_wall_ns,
                            scan_mono_ns,
                            matched_directions: outcome.matched_directions,
                            storm_active: outcome.storm_active,
                            storm_until: outcome.storm_until,
                            ticker_errors: round.ticker_errors,
                            ticker_unavailable: round.ticker_unavailable,
                            hints: outcome.hints,
                            prewarm_keys: outcome.prewarm_keys,
                        })
                    } else {
                        None
                    }
                } else {
                    None
                }
            } else {
                None
            };

            if let Some(msg) = round_msg_opt {
                if let Ok(frame) = Frame::from_json(MSG_SENTINEL_ROUND, FLAG_URGENT, 0, &msg) {
                    shared.send_p0_if_connected(frame);
                }
            }

            last_poll_finished_ns = Some(clock::mono_ns());
        }
    }

    const UDS_WRITE_TIMEOUT: Duration = Duration::from_secs(5);

    async fn write_frames_all<W: tokio::io::AsyncWrite + Unpin>(
        writer: &mut W,
        frames: &[Frame],
    ) -> Result<(), LinkError> {
        for frame in frames {
            write_frame(writer, frame).await?;
        }
        writer.flush().await?;
        Ok(())
    }

    async fn flush_outbox<W: tokio::io::AsyncWrite + Unpin>(
        writer: &mut W,
        outbox: &SessionOutbox,
    ) -> Result<(), LinkError> {
        if outbox.is_aborted() {
            return Err(LinkError::Handshake("p0_overflow"));
        }
        let frames = match outbox.drain_frames(clock::mono_ns()) {
            Ok(f) => f,
            Err(OutboxError::Proto(e)) => return Err(LinkError::Proto(e)),
            Err(OutboxError::P0Overflow) => {
                return Err(LinkError::Handshake("p0_overflow"));
            }
        };
        if frames.is_empty() {
            return Ok(());
        }
        // 写路径必须与 outbox.aborted_notified() 及写超时并发竞争，防止对端卡死满缓冲时
        // 永久阻塞在 write_all.await 而无法感知 P0 溢出 fail-closed 断连。
        tokio::select! {
            biased;
            _ = outbox.aborted_notified() => {
                Err(LinkError::Handshake("p0_overflow"))
            }
            res = tokio::time::timeout(UDS_WRITE_TIMEOUT, write_frames_all(writer, &frames)) => {
                match res {
                    Ok(inner) => inner,
                    Err(_) => Err(LinkError::Handshake("uds_write_timeout")),
                }
            }
        }
    }

    async fn handle_session(
        mut stream: UnixStream,
        shared: Arc<SharedState>,
        linger_secs: u64,
        p1_flush_ms: u64,
    ) -> bool {
        if let Err(e) = configure_stream_buffers(&stream) {
            warn!(error = %e, "failed to configure UDS SO_SNDBUF");
        }
        let hello = match server_handshake(&mut stream, linger_secs).await {
            Ok(h) => h,
            Err(e) => {
                warn!(error = %e, "UDS handshake failed");
                return false;
            }
        };
        info!(
            client_id = %hello.client_id,
            session_gen = hello.session_gen,
            mode = %hello.mode,
            "UDS session established"
        );

        let (mut reader, mut writer) = stream.into_split();
        let outbox = SessionOutbox::new();
        let session_seq = shared.begin_session(Arc::clone(&outbox));

        // 独立常驻读任务：避免在 tokio::select! 中反复创建/取消非 cancellation-safe 的
        // read_frame(&mut reader)（内部含两次 read_exact），杜绝 2ms p1_tick / wake_notified
        // 抢占时丢失半帧字节造成 UDS 帧边界错位与大帧断连死循环。
        let (in_tx, mut in_rx) = tokio::sync::mpsc::channel::<Result<Frame, LinkError>>(64);
        let reader_task = tokio::spawn(async move {
            loop {
                let res = read_frame(&mut reader).await;
                let is_err = res.is_err();
                if in_tx.send(res).await.is_err() || is_err {
                    break;
                }
            }
        });

        let mut tee_buf = TeeRoundBuffer::default();
        let mut p1_tick = tokio::time::interval(Duration::from_millis(p1_flush_ms));
        p1_tick.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
        let mut released_explicitly = false;

        loop {
            if shared.shutdown.load(Ordering::Acquire) {
                released_explicitly = true;
                break;
            }
            if outbox.is_aborted() {
                error!("session aborted due to P0 overflow or outbox error (fail-closed)");
                break;
            }
            tokio::select! {
                biased;
                _ = outbox.aborted_notified() => {
                    error!("session aborted due to P0 overflow (fail-closed)");
                    break;
                }
                _ = outbox.wake_notified() => {
                    if outbox.is_aborted() {
                        break;
                    }
                    if flush_outbox(&mut writer, &outbox).await.is_err() {
                        break;
                    }
                }
                maybe_read = in_rx.recv() => {
                    let Some(read_res) = maybe_read else {
                        info!("UDS reader task closed");
                        break;
                    };
                    let frame = match read_res {
                        Ok(f) => f,
                        Err(LinkError::Eof) => {
                            info!("UDS client EOF");
                            break;
                        }
                        Err(e) => {
                            warn!(error = %e, "UDS read error -> fail-closed closing session");
                            break;
                        }
                    };
                    match frame.header.msg_type {
                        MSG_PING => {
                            match handle_ping(&frame) {
                                Ok(pong) => {
                                    if !outbox.push_p0_frame(pong) {
                                        break;
                                    }
                                    if flush_outbox(&mut writer, &outbox).await.is_err() {
                                        break;
                                    }
                                }
                                Err(e) => {
                                    warn!(error = %e, "bad PING payload");
                                    break;
                                }
                            }
                        }
                        MSG_GOODBYE => {
                            match parse_goodbye(&frame) {
                                Ok(gb) => {
                                    info!(release = gb.release, reason = %gb.reason, "received GOODBYE");
                                    released_explicitly = gb.release;
                                }
                                Err(e) => {
                                    warn!(error = %e, "bad GOODBYE payload");
                                }
                            }
                            break;
                        }
                        MSG_SENTINEL_CATALOG => {
                            match serde_json::from_slice::<SentinelCatalogMsg>(&frame.payload) {
                                Ok(msg) => {
                                    if let Ok(mut eng) = shared.engine.lock() {
                                        eng.apply_catalog_chunk(msg);
                                    }
                                }
                                Err(e) => {
                                    warn!(error = %e, "bad SENTINEL_CATALOG payload");
                                    break;
                                }
                            }
                        }
                        MSG_SENTINEL_BASELINE => {
                            match serde_json::from_slice::<SentinelBaselineMsg>(&frame.payload) {
                                Ok(msg) => {
                                    if let Ok(mut eng) = shared.engine.lock() {
                                        eng.apply_baseline_chunk(msg);
                                    }
                                }
                                Err(e) => {
                                    warn!(error = %e, "bad SENTINEL_BASELINE payload");
                                    break;
                                }
                            }
                        }
                        MSG_SENTINEL_HOTPARAMS => {
                            match serde_json::from_slice::<SentinelHotParamsMsg>(&frame.payload) {
                                Ok(msg) => {
                                    let should_wake = if let Ok(mut eng) = shared.engine.lock() {
                                        let was_active = eng.can_scan() && !eng.hot.tee_mode;
                                        let old_interval = eng.hot.interval_s;
                                        eng.apply_hotparams(msg);
                                        let now_active = eng.can_scan() && !eng.hot.tee_mode;
                                        now_active != was_active
                                            || (now_active && eng.hot.interval_s < old_interval)
                                    } else {
                                        false
                                    };
                                    if should_wake {
                                        shared.poll_wake.notify_one();
                                    }
                                }
                                Err(e) => {
                                    warn!(error = %e, "bad SENTINEL_HOTPARAMS payload");
                                    break;
                                }
                            }
                        }
                        MSG_SENTINEL_RECORD_REJECT => {
                            match serde_json::from_slice::<SentinelRecordRejectMsg>(&frame.payload) {
                                Ok(msg) => {
                                    if let Ok(mut eng) = shared.engine.lock() {
                                        eng.record_reject(
                                            msg.buy_key,
                                            msg.sell_key,
                                            clock::ns_to_secs(msg.now_mono_ns),
                                        );
                                    }
                                }
                                Err(e) => {
                                    warn!(error = %e, "bad SENTINEL_RECORD_REJECT payload");
                                    break;
                                }
                            }
                        }
                        MSG_VENUE_RATE_LIMIT => {
                            match serde_json::from_slice::<VenueRateLimitMsg>(&frame.payload) {
                                Ok(msg) => {
                                    let now_ns = clock::mono_ns();
                                    if let Ok(mut lim) = shared.limiter.lock() {
                                        lim.apply_external_rate_limit(&msg, now_ns);
                                    }
                                    info!(venue = %msg.venue, retry_s = msg.retry_after_s, "applied peer VENUE_RATE_LIMIT");
                                }
                                Err(e) => {
                                    warn!(error = %e, "bad VENUE_RATE_LIMIT payload");
                                    break;
                                }
                            }
                        }
                        MSG_SHADOW_TICKER_TEE => {
                            match TeeHeader::decode(&frame.payload) {
                                Ok(hdr) => {
                                    let raw = &frame.payload[TEE_HEADER_SIZE..];
                                    let maybe_res = if let Ok(mut eng) = shared.engine.lock() {
                                        tee_buf.ingest_tee_frame(&mut eng, hdr, raw)
                                    } else {
                                        None
                                    };
                                    if let Some(res) = maybe_res {
                                        match Frame::from_json(
                                            MSG_SENTINEL_TEE_RESULT,
                                            FLAG_URGENT,
                                            frame.header.seq_or_req_id,
                                            &res,
                                        ) {
                                            Ok(resp) => {
                                                if !outbox.push_p0_frame(resp) {
                                                    break;
                                                }
                                                if flush_outbox(&mut writer, &outbox).await.is_err() {
                                                    break;
                                                }
                                            }
                                            Err(e) => {
                                                warn!(error = %e, "encode SENTINEL_TEE_RESULT failed");
                                                break;
                                            }
                                        }
                                    }
                                }
                                Err(e) => {
                                    warn!(error = %e, "bad SHADOW_TICKER_TEE payload");
                                    break;
                                }
                            }
                        }
                        MSG_SET_WATCH => {
                            match serde_json::from_slice::<SetWatchMsg>(&frame.payload) {
                                Ok(msg) => {
                                    outbox.set_watch(msg.indices.iter().copied());
                                    shared.ws.set_watch(msg);
                                }
                                Err(e) => {
                                    warn!(error = %e, "bad SET_WATCH payload");
                                    break;
                                }
                            }
                        }
                        MSG_CATALOG_UPSERT => {
                            match serde_json::from_slice::<CatalogUpsertMsg>(&frame.payload) {
                                Ok(msg) => shared.ws.catalog_upsert(msg),
                                Err(e) => {
                                    warn!(error = %e, "bad CATALOG_UPSERT payload");
                                    break;
                                }
                            }
                        }
                        MSG_SET_LIGHTER_ROUTING => {
                            match serde_json::from_slice::<SetLighterRoutingMsg>(&frame.payload) {
                                Ok(msg) => shared.ws.set_lighter_routing(msg),
                                Err(e) => {
                                    warn!(error = %e, "bad SET_LIGHTER_ROUTING payload");
                                    break;
                                }
                            }
                        }
                        MSG_SUBSCRIBE => {
                            match serde_json::from_slice::<SubscribeMsg>(&frame.payload) {
                                Ok(msg) => shared.ws.subscribe(msg),
                                Err(e) => {
                                    warn!(error = %e, "bad SUBSCRIBE payload");
                                    break;
                                }
                            }
                        }
                        MSG_UNSUBSCRIBE => {
                            match serde_json::from_slice::<UnsubscribeMsg>(&frame.payload) {
                                Ok(msg) => shared.ws.unsubscribe(msg),
                                Err(e) => {
                                    warn!(error = %e, "bad UNSUBSCRIBE payload");
                                    break;
                                }
                            }
                        }
                        other => {
                            warn!(msg_type = other, "unexpected client frame type -> closing session");
                            break;
                        }
                    }
                }
                _ = p1_tick.tick() => {
                    if outbox.has_any_pending() && flush_outbox(&mut writer, &outbox).await.is_err() {
                        break;
                    }
                }
            }
        }

        // 停止独立读任务并原子清理活跃会话引用（消除 linger reaper TOCTOU）。
        reader_task.abort();
        shared.end_session(session_seq, released_explicitly, linger_secs);

        released_explicitly
    }

    pub async fn run_daemon(cfg: Config) -> Result<(), Box<dyn std::error::Error>> {
        // 按蓝图 2.2 统一纯 rustls + ring + webpki-roots。
        #[allow(deprecated)]
        let _ = rustls::crypto::ring::default_provider().install_default();
        let poller = Arc::new(TickerPoller::new()?);
        let listener = bind_uds_listener(&cfg.socket_path, cfg.socket_mode)?;
        info!(
            socket = %cfg.socket_path.display(),
            expected_peer_uid = cfg.expected_peer_uid,
            linger_secs = cfg.linger_secs,
            p1_flush_ms = cfg.p1_flush_ms,
            layout = md_proto::LAYOUT_FINGERPRINT,
            "crossex-md listening"
        );

        let ws_supervisor = WsSupervisorHandle::spawn(cfg.ws_cfg.clone());
        let shared = Arc::new(SharedState::new(ws_supervisor));
        let wd_task = tokio::spawn(run_watchdog(Arc::clone(&shared)));
        let reaper_task = tokio::spawn(run_linger_reaper(Arc::clone(&shared)));
        let poll_task = tokio::spawn(run_sentinel_poller(Arc::clone(&shared), Arc::clone(&poller)));

        let _ = sd_notify::notify(false, &[NotifyState::Ready]);

        let mut sigterm =
            tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())?;
        let mut sigint =
            tokio::signal::unix::signal(tokio::signal::unix::SignalKind::interrupt())?;

        let mut active_task: Option<tokio::task::JoinHandle<bool>> = None;

        loop {
            tokio::select! {
                _ = sigterm.recv() => {
                    info!("received SIGTERM, shutting down");
                    break;
                }
                _ = sigint.recv() => {
                    info!("received SIGINT, shutting down");
                    break;
                }
                accepted = listener.accept() => {
                    let (stream, _) = match accepted {
                        Ok(pair) => pair,
                        Err(e) => {
                            warn!(error = %e, "UDS accept error");
                            tokio::time::sleep(Duration::from_millis(50)).await;
                            continue;
                        }
                    };
                    if let Err(e) = verify_peer_uid(&stream, Some(cfg.expected_peer_uid)) {
                        warn!(error = %e, "rejected unauthorized UDS peer");
                        drop(stream);
                        continue;
                    }
                    if let Some(ref handle) = active_task {
                        if !handle.is_finished() {
                            warn!("rejecting concurrent second UDS connection (single active session)");
                            drop(stream);
                            continue;
                        }
                    }
                    let s_clone = Arc::clone(&shared);
                    let linger = cfg.linger_secs;
                    let p1_flush_ms = cfg.p1_flush_ms;
                    active_task = Some(tokio::spawn(async move {
                        handle_session(stream, s_clone, linger, p1_flush_ms).await
                    }));
                }
            }
        }

        let _ = sd_notify::notify(false, &[NotifyState::Stopping]);
        shared.shutdown.store(true, Ordering::Release);
        shared.ws.clear_all("shutdown");
        shared.poll_wake.notify_one();
        shared.linger_reset.notify_one();

        if let Some(handle) = active_task {
            let _ = tokio::time::timeout(Duration::from_secs(2), handle).await;
        }
        wd_task.abort();
        reaper_task.abort();
        poll_task.abort();
        let _ = std::fs::remove_file(&cfg.socket_path);
        Ok(())
    }

    #[cfg(test)]
    mod tests {
        use super::*;

        #[test]
        fn sentinel_poll_wait_enforces_interval_and_min_gap() {
            // 首次轮询无历史记录 -> 零等待立即启动
            assert_eq!(sentinel_poll_wait_ns(None, None, 10_000_000_000, 1.0), None);

            // 上轮起点 10.0s、结束 10.08s，10.12s 被热参唤醒 -> 必须继续睡满剩余 0.88s
            let start = 10_000_000_000u64;
            let finish = 10_080_000_000u64;
            assert_eq!(
                sentinel_poll_wait_ns(Some(start), Some(finish), 10_120_000_000, 1.0),
                Some(880_000_000)
            );

            // 满 1.0s 后放行
            assert_eq!(
                sentinel_poll_wait_ns(Some(start), Some(finish), 11_000_000_000, 1.0),
                None
            );

            // interval_s 从 3.0s 缩短到 1.0s，当前 11.2s -> 立即放行
            assert_eq!(
                sentinel_poll_wait_ns(Some(start), Some(finish), 11_200_000_000, 3.0),
                Some(1_800_000_000)
            );
            assert_eq!(
                sentinel_poll_wait_ns(Some(start), Some(finish), 11_200_000_000, 1.0),
                None
            );

            // 慢轮询（耗时 1.2s 超过 interval_s=1.0s）仍强制保留 10ms 喘息间隙
            let slow_finish = 11_200_000_000u64;
            assert_eq!(
                sentinel_poll_wait_ns(Some(start), Some(slow_finish), 11_202_000_000, 1.0),
                Some(8_000_000)
            );
            assert_eq!(
                sentinel_poll_wait_ns(Some(start), Some(slow_finish), 11_210_000_000, 1.0),
                None
            );

            // 非法/非正 interval_s 安全回退至 1.0s
            assert_eq!(
                sentinel_poll_wait_ns(Some(start), Some(finish), 10_500_000_000, 0.0),
                Some(500_000_000)
            );
            assert_eq!(
                sentinel_poll_wait_ns(Some(start), Some(finish), 10_500_000_000, f64::NAN),
                Some(500_000_000)
            );
        }
    }
}

#[cfg(unix)]
fn main() {
    tracing_subscriber::fmt()
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| tracing_subscriber::EnvFilter::new("info")),
        )
        .with_target(false)
        .json()
        .init();

    let cfg = match daemon::parse_args() {
        Ok(c) => c,
        Err(e) => {
            eprintln!("crossex-md argument error: {e}");
            std::process::exit(2);
        }
    };

    let rt = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(2)
        .thread_name("crossex-md-rt")
        .enable_all()
        .build()
        .expect("build tokio runtime");

    if let Err(e) = rt.block_on(daemon::run_daemon(cfg)) {
        eprintln!("crossex-md fatal error: {e}");
        std::process::exit(1);
    }
}

#[cfg(not(unix))]
fn main() {
    eprintln!("crossex-md daemon requires Linux/Unix AF_UNIX UDS target (build in WSL x86_64-unknown-linux-gnu)");
    std::process::exit(1);
}
