"""SQLAlchemy Core 异步 SQLite store(镜像 gold-bot packages/persistence/src/index.ts createSqliteEaStore)。

DDL 完全由 migrations/ 控制;本模块只做查询层。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from backend.persistence.helpers import (
    account_id,
    build_runtime_command,
    build_stored_command,
    candidate_signal_decision_event,
    clone_record,
    command_decision_event,
    command_result_decision_event,
    current_timestamp,
    filter_shadow_comparisons,
    from_json,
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
from backend.persistence.records import EaRecord, StoredCommand, is_runtime_mode
from backend.persistence.strategy_support import decode_ticket_list, parse_split_leg_tickets


class SqliteEaStore:
    def __init__(self, path: str) -> None:
        self._path = path
        self._engine = create_async_engine(f"sqlite+aiosqlite:///{path}")

    # ------------------------------------------------------------------ 基础
    def _connect(self) -> AsyncConnection:
        return self._engine.connect()

    @property
    def _row_order_column(self) -> str:
        return "rowid"

    @property
    def _snapshot_stamp_sql(self) -> str:
        """快照写入时间戳表达式。

        CURRENT_TIMESTAMP 精度只到秒:同一秒内写入的两个变体行时间戳相同,
        "取最新变体"就退化成按行序猜。改用毫秒/微秒精度的同格式表达式,
        保证 updated_at 的字典序与写入顺序一致。
        """
        return "strftime('%Y-%m-%d %H:%M:%f', 'now')"

    @property
    def _insert_token_account_ignore_sql(self) -> str:
        return "INSERT OR IGNORE INTO token_accounts (token, account_id) VALUES (:token, :account)"

    async def _row(self, conn: AsyncConnection, sql: str, **params: Any) -> dict[str, Any] | None:
        result = await conn.execute(text(sql), params)
        mapping = result.mappings().first()
        return dict(mapping) if mapping is not None else None

    async def _rows(self, conn: AsyncConnection, sql: str, **params: Any) -> list[dict[str, Any]]:
        result = await conn.execute(text(sql), params)
        return [dict(row) for row in result.mappings().all()]

    # ------------------------------------------------------------------ 快照
    async def _save_snapshot(
        self, conn: AsyncConnection, kind: str, account: str, symbol: str, payload: EaRecord, timeframe: str = ""
    ) -> None:
        await conn.execute(
            text(
                f"""
                INSERT INTO ea_snapshots (kind, account_id, symbol, timeframe, payload_json, updated_at)
                VALUES (:kind, :account, :symbol, :timeframe, :payload, {self._snapshot_stamp_sql})
                ON CONFLICT(kind, account_id, symbol, timeframe)
                DO UPDATE SET payload_json = excluded.payload_json, updated_at = {self._snapshot_stamp_sql}
                """
            ),
            {
                "kind": kind,
                "account": account,
                "symbol": symbol,
                "timeframe": timeframe,
                "payload": to_json(payload),
            },
        )

    async def _get_snapshot(
        self, conn: AsyncConnection, kind: str, account: str, symbol: str, timeframe: str = ""
    ) -> EaRecord | None:
        # 大小写不敏感匹配:/bars 入库 upper() 而 /tick /positions 保留 EA 原样,
        # 查询侧统一折叠,避免 GOLDM#(bars) 与 GOLDm#(tick/positions) 分裂。
        row = await self._row(
            conn,
            f"""
            SELECT payload_json FROM ea_snapshots
            WHERE kind = :kind AND account_id = :account
              AND upper(symbol) = upper(:symbol) AND timeframe = :timeframe
            ORDER BY {self._row_order_column} ASC
            LIMIT 1
            """,
            kind=kind,
            account=account,
            symbol=symbol,
            timeframe=timeframe,
        )
        return from_json(row["payload_json"]) if row is not None and isinstance(row.get("payload_json"), str) else None

    async def save_registration(self, payload: EaRecord) -> None:
        async with self._connect() as conn:
            await self._save_snapshot(conn, "registration", account_id(payload), "", payload)
            await conn.commit()

    async def get_registration(self, account_id_: str) -> EaRecord | None:
        async with self._connect() as conn:
            return await self._get_snapshot(conn, "registration", account_id_, "")

    async def save_heartbeat(self, payload: EaRecord) -> None:
        async with self._connect() as conn:
            await self._save_snapshot(conn, "heartbeat", account_id(payload), "", payload)
            await conn.commit()

    async def get_heartbeat(self, account_id_: str) -> EaRecord | None:
        async with self._connect() as conn:
            return await self._get_snapshot(conn, "heartbeat", account_id_, "")

    async def save_tick(self, payload: EaRecord) -> None:
        async with self._connect() as conn:
            await self._save_snapshot(conn, "tick", account_id(payload), symbol_default(payload), payload)
            await conn.commit()

    async def get_latest_tick(self, account_id_: str, symbol: str) -> EaRecord | None:
        # tick 的语义是"最新报价"：ea_snapshots 里同一品种可能同时存在大小写不同的
        # 变体行（GOLDM# 旧行 / GOLDm# 新行，/bars 会 upper()、/tick 保留 EA 原样）。
        # _get_snapshot 为了"变体并存取最早行"按 ctid 升序，用在 tick 上会拿到数天前
        # 的旧价（生产实测：战略层读到 12-02 的 3611.22，实际盘口已 3790.82）。
        # 这里单独按 updated_at 倒序取最新一条。
        async with self._connect() as conn:
            row = await self._row(
                conn,
                f"""
                SELECT payload_json FROM ea_snapshots
                WHERE kind = 'tick' AND account_id = :account
                  AND upper(symbol) = upper(:symbol)
                ORDER BY updated_at DESC, {self._row_order_column} DESC
                LIMIT 1
                """,
                account=account_id_,
                symbol=symbol,
            )
        return from_json(row["payload_json"]) if row is not None and isinstance(row.get("payload_json"), str) else None

    async def save_bars(self, payload: EaRecord) -> None:
        async with self._connect() as conn:
            await self._save_snapshot(
                conn, "bars", account_id(payload), symbol_default(payload), payload, string_field(payload, "timeframe")
            )
            await conn.commit()

    async def get_bars(self, account_id_: str, symbol: str, timeframe: str) -> list[EaRecord]:
        async with self._connect() as conn:
            record = await self._get_snapshot(conn, "bars", account_id_, symbol, timeframe)
            bars = record.get("bars") if record is not None else None
            return [clone_record(b) for b in bars] if isinstance(bars, list) else []

    async def claim_bar_close_event(
        self, account_id_: str, symbol: str, timeframe: str, bar_time: str
    ) -> bool:
        async with self._connect() as conn:
            result = await conn.execute(
                text(
                    """
                    INSERT INTO bar_close_events (account_id, symbol, timeframe, bar_time)
                    VALUES (:account, :symbol, :timeframe, :bar_time)
                    ON CONFLICT(account_id, symbol, timeframe, bar_time) DO NOTHING
                    """
                ),
                {
                    "account": account_id_,
                    "symbol": symbol,
                    "timeframe": timeframe,
                    "bar_time": bar_time,
                },
            )
            await conn.commit()
            return result.rowcount == 1

    async def save_positions(self, payload: EaRecord) -> None:
        async with self._connect() as conn:
            await self._save_snapshot(conn, "positions", account_id(payload), symbol_default(payload), payload)
            await conn.commit()

    async def get_positions(self, account_id_: str, symbol: str | None = None) -> list[EaRecord]:
        async with self._connect() as conn:
            if symbol is not None and len(symbol) > 0:
                # 持仓语义是"账户当前状态":变体并存(如 SILVERM# 旧行 / SILVERm# 新行)时
                # 必须取最新一份。历史实现按行序取最早行,让服务端在仓位早已平掉后仍读到
                # 12-02 的旧快照 → PM 持续对死 ticket 发 CLOSE,EA 一路回 order_not_found。
                # 快照是整份持仓列表,不存在"合并变体"的需求,取最新单行即可。
                row = await self._row(
                    conn,
                    f"""
                    SELECT payload_json FROM ea_snapshots
                    WHERE kind = 'positions' AND account_id = :account
                      AND upper(symbol) = upper(:symbol)
                    ORDER BY updated_at DESC, {self._row_order_column} DESC
                    LIMIT 1
                    """,
                    account=account_id_,
                    symbol=symbol,
                )
                payload_str = row.get("payload_json") if row is not None else None
                record = (
                    from_json(payload_str) if payload_str is not None and isinstance(payload_str, str) else None
                )
                positions = record.get("positions") if isinstance(record, dict) else None
                return [clone_record(p) for p in positions] if isinstance(positions, list) else []
            row_order = self._row_order_column
            rows = await self._rows(
                conn,
                f"SELECT payload_json FROM ea_snapshots "
                f"WHERE kind = 'positions' AND account_id = :account ORDER BY {row_order} ASC",
                account=account_id_,
            )
            out: list[EaRecord] = []
            for row in rows:
                payload = from_json(row["payload_json"])
                if isinstance(payload, dict) and isinstance(payload.get("positions"), list):
                    out.extend(clone_record(p) for p in payload["positions"])
            return out

    # ------------------------------------------------------------------ 持仓状态
    async def save_position_state(self, account_id_: str, symbol: str, state: EaRecord) -> None:
        normalized = normalize_position_state(state)
        async with self._connect() as conn:
            await conn.execute(
                text(
                    """
                    INSERT INTO position_states (
                      account_id, symbol, ticket, tp1_hit, tp2_hit, max_profit_atr, be_moved, be_trigger_atr,
                      best_sl, open_time, last_modify_time, add_on_count, last_add_on_time, last_add_on_price,
                      group_id, group_avg_entry, group_best_sl, trailing_closed
                    ) VALUES (
                      :account_id, :symbol, :ticket, :tp1_hit, :tp2_hit, :max_profit_atr, :be_moved, :be_trigger_atr,
                      :best_sl, :open_time, :last_modify_time, :add_on_count, :last_add_on_time, :last_add_on_price,
                      :group_id, :group_avg_entry, :group_best_sl, :trailing_closed
                    )
                    ON CONFLICT(account_id, symbol, ticket) DO UPDATE SET
                      tp1_hit = excluded.tp1_hit, tp2_hit = excluded.tp2_hit,
                      max_profit_atr = excluded.max_profit_atr, be_moved = excluded.be_moved,
                      be_trigger_atr = excluded.be_trigger_atr, best_sl = excluded.best_sl,
                      open_time = excluded.open_time, last_modify_time = excluded.last_modify_time,
                      add_on_count = excluded.add_on_count, last_add_on_time = excluded.last_add_on_time,
                      last_add_on_price = excluded.last_add_on_price, group_id = excluded.group_id,
                      group_avg_entry = excluded.group_avg_entry, group_best_sl = excluded.group_best_sl,
                      trailing_closed = excluded.trailing_closed
                    """
                ),
                {
                    "account_id": account_id_,
                    "symbol": symbol,
                    "ticket": int(normalized["ticket"]),
                    "tp1_hit": 1 if normalized["tp1_hit"] else 0,
                    "tp2_hit": 1 if normalized["tp2_hit"] else 0,
                    "max_profit_atr": normalized["max_profit_atr"],
                    "be_moved": 1 if normalized["be_moved"] else 0,
                    "be_trigger_atr": normalized["be_trigger_atr"],
                    "best_sl": normalized["best_sl"],
                    "open_time": normalized["open_time"],
                    "last_modify_time": normalized["last_modify_time"],
                    "add_on_count": normalized["add_on_count"],
                    "last_add_on_time": normalized["last_add_on_time"],
                    "last_add_on_price": normalized["last_add_on_price"],
                    "group_id": normalized["group_id"],
                    "group_avg_entry": normalized["group_avg_entry"],
                    "group_best_sl": normalized["group_best_sl"],
                    "trailing_closed": 1 if normalized["trailing_closed"] else 0,
                },
            )
            await conn.commit()

    async def load_position_states(self, account_id_: str, symbol: str) -> list[EaRecord]:
        async with self._connect() as conn:
            rows = await self._rows(
                conn,
                f"""
                SELECT p.ticket, p.tp1_hit, p.tp2_hit, p.max_profit_atr, p.be_moved, p.be_trigger_atr, p.best_sl,
                       p.open_time, p.last_modify_time, p.add_on_count, p.last_add_on_time, p.last_add_on_price,
                       p.group_id, p.group_avg_entry, p.group_best_sl, p.trailing_closed
                FROM position_states p
                WHERE p.account_id = :account AND upper(p.symbol) = upper(:symbol)
                  AND p.{self._row_order_column} = (
                      SELECT MIN(q.{self._row_order_column}) FROM position_states q
                      WHERE q.account_id = p.account_id AND upper(q.symbol) = upper(p.symbol)
                        AND q.ticket = p.ticket
                  )
                ORDER BY p.ticket ASC
                """,
                account=account_id_,
                symbol=symbol,
            )
            states = [position_state_from_row(row) for row in rows]
            states.sort(key=lambda s: int(s["ticket"]))
            return states

    async def delete_stale_position_states(self, account_id_: str, symbol: str, active_tickets: list[int]) -> None:
        async with self._connect() as conn:
            if not active_tickets:
                await conn.execute(
                    text(
                        "DELETE FROM position_states WHERE account_id = :account AND upper(symbol) = upper(:symbol)"
                    ),
                    {"account": account_id_, "symbol": symbol},
                )
            else:
                placeholders = ", ".join(f":t{i}" for i in range(len(active_tickets)))
                await conn.execute(
                    text(
                        f"DELETE FROM position_states WHERE account_id = :account "
                        f"AND upper(symbol) = upper(:symbol) "
                        f"AND ticket NOT IN ({placeholders})"
                    ),
                    {"account": account_id_, "symbol": symbol, **{f"t{i}": t for i, t in enumerate(active_tickets)}},
                )
            await conn.commit()

    # ------------------------------------------------------------------ 订单回报
    async def _insert_event(
        self, conn: AsyncConnection, kind: str, account: str, symbol: str, payload: EaRecord, delivered: int
    ) -> None:
        await conn.execute(
            text(
                "INSERT INTO ea_events (kind, account_id, symbol, payload_json, delivered) "
                "VALUES (:kind, :account, :symbol, :payload, :delivered)"
            ),
            {"kind": kind, "account": account, "symbol": symbol, "payload": to_json(payload), "delivered": delivered},
        )

    async def save_order_result(self, payload: EaRecord) -> None:
        async with self._connect() as conn:
            await self._insert_event(conn, "order_result", account_id(payload), "", payload, 1)
            await conn.commit()

    async def get_order_results(self, account_id_: str) -> list[EaRecord]:
        async with self._connect() as conn:
            rows = await self._rows(
                conn,
                "SELECT payload_json FROM ea_events "
                f"WHERE kind = 'order_result' AND account_id = :account ORDER BY {self._row_order_column} ASC",
                account=account_id_,
            )
            return [from_json(row["payload_json"]) for row in rows if isinstance(row.get("payload_json"), str)]

    # ------------------------------------------------------------------ 命令生命周期
    async def enqueue_command(self, account_id_: str, command: EaRecord) -> None:
        stored, visible = build_stored_command(account_id_, command, "queued")
        async with self._connect() as conn:
            await self._insert_runtime_command_row(conn, stored, visible)
            await self._run_command_decision(conn, stored, "command_enqueued", "pending", stored["created_at"], visible)
            await conn.commit()

    async def save_command_candidate(self, account_id_: str, candidate: EaRecord) -> StoredCommand:
        stored, visible = build_stored_command(account_id_, candidate, "draft")
        async with self._connect() as conn:
            await self._insert_runtime_command_row(conn, stored, visible)
            await conn.commit()
        return clone_record(stored)

    async def _insert_runtime_command_row(self, conn: AsyncConnection, stored: StoredCommand, visible: bool) -> None:
        await conn.execute(
            text(
                """
                INSERT INTO runtime_commands (
                  command_id, account_id, status, source, symbol, payload_json, result, ticket,
                  created_at, delivered_at, updated_at
                ) VALUES (:command_id, :account_id, :status, :source, :symbol, :payload, '', :ticket,
                  :created_at, '', CURRENT_TIMESTAMP)
                """
            ),
            {
                "command_id": stored["command_id"],
                "account_id": stored["account_id"],
                "status": stored["status"],
                "source": stored["source"],
                "symbol": symbol_default(stored),
                "payload": to_json(to_ea_command(stored, visible)),
                "ticket": stored.get("ticket")
                if isinstance(stored.get("ticket"), int) and not isinstance(stored.get("ticket"), bool)
                else None,
                "created_at": stored.get("created_at", current_timestamp()),
            },
        )

    async def _run_command_decision(
        self, conn: AsyncConnection, command: StoredCommand, stage: str, status: str, created_at: str, visible: bool
    ) -> None:
        event = command_decision_event(command, stage, status, created_at, visible)
        if event is not None:
            await self._insert_decision_event(conn, event)

    async def _select_runtime_command(
        self, conn: AsyncConnection, command_id: str
    ) -> tuple[StoredCommand, bool] | None:
        row = await self._row(
            conn,
            """
            SELECT command_id, account_id, status, source, payload_json, result, ticket,
                   created_at, delivered_at, acked_at, failed_at, error_text
            FROM runtime_commands WHERE command_id = :command_id
            """,
            command_id=command_id,
        )
        if row is None:
            return None
        return build_runtime_command(command_id, row)

    async def promote_command(self, command_id: str) -> None:
        async with self._connect() as conn:
            found = await self._select_runtime_command(conn, command_id)
            await conn.execute(
                text(
                    "UPDATE runtime_commands SET status = 'queued', "
                    "updated_at = CURRENT_TIMESTAMP WHERE command_id = :command_id"
                ),
                {"command_id": command_id},
            )
            if found is not None and found[0].get("status") != "queued":
                stored, visible = found
                await self._run_command_decision(
                    conn, stored, "command_enqueued", "pending", stored["created_at"], visible
                )
            await conn.commit()

    async def demote_command_to_shadow_only(self, command_id: str) -> None:
        async with self._connect() as conn:
            await conn.execute(
                text(
                    "UPDATE runtime_commands SET status = 'shadow_only', "
                    "updated_at = CURRENT_TIMESTAMP WHERE command_id = :command_id"
                ),
                {"command_id": command_id},
            )
            await conn.commit()

    async def get_command(self, command_id: str) -> StoredCommand | None:
        async with self._connect() as conn:
            found = await self._select_runtime_command(conn, command_id)
            return clone_record(found[0]) if found is not None else None

    async def list_commands(self, account_id_: str) -> list[StoredCommand]:
        async with self._connect() as conn:
            rows = await self._rows(
                conn,
                """
                SELECT command_id, account_id, status, source, payload_json, result, ticket,
                       created_at, delivered_at, acked_at, failed_at, error_text
                FROM runtime_commands WHERE account_id = :account
                ORDER BY created_at ASC, command_id ASC
                """,
                account=account_id_,
            )
            return [build_runtime_command(row["command_id"], row)[0] for row in rows]

    async def find_signal_command_by_ticket(self, account_id_: str, ticket: int) -> StoredCommand | None:
        if isinstance(ticket, bool):
            return None
        tid = int(ticket or 0)
        acc = account_id_.strip()
        if tid <= 0 or not acc:
            return None
        acc_variants = list(dict.fromkeys([acc, acc.upper(), acc.lower()]))
        if len(acc_variants) == 1:
            account_clause = "account_id = :acc_0"
        else:
            placeholders = ", ".join(f":acc_{idx}" for idx in range(len(acc_variants)))
            account_clause = f"account_id IN ({placeholders})"
        params: dict[str, Any] = {
            **{f"acc_{idx}": val for idx, val in enumerate(acc_variants)},
            "ticket": tid,
            "ticket_like": f"%{tid}%",
        }
        sql = f"""
            SELECT command_id, account_id, status, source, payload_json, result, ticket,
                   created_at, delivered_at, acked_at, failed_at, error_text
            FROM runtime_commands
            WHERE {account_clause}
              AND (ticket = :ticket OR error_text LIKE :ticket_like)
            ORDER BY created_at DESC, command_id DESC
        """
        async with self._connect() as conn:
            rows = await self._rows(conn, sql, **params)
        for row in rows:
            cmd = build_runtime_command(row["command_id"], row)[0]
            if str(cmd.get("action") or "").strip().upper() != "SIGNAL":
                continue
            if not str(cmd.get("plan_id") or "").strip():
                continue
            raw_tid = cmd.get("ticket")
            main_tid = (
                int(raw_tid)
                if isinstance(raw_tid, (int, float)) and not isinstance(raw_tid, bool)
                else None
            )
            if tid in parse_split_leg_tickets(main_tid, str(cmd.get("error_text") or ""))[2]:
                return clone_record(cmd)
        return None

    async def has_active_ai_approve_pending(self, account_id_: str, symbol: str, side: str, now_iso: str) -> bool:
        async with self._connect() as conn:
            rows = await self._rows(
                conn,
                """
                SELECT command_id, account_id, status, source, payload_json, result, ticket,
                       created_at, delivered_at, acked_at, failed_at, error_text
                FROM runtime_commands WHERE account_id = :account AND status = 'queued'
                ORDER BY created_at ASC, command_id ASC
                """,
                account=account_id_,
            )
            commands = [build_runtime_command(row["command_id"], row)[0] for row in rows]
            return any(is_active_ai_approve_pending(c, account_id_, symbol, side, now_iso) for c in commands)

    async def get_runtime_mode(self, account_id_: str) -> str:
        async with self._connect() as conn:
            row = await self._row(
                conn, "SELECT mode FROM runtime_state WHERE account_id = :account", account=account_id_
            )
            mode = row.get("mode") if row is not None else None
            return mode if isinstance(mode, str) and is_runtime_mode(mode) else "oracle"

    async def set_runtime_mode(self, account_id_: str, mode: str) -> None:
        async with self._connect() as conn:
            await conn.execute(
                text(
                    """
                    INSERT INTO runtime_state (account_id, mode, cutover_enabled, updated_at)
                    VALUES (:account, :mode, :cutover, CURRENT_TIMESTAMP)
                    ON CONFLICT(account_id) DO UPDATE SET
                      mode = excluded.mode, cutover_enabled = excluded.cutover_enabled, updated_at = CURRENT_TIMESTAMP
                    """
                ),
                {"account": account_id_, "mode": mode, "cutover": 1 if mode == "cutover" else 0},
            )
            await conn.commit()

    async def reconcile_command_result(
        self,
        account_id_: str,
        command_id: str,
        result: str,
        ticket: int | None = None,
        error_text: str = "",
        created_at: str | None = None,
    ) -> bool:
        created_at = created_at or current_timestamp()
        normalized_ticket = ticket if ticket is not None else 0
        is_ack = result == "OK"
        status = "acked" if is_ack else "failed"
        timestamp_field = "acked_at" if is_ack else "failed_at"
        async with self._connect() as conn:
            write = await conn.execute(
                text(
                    f"""
                    UPDATE runtime_commands
                    SET status = :status, result = :result, ticket = :ticket, error_text = :error_text,
                        {timestamp_field} = :created_at, updated_at = CURRENT_TIMESTAMP
                    WHERE command_id = :command_id AND account_id = :account AND status = 'delivered'
                    """
                ),
                {
                    "status": status,
                    "result": result,
                    "ticket": normalized_ticket,
                    "error_text": error_text,
                    "created_at": created_at,
                    "command_id": command_id,
                    "account": account_id_,
                },
            )
            if write.rowcount == 0:
                return False
            await self._insert_event(
                conn,
                "order_result",
                account_id_,
                "",
                {
                    "account_id": account_id_,
                    "command_id": command_id,
                    "result": result,
                    "ticket": normalized_ticket,
                    "error_text": error_text,
                    "created_at": created_at,
                },
                1,
            )
            found = await self._select_runtime_command(conn, command_id)
            if found is not None:
                stored, visible = found
                event = command_result_decision_event(
                    stored, result, normalized_ticket, error_text, created_at, visible
                )
                if event is not None:
                    await self._insert_decision_event(conn, event)
            await conn.commit()
            return True

    async def poll_commands(self, account_id_: str) -> list[EaRecord]:
        async with self._connect() as conn:
            rows = await self._rows(
                conn,
                """
                SELECT command_id, account_id, status, source, payload_json, result, ticket,
                       created_at, delivered_at, acked_at, failed_at, error_text
                FROM runtime_commands WHERE account_id = :account AND status = 'queued'
                ORDER BY created_at ASC, command_id ASC
                """,
                account=account_id_,
            )
            delivered: list[EaRecord] = []
            delivered_at = current_timestamp()
            for row in rows:
                command, visible = build_runtime_command(row["command_id"], row)
                if is_runtime_command_expired(command, delivered_at):
                    await conn.execute(
                        text(
                            """
                            UPDATE runtime_commands
                            SET status = 'failed', result = 'expired', ticket = 0,
                                error_text = 'command expired before delivery', failed_at = :delivered_at,
                                updated_at = CURRENT_TIMESTAMP
                            WHERE command_id = :command_id AND account_id = :account AND status = 'queued'
                            """
                        ),
                        {"delivered_at": delivered_at, "command_id": row["command_id"], "account": account_id_},
                    )
                    expired: StoredCommand = {
                        **command,
                        "status": "failed",
                        "result": "expired",
                        "ticket": 0,
                        "error_text": "command expired before delivery",
                        "failed_at": delivered_at,
                    }
                    event = command_result_decision_event(
                        expired, "expired", 0, "command expired before delivery", delivered_at, visible
                    )
                    if event is not None:
                        await self._insert_decision_event(conn, event)
                    continue
                await conn.execute(
                    text(
                        """
                        UPDATE runtime_commands
                        SET status = 'delivered', delivered_at = :delivered_at, updated_at = CURRENT_TIMESTAMP
                        WHERE command_id = :command_id
                        """
                    ),
                    {"delivered_at": delivered_at, "command_id": row["command_id"]},
                )
                delivered_command: StoredCommand = {**command, "status": "delivered", "delivered_at": delivered_at}
                await self._run_command_decision(
                    conn, delivered_command, "command_delivered", "delivered", delivered_at, visible
                )
                delivered.append(to_ea_command(delivered_command, visible))
            await conn.commit()
            return delivered

    # ------------------------------------------------------------------ 影子校验
    async def record_shadow_comparison(self, payload: EaRecord) -> None:
        async with self._connect() as conn:
            await conn.execute(
                text(
                    """
                    INSERT INTO shadow_comparisons (
                      account_id, symbol, protocol_ok, signal_drift, command_drift, oracle_compared,
                      source, created_at
                    ) VALUES (
                      :account_id, :symbol, :protocol_ok, :signal_drift, :command_drift, :oracle_compared,
                      :source, :created_at
                    )
                    """
                ),
                {
                    "account_id": payload.get("account_id", ""),
                    "symbol": payload.get("symbol", ""),
                    "protocol_ok": 1 if payload.get("protocol_ok", True) else 0,
                    "signal_drift": 1 if payload.get("signal_drift", False) else 0,
                    "command_drift": 1 if payload.get("command_drift", False) else 0,
                    "oracle_compared": 1 if payload.get("oracle_compared", False) else 0,
                    "source": payload.get("source", "ea_analysis"),
                    "created_at": payload.get("created_at", current_timestamp()),
                },
            )
            await conn.commit()

    async def list_shadow_comparisons(self, filter_: EaRecord | None = None) -> list[EaRecord]:
        async with self._connect() as conn:
            rows = await self._rows(
                conn,
                "SELECT * FROM shadow_comparisons ORDER BY created_at ASC",
            )
            comparisons: list[EaRecord] = []
            for row in rows:
                source = row.get("source")
                comparisons.append(
                    {
                        "account_id": row["account_id"],
                        "symbol": row["symbol"],
                        "protocol_ok": int(row["protocol_ok"]) == 1,
                        "signal_drift": int(row["signal_drift"]) == 1,
                        "command_drift": int(row["command_drift"]) == 1,
                        "oracle_compared": int(row["oracle_compared"]) == 1,
                        "source": source if source in ("position_review", "ai_result") else "ea_analysis",
                        "created_at": row["created_at"],
                    }
                )
            return filter_shadow_comparisons(comparisons, filter_)

    async def summarize_shadow_comparisons(self, filter_: EaRecord | None = None) -> EaRecord:
        return summarize_shadow_comparisons(await self.list_shadow_comparisons(filter_))

    async def save_shadow_snapshot(self, payload: EaRecord) -> None:
        async with self._connect() as conn:
            await conn.execute(
                text(
                    """
                    INSERT INTO shadow_snapshots (account_id, symbol, source, payload_json, updated_at)
                    VALUES (:account_id, :symbol, :source, :payload, CURRENT_TIMESTAMP)
                    ON CONFLICT(account_id, symbol, source)
                    DO UPDATE SET payload_json = excluded.payload_json, updated_at = CURRENT_TIMESTAMP
                    """
                ),
                {
                    "account_id": payload.get("account_id", ""),
                    "symbol": payload.get("symbol", ""),
                    "source": payload.get("source", ""),
                    "payload": to_json(payload),
                },
            )
            await conn.commit()

    async def get_latest_shadow_snapshot(self, account_id_: str, symbol: str, source: str) -> EaRecord | None:
        async with self._connect() as conn:
            row = await self._row(
                conn,
                "SELECT payload_json FROM shadow_snapshots "
                "WHERE account_id = :account AND symbol = :symbol AND source = :source",
                account=account_id_,
                symbol=symbol,
                source=source,
            )
            value = row.get("payload_json") if row is not None else None
            result = from_json(value) if isinstance(value, str) else None
            return result if isinstance(result, dict) else None

    # ------------------------------------------------------------------ 决策时间线
    async def _insert_decision_event(self, conn: AsyncConnection, event: EaRecord) -> None:
        normalized = normalize_decision_event(event)
        await conn.execute(
            text(
                """
                INSERT INTO decision_events (
                  decision_id, account_id, symbol, stage, status, reason_codes_json, summary_json,
                  related_command_id, created_at
                ) VALUES (
                  :decision_id, :account_id, :symbol, :stage, :status, :reason_codes, :summary,
                  :related_command_id, :created_at
                )
                """
            ),
            {
                "decision_id": normalized["decision_id"],
                "account_id": normalized["account_id"],
                "symbol": normalized["symbol"],
                "stage": normalized["stage"],
                "status": normalized["status"],
                "reason_codes": to_json(normalized["reason_codes"]),
                "summary": to_json(normalized["summary"]),
                "related_command_id": normalized["related_command_id"],
                "created_at": normalized["created_at"],
            },
        )

    async def record_decision_event(self, payload: EaRecord) -> None:
        async with self._connect() as conn:
            await self._insert_decision_event(conn, payload)
            await conn.commit()

    async def list_decision_events(self, filter_: EaRecord) -> list[EaRecord]:
        clauses = ["account_id = :account"]
        params: dict[str, Any] = {"account": string_field(filter_, "account_id")}
        if len(string_field(filter_, "symbol")) > 0:
            clauses.append("upper(symbol) = upper(:symbol)")
            params["symbol"] = string_field(filter_, "symbol")
        if len(string_field(filter_, "status")) > 0:
            clauses.append("status = :status")
            params["status"] = string_field(filter_, "status")
        limit = filter_.get("limit")
        params["limit"] = 50 if not isinstance(limit, int) or limit <= 0 or limit > 200 else limit
        async with self._connect() as conn:
            rows = await self._rows(
                conn,
                f"""
                SELECT id, decision_id, account_id, symbol, stage, status,
                       reason_codes_json, summary_json, related_command_id, created_at
                FROM decision_events
                WHERE {" AND ".join(clauses)}
                ORDER BY created_at DESC, id DESC
                LIMIT :limit
                """,
                **params,
            )
        events: list[EaRecord] = []
        for row in rows:
            reason_codes = from_json(row["reason_codes_json"])
            summary = from_json(row["summary_json"])
            events.append(
                {
                    "id": int(row["id"]),
                    "decision_id": row["decision_id"],
                    "account_id": row["account_id"],
                    "symbol": row["symbol"],
                    "stage": row["stage"],
                    "status": row["status"],
                    "reason_codes": [c for c in reason_codes if isinstance(c, str)]
                    if isinstance(reason_codes, list)
                    else [],
                    "summary": summary if isinstance(summary, dict) else {},
                    "related_command_id": row["related_command_id"],
                    "created_at": row["created_at"],
                }
            )
        return events

    # ------------------------------------------------------------------ 候选信号
    async def save_pending_signal(self, payload: EaRecord) -> None:
        signal = normalize_pending_signal(payload)
        explicit_id = int(numeric_field(signal, "id"))
        async with self._connect() as conn:
            if explicit_id > 0:
                # 显式 id 仅替换已存在信号;不插入、不记录决策事件(镜像 TS)
                await self._replace_pending_signal_in_sqlite(conn, signal)
                await conn.commit()
                return
            signal["id"] = await self._next_pending_signal_id_in_sqlite(conn)
            await self._insert_event(conn, "pending_signal", account_id(signal), symbol_default(signal), signal, 1)
            event = candidate_signal_decision_event(signal)
            if event is not None:
                await self._insert_decision_event(conn, event)
            await conn.commit()

    async def _next_pending_signal_id_in_sqlite(self, conn: AsyncConnection) -> int:
        rows = await self._rows(
            conn,
            f"SELECT payload_json FROM ea_events WHERE kind = 'pending_signal' ORDER BY {self._row_order_column} ASC",
        )
        max_id = 0
        for row in rows:
            payload = from_json(row["payload_json"])
            if isinstance(payload, dict):
                max_id = max(max_id, int(numeric_field(payload, "id")))
        return max_id + 1

    async def _replace_pending_signal_in_sqlite(self, conn: AsyncConnection, signal: EaRecord) -> bool:
        signal_id = int(numeric_field(signal, "id"))
        rows = await self._rows(
            conn,
            f"SELECT {self._row_order_column} AS row_id, payload_json FROM ea_events "
            f"WHERE kind = 'pending_signal' ORDER BY {self._row_order_column} ASC",
        )
        for row in rows:
            payload = from_json(row["payload_json"])
            if isinstance(payload, dict) and int(numeric_field(payload, "id")) == signal_id:
                await conn.execute(
                    text(
                        "UPDATE ea_events SET account_id = :account, symbol = :symbol, "
                        f"payload_json = :payload WHERE {self._row_order_column} = :row_id"
                    ),
                    {
                        "account": account_id(signal),
                        "symbol": symbol_default(signal),
                        "payload": to_json(signal),
                        "row_id": row["row_id"],
                    },
                )
                return True
        return False

    async def get_pending_signals(self, account_id_: str, symbol: str) -> list[EaRecord]:
        async with self._connect() as conn:
            rows = await self._rows(
                conn,
                f"""
                SELECT payload_json FROM ea_events
                WHERE kind = 'pending_signal' AND account_id = :account AND upper(symbol) = upper(:symbol)
                ORDER BY {self._row_order_column} ASC
                """,
                account=account_id_,
                symbol=symbol,
            )
            payloads: list[EaRecord] = []
            for row in rows:
                payload = from_json(row["payload_json"])
                if isinstance(payload, dict):
                    payloads.append(payload)
            pending = [p for p in payloads if string_field(p, "status") == "pending"]
            pending.sort(key=lambda p: string_field(p, "created_at"), reverse=True)
            return [clone_record(p) for p in pending]

    async def get_pending_signal_by_id(self, account_id_: str, symbol: str, id_: int) -> EaRecord | None:
        for signal in await self.get_pending_signals(account_id_, symbol):
            if int(numeric_field(signal, "id")) == id_:
                return clone_record(signal)
        return None

    async def update_pending_signal_arbitration(self, id_: int, result: str, reason: str) -> bool:
        async with self._connect() as conn:
            rows = await self._rows(
                conn,
                f"SELECT {self._row_order_column} AS row_id, payload_json FROM ea_events "
                f"WHERE kind = 'pending_signal' ORDER BY {self._row_order_column} ASC",
            )
            for row in rows:
                payload = from_json(row["payload_json"])
                if isinstance(payload, dict) and int(numeric_field(payload, "id")) == id_:
                    update_pending_signal_payload(payload, result, reason)
                    await conn.execute(
                        text(f"UPDATE ea_events SET payload_json = :payload WHERE {self._row_order_column} = :row_id"),
                        {"payload": to_json(payload), "row_id": row["row_id"]},
                    )
                    await conn.commit()
                    return True
        return False

    async def expire_pending_signals(self, now_iso: str) -> int:
        expired = 0
        async with self._connect() as conn:
            rows = await self._rows(
                conn,
                f"SELECT {self._row_order_column} AS row_id, payload_json FROM ea_events "
                f"WHERE kind = 'pending_signal' ORDER BY {self._row_order_column} ASC",
            )
            for row in rows:
                payload = from_json(row["payload_json"])
                if (
                    isinstance(payload, dict)
                    and string_field(payload, "status") == "pending"
                    and is_pending_signal_expired(payload, now_iso)
                ):
                    payload["status"] = "timeout"
                    payload["arbitration_result"] = "timeout"
                    payload["arbitration_reason"] = "expired"
                    await conn.execute(
                        text(f"UPDATE ea_events SET payload_json = :payload WHERE {self._row_order_column} = :row_id"),
                        {"payload": to_json(payload), "row_id": row["row_id"]},
                    )
                    expired += 1
            await conn.commit()
        return expired

    # ------------------------------------------------------------------ AI 结果
    async def save_ai_result(self, account_id_: str, symbol: str, payload: EaRecord) -> None:
        async with self._connect() as conn:
            await self._save_snapshot(
                conn, "ai_result", account_id_, symbol, {"account_id": account_id_, "symbol": symbol, **payload}
            )
            await conn.commit()

    async def get_ai_results(self, account_id_: str) -> list[EaRecord]:
        async with self._connect() as conn:
            rows = await self._rows(
                conn,
                "SELECT payload_json FROM ea_snapshots "
                f"WHERE kind = 'ai_result' AND account_id = :account ORDER BY {self._row_order_column} ASC",
                account=account_id_,
            )
            results: list[EaRecord] = []
            for row in rows:
                payload = from_json(row["payload_json"])
                if isinstance(payload, dict):
                    results.append(clone_record(payload))
            return results

    # ------------------------------------------------------------------ Token
    async def save_api_token(self, payload: EaRecord) -> None:
        token = normalize_api_token(payload)
        async with self._connect() as conn:
            await conn.execute(
                text(
                    """
                    INSERT INTO tokens (token, name, is_admin, created_at)
                    VALUES (:token, :name, :is_admin, :created_at)
                    ON CONFLICT(token) DO UPDATE SET name = excluded.name, is_admin = excluded.is_admin
                    """
                ),
                {
                    "token": token["token"],
                    "name": token["name"],
                    "is_admin": 1 if token["is_admin"] else 0,
                    "created_at": token["created_at"],
                },
            )
            await conn.execute(text("DELETE FROM token_accounts WHERE token = :token"), {"token": token["token"]})
            for account in token["accounts"]:
                await conn.execute(
                    text(self._insert_token_account_ignore_sql),
                    {"token": token["token"], "account": account},
                )
            await conn.commit()

    async def list_api_tokens(self) -> list[EaRecord]:
        async with self._connect() as conn:
            rows = await self._rows(
                conn, "SELECT token, name, is_admin, created_at FROM tokens ORDER BY created_at ASC, token ASC"
            )
            tokens: list[EaRecord] = []
            for row in rows:
                accounts = await self._rows(
                    conn,
                    "SELECT account_id FROM token_accounts WHERE token = :token ORDER BY account_id ASC",
                    token=row["token"],
                )
                tokens.append(
                    {
                        "token": row["token"],
                        "name": row["name"],
                        "accounts": [a["account_id"] for a in accounts],
                        "is_admin": int(row["is_admin"]) == 1,
                        "created_at": row["created_at"],
                    }
                )
            return tokens

    async def delete_api_token(self, token: str) -> bool:
        async with self._connect() as conn:
            await conn.execute(text("DELETE FROM token_accounts WHERE token = :token"), {"token": token})
            result = await conn.execute(text("DELETE FROM tokens WHERE token = :token"), {"token": token})
            await conn.commit()
            return result.rowcount > 0

    # ------------------------------------------------------------------ 账户/品种
    async def list_account_ids(self) -> list[str]:
        async with self._connect() as conn:
            rows = await self._rows(
                conn,
                "SELECT account_id FROM ea_snapshots GROUP BY account_id ORDER BY account_id ASC",
            )
            events = await self._rows(
                conn,
                "SELECT account_id FROM ea_events GROUP BY account_id ORDER BY account_id ASC",
            )
        out: list[str] = []
        for row in [*rows, *events]:
            value = row["account_id"]
            if isinstance(value, str) and len(value) > 0 and value not in out:
                out.append(value)
        return out

    async def list_symbols(self, account_id_: str) -> list[str]:
        async with self._connect() as conn:
            # 大小写折叠去重;代表符号取首行(窗口函数 PG/SQLite 3.25+ 均支持)。
            # 注意不能用 GROUP BY upper(symbol) 直接 SELECT symbol —— Postgres 会报
            # "column must appear in GROUP BY",SQLite 宽松导致测试漏掉。
            rows = await self._rows(
                conn,
                f"""
                SELECT symbol FROM (
                    SELECT {self._row_order_column} AS rid, symbol,
                           ROW_NUMBER() OVER (
                               PARTITION BY upper(symbol)
                               ORDER BY {self._row_order_column} ASC
                           ) AS rn
                    FROM ea_snapshots
                    WHERE account_id = :account AND symbol <> '' AND kind IN ('tick', 'bars', 'positions')
                ) ranked
                WHERE rn = 1
                ORDER BY rid ASC
                """,
                account=account_id_,
            )
        out: list[str] = []
        seen: set[str] = set()
        for row in rows:
            value = row["symbol"]
            if isinstance(value, str) and len(value) > 0:
                key = value.upper()
                if key not in seen:
                    seen.add(key)
                    out.append(value)
        return out

    async def list_ai_symbols(self, account_id_: str) -> list[str]:
        registration_symbols = string_array_field(await self.get_registration(account_id_), "ai_symbols")
        if registration_symbols:
            return registration_symbols
        heartbeat_symbols = string_array_field(await self.get_heartbeat(account_id_), "ai_symbols")
        return heartbeat_symbols if heartbeat_symbols else sorted(await self.list_symbols(account_id_))

    # ------------------------------------------------------------------ 已平仓/日权益
    async def save_closed_trade(self, payload: EaRecord) -> None:
        position_id = int(payload.get("position_id", 0) or 0)
        raw_plan_id = payload.get("plan_id")
        plan_id = str(raw_plan_id).strip() if isinstance(raw_plan_id, str) and raw_plan_id.strip() else None
        comment = str(payload.get("comment", "") or "")
        async with self._connect() as conn:
            await conn.execute(
                text(
                    """
                    INSERT INTO closed_trades
                      (account_id, ticket, position_id, plan_id, comment, magic, symbol, strategy, side,
                       open_price, close_price, lots, profit, open_time, close_time, duration_min)
                    VALUES (:account_id, :ticket, :position_id, :plan_id, :comment, :magic, :symbol,
                            :strategy, :side, :open_price, :close_price, :lots, :profit, :open_time,
                            :close_time, :duration_min)
                    ON CONFLICT(account_id, ticket) DO UPDATE SET
                      profit = excluded.profit,
                      close_price = excluded.close_price,
                      close_time = excluded.close_time,
                      duration_min = excluded.duration_min,
                      position_id = CASE
                        WHEN excluded.position_id > 0 THEN excluded.position_id
                        ELSE closed_trades.position_id
                      END,
                      plan_id = COALESCE(excluded.plan_id, closed_trades.plan_id),
                      comment = CASE
                        WHEN excluded.comment != '' THEN excluded.comment
                        ELSE closed_trades.comment
                      END
                    """
                ),
                {
                    "account_id": payload.get("account_id", ""),
                    "ticket": payload.get("ticket", 0),
                    "position_id": position_id,
                    "plan_id": plan_id,
                    "comment": comment,
                    "magic": payload.get("magic", 0),
                    "symbol": payload.get("symbol", ""),
                    "strategy": payload.get("strategy", ""),
                    "side": payload.get("side", ""),
                    "open_price": payload.get("open_price", 0),
                    "close_price": payload.get("close_price", 0),
                    "lots": payload.get("lots", 0),
                    "profit": payload.get("profit", 0),
                    "open_time": payload.get("open_time", ""),
                    "close_time": payload.get("close_time", ""),
                    "duration_min": payload.get("duration_min", 0),
                },
            )
            await conn.commit()

    async def list_closed_trades(self, account_id_: str, limit: int = 50) -> list[EaRecord]:
        async with self._connect() as conn:
            result = await conn.execute(
                text(
                    """
                    SELECT account_id, ticket, magic, symbol, strategy, side,
                           open_price, close_price, lots, profit, open_time, close_time, duration_min,
                           position_id, plan_id, comment
                    FROM closed_trades
                    WHERE account_id = :account
                    ORDER BY close_time DESC, ticket DESC
                    LIMIT :lim
                    """
                ),
                {"account": account_id_, "lim": max(1, int(limit))},
            )
            rows = result.fetchall()
        keys = (
            "account_id",
            "ticket",
            "magic",
            "symbol",
            "strategy",
            "side",
            "open_price",
            "close_price",
            "lots",
            "profit",
            "open_time",
            "close_time",
            "duration_min",
            "position_id",
            "plan_id",
            "comment",
        )
        return [dict(zip(keys, row, strict=False)) for row in rows]

    async def get_closed_trade_stats(self, account_id_: str) -> list[EaRecord]:
        async with self._connect() as conn:
            rows = await self._rows(
                conn,
                """
                SELECT strategy, COUNT(*) AS total,
                  SUM(CASE WHEN profit > 0 THEN 1 ELSE 0 END) AS wins,
                  SUM(CASE WHEN profit <= 0 THEN 1 ELSE 0 END) AS losses,
                  SUM(profit) AS total_profit,
                  AVG(profit) AS avg_profit,
                  AVG(CASE WHEN profit > 0 THEN profit END) AS avg_win,
                  AVG(CASE WHEN profit <= 0 THEN profit END) AS avg_loss,
                  AVG(duration_min) AS avg_duration_min
                FROM closed_trades WHERE account_id = :account
                GROUP BY strategy ORDER BY total DESC
                """,
                account=account_id_,
            )
        stats: list[EaRecord] = []
        for row in rows:
            wins = float(row["wins"] or 0)
            total = float(row["total"] or 0)
            win_rate = wins / total if total > 0 else 0.0
            avg_win = float(row["avg_win"] or 0)
            avg_loss = float(row["avg_loss"] or 0)
            stats.append(
                {
                    "strategy": str(row["strategy"]),
                    "total": int(total),
                    "wins": int(wins),
                    "losses": int(float(row["losses"] or 0)),
                    "win_rate": win_rate,
                    "total_profit": float(row["total_profit"] or 0),
                    "avg_profit": float(row["avg_profit"] or 0),
                    "avg_win": avg_win,
                    "avg_loss": avg_loss,
                    "expectancy": win_rate * avg_win + (1 - win_rate) * avg_loss,
                    "avg_duration_min": float(row["avg_duration_min"] or 0),
                }
            )
        # 与 TS 一致:empty → []
        return stats

    async def get_daily_start_equity(self, account_id_: str, utc_date: str) -> float | None:
        async with self._connect() as conn:
            row = await self._row(
                conn,
                "SELECT start_equity FROM daily_equity WHERE account_id = :account AND utc_date = :utc_date",
                account=account_id_,
                utc_date=utc_date,
            )
        value = row.get("start_equity") if row is not None else None
        return float(value) if isinstance(value, (int, float)) else None

    async def save_daily_start_equity(self, account_id_: str, utc_date: str, equity: float) -> None:
        async with self._connect() as conn:
            await conn.execute(
                text(
                    """
                    INSERT INTO daily_equity (account_id, utc_date, start_equity)
                    VALUES (:account, :utc_date, :equity)
                    ON CONFLICT(account_id, utc_date) DO NOTHING
                    """
                ),
                {"account": account_id_, "utc_date": utc_date, "equity": equity},
            )
            await conn.commit()

    # ------------------------------------------------------- market_bars(Spec §3.2)
    async def upsert_market_bars(
        self, account_id_: str, symbol: str, timeframe: str, bars: list[EaRecord]
    ) -> int:
        import time as _time

        from backend.persistence.strategy_support import normalize_market_bars

        sym = symbol.strip().upper()
        tf = timeframe.strip().upper()
        records = normalize_market_bars(bars or [])
        if records:
            # Batch the whole upload as ONE executemany round trip. Per-row execute()
            # serialises N round trips: with the production PostgreSQL reached over a
            # ~74 ms Tailscale link, a 1000-bar upload held a pooled connection for over
            # a minute, queued concurrent timeframe uploads behind its row locks and
            # exhausted the SQLAlchemy pool (QueuePool limit ... connection timed out).
            stamp = current_timestamp()
            params = [
                {
                    "account": account_id_,
                    "symbol": sym,
                    "tf": tf,
                    "bar_time": sec,
                    "open": record["open"],
                    "high": record["high"],
                    "low": record["low"],
                    "close": record["close"],
                    "volume": record["volume"],
                    "payload_json": record.get("payload_json", "{}")
                    if isinstance(record.get("payload_json", "{}"), str)
                    else "{}",
                    "updated_at": stamp,
                }
                for sec, record in records.items()
            ]
            # 单连接完成 insert + prune + commit：每次 /bars 都新开连接在生产
            # (Tailscale ~74ms/往返) 要额外付 0.2~1.1s，两个连接直接吃掉 EA 的
            # WebRequest 超时预算，EA 侧表现为 err=5203 上送失败。
            async with self._connect() as conn:
                await conn.execute(
                    text(
                        """
                        INSERT INTO market_bars
                          (account_id, symbol, timeframe, bar_time, open, high, low, close,
                           volume, payload_json, updated_at)
                        VALUES (:account, :symbol, :tf, :bar_time, :open, :high, :low,
                                :close, :volume, :payload_json, :updated_at)
                        ON CONFLICT(account_id, symbol, timeframe, bar_time) DO UPDATE SET
                          open = excluded.open, high = excluded.high, low = excluded.low,
                          close = excluded.close, volume = excluded.volume,
                          payload_json = excluded.payload_json, updated_at = excluded.updated_at
                        """
                    ),
                    params,
                )
                # 保留策略不需要每次上送都跑：两条 DELETE 带子查询，每 5 分钟一次足够。
                now_sec = int(_time.time())
                prune_seen = getattr(self, "_market_bars_prune_at", None)
                if prune_seen is None:
                    prune_seen = {}
                    self._market_bars_prune_at = prune_seen
                prune_key = (account_id_, sym, tf)
                if now_sec - prune_seen.get(prune_key, 0) >= 300:
                    prune_seen[prune_key] = now_sec
                    await self._prune_market_bars(conn, account_id_, sym, tf, now_sec)
                await conn.commit()
        # 返回值仅用于日志/调试；避免再开一次连接做 COUNT(*)。
        return len(params)

    async def _prune_market_bars(
        self, conn: AsyncConnection, account: str, symbol: str, tf: str, now_sec: int
    ) -> None:
        """滚动留存:早于 7 天 且 不在最新 1000 根内的记录删除;超 10080 硬上限裁最旧。"""
        floor_7d = now_sec - 7 * 86400
        # 超绝对上限:保留最新 10080 根
        await conn.execute(
            text(
                """
                DELETE FROM market_bars
                WHERE account_id = :account AND symbol = :symbol AND timeframe = :tf
                  AND bar_time <= (
                    SELECT MIN(bar_time) FROM (
                      SELECT bar_time FROM market_bars
                      WHERE account_id = :account AND symbol = :symbol AND timeframe = :tf
                      ORDER BY bar_time DESC LIMIT 10080 OFFSET 10079
                    )
                  )
                """
            ),
            {"account": account, "symbol": symbol, "tf": tf},
        )
        # 7 天 + 保底 1000 根
        await conn.execute(
            text(
                """
                DELETE FROM market_bars
                WHERE account_id = :account AND symbol = :symbol AND timeframe = :tf
                  AND bar_time < :floor
                  AND bar_time NOT IN (
                    SELECT bar_time FROM market_bars
                    WHERE account_id = :account AND symbol = :symbol AND timeframe = :tf
                    ORDER BY bar_time DESC LIMIT 1000
                  )
                """
            ),
            {"account": account, "symbol": symbol, "tf": tf, "floor": floor_7d},
        )

    async def get_market_bars(
        self, account_id_: str, symbol: str, timeframe: str, limit: int | None = None
    ) -> list[EaRecord]:
        sym = symbol.strip().upper()
        tf = timeframe.strip().upper()
        query = (
            "SELECT bar_time, open, high, low, close, volume, payload_json "
            "FROM market_bars WHERE account_id = :account AND symbol = :symbol "
            "AND timeframe = :tf ORDER BY bar_time DESC"
        )
        if limit is not None:
            query += " LIMIT :lim"
        async with self._connect() as conn:
            result = await conn.execute(
                text(query),
                {"account": account_id_, "symbol": sym, "tf": tf, "lim": limit},
            )
            rows = result.fetchall()
        out: list[EaRecord] = []
        for row in rows:
            out.append(
                {
                    "bar_time": int(row[0]),
                    "open": float(row[1]),
                    "high": float(row[2]),
                    "low": float(row[3]),
                    "close": float(row[4]),
                    "volume": int(row[5]),
                    "payload_json": row[6] if row[6] else "{}",
                }
            )
        return out

    # ------------------------------------------------------- strategy_plans(Spec §5.1)
    _PLAN_FIELDS = (
        "plan_id", "account_id", "symbol", "timeframe", "bar_time", "status", "bias",
        "confidence", "entry_zone_low", "entry_zone_high", "allowed_order_types",
        "stop_loss", "take_profit_1", "take_profit_2", "invalidation_price",
        "sl_basis", "tp_basis", "max_orders", "orders_placed", "active_tickets",
        "expires_at", "plan_payload_json", "created_at", "updated_at",
    )

    _UPSERT_PLAN_SQL = """
        INSERT INTO strategy_plans
          (plan_id, account_id, symbol, timeframe, bar_time, status, bias,
           confidence, entry_zone_low, entry_zone_high, allowed_order_types,
           stop_loss, take_profit_1, take_profit_2, invalidation_price,
           sl_basis, tp_basis, max_orders, orders_placed, active_tickets,
           expires_at, plan_payload_json, created_at, updated_at)
        VALUES (:plan_id, :account, :symbol, :timeframe, :bar_time, :status, :bias,
                :confidence, :zone_low, :zone_high, :allowed, :stop_loss, :tp1, :tp2,
                :invalidation, :sl_basis, :tp_basis, :max_orders, :orders_placed,
                :active_tickets, :expires_at, :payload_json, :created_at, :updated_at)
        ON CONFLICT(plan_id) DO UPDATE SET
          status = excluded.status,
          bias = excluded.bias,
          confidence = excluded.confidence,
          entry_zone_low = excluded.entry_zone_low,
          entry_zone_high = excluded.entry_zone_high,
          allowed_order_types = excluded.allowed_order_types,
          stop_loss = excluded.stop_loss,
          take_profit_1 = excluded.take_profit_1,
          take_profit_2 = excluded.take_profit_2,
          invalidation_price = excluded.invalidation_price,
          sl_basis = excluded.sl_basis,
          tp_basis = excluded.tp_basis,
          orders_placed = excluded.orders_placed,
          active_tickets = excluded.active_tickets,
          expires_at = excluded.expires_at,
          plan_payload_json = excluded.plan_payload_json,
          updated_at = excluded.updated_at
    """

    @staticmethod
    def _strategy_plan_params(plan: EaRecord) -> dict[str, Any]:
        import json as _json

        from backend.persistence.strategy_support import compute_plan_expires_at

        stored = dict(plan)
        account = str(stored.get("account_id", "")).strip().upper()
        symbol = str(stored.get("symbol", "")).strip().upper()
        status = str(stored.get("status", "active")).strip().lower()
        timeframe = str(stored.get("timeframe", "H1")).strip().upper() or "H1"
        bar_time = int(stored.get("bar_time", 0) or 0)
        expires = stored.get("expires_at")
        if not expires:
            expires_val = compute_plan_expires_at(timeframe, bar_time)
        else:
            try:
                expires_val = int(expires)
            except (TypeError, ValueError):
                expires_val = compute_plan_expires_at(timeframe, bar_time)

        serialized: dict[str, str] = {}
        for field in ("allowed_order_types", "active_tickets"):
            value = stored.get(field, [])
            serialized[field] = _json.dumps(value) if isinstance(value, list) else str(value or "[]")
        raw_payload = stored.get("plan_payload_json", "{}")
        payload_json = (
            _json.dumps(raw_payload, ensure_ascii=False)
            if isinstance(raw_payload, dict)
            else str(raw_payload or "{}")
        )
        now_ts = current_timestamp()
        return {
            "plan_id": stored.get("plan_id"),
            "account": account,
            "symbol": symbol,
            "timeframe": timeframe,
            "bar_time": bar_time,
            "status": status,
            "bias": str(stored.get("bias", "hold")).strip().lower(),
            "confidence": int(stored.get("confidence", 0) or 0),
            "zone_low": float(stored.get("entry_zone_low", 0) or 0),
            "zone_high": float(stored.get("entry_zone_high", 0) or 0),
            "allowed": serialized["allowed_order_types"],
            "stop_loss": stored.get("stop_loss"),
            "tp1": stored.get("take_profit_1"),
            "tp2": stored.get("take_profit_2"),
            "invalidation": stored.get("invalidation_price"),
            "sl_basis": str(stored.get("sl_basis", "") or ""),
            "tp_basis": str(stored.get("tp_basis", "") or ""),
            "max_orders": int(stored.get("max_orders", 1) or 1),
            "orders_placed": int(stored.get("orders_placed", 0) or 0),
            "active_tickets": serialized["active_tickets"],
            "expires_at": expires_val,
            "payload_json": payload_json,
            "created_at": str(stored.get("created_at") or now_ts),
            "updated_at": now_ts,
        }

    async def save_strategy_plan(self, plan: EaRecord) -> None:
        params = self._strategy_plan_params(plan)
        async with self._connect() as conn:
            await conn.execute(text(self._UPSERT_PLAN_SQL), params)
            await conn.commit()

    async def supersede_and_save_strategy_plan(
        self, plan: EaRecord, *, previous_status: str = "superseded"
    ) -> list[EaRecord]:
        """同一事务内将同 (account_id, symbol) 旧非终态剧本置 previous_status 并写入新剧本。"""
        params = self._strategy_plan_params(plan)
        params["status"] = str(plan.get("status", "active") or "active").strip().lower()
        prev_status = (previous_status or "superseded").strip().lower()
        async with self._connect() as conn:
            existing = await conn.execute(
                text(
                    "SELECT * FROM strategy_plans WHERE account_id = :account AND symbol = :symbol "
                    "AND status IN ('active', 'refreshing') AND plan_id != :plan_id"
                ),
                {
                    "account": params["account"],
                    "symbol": params["symbol"],
                    "plan_id": params["plan_id"],
                },
            )
            superseded_rows = [self._plan_from_row(row) for row in existing.fetchall()]
            if superseded_rows:
                await conn.execute(
                    text(
                        "UPDATE strategy_plans SET status = :prev_status, updated_at = :updated "
                        "WHERE account_id = :account AND symbol = :symbol "
                        "AND status IN ('active', 'refreshing') AND plan_id != :plan_id"
                    ),
                    {
                        "prev_status": prev_status,
                        "updated": params["updated_at"],
                        "account": params["account"],
                        "symbol": params["symbol"],
                        "plan_id": params["plan_id"],
                    },
                )
            await conn.execute(text(self._UPSERT_PLAN_SQL), params)
            await conn.commit()
        return superseded_rows

    async def get_active_plan(self, account_id_: str, symbol: str) -> EaRecord | None:
        import time as _time

        async with self._connect() as conn:
            result = await conn.execute(
                text(
                    "SELECT * FROM strategy_plans WHERE account_id = :account AND symbol = :symbol "
                    "AND status IN ('active', 'refreshing') AND expires_at > :now "
                    "ORDER BY bar_time DESC LIMIT 1"
                ),
                {
                    "account": account_id_.strip().upper(),
                    "symbol": symbol.strip().upper(),
                    "now": int(_time.time()),
                },
            )
            row = result.fetchone()
        return self._plan_from_row(row) if row is not None else None

    async def get_strategy_plan(self, plan_id: str) -> EaRecord | None:
        async with self._connect() as conn:
            result = await conn.execute(
                text("SELECT * FROM strategy_plans WHERE plan_id = :plan_id"),
                {"plan_id": plan_id},
            )
            row = result.fetchone()
        return self._plan_from_row(row) if row is not None else None

    async def find_strategy_plan_by_ticket(
        self, account_id_: str, ticket: int, symbol: str = ""
    ) -> EaRecord | None:
        if isinstance(ticket, bool):
            return None
        tid = int(ticket or 0)
        account = account_id_.strip().upper()
        if tid <= 0 or not account:
            return None
        sql = "SELECT * FROM strategy_plans WHERE account_id = :account AND active_tickets LIKE :ticket_like"
        params: dict[str, Any] = {
            "account": account,
            "ticket_like": f"%{tid}%",
        }
        if symbol.strip():
            sql += " AND symbol = :symbol"
            params["symbol"] = symbol.strip().upper()
        sql += " ORDER BY bar_time DESC, updated_at DESC"
        async with self._connect() as conn:
            result = await conn.execute(text(sql), params)
            rows = result.fetchall()
        for row in rows:
            plan = self._plan_from_row(row)
            if tid in decode_ticket_list(plan.get("active_tickets")):
                return plan
        return None

    async def list_strategy_plans(
        self, account_id_: str, symbol: str = "", limit: int = 20
    ) -> list[EaRecord]:
        sql = "SELECT * FROM strategy_plans WHERE account_id = :account"
        params: dict[str, Any] = {
            "account": account_id_.strip().upper(),
            "lim": max(1, int(limit)),
        }
        if symbol.strip():
            sql += " AND symbol = :symbol"
            params["symbol"] = symbol.strip().upper()
        sql += " ORDER BY bar_time DESC, updated_at DESC LIMIT :lim"
        async with self._connect() as conn:
            result = await conn.execute(text(sql), params)
            rows = result.fetchall()
        return [self._plan_from_row(row) for row in rows]

    @staticmethod
    def _plan_from_row(row: Any) -> EaRecord:
        import json as _json

        if row is None:
            return {}
        cols = row._mapping.keys() if hasattr(row, "_mapping") else range(len(row))
        if not isinstance(cols, (list, tuple)) and not hasattr(row, "_mapping"):
            cols = [c[0] for c in row.cursor_description]  # pragma: no cover
        mapping = row._mapping if hasattr(row, "_mapping") else dict(zip(cols, row, strict=False))
        plan: EaRecord = {}
        for key, value in dict(mapping).items():
            if key in ("allowed_order_types", "active_tickets"):
                try:
                    parsed = _json.loads(value) if value else []
                    plan[key] = parsed if isinstance(parsed, list) else []
                except (TypeError, ValueError):
                    plan[key] = []
            elif key == "plan_payload_json":
                try:
                    parsed = _json.loads(value) if value else {}
                    plan[key] = parsed if isinstance(parsed, dict) else {}
                except (TypeError, ValueError):
                    plan[key] = {}
            else:
                plan[key] = value
        return plan

    async def update_strategy_plan_status(self, plan_id: str, status: str) -> None:
        async with self._connect() as conn:
            await conn.execute(
                text(
                    "UPDATE strategy_plans SET status = :status, updated_at = :updated "
                    "WHERE plan_id = :plan_id"
                ),
                {"status": status.strip().lower(), "updated": current_timestamp(), "plan_id": plan_id},
            )
            await conn.commit()

    async def update_strategy_plan_execution(
        self,
        plan_id: str,
        *,
        active_tickets: list[int] | None = None,
        orders_placed: int | None = None,
        status: str | None = None,
    ) -> EaRecord | None:
        import json as _json

        clauses = ["updated_at = :updated"]
        params: dict[str, Any] = {"updated": current_timestamp(), "plan_id": plan_id}
        if active_tickets is not None:
            deduped = list(dict.fromkeys(int(t) for t in active_tickets if int(t) > 0))
            clauses.append("active_tickets = :active_tickets")
            params["active_tickets"] = _json.dumps(deduped)
        if orders_placed is not None:
            clauses.append("orders_placed = :orders_placed")
            params["orders_placed"] = max(0, int(orders_placed))
        if status is not None:
            clauses.append("status = :status")
            params["status"] = status.strip().lower()

        async with self._connect() as conn:
            await conn.execute(
                text(f"UPDATE strategy_plans SET {', '.join(clauses)} WHERE plan_id = :plan_id"),
                params,
            )
            await conn.commit()
            result = await conn.execute(
                text("SELECT * FROM strategy_plans WHERE plan_id = :plan_id"),
                {"plan_id": plan_id},
            )
            row = result.fetchone()
        return self._plan_from_row(row) if row is not None else None

    async def cas_increment_orders_placed(self, plan_id: str) -> bool:
        async with self._connect() as conn:
            result = await conn.execute(
                text(
                    "UPDATE strategy_plans SET orders_placed = orders_placed + 1, "
                    "updated_at = :updated "
                    "WHERE plan_id = :plan_id AND status = 'active' "
                    "AND orders_placed < max_orders"
                ),
                {"updated": current_timestamp(), "plan_id": plan_id},
            )
            await conn.commit()
            return result.rowcount == 1

    # ------------------------------------------------------- 刷新屏障(Spec §4.2)
    _plan_refreshing: dict[str, float] = {}

    async def set_plan_refreshing(self, account_id_: str, symbol: str, ttl_seconds: int = 600) -> None:
        import time as _time

        from backend.persistence.strategy_support import refreshing_key

        type(self)._plan_refreshing[refreshing_key(account_id_, symbol)] = (
            _time.monotonic() + ttl_seconds
        )

    async def is_plan_refreshing(self, account_id_: str, symbol: str) -> bool:
        import time as _time

        from backend.persistence.strategy_support import refreshing_key

        expires = type(self)._plan_refreshing.get(refreshing_key(account_id_, symbol))
        return expires is not None and expires > _time.monotonic()

    async def clear_plan_refreshing(self, account_id_: str, symbol: str) -> None:
        from backend.persistence.strategy_support import refreshing_key

        type(self)._plan_refreshing.pop(refreshing_key(account_id_, symbol), None)

    # ------------------------------------------------------- strategy_memory_logs(Spec §5.2)
    async def save_strategy_memory_log(self, log: EaRecord) -> None:
        raw_dedupe = log.get("dedupe_key")
        dedupe_key = str(raw_dedupe).strip() if isinstance(raw_dedupe, str) and raw_dedupe.strip() else None
        async with self._connect() as conn:
            await conn.execute(
                text(
                    "INSERT INTO strategy_memory_logs "
                    "(account_id, symbol, plan_id, event_type, summary, dedupe_key, created_at) "
                    "VALUES (:account, :symbol, :plan_id, :event_type, :summary, :dedupe_key, :created_at) "
                    "ON CONFLICT(account_id, dedupe_key) WHERE dedupe_key IS NOT NULL DO NOTHING"
                ),
                {
                    "account": str(log.get("account_id", "")).strip().upper(),
                    "symbol": str(log.get("symbol", "")).strip().upper(),
                    "plan_id": log.get("plan_id"),
                    "event_type": log.get("event_type", "strategic_review"),
                    "summary": log.get("summary", ""),
                    "dedupe_key": dedupe_key,
                    "created_at": log.get("created_at") or current_timestamp(),
                },
            )
            await conn.commit()

    async def get_recent_memory_logs(
        self,
        account_id_: str,
        symbol: str,
        limit: int = 6,
        event_types: list[str] | tuple[str, ...] | None = None,
    ) -> list[EaRecord]:
        sql = (
            "SELECT id, account_id, symbol, plan_id, event_type, summary, created_at "
            "FROM strategy_memory_logs WHERE account_id = :account AND symbol = :symbol"
        )
        params: dict[str, Any] = {
            "account": account_id_.strip().upper(),
            "symbol": symbol.strip().upper(),
            "lim": max(1, int(limit)),
        }
        if event_types:
            cleaned = [str(et).strip() for et in event_types if str(et).strip()]
            if cleaned:
                placeholders: list[str] = []
                for idx, val in enumerate(cleaned):
                    key = f"et_{idx}"
                    placeholders.append(f":{key}")
                    params[key] = val
                sql += f" AND event_type IN ({', '.join(placeholders)})"
        sql += " ORDER BY created_at DESC, id DESC LIMIT :lim"
        async with self._connect() as conn:
            result = await conn.execute(text(sql), params)
            rows = result.fetchall()
        keys = ("id", "account_id", "symbol", "plan_id", "event_type", "summary", "created_at")
        return [dict(zip(keys, row, strict=False)) for row in rows]

    # ------------------------------------------------------- strategic_run_traces & macro_event_blackouts
    async def save_strategic_run_trace(self, trace: EaRecord) -> None:
        import json as _json

        tool_calls = trace.get("tool_calls")
        if not isinstance(tool_calls, str):
            tool_calls = _json.dumps(tool_calls if isinstance(tool_calls, list) else [], ensure_ascii=False)
        skills_used = trace.get("skills_used")
        if not isinstance(skills_used, str):
            skills_used = _json.dumps(skills_used if isinstance(skills_used, list) else [], ensure_ascii=False)
        usage = trace.get("usage")
        if not isinstance(usage, str):
            usage = _json.dumps(usage if isinstance(usage, dict) else {}, ensure_ascii=False)

        async with self._connect() as conn:
            await conn.execute(
                text(
                    """
                    INSERT INTO strategic_run_traces (
                      run_id, account_id, symbol, timeframe, bar_time, status, plan_id,
                      reasoning, tool_calls_json, skills_used_json, usage_json,
                      duration_ms, error_text, created_at
                    ) VALUES (
                      :run_id, :account_id, :symbol, :timeframe, :bar_time, :status, :plan_id,
                      :reasoning, :tool_calls_json, :skills_used_json, :usage_json,
                      :duration_ms, :error_text, :created_at
                    )
                    ON CONFLICT(run_id) DO UPDATE SET
                      status = excluded.status,
                      plan_id = COALESCE(excluded.plan_id, strategic_run_traces.plan_id),
                      reasoning = excluded.reasoning,
                      tool_calls_json = excluded.tool_calls_json,
                      skills_used_json = excluded.skills_used_json,
                      usage_json = excluded.usage_json,
                      duration_ms = excluded.duration_ms,
                      error_text = excluded.error_text
                    """
                ),
                {
                    "run_id": str(trace.get("run_id", "")).strip(),
                    "account_id": str(trace.get("account_id", "")).strip().upper(),
                    "symbol": str(trace.get("symbol", "")).strip().upper(),
                    "timeframe": str(trace.get("timeframe", "H1")).strip().upper(),
                    "bar_time": int(trace.get("bar_time", 0) or 0),
                    "status": str(trace.get("status", "ok")).strip().lower(),
                    "plan_id": trace.get("plan_id"),
                    "reasoning": str(trace.get("reasoning", "") or ""),
                    "tool_calls_json": tool_calls,
                    "skills_used_json": skills_used,
                    "usage_json": usage,
                    "duration_ms": int(trace.get("duration_ms", 0) or 0),
                    "error_text": str(trace.get("error_text", "") or ""),
                    "created_at": trace.get("created_at") or current_timestamp(),
                },
            )
            await conn.commit()

    async def list_strategic_run_traces(
        self, account_id_: str, symbol: str = "", limit: int = 20
    ) -> list[EaRecord]:
        import json as _json

        sql = (
            "SELECT run_id, account_id, symbol, timeframe, bar_time, status, plan_id, "
            "reasoning, tool_calls_json, skills_used_json, usage_json, duration_ms, "
            "error_text, created_at FROM strategic_run_traces WHERE account_id = :account"
        )
        params: dict[str, Any] = {
            "account": account_id_.strip().upper(),
            "lim": max(1, int(limit)),
        }
        if symbol.strip():
            sql += " AND symbol = :symbol"
            params["symbol"] = symbol.strip().upper()
        sql += " ORDER BY created_at DESC LIMIT :lim"
        async with self._connect() as conn:
            result = await conn.execute(text(sql), params)
            rows = result.fetchall()
        keys = (
            "run_id", "account_id", "symbol", "timeframe", "bar_time", "status", "plan_id",
            "reasoning", "tool_calls_json", "skills_used_json", "usage_json", "duration_ms",
            "error_text", "created_at",
        )
        out: list[EaRecord] = []
        for row in rows:
            rec = dict(zip(keys, row, strict=False))
            for raw_k, dst_k, fallback in (
                ("tool_calls_json", "tool_calls", []),
                ("skills_used_json", "skills_used", []),
                ("usage_json", "usage", {}),
            ):
                try:
                    rec[dst_k] = _json.loads(rec[raw_k]) if rec.get(raw_k) else fallback
                except (TypeError, ValueError):
                    rec[dst_k] = fallback
            out.append(rec)
        return out

    async def save_macro_blackout(self, event: EaRecord) -> None:
        async with self._connect() as conn:
            await conn.execute(
                text(
                    """
                    INSERT INTO macro_event_blackouts
                      (event_id, title, currency, severity, starts_at, ends_at, created_at)
                    VALUES (:event_id, :title, :currency, :severity, :starts_at, :ends_at, :created_at)
                    ON CONFLICT(event_id) DO UPDATE SET
                      title = excluded.title,
                      currency = excluded.currency,
                      severity = excluded.severity,
                      starts_at = excluded.starts_at,
                      ends_at = excluded.ends_at
                    """
                ),
                {
                    "event_id": str(event.get("event_id", "")).strip(),
                    "title": str(event.get("title", "")).strip(),
                    "currency": str(event.get("currency", "USD")).strip().upper() or "USD",
                    "severity": str(event.get("severity", "CRITICAL")).strip().upper() or "CRITICAL",
                    "starts_at": int(event.get("starts_at", 0) or 0),
                    "ends_at": int(event.get("ends_at", 0) or 0),
                    "created_at": event.get("created_at") or current_timestamp(),
                },
            )
            await conn.commit()

    async def list_macro_blackouts(self, active_after: int = 0) -> list[EaRecord]:
        async with self._connect() as conn:
            result = await conn.execute(
                text(
                    "SELECT event_id, title, currency, severity, starts_at, ends_at, created_at "
                    "FROM macro_event_blackouts WHERE ends_at >= :floor ORDER BY starts_at ASC"
                ),
                {"floor": int(active_after or 0)},
            )
            rows = result.fetchall()
        keys = ("event_id", "title", "currency", "severity", "starts_at", "ends_at", "created_at")
        return [dict(zip(keys, row, strict=False)) for row in rows]

    async def delete_macro_blackout(self, event_id: str) -> bool:
        async with self._connect() as conn:
            result = await conn.execute(
                text("DELETE FROM macro_event_blackouts WHERE event_id = :event_id"),
                {"event_id": event_id.strip()},
            )
            await conn.commit()
            return bool(result.rowcount and result.rowcount > 0)

    # ------------------------------------------------------- patrol_logs(Spec §7)
    async def save_patrol_log(self, log: EaRecord) -> None:
        """写入一条巡检决策留痕（阻断/跳过/下单都要落库，避免静默无单）。"""
        import uuid

        details = log.get("details")
        await self._insert_patrol_log(
            {
                "id": str(log.get("id") or uuid.uuid4()),
                "account_id": str(log.get("account_id", "")).strip().upper(),
                "symbol": str(log.get("symbol", "")).strip().upper(),
                "trigger_type": str(log.get("trigger_type", "patrol")),
                "tier": str(log.get("tier", "patrol")),
                "alert_level": str(log.get("alert_level", "silent")),
                "action_taken": str(log.get("action_taken", "")),
                "summary": str(log.get("summary", "")),
                "details_json": to_json(dict(details) if isinstance(details, dict) else {}),
                "created_at": log.get("created_at") or current_timestamp(),
            }
        )

    async def _insert_patrol_log(self, row: EaRecord) -> None:
        async with self._connect() as conn:
            await conn.execute(
                text(
                    """
                    INSERT INTO patrol_logs (
                      id, account_id, symbol, trigger_type, tier, alert_level,
                      action_taken, summary, details_json, created_at
                    ) VALUES (
                      :id, :account_id, :symbol, :trigger_type, :tier, :alert_level,
                      :action_taken, :summary, :details_json, :created_at
                    )
                    """
                ),
                row,
            )
            await conn.commit()

    async def list_patrol_logs(
        self, account_id: str = "", symbol: str = "", limit: int = 50
    ) -> list[EaRecord]:
        sql = (
            "SELECT id, account_id, symbol, trigger_type, tier, alert_level, action_taken, "
            "summary, details_json, created_at FROM patrol_logs WHERE 1 = 1"
        )
        params: dict[str, Any] = {"lim": limit}
        if account_id.strip():
            sql += " AND account_id = :account"
            params["account"] = account_id.strip().upper()
        if symbol.strip():
            sql += " AND symbol = :symbol"
            params["symbol"] = symbol.strip().upper()
        sql += " ORDER BY created_at DESC LIMIT :lim"
        async with self._connect() as conn:
            result = await conn.execute(text(sql), params)
            rows = result.fetchall()
        keys = (
            "id", "account_id", "symbol", "trigger_type", "tier", "alert_level",
            "action_taken", "summary", "details_json", "created_at",
        )
        return [dict(zip(keys, row, strict=False)) for row in rows]

    async def close(self) -> None:
        await self._engine.dispose()
