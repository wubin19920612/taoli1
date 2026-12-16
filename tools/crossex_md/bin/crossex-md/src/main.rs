//! `crossex-md` 独立行情与 Sentinel 粗筛 Sidecar（MVP-1：UDS 协议骨架 + Sentinel 先行）。
//!
//! 严格工程红线：
//! - 零私钥、零 SQLite、零 OpenSSL；
//! - 无活跃会话且不在 linger 窗口时不出网；
//! - 单活跃会话 + `SO_PEERCRED` UID 强验权；
//! - P0 队列溢出或协议违约立即 fail-closed 断开会话。

#[cfg(unix)]
mod daemon {
    use md_link::{
        handle_ping, parse_goodbye, read_frame, server_handshake,
        server::unix::{
            bind_uds_listener, configure_stream_buffers, resolve_uid_by_username, verify_peer_uid,
        },
        write_frame, CoalescingOutbox, LinkError, OutboxError, P1_FLUSH_INTERVAL_MS,
    };
    use md_proto::{
        clock, CatalogUpsertMsg, Frame, SentinelBaselineMsg, SentinelCatalogMsg,
        SentinelHotParamsMsg, SentinelRecordRejectMsg, SentinelRoundMsg, SetLighterRoutingMsg,
        SetWatchMsg, SubFailMsg, SubscribeMsg, TeeHeader, UnsubAckMsg, UnsubscribeMsg,
        VenueRateLimitMsg, FLAG_URGENT, MSG_CATALOG_UPSERT, MSG_GOODBYE, MSG_PING,
        MSG_SENTINEL_BASELINE, MSG_SENTINEL_CATALOG, MSG_SENTINEL_HOTPARAMS,
        MSG_SENTINEL_RECORD_REJECT, MSG_SENTINEL_ROUND, MSG_SENTINEL_TEE_RESULT,
        MSG_SET_LIGHTER_ROUTING, MSG_SET_WATCH, MSG_SHADOW_TICKER_TEE, MSG_SUBSCRIBE,
        MSG_SUB_FAIL, MSG_UNSUBSCRIBE, MSG_UNSUB_ACK, MSG_VENUE_RATE_LIMIT, TEE_HEADER_SIZE,
    };
    use md_sentinel::{SentinelEngine, TeeRoundBuffer, TickerPoller, VenueRateLimiter};
    use sd_notify::NotifyState;
    use std::path::PathBuf;
    use std::sync::{
        atomic::{AtomicBool, Ordering},
        Arc, Mutex,
    };
    use std::time::Duration;
    use tokio::io::AsyncWriteExt;
    use tokio::net::UnixStream;
    use tokio::sync::{mpsc, Notify};
    use tracing::{error, info, warn};

    #[derive(Debug, Clone)]
    pub struct Config {
        pub socket_path: PathBuf,
        pub socket_mode: u32,
        pub expected_peer_uid: u32,
        pub linger_secs: u64,
    }

    pub fn parse_args() -> Result<Config, String> {
        let mut socket_path = PathBuf::from("/run/crossex-md/md.sock");
        let mut socket_mode: u32 = 0o660;
        let mut peer_uid: Option<u32> = None;
        let mut peer_user: Option<String> = None;
        let mut linger_secs: u64 = 15;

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
                "--help" | "-h" => {
                    println!(
                        "crossex-md [--socket PATH] [--socket-mode OCTAL] [--peer-uid UID | --peer-user USER] [--linger-secs N]"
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

        Ok(Config {
            socket_path,
            socket_mode,
            expected_peer_uid,
            linger_secs,
        })
    }

    struct SharedState {
        engine: Mutex<SentinelEngine>,
        limiter: Mutex<VenueRateLimiter>,
        session_tx: Mutex<Option<mpsc::Sender<Frame>>>,
        session_active: AtomicBool,
        session_abort: Notify,
        shutdown: AtomicBool,
        poll_wake: Notify,
        linger_reset: Notify,
        linger_deadline_ns: Mutex<Option<u64>>,
    }

    impl SharedState {
        fn new() -> Self {
            Self {
                engine: Mutex::new(SentinelEngine::new()),
                limiter: Mutex::new(VenueRateLimiter::new()),
                session_tx: Mutex::new(None),
                session_active: AtomicBool::new(false),
                session_abort: Notify::new(),
                shutdown: AtomicBool::new(false),
                poll_wake: Notify::new(),
                linger_reset: Notify::new(),
                linger_deadline_ns: Mutex::new(None),
            }
        }

        /// P0 通道发送：满 256 绝不静默丢帧，立即触发 `session_abort` 关闭当前 UDS 会话（fail-closed）。
        fn send_p0_if_connected(&self, frame: Frame) {
            let tx_opt = self.session_tx.lock().ok().and_then(|g| g.clone());
            if let Some(tx) = tx_opt {
                match tx.try_send(frame) {
                    Ok(()) => {}
                    Err(mpsc::error::TrySendError::Full(_)) => {
                        error!("P0 channel full (256) -> fail-closed aborting active UDS session");
                        self.session_abort.notify_one();
                    }
                    Err(mpsc::error::TrySendError::Closed(_)) => {}
                }
            }
        }

        fn clear_plan_and_state(&self, reason: &str) {
            if let Ok(mut eng) = self.engine.lock() {
                eng.has_plan = false;
                eng.hot.paused = true;
                eng.hot.open_gate_allowed = false;
                eng.instruments_by_key.clear();
                eng.baseline_states.clear();
            }
            if let Ok(mut dl) = self.linger_deadline_ns.lock() {
                *dl = None;
            }
            self.poll_wake.notify_one();
            info!(reason = reason, "cleared sentinel runtime state (idle/no-network)");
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
            let deadline_opt = shared.linger_deadline_ns.lock().ok().and_then(|g| *g);
            match deadline_opt {
                None => {
                    shared.linger_reset.notified().await;
                }
                Some(dl_ns) => {
                    let now_ns = clock::mono_ns();
                    if now_ns >= dl_ns {
                        if !shared.session_active.load(Ordering::Acquire) {
                            shared.clear_plan_and_state("linger_expired");
                        } else if let Ok(mut dl) = shared.linger_deadline_ns.lock() {
                            *dl = None;
                        }
                    } else {
                        let wait = Duration::from_nanos(dl_ns - now_ns);
                        tokio::select! {
                            _ = tokio::time::sleep(wait) => {}
                            _ = shared.linger_reset.notified() => {}
                        }
                    }
                }
            }
        }
    }

    async fn run_sentinel_poller(shared: Arc<SharedState>, poller: Arc<TickerPoller>) {
        loop {
            if shared.shutdown.load(Ordering::Acquire) {
                break;
            }
            let snapshot = {
                let has_session = shared.session_active.load(Ordering::Acquire);
                if !has_session {
                    None
                } else if let Ok(eng) = shared.engine.lock() {
                    if eng.can_scan() && !eng.hot.tee_mode {
                        Some((
                            eng.hot.plan_gen,
                            eng.hot.open_gate_gen,
                            eng.hot.control_revision,
                            eng.local_gate_epoch,
                            eng.hot.interval_s,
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

            let Some((plan_gen, gate_gen, ctrl_rev, gate_epoch, interval_s, excluded, sym_maps)) = snapshot else {
                shared.poll_wake.notified().await;
                continue;
            };

            let started_ns = clock::mono_ns();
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

            let elapsed_s = clock::ns_to_secs(clock::mono_ns().saturating_sub(started_ns));
            let wait_s = (interval_s - elapsed_s).max(0.01);
            tokio::select! {
                _ = tokio::time::sleep(Duration::from_secs_f64(wait_s)) => {}
                _ = shared.poll_wake.notified() => {}
            }
        }
    }

    async fn flush_outbox<W: tokio::io::AsyncWrite + Unpin>(
        writer: &mut W,
        outbox: &mut CoalescingOutbox,
    ) -> Result<(), LinkError> {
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
        for frame in &frames {
            write_frame(writer, frame).await?;
        }
        writer.flush().await?;
        Ok(())
    }

    async fn handle_session(
        mut stream: UnixStream,
        shared: Arc<SharedState>,
        linger_secs: u64,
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
        let (tx, mut rx) = mpsc::channel::<Frame>(256);
        {
            if let Ok(mut eng) = shared.engine.lock() {
                // 新会话开启时重置同步代际，允许重连后的客户端从新 control_revision/plan_gen 全量重放。
                eng.reset_sync_epoch();
            }
            if let Ok(mut dl) = shared.linger_deadline_ns.lock() {
                *dl = None;
            }
            if let Ok(mut guard) = shared.session_tx.lock() {
                *guard = Some(tx);
            }
            shared.session_active.store(true, Ordering::Release);
            shared.linger_reset.notify_one();
            shared.poll_wake.notify_one();
        }

        let mut outbox = CoalescingOutbox::new();
        let mut tee_buf = TeeRoundBuffer::default();
        let mut p1_tick = tokio::time::interval(Duration::from_millis(P1_FLUSH_INTERVAL_MS));
        let mut released_explicitly = false;

        loop {
            if shared.shutdown.load(Ordering::Acquire) {
                released_explicitly = true;
                break;
            }
            tokio::select! {
                biased;
                _ = shared.session_abort.notified() => {
                    error!("session aborted due to P0 overflow (fail-closed)");
                    break;
                }
                maybe_out = rx.recv() => {
                    match maybe_out {
                        Some(frame) => {
                            if outbox.push_p0_frame(frame).is_err() {
                                error!("P0 outbox ring overflow -> fail-closed closing session");
                                break;
                            }
                            if flush_outbox(&mut writer, &mut outbox).await.is_err() {
                                break;
                            }
                        }
                        None => break,
                    }
                }
                read_res = read_frame(&mut reader) => {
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
                                    if outbox.push_p0_frame(pong).is_err() {
                                        break;
                                    }
                                    if flush_outbox(&mut writer, &mut outbox).await.is_err() {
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
                                    if let Ok(mut eng) = shared.engine.lock() {
                                        eng.apply_hotparams(msg);
                                    }
                                    shared.poll_wake.notify_one();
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
                                                if outbox.push_p0_frame(resp).is_err() {
                                                    break;
                                                }
                                                if flush_outbox(&mut writer, &mut outbox).await.is_err() {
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
                                Ok(msg) => outbox.set_watch(msg.indices),
                                Err(e) => {
                                    warn!(error = %e, "bad SET_WATCH payload");
                                    break;
                                }
                            }
                        }
                        MSG_CATALOG_UPSERT => {
                            if let Err(e) = serde_json::from_slice::<CatalogUpsertMsg>(&frame.payload) {
                                warn!(error = %e, "bad CATALOG_UPSERT payload");
                                break;
                            }
                        }
                        MSG_SET_LIGHTER_ROUTING => {
                            if let Err(e) = serde_json::from_slice::<SetLighterRoutingMsg>(&frame.payload) {
                                warn!(error = %e, "bad SET_LIGHTER_ROUTING payload");
                                break;
                            }
                        }
                        MSG_SUBSCRIBE => {
                            match serde_json::from_slice::<SubscribeMsg>(&frame.payload) {
                                Ok(msg) => {
                                    let fail = SubFailMsg {
                                        idx: msg.idx,
                                        slot_epoch: msg.slot_epoch,
                                        reason: "ws_engine_mvp2_pending".into(),
                                    };
                                    if let Ok(resp) = Frame::from_json(
                                        MSG_SUB_FAIL,
                                        FLAG_URGENT,
                                        frame.header.seq_or_req_id,
                                        &fail,
                                    ) {
                                        if outbox.push_p0_frame(resp).is_err()
                                            || flush_outbox(&mut writer, &mut outbox).await.is_err()
                                        {
                                            break;
                                        }
                                    }
                                }
                                Err(e) => {
                                    warn!(error = %e, "bad SUBSCRIBE payload");
                                    break;
                                }
                            }
                        }
                        MSG_UNSUBSCRIBE => {
                            match serde_json::from_slice::<UnsubscribeMsg>(&frame.payload) {
                                Ok(msg) => {
                                    let ack = UnsubAckMsg {
                                        idx: msg.idx,
                                        slot_epoch: msg.slot_epoch,
                                    };
                                    if let Ok(resp) = Frame::from_json(
                                        MSG_UNSUB_ACK,
                                        FLAG_URGENT,
                                        frame.header.seq_or_req_id,
                                        &ack,
                                    ) {
                                        if outbox.push_p0_frame(resp).is_err()
                                            || flush_outbox(&mut writer, &mut outbox).await.is_err()
                                        {
                                            break;
                                        }
                                    }
                                }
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
                    if outbox.has_any_pending() && flush_outbox(&mut writer, &mut outbox).await.is_err() {
                        break;
                    }
                }
            }
        }

        // 清理活跃会话引用
        shared.session_active.store(false, Ordering::Release);
        if let Ok(mut guard) = shared.session_tx.lock() {
            *guard = None;
        }
        shared.poll_wake.notify_one();

        if released_explicitly || linger_secs == 0 {
            shared.clear_plan_and_state("goodbye_release");
        } else {
            let dl_ns = clock::mono_ns().saturating_add(linger_secs.saturating_mul(1_000_000_000));
            if let Ok(mut dl) = shared.linger_deadline_ns.lock() {
                *dl = Some(dl_ns);
            }
            shared.linger_reset.notify_one();
            info!(linger_secs = linger_secs, "session ended; entered linger window");
        }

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
            layout = md_proto::LAYOUT_FINGERPRINT,
            "crossex-md listening"
        );

        let shared = Arc::new(SharedState::new());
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
                    active_task = Some(tokio::spawn(async move {
                        handle_session(stream, s_clone, linger).await
                    }));
                }
            }
        }

        let _ = sd_notify::notify(false, &[NotifyState::Stopping]);
        shared.shutdown.store(true, Ordering::Release);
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
