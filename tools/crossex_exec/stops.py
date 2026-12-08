"""Independent, owner-scoped opening locks. stop_reason is only a UI projection."""


class StopLocks:
    def __init__(self, store):
        self.store = store
        # One journal-scoped lock protects persistence AND in-memory latches.
        # A second lock here would invert Store -> StopLocks in the send barrier.
        self.lock = store.lock
        saved = store.meta('stop_locks')
        pairs=store.pairs(active=True)
        init = {k:set(v) for k,v in (saved or {}).items()}
        if saved is None and store.meta('stop_reason'):
            legacy=store.meta('stop_reason')
            owners={p['id'] for p in pairs if p.get('repair_stopped')} if legacy in ('unhedged_position','repair_stopped') else set()
            init[legacy] = owners or {'global'}
        if store.meta('position_mismatch'):
            init.setdefault('position_mismatch', set()).add('global')
        for pair in pairs:
            if pair.get('repair_stopped'):
                for reason in ('repair_stopped', 'unhedged_position'):
                    init.setdefault(reason, set()).add(pair['id'])
        self._reasons = init
        self._pending_adds = {k: set(v) for k, v in init.items()}
        self._pending_discards = {}
        self._uncommitted_adds = []
        self._next_journal_seq = 1
        db = getattr(store, 'db', None)
        if db is not None:
            try:
                db.execute('CREATE TEMP TABLE IF NOT EXISTS _stop_lock_journal (seq INTEGER PRIMARY KEY)')
            except Exception:
                pass
        self.dirty = True
        self.flush()

    def _journal_seq_exists(self, seq):
        """查询连接私有 temp._stop_lock_journal：仅随本连接真实 COMMIT 存活，原生/保存点回滚即消失，不受其他连接干扰。"""
        db = getattr(self.store, 'db', None)
        if db is None:
            return None
        try:
            row = db.execute('SELECT 1 FROM temp._stop_lock_journal WHERE seq=?', (seq,)).fetchone()
            return row is not None
        except Exception as error:
            if 'no such table' in str(error).lower():
                return False
            return None

    def has_uncommitted(self):
        with self.lock:
            return bool(self._uncommitted_adds)

    def _reconcile_uncommitted(self):
        """基于连接私有事务表 temp._stop_lock_journal 精确区分回滚与提交：杜绝跨实例写入干扰，同时绝不复活已解锁项。"""
        if not self._uncommitted_adds:
            return
        db = getattr(self.store, 'db', None)
        in_tx = bool(db is not None and db.in_transaction)
        in_review = bool(getattr(self.store, '_review_cache_depth', 0))
        still_watching = []
        rolled_back = False
        committed_seqs = []
        for seq, snap in self._uncommitted_adds:
            present = self._journal_seq_exists(seq)
            if present is False:
                # 连接私有日志行消失：100% 确定该次写入已被原生 ROLLBACK 或 SAVEPOINT ROLLBACK TO 撤销。
                for k, owners in snap.items():
                    self._pending_adds.setdefault(k, set()).update(owners)
                rolled_back = True
            elif present is None:
                # 查询异常时保守恢复待持久化加锁，维持 fail-closed。
                for k, owners in snap.items():
                    self._pending_adds.setdefault(k, set()).update(owners)
                rolled_back = True
            elif in_tx or in_review:
                # Defer journal cleanup until both the transaction and review have ended.
                still_watching.append((seq, snap))
            else:
                # 已退出事务且私有日志行存活：100% 确定本连接原事务已 COMMIT，后续若库中无锁必为合法解锁。
                committed_seqs.append(seq)
        self._uncommitted_adds = still_watching
        if committed_seqs and db is not None and not in_tx:
            try:
                if not bool(db.execute('PRAGMA query_only').fetchone()[0]):
                    for seq in committed_seqs:
                        db.execute('DELETE FROM temp._stop_lock_journal WHERE seq=?', (seq,))
            except Exception:
                pass
        if rolled_back:
            self.dirty = True

    def _read_db_reasons(self):
        """读取 SQLite stop_locks；返回 (ok, mapping)，库不可读时明确报 False（绝不静默放行）。"""
        db = getattr(self.store, 'db', None)
        in_txn = bool(db is not None and db.in_transaction)
        meta_fn = self.store.meta if in_txn else getattr(self.store, 'cached_meta', self.store.meta)
        try:
            saved = meta_fn('stop_locks')
        except Exception:
            return False, None
        if saved is None:
            return True, {k: set(v) for k, v in self._reasons.items()}
        if not isinstance(saved, dict):
            return False, None
        return True, {k: set(v) for k, v in saved.items()}

    def _db_reasons(self):
        """兼容内部调用：库可读时返回权威视图，库不可读时保持 fail-closed 阻断视图。"""
        self._reconcile_uncommitted()
        ok, db_map = self._read_db_reasons()
        if ok:
            return db_map
        view = {k: set(v) for k, v in self._reasons.items()}
        for k, owners in self._pending_adds.items():
            view.setdefault(k, set()).update(owners)
        view.setdefault('stop_locks_unreadable', set()).add('global')
        return view

    @property
    def reasons(self):
        with self.lock:
            self._reconcile_uncommitted()
            ok, db_map = self._read_db_reasons()
            if not ok:
                view = {k: set(v) for k, v in self._reasons.items()}
                for k, owners in self._pending_adds.items():
                    view.setdefault(k, set()).update(owners)
                view.setdefault('stop_locks_unreadable', set()).add('global')
                return view
            if not self.dirty and not self._pending_adds:
                return db_map
            merged = {k: set(v) for k, v in db_map.items()}
            for k, owners in self._pending_adds.items():
                merged.setdefault(k, set()).update(owners)
            return merged

    @reasons.setter
    def reasons(self, value):
        with self.lock:
            self._reasons = {k: set(v) for k, v in (value or {}).items()}

    def flush(self, preferred=None):
        with self.lock:
            self._reconcile_uncommitted()
            if not self.dirty and not self._pending_adds and not self._pending_discards:
                return
            adds_snapshot = {k: set(v) for k, v in self._pending_adds.items()}
            db = getattr(self.store, 'db', None)
            was_in_txn = bool(db is not None and db.in_transaction)
            in_store_txn = bool(getattr(self.store, '_in_store_txn', False))
            try:
                # 在单个 SQLite 写事务（BEGIN IMMEDIATE）内原子完成读取、合并与写回，杜绝跨连接丢锁。
                with self.store.transaction():
                    ok, db_map = self._read_db_reasons()
                    if not ok:
                        self.dirty = True
                        return
                    merged = {k: set(v) for k, v in db_map.items()}
                    for k, owners in self._pending_discards.items():
                        cur_owners = merged.get(k)
                        if cur_owners:
                            cur_owners.difference_update(owners)
                            if not cur_owners:
                                merged.pop(k, None)
                    for k, owners in self._pending_adds.items():
                        merged.setdefault(k, set()).update(owners)
                    self.store.set_meta('stop_locks', {k: sorted(v) for k, v in merged.items()})
                    current = self.store.meta('stop_reason')
                    reason = preferred if preferred in merged else current
                    if reason not in merged:
                        reason = next(iter(merged), None)
                    self.store.set_meta('stop_reason', reason)
                    if was_in_txn and adds_snapshot and db is not None:
                        seq = self._next_journal_seq
                        self._next_journal_seq += 1
                        db.execute('CREATE TEMP TABLE IF NOT EXISTS _stop_lock_journal (seq INTEGER PRIMARY KEY)')
                        db.execute('INSERT INTO temp._stop_lock_journal(seq) VALUES (?)', (seq,))
                        entry = (seq, adds_snapshot)
                        self._uncommitted_adds.append(entry)
                        if in_store_txn:
                            if hasattr(self.store, 'register_rollback_hook'):
                                def _restore_adds(e=entry):
                                    with self.lock:
                                        if e in self._uncommitted_adds:
                                            self._uncommitted_adds.remove(e)
                                        for rk, ro in e[1].items():
                                            self._pending_adds.setdefault(rk, set()).update(ro)
                                        self.dirty = True
                                self.store.register_rollback_hook(_restore_adds)
                            if hasattr(self.store, 'register_commit_hook'):
                                def _verify_commit():
                                    with self.lock:
                                        self._reconcile_uncommitted()
                                        if self.dirty or self._pending_adds:
                                            self.flush()
                                self.store.register_commit_hook(_verify_commit)
                self._reasons = merged
                self._pending_adds.clear()
                self._pending_discards.clear()
                self.dirty = False
            except Exception:
                # 持久化失败时保留待落库加锁并维持 dirty=True，持续阻断且等下次重试与数据库合并。
                self.dirty = True

    def add(self, reason, owner='global'):
        with self.lock:
            self._reconcile_uncommitted()
            if reason in self._pending_discards:
                self._pending_discards[reason].discard(owner)
                if not self._pending_discards[reason]:
                    self._pending_discards.pop(reason, None)
            ok, db_map = self._read_db_reasons()
            cur = {k: set(v) for k, v in (db_map if ok else self._reasons).items()}
            for k, owners in self._pending_adds.items():
                cur.setdefault(k, set()).update(owners)
            if ok and not self.dirty and not self._pending_adds and owner in cur.get(reason, ()):
                self._reasons = cur
                try:
                    if self.store.meta('stop_reason') != reason:
                        self.dirty = True
                        self.flush(reason)
                except Exception:
                    self._pending_adds.setdefault(reason, set()).add(owner)
                    self.dirty = True
                return
            self._pending_adds.setdefault(reason, set()).add(owner)
            cur.setdefault(reason, set()).add(owner)
            self._reasons = cur
            self.dirty = True
            self.flush(reason)

    def discard(self, reason, owner='global'):
        with self.lock:
            self._reconcile_uncommitted()
            ok, db_map = self._read_db_reasons()
            if not ok:
                self.dirty = True
                return
            cur = {k: set(v) for k, v in db_map.items()}
            for k, owners in self._pending_adds.items():
                cur.setdefault(k, set()).update(owners)
            owners = cur.get(reason)
            if not owners or owner not in owners:
                return
            owners.remove(owner)
            if not owners:
                cur.pop(reason, None)
            if reason in self._pending_adds:
                self._pending_adds[reason].discard(owner)
                if not self._pending_adds[reason]:
                    self._pending_adds.pop(reason, None)
            # 事务内严禁提前清除 _uncommitted_adds：若本 discard 落在保存点内且后续与外层事务依次回滚，
            # 原加锁的私有日志行消失后必须完整恢复；若外层事务最终提交，原日志行存活会自动退役不复活。
            self._pending_discards.setdefault(reason, set()).add(owner)
            self._reasons = cur
            self.dirty = True
            self.flush()

    def __bool__(self):
        with self.lock:
            self._reconcile_uncommitted()
            return bool(self.reasons) or self.dirty or bool(self._pending_adds)

    def recovered(self, reason, event_kind, values):
        """A recovery event and its owner-scoped unlock commit together."""
        with self.lock:
            self._reconcile_uncommitted()
            ok, db_map = self._read_db_reasons()
            if not ok:
                raise OSError('stop_locks_unreadable')
            cur = {k: set(v) for k, v in db_map.items()}
            for k, owners in self._pending_adds.items():
                cur.setdefault(k, set()).update(owners)
            if 'global' not in cur.get(reason, ()):
                return
            before = {k: set(v) for k, v in cur.items()}
            try:
                with self.store.transaction():
                    self.store.event(event_kind, values)
                    self.discard(reason)
                    if self.dirty:
                        raise OSError('stop_lock_persistence_failed')
            except Exception:
                if reason in self._pending_discards:
                    self._pending_discards[reason].discard('global')
                    if not self._pending_discards[reason]:
                        self._pending_discards.pop(reason, None)
                self._reasons = before
                self.dirty = True
                raise
