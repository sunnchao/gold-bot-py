"""内存版 EaStore(镜像 gold-bot packages/persistence/src/index.ts createInMemoryEaStore)。

用于单元测试与服务注入;语义必须与 SQLite 版逐项一致(共享 suite 验证)。
"""

from __future__ import annotations

from backend.persistence.helpers import (
    account_id,
    build_closed_trade_stats,
    build_stored_command,
    candidate_signal_decision_event,
    clone_array,
    clone_record,
    command_decision_event,
    command_result_decision_event,
    current_timestamp,
    filter_decision_events,
    filter_shadow_comparisons,
    is_active_ai_approve_pending,
    is_pending_signal_expired,
    is_runtime_command_expired,
    normalize_api_token,
    normalize_decision_event,
    normalize_pending_signal,
    normalize_position_state,
    numeric_field,
    position_state_from_row,
    string_array_field,
    string_field,
    summarize_shadow_comparisons,
    symbol_default,
    to_ea_command,
    to_json,
    update_pending_signal_payload,
)
from backend.persistence.records import (
    EaRecord,
    StoredApiToken,
    StoredCommand,
)
from backend.persistence.store import EaStore
from backend.persistence.strategy_support import (
    compute_plan_expires_at,
    normalize_market_bars,
    refreshing_key,
)

SnapshotKey = tuple[str, str, str, str]  # (kind, account_id, symbol, timeframe)


class InMemoryEaStore(EaStore):
    """dict 驱动的 EaStore;与 SQLite 版共享同一测试套件。"""

    def __init__(self) -> None:
        self._snapshots: dict[SnapshotKey, EaRecord] = {}
        self._events: list[EaRecord] = []  # {kind, account_id, symbol, payload, delivered}
        self._position_states: dict[str, EaRecord] = {}  # key account:symbol:ticket
        self._runtime_modes: dict[str, str] = {}
        self._commands: dict[str, StoredCommand] = {}
        self._poll_source_visible: dict[str, bool] = {}
        self._shadow_comparisons: list[EaRecord] = []
        self._shadow_snapshots: dict[str, EaRecord] = {}
        self._decision_events: list[EaRecord] = []
        self._pending_signals: dict[str, list[EaRecord]] = {}
        self._ai_results: dict[tuple[str, str], EaRecord] = {}
        self._api_tokens: dict[str, EaRecord] = {}
        self._closed_trades: list[EaRecord] = []
        self._daily_equities: dict[str, float] = {}
        self._bar_close_events: set[tuple[str, str, str, str]] = set()
        self._market_bars: dict[tuple[str, str, str], dict[int, EaRecord]] = {}
        self._strategy_plans: dict[str, EaRecord] = {}
        self._strategy_plans_seq: list[str] = []
        self._strategy_memory_logs: list[EaRecord] = []
        self._patrol_logs: list[EaRecord] = []
        self._plan_refreshing: dict[str, float] = {}  # key → expires_at (monotonic)
        self._next_memory_log_id = 1
        self._next_decision_event_id = 1
        self._next_pending_signal_id = 1

    # ------------------------------------------------------------------ 快照
    def _snapshot(self, kind: str, account: str, symbol: str, timeframe: str = "") -> EaRecord | None:
        # 大小写不敏感匹配(与 SQLite 版一致):/bars 入库 upper 而 /tick 等保留 EA 原样
        for key, value in self._snapshots.items():
            if (
                key[0] == kind
                and key[1] == account
                and key[2].upper() == symbol.upper()
                and key[3] == timeframe
            ):
                return clone_record(value)
        return None

    def _save_snapshot(self, kind: str, account: str, symbol: str, payload: EaRecord, timeframe: str = "") -> None:
        # 存储时保留原样(读写都经大小写折叠),便于诊断时看到 EA 真实符号
        key = (kind, account, symbol, timeframe)
        self._snapshots[key] = clone_record(payload)
        seq = getattr(self, "_snapshot_seq", None)
        if seq is None:
            seq = {}
            self._snapshot_seq = seq
        self._snapshot_seq_counter = getattr(self, "_snapshot_seq_counter", 0) + 1
        seq[key] = self._snapshot_seq_counter

    def _latest_snapshot(self, kind: str, account: str, symbol: str, timeframe: str = "") -> EaRecord | None:
        """取大小写折叠后最近一次写入的快照（tick 只认最新报价）。"""
        seq = getattr(self, "_snapshot_seq", {}) or {}
        best_key: tuple[str, str, str, str] | None = None
        best_seq = -1
        for key in self._snapshots:
            if (
                key[0] == kind
                and key[1] == account
                and key[2].upper() == symbol.upper()
                and key[3] == timeframe
                and seq.get(key, 0) > best_seq
            ):
                best_key = key
                best_seq = seq.get(key, 0)
        if best_key is None:
            return None
        return clone_record(self._snapshots[best_key])

    async def save_registration(self, payload: EaRecord) -> None:
        self._save_snapshot("registration", account_id(payload), "", payload)

    async def get_registration(self, account_id_: str) -> EaRecord | None:
        return self._snapshot("registration", account_id_, "")

    async def save_heartbeat(self, payload: EaRecord) -> None:
        self._save_snapshot("heartbeat", account_id(payload), "", payload)

    async def get_heartbeat(self, account_id_: str) -> EaRecord | None:
        return self._snapshot("heartbeat", account_id_, "")

    async def save_tick(self, payload: EaRecord) -> None:
        self._save_snapshot("tick", account_id(payload), symbol_default(payload), payload)

    async def get_latest_tick(self, account_id_: str, symbol: str) -> EaRecord | None:
        # tick 语义是"最新报价"：变体并存(GOLDM# 旧行 / GOLDm# 新行)时取最近写入的一条。
        return self._latest_snapshot("tick", account_id_, symbol)

    async def save_bars(self, payload: EaRecord) -> None:
        self._save_snapshot(
            "bars", account_id(payload), symbol_default(payload), payload, string_field(payload, "timeframe")
        )

    async def get_bars(self, account_id_: str, symbol: str, timeframe: str) -> list[EaRecord]:
        record = self._snapshot("bars", account_id_, symbol, timeframe)
        bars = record.get("bars") if record is not None else None
        return clone_array(bars) if isinstance(bars, list) else []

    async def claim_bar_close_event(
        self, account_id_: str, symbol: str, timeframe: str, bar_time: str
    ) -> bool:
        key = (account_id_, symbol, timeframe, bar_time)
        if key in self._bar_close_events:
            return False
        self._bar_close_events.add(key)
        return True

    async def save_positions(self, payload: EaRecord) -> None:
        self._save_snapshot("positions", account_id(payload), symbol_default(payload), payload)

    async def get_positions(self, account_id_: str, symbol: str | None = None) -> list[EaRecord]:
        records: list[EaRecord] = []
        # 大小写折叠匹配;带 symbol 时与 SQLite 语义一致,命中多个变体快照只取
        # 最新写入的一个(_snapshot_seq 记录写入序,键插入序在覆盖写时不会更新),
        # 避免读到已平仓的旧快照。无 symbol 列出全部。
        symbol_upper = symbol.upper() if symbol is not None and len(symbol) > 0 else None
        seq = getattr(self, "_snapshot_seq", {}) or {}
        matched: list[tuple[EaRecord, int]] = []
        for key, value in self._snapshots.items():
            kind, account, key_symbol, _ = key
            if kind != "positions" or account != account_id_:
                continue
            if symbol_upper is not None and key_symbol.upper() != symbol_upper:
                continue
            matched.append((value, seq.get(key, 0)))
        if not matched:
            return []
        if symbol_upper is not None:
            matched = [max(matched, key=lambda pair: pair[1])]
        for value, _index in matched:
            positions = value.get("positions")
            if isinstance(positions, list):
                records.extend(clone_array(positions))
        return records

    # ------------------------------------------------------------------ 命令
    async def enqueue_command(self, account_id_: str, command: EaRecord) -> None:
        stored, visible = build_stored_command(account_id_, command, "queued")
        self._commands[stored["command_id"]] = stored
        self._poll_source_visible[stored["command_id"]] = visible
        self._record_command_decision(stored, "command_enqueued", "pending", stored["created_at"], visible)

    async def save_command_candidate(self, account_id_: str, candidate: EaRecord) -> StoredCommand:
        stored, visible = build_stored_command(account_id_, candidate, "draft")
        self._commands[stored["command_id"]] = stored
        self._poll_source_visible[stored["command_id"]] = visible
        return clone_record(stored)

    async def promote_command(self, command_id: str) -> None:
        command = self._commands.get(command_id)
        if command is None:
            return
        was_queued = command.get("status") == "queued"
        command["status"] = "queued"
        if not was_queued:
            self._record_command_decision(
                command,
                "command_enqueued",
                "pending",
                command.get("created_at", ""),
                self._poll_source_visible.get(command_id, False),
            )

    async def demote_command_to_shadow_only(self, command_id: str) -> None:
        command = self._commands.get(command_id)
        if command is not None:
            command["status"] = "shadow_only"

    async def get_command(self, command_id: str) -> StoredCommand | None:
        command = self._commands.get(command_id)
        return None if command is None else clone_record(command)

    async def list_commands(self, account_id_: str) -> list[StoredCommand]:
        return [
            clone_record(c)
            for c in sorted(
                (c for c in self._commands.values() if c.get("account_id") == account_id_),
                key=lambda c: c.get("created_at", ""),
            )
        ]

    async def has_active_ai_approve_pending(self, account_id_: str, symbol: str, side: str, now_iso: str) -> bool:
        return any(is_active_ai_approve_pending(c, account_id_, symbol, side, now_iso) for c in self._commands.values())

    async def get_runtime_mode(self, account_id_: str) -> str:
        return self._runtime_modes.get(account_id_, "oracle")

    async def set_runtime_mode(self, account_id_: str, mode: str) -> None:
        self._runtime_modes[account_id_] = mode

    async def reconcile_command_result(
        self,
        account_id_: str,
        command_id: str,
        result: str,
        ticket: int | None = None,
        error_text: str = "",
        created_at: str | None = None,
    ) -> bool:
        command = self._commands.get(command_id)
        if command is None or command.get("account_id") != account_id_ or command.get("status") != "delivered":
            return False
        created_at = created_at or current_timestamp()
        normalized_ticket = ticket if ticket is not None else 0
        status = "acked" if result == "OK" else "failed"
        command["result"] = result
        command["ticket"] = normalized_ticket
        command["error_text"] = error_text
        command["status"] = status
        if status == "acked":
            command["acked_at"] = created_at
        else:
            command["failed_at"] = created_at
        self._events.append(
            {
                "kind": "order_result",
                "account_id": account_id_,
                "symbol": "",
                "payload": {
                    "account_id": account_id_,
                    "command_id": command_id,
                    "result": result,
                    "ticket": normalized_ticket,
                    "error_text": error_text,
                    "created_at": created_at,
                },
                "delivered": 1,
            }
        )
        event = command_result_decision_event(
            command, result, normalized_ticket, error_text, created_at, self._poll_source_visible.get(command_id, False)
        )
        if event is not None:
            self._decision_events.append(self._finalize_decision(event))
        return True

    async def save_order_result(self, payload: EaRecord) -> None:
        self._events.append(
            {
                "kind": "order_result",
                "account_id": account_id(payload),
                "symbol": "",
                "payload": clone_record(payload),
                "delivered": 1,
            }
        )

    async def get_order_results(self, account_id_: str) -> list[EaRecord]:
        return [
            clone_record(e["payload"])
            for e in self._events
            if e["kind"] == "order_result" and e["account_id"] == account_id_
        ]

    async def poll_commands(self, account_id_: str) -> list[EaRecord]:
        pending = sorted(
            (c for c in self._commands.values() if c.get("account_id") == account_id_ and c.get("status") == "queued"),
            key=lambda c: (c.get("created_at", ""), c.get("command_id", "")),
        )
        delivered_at = current_timestamp()
        delivered: list[StoredCommand] = []
        for command in pending:
            command_id = command.get("command_id", "")
            if is_runtime_command_expired(command, delivered_at):
                command["status"] = "failed"
                command["result"] = "expired"
                command["ticket"] = 0
                command["error_text"] = "command expired before delivery"
                command["failed_at"] = delivered_at
                event = command_result_decision_event(
                    command,
                    "expired",
                    0,
                    "command expired before delivery",
                    delivered_at,
                    self._poll_source_visible.get(command_id, False),
                )
                if event is not None:
                    self._decision_events.append(self._finalize_decision(event))
                continue
            command["status"] = "delivered"
            command["delivered_at"] = delivered_at
            self._record_command_decision(
                command,
                "command_delivered",
                "delivered",
                delivered_at,
                self._poll_source_visible.get(command_id, False),
            )
            delivered.append(command)
        return [to_ea_command(c, self._poll_source_visible.get(c.get("command_id", ""), False)) for c in delivered]

    # ------------------------------------------------------------------ 持仓状态
    async def save_position_state(self, account_id_: str, symbol: str, state: EaRecord) -> None:
        normalized = normalize_position_state(state)
        self._position_states[f"{account_id_}:{symbol}:{normalized['ticket']}"] = normalized

    async def load_position_states(self, account_id_: str, symbol: str) -> list[EaRecord]:
        # 只折叠 symbol 段;account_id 精确匹配(大小写不同的账户是不同账户)。
        # 同 ticket 变体并存时取首个(key 插入序),与 SQL MIN(rowid) 语义一致。
        prefix = f"{account_id_}:{symbol}:".upper()
        by_ticket: dict[int, EaRecord] = {}
        for k, v in self._position_states.items():
            if not k.upper().startswith(prefix) or not k.startswith(f"{account_id_}:"):
                continue
            state = position_state_from_row(v)
            by_ticket.setdefault(int(state["ticket"]), state)
        return sorted(by_ticket.values(), key=lambda s: int(s["ticket"]))

    async def delete_stale_position_states(self, account_id_: str, symbol: str, active_tickets: list[int]) -> None:
        active = set(active_tickets)
        symbol_upper = symbol.upper()
        for key in list(self._position_states.keys()):
            account, key_symbol, ticket = key.split(":")
            if account == account_id_ and key_symbol.upper() == symbol_upper and int(ticket) not in active:
                del self._position_states[key]

    # ------------------------------------------------------------------ 影子
    async def record_shadow_comparison(self, payload: EaRecord) -> None:
        self._shadow_comparisons.append(clone_record(payload))

    async def list_shadow_comparisons(self, filter_: EaRecord | None = None) -> list[EaRecord]:
        return clone_array(filter_shadow_comparisons(self._shadow_comparisons, filter_))

    async def summarize_shadow_comparisons(self, filter_: EaRecord | None = None) -> EaRecord:
        return summarize_shadow_comparisons(filter_shadow_comparisons(self._shadow_comparisons, filter_))

    async def save_shadow_snapshot(self, payload: EaRecord) -> None:
        key = f"{payload.get('account_id', '')}:{payload.get('symbol', '')}:{payload.get('source', '')}"
        self._shadow_snapshots[key] = clone_record(payload)

    async def get_latest_shadow_snapshot(self, account_id_: str, symbol: str, source: str) -> EaRecord | None:
        value = self._shadow_snapshots.get(f"{account_id_}:{symbol}:{source}")
        return None if value is None else clone_record(value)

    # ------------------------------------------------------------------ 决策时间线
    def _finalize_decision(self, event: EaRecord) -> EaRecord:
        normalized = normalize_decision_event(event)
        normalized["id"] = self._next_decision_event_id
        self._next_decision_event_id += 1
        return normalized

    def _record_command_decision(
        self, command: StoredCommand, stage: str, status: str, created_at: str, visible: bool
    ) -> None:
        event = command_decision_event(command, stage, status, created_at, visible)
        if event is not None:
            self._decision_events.append(self._finalize_decision(event))

    async def record_decision_event(self, payload: EaRecord) -> None:
        self._decision_events.append(self._finalize_decision(payload))

    async def list_decision_events(self, filter_: EaRecord) -> list[EaRecord]:
        return clone_array(filter_decision_events(self._decision_events, filter_))

    # ------------------------------------------------------------------ 候选信号
    async def save_pending_signal(self, payload: EaRecord) -> None:
        signal = normalize_pending_signal(payload)
        explicit_id = int(numeric_field(signal, "id"))
        key = f"{account_id(signal)}:{symbol_default(signal)}"
        if explicit_id > 0:
            if self._replace_pending_signal(signal, key):
                self._next_pending_signal_id = max(self._next_pending_signal_id, explicit_id + 1)
            return
        signal["id"] = self._next_pending_signal_id
        self._next_pending_signal_id += 1
        self._pending_signals.setdefault(key, []).append(clone_record(signal))
        event = candidate_signal_decision_event(signal)
        if event is not None:
            self._decision_events.append(self._finalize_decision(event))

    def _replace_pending_signal(self, signal: EaRecord, next_key: str) -> bool:
        signal_id = int(numeric_field(signal, "id"))
        for current_key, entries in list(self._pending_signals.items()):
            for index, entry in enumerate(entries):
                if int(numeric_field(entry, "id")) != signal_id:
                    continue
                if current_key == next_key:
                    entries[index] = clone_record(signal)
                else:
                    remaining = [*entries[:index], *entries[index + 1 :]]
                    if remaining:
                        self._pending_signals[current_key] = remaining
                    else:
                        del self._pending_signals[current_key]
                    self._pending_signals.setdefault(next_key, []).append(clone_record(signal))
                return True
        return False

    async def get_pending_signals(self, account_id_: str, symbol: str) -> list[EaRecord]:
        # 大小写不敏感只作用于 symbol;account_id 精确匹配(与 SQLite 版语义对齐)。
        prefix = f"{account_id_}:"
        symbol_upper = symbol.upper()
        entries = [
            v
            for k, vs in self._pending_signals.items()
            if k.startswith(prefix) and k[len(prefix):].upper() == symbol_upper
            for v in vs
        ]
        pending = [e for e in entries if string_field(e, "status") == "pending"]
        pending.sort(key=lambda e: string_field(e, "created_at"), reverse=True)
        return [clone_record(e) for e in pending]

    async def get_pending_signal_by_id(self, account_id_: str, symbol: str, id_: int) -> EaRecord | None:
        prefix = f"{account_id_}:"
        symbol_upper = symbol.upper()
        for entry in (
            v
            for k, vs in self._pending_signals.items()
            if k.startswith(prefix) and k[len(prefix):].upper() == symbol_upper
            for v in vs
        ):
            if int(numeric_field(entry, "id")) == id_:
                return clone_record(entry)
        return None

    async def update_pending_signal_arbitration(self, id_: int, result: str, reason: str) -> bool:
        for entries in self._pending_signals.values():
            for signal in entries:
                if int(numeric_field(signal, "id")) == id_:
                    update_pending_signal_payload(signal, result, reason)
                    return True
        return False

    async def expire_pending_signals(self, now_iso: str) -> int:
        expired = 0
        for entries in self._pending_signals.values():
            for signal in entries:
                if string_field(signal, "status") == "pending" and is_pending_signal_expired(signal, now_iso):
                    signal["status"] = "timeout"
                    signal["arbitration_result"] = "timeout"
                    signal["arbitration_reason"] = "expired"
                    expired += 1
        return expired

    # ------------------------------------------------------------------ AI 结果
    async def save_ai_result(self, account_id_: str, symbol: str, payload: EaRecord) -> None:
        self._ai_results[(account_id_, symbol)] = {"account_id": account_id_, "symbol": symbol, **clone_record(payload)}

    async def get_ai_results(self, account_id_: str) -> list[EaRecord]:
        return [clone_record(v) for k, v in self._ai_results.items() if k[0] == account_id_]

    # ------------------------------------------------------------------ Token
    async def save_api_token(self, payload: EaRecord) -> None:
        token = normalize_api_token(payload)
        self._api_tokens[token["token"]] = token

    async def list_api_tokens(self) -> list[StoredApiToken]:
        return [
            clone_record(t)
            for t in sorted(self._api_tokens.values(), key=lambda t: (t.get("created_at", ""), t.get("token", "")))
        ]

    async def delete_api_token(self, token: str) -> bool:
        return self._api_tokens.pop(token, None) is not None

    # ------------------------------------------------------------------ 账户/品种
    async def list_account_ids(self) -> list[str]:
        out: list[str] = []
        for _kind, account, _symbol, _timeframe in self._snapshots:
            self._append_unique(out, account)
        for event in self._events:
            self._append_unique(out, string_field(event, "account_id"))
        for account, _symbol in self._ai_results:
            self._append_unique(out, account)
        return out

    async def list_symbols(self, account_id_: str) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for (kind, account, symbol, _), _value in self._snapshots.items():
            if kind in ("tick", "bars", "positions") and account == account_id_ and len(symbol) > 0:
                key = symbol.upper()
                if key not in seen:
                    seen.add(key)
                    out.append(symbol)
        return out

    async def list_ai_symbols(self, account_id_: str) -> list[str]:
        registration_symbols = string_array_field(self._snapshot("registration", account_id_, ""), "ai_symbols")
        if registration_symbols:
            return registration_symbols
        heartbeat_symbols = string_array_field(self._snapshot("heartbeat", account_id_, ""), "ai_symbols")
        if heartbeat_symbols:
            return heartbeat_symbols
        return sorted(await self.list_symbols(account_id_))

    @staticmethod
    def _append_unique(out: list[str], value: str) -> None:
        if len(value) > 0 and value not in out:
            out.append(value)

    # ------------------------------------------------------------------ 已平仓/日权益
    async def save_closed_trade(self, payload: EaRecord) -> None:
        for index, trade in enumerate(self._closed_trades):
            if trade.get("account_id") == payload.get("account_id") and trade.get("ticket") == payload.get("ticket"):
                self._closed_trades[index] = {**payload}
                return
        self._closed_trades.append({**payload})

    async def list_closed_trades(self, account_id_: str, limit: int = 50) -> list[EaRecord]:
        matched = [
            clone_record(t)
            for t in self._closed_trades
            if t.get("account_id") == account_id_
        ]
        matched.sort(
            key=lambda t: (str(t.get("close_time", "")), int(t.get("ticket", 0) or 0)),
            reverse=True,
        )
        return matched[: max(1, int(limit))]

    async def get_closed_trade_stats(self, account_id_: str) -> list[EaRecord]:
        return build_closed_trade_stats(t for t in self._closed_trades if t.get("account_id") == account_id_)

    async def get_daily_start_equity(self, account_id_: str, utc_date: str) -> float | None:
        return self._daily_equities.get(f"{account_id_}|{utc_date}")

    async def save_daily_start_equity(self, account_id_: str, utc_date: str, equity: float) -> None:
        key = f"{account_id_}|{utc_date}"
        if key not in self._daily_equities:
            self._daily_equities[key] = equity

    # ------------------------------------------------------- market_bars(Spec §3.2)
    def _bars_key(self, account: str, symbol: str, timeframe: str) -> tuple[str, str, str]:
        return (account, symbol.strip().upper(), timeframe.strip().upper())

    async def upsert_market_bars(
        self, account_id_: str, symbol: str, timeframe: str, bars: list[EaRecord]
    ) -> int:
        import time as _time

        key = self._bars_key(account_id_, symbol, timeframe)
        series = self._market_bars.setdefault(key, {})
        # 层 1+2:时间戳归一 + 批内去重(后者覆盖前者)
        for sec, record in normalize_market_bars(bars or []).items():
            stored = dict(record)
            if "payload_json" not in stored:
                stored["payload_json"] = "{}"
            series[sec] = stored  # 层 3:UPSERT 覆盖
        self._prune_market_bars(key, int(_time.time()))
        return len(series)

    def _prune_market_bars(self, key: tuple[str, str, str], now_sec: int) -> None:
        series = self._market_bars.get(key)
        if not series:
            return
        floor_7d = now_sec - 7 * 86400
        ranked = sorted(series.keys(), reverse=True)
        keep_top1000 = set(ranked[:1000])
        keep_cap = set(ranked[:10080])
        for sec in ranked:
            if sec not in keep_cap:
                del series[sec]  # 超绝对上限的最旧记录
            elif sec < floor_7d and sec not in keep_top1000:
                del series[sec]  # 早于 7 天且不在最新 1000 根内

    async def get_market_bars(
        self, account_id_: str, symbol: str, timeframe: str, limit: int | None = None
    ) -> list[EaRecord]:
        key = self._bars_key(account_id_, symbol, timeframe)
        series = self._market_bars.get(key, {})
        ranked = sorted(series.keys(), reverse=True)
        if limit is not None:
            ranked = ranked[:limit]
        return [clone_record(series[sec]) for sec in ranked]

    # ------------------------------------------------------- strategy_plans(Spec §5.1)
    def _normalize_plan_for_store(self, plan: EaRecord) -> EaRecord:
        import json as _json

        stored = clone_record(plan)
        account = str(stored.get("account_id", "")).strip().upper()
        symbol = str(stored.get("symbol", "")).strip().upper()
        stored["account_id"] = account
        stored["symbol"] = symbol
        stored["timeframe"] = str(stored.get("timeframe", "H1")).strip().upper() or "H1"
        stored["status"] = str(stored.get("status", "active")).strip().lower()
        stored["bias"] = str(stored.get("bias", "hold")).strip().lower()
        bar_time = int(stored.get("bar_time", 0) or 0)
        if not stored.get("expires_at"):
            stored["expires_at"] = compute_plan_expires_at(stored["timeframe"], bar_time)
        else:
            try:
                stored["expires_at"] = int(stored["expires_at"])
            except (TypeError, ValueError):
                stored["expires_at"] = compute_plan_expires_at(stored["timeframe"], bar_time)

        for field in ("allowed_order_types", "active_tickets"):
            value = stored.get(field, [])
            if isinstance(value, str):
                try:
                    parsed = _json.loads(value)
                    stored[field] = parsed if isinstance(parsed, list) else []
                except (TypeError, ValueError):
                    stored[field] = []
            elif isinstance(value, list):
                stored[field] = list(value)
            else:
                stored[field] = []
        raw_payload = stored.get("plan_payload_json", {})
        if isinstance(raw_payload, str):
            try:
                parsed_payload = _json.loads(raw_payload)
                stored["plan_payload_json"] = parsed_payload if isinstance(parsed_payload, dict) else {}
            except (TypeError, ValueError):
                stored["plan_payload_json"] = {}
        elif not isinstance(raw_payload, dict):
            stored["plan_payload_json"] = {}

        if "max_orders" not in stored or stored["max_orders"] is None:
            stored["max_orders"] = 1
        stored.setdefault("orders_placed", 0)
        stored.setdefault("created_at", current_timestamp())
        stored["updated_at"] = current_timestamp()
        return stored

    async def save_strategy_plan(self, plan: EaRecord) -> None:
        stored = self._normalize_plan_for_store(plan)
        account = stored["account_id"]
        symbol = stored["symbol"]
        status = stored["status"]
        # 单活硬约束:同 (account, symbol) 只允许一份 active/refreshing
        if status in ("active", "refreshing"):
            for other_id, other in self._strategy_plans.items():
                if (
                    other_id != stored.get("plan_id")
                    and other.get("account_id") == account
                    and other.get("symbol") == symbol
                    and str(other.get("status")).lower() in ("active", "refreshing")
                ):
                    raise ValueError(
                        f"single-active constraint violated: plan {other_id} still "
                        f"{other.get('status')} for {account}/{symbol}"
                    )
        plan_id = stored["plan_id"]
        if plan_id not in self._strategy_plans:
            self._strategy_plans_seq.append(plan_id)
        self._strategy_plans[plan_id] = stored

    async def supersede_and_save_strategy_plan(
        self, plan: EaRecord, *, previous_status: str = "superseded"
    ) -> list[EaRecord]:
        stored = self._normalize_plan_for_store(plan)
        account = stored["account_id"]
        symbol = stored["symbol"]
        plan_id = stored["plan_id"]
        prev_status = (previous_status or "superseded").strip().lower()
        superseded: list[EaRecord] = []
        for other_id, other in self._strategy_plans.items():
            if (
                other_id != plan_id
                and other.get("account_id") == account
                and other.get("symbol") == symbol
                and str(other.get("status")).lower() in ("active", "refreshing")
            ):
                superseded.append(clone_record(other))
                other["status"] = prev_status
                other["updated_at"] = stored["updated_at"]
        if plan_id not in self._strategy_plans:
            self._strategy_plans_seq.append(plan_id)
        self._strategy_plans[plan_id] = stored
        return superseded

    async def get_active_plan(self, account_id_: str, symbol: str) -> EaRecord | None:
        import time as _time

        account = account_id_.strip().upper()
        sym = symbol.strip().upper()
        now_sec = int(_time.time())
        best: EaRecord | None = None
        for plan in self._strategy_plans.values():
            if plan.get("account_id") != account or plan.get("symbol") != sym:
                continue
            if str(plan.get("status")).lower() not in ("active", "refreshing"):
                continue
            try:
                expires = int(plan.get("expires_at", 0) or 0)
            except (TypeError, ValueError):
                expires = 0
            if expires <= now_sec:
                continue
            if best is None or int(plan.get("bar_time", 0) or 0) > int(best.get("bar_time", 0) or 0):
                best = plan
        return clone_record(best) if best is not None else None

    async def get_strategy_plan(self, plan_id: str) -> EaRecord | None:
        plan = self._strategy_plans.get(plan_id)
        return clone_record(plan) if plan is not None else None

    async def update_strategy_plan_status(self, plan_id: str, status: str) -> None:
        plan = self._strategy_plans.get(plan_id)
        if plan is None:
            return
        plan["status"] = status.strip().lower()
        plan["updated_at"] = current_timestamp()

    async def update_strategy_plan_execution(
        self,
        plan_id: str,
        *,
        active_tickets: list[int] | None = None,
        orders_placed: int | None = None,
        status: str | None = None,
    ) -> EaRecord | None:
        plan = self._strategy_plans.get(plan_id)
        if plan is None:
            return None
        if active_tickets is not None:
            plan["active_tickets"] = list(dict.fromkeys(int(t) for t in active_tickets if int(t) > 0))
        if orders_placed is not None:
            plan["orders_placed"] = max(0, int(orders_placed))
        if status is not None:
            plan["status"] = status.strip().lower()
        plan["updated_at"] = current_timestamp()
        return clone_record(plan)

    async def cas_increment_orders_placed(self, plan_id: str) -> bool:
        """DB CAS:orders_placed + 1 当且仅当仍 < max_orders。"""
        plan = self._strategy_plans.get(plan_id)
        if plan is None:
            return False
        current = int(plan.get("orders_placed", 0) or 0)
        maximum = int(plan.get("max_orders", 1) or 1)
        if current >= maximum:
            return False
        if str(plan.get("status")).lower() != "active":
            return False
        plan["orders_placed"] = current + 1
        return True

    # ------------------------------------------------------- 刷新屏障(Spec §4.2)
    async def set_plan_refreshing(self, account_id_: str, symbol: str, ttl_seconds: int = 600) -> None:
        import time as _time

        self._plan_refreshing[refreshing_key(account_id_, symbol)] = _time.monotonic() + ttl_seconds

    async def is_plan_refreshing(self, account_id_: str, symbol: str) -> bool:
        import time as _time

        expires = self._plan_refreshing.get(refreshing_key(account_id_, symbol))
        return expires is not None and expires > _time.monotonic()

    async def clear_plan_refreshing(self, account_id_: str, symbol: str) -> None:
        self._plan_refreshing.pop(refreshing_key(account_id_, symbol), None)

    # ------------------------------------------------------- strategy_memory_logs(Spec §5.2)
    async def save_strategy_memory_log(self, log: EaRecord) -> None:
        import time as _time

        entry = clone_record(log)
        entry.setdefault("id", self._next_memory_log_id)
        self._next_memory_log_id += 1
        entry.setdefault(
            "created_at",
            _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime(_time.time())),
        )
        self._strategy_memory_logs.append(entry)

    async def get_recent_memory_logs(
        self, account_id_: str, symbol: str, limit: int = 6
    ) -> list[EaRecord]:
        account = account_id_.strip().upper()
        sym = symbol.strip().upper()
        matched = [
            clone_record(entry)
            for entry in self._strategy_memory_logs
            if str(entry.get("account_id", "")).upper() == account
            and str(entry.get("symbol", "")).upper() == sym
        ]
        matched.sort(key=lambda e: str(e.get("created_at", "")), reverse=True)
        return matched[:limit]

    # ------------------------------------------------------- patrol_logs(Spec §7)
    async def save_patrol_log(self, log: EaRecord) -> None:
        import time as _time
        import uuid

        entry = clone_record(log)
        entry.setdefault("id", str(uuid.uuid4()))
        entry.setdefault(
            "created_at",
            _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime(_time.time())),
        )
        entry.setdefault("trigger_type", "patrol")
        entry.setdefault("tier", "patrol")
        entry.setdefault("alert_level", "silent")
        details = entry.get("details")
        entry["details_json"] = to_json(dict(details) if isinstance(details, dict) else {})
        entry["account_id"] = str(entry.get("account_id", "")).strip().upper()
        entry["symbol"] = str(entry.get("symbol", "")).strip().upper()
        self._patrol_logs.append(entry)

    async def list_patrol_logs(
        self, account_id: str = "", symbol: str = "", limit: int = 50
    ) -> list[EaRecord]:
        account = account_id.strip().upper()
        sym = symbol.strip().upper()
        matched = [
            clone_record(entry)
            for entry in self._patrol_logs
            if str(entry.get("account_id", "")).upper() == account
            and (not sym or str(entry.get("symbol", "")).upper() == sym)
        ]
        matched.sort(key=lambda e: str(e.get("created_at", "")), reverse=True)
        return matched[:limit]

    async def close(self) -> None:
        return None
