"""SQLite persistence for conversations, memories, settings and schedules."""
from __future__ import annotations

import json
import os
import sqlite3
import time
from array import array
from pathlib import Path
from typing import Optional


RETRY_DELAYS = (120, 600)  # пауза перед второй и третьей попыткой


class Store:
    def __init__(self, path: Path, legacy_owner: int = 0) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        if os.name == "posix":
            path.parent.chmod(0o700)
        self.db = sqlite3.connect(path, check_same_thread=False)
        if os.name == "posix":
            path.chmod(0o600)
        self.db.executescript(
            """CREATE TABLE IF NOT EXISTS chats(id INTEGER PRIMARY KEY, summary TEXT, history TEXT);
               CREATE TABLE IF NOT EXISTS memories(
                   id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT, emb BLOB, ts REAL);"""
        )
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS settings(chat_id INTEGER, key TEXT, value TEXT, PRIMARY KEY(chat_id, key))")
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS schedules(
                   id INTEGER PRIMARY KEY AUTOINCREMENT, owner INTEGER, kind TEXT, spec TEXT, prompt TEXT,
                   next_run REAL, created REAL, last_run REAL)"""
        )
        try:  # миграция: у старых записей нет владельца, отдаём их главному админу
            self.db.execute("ALTER TABLE memories ADD COLUMN owner INTEGER")
        except sqlite3.OperationalError:
            pass
        self.db.execute("UPDATE memories SET owner=? WHERE owner IS NULL", (legacy_owner,))
        # Additive migrations for durable scheduled-task execution and delivery.
        for declaration in (
            "status TEXT NOT NULL DEFAULT 'pending'", "attempts INTEGER NOT NULL DEFAULT 0",
            "result TEXT", "delivery_attempts INTEGER NOT NULL DEFAULT 0", "retry_at REAL",
            "lease_until REAL", "last_error TEXT",
        ):
            try:
                self.db.execute(f"ALTER TABLE schedules ADD COLUMN {declaration}")
            except sqlite3.OperationalError:
                pass
        self.db.execute("CREATE INDEX IF NOT EXISTS idx_schedules_due ON schedules(status, next_run, retry_at)")
        self.db.commit()

    def load_chat(self, chat_id: int) -> tuple[str, list]:
        row = self.db.execute("SELECT summary, history FROM chats WHERE id=?", (chat_id,)).fetchone()
        if not row:
            return "", []
        try:
            return row[0] or "", json.loads(row[1] or "[]")
        except Exception:
            return "", []

    def save_chat(self, chat_id: int, summary: str, history: list) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO chats(id, summary, history) VALUES(?,?,?)",
            (chat_id, summary, json.dumps(history, ensure_ascii=False)),
        )
        self.db.commit()

    def add_memory(self, text: str, emb: Optional[array], owner: int) -> None:
        self.db.execute(
            "INSERT INTO memories(text, emb, ts, owner) VALUES(?,?,?,?)",
            (text, emb.tobytes() if emb is not None else None, time.time(), owner),
        )
        self.db.commit()

    def get_setting(self, chat_id: int, key: str) -> Optional[str]:
        row = self.db.execute("SELECT value FROM settings WHERE chat_id=? AND key=?", (chat_id, key)).fetchone()
        return row[0] if row else None

    def set_setting(self, chat_id: int, key: str, value: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO settings(chat_id, key, value) VALUES(?,?,?)", (chat_id, key, value))
        self.db.commit()

    def add_task(self, owner: int, kind: str, spec: str, prompt: str, next_run: float) -> int:
        cur = self.db.execute(
            "INSERT INTO schedules(owner, kind, spec, prompt, next_run, created) VALUES(?,?,?,?,?,?)",
            (owner, kind, spec, prompt, next_run, time.time()))
        self.db.commit()
        return int(cur.lastrowid)

    def list_tasks(self, owner: int) -> list[tuple]:
        return self.db.execute(
            "SELECT id, kind, spec, prompt, next_run FROM schedules WHERE owner=? ORDER BY id", (owner,)).fetchall()

    def task_status(self, task_id: int, owner: int) -> Optional[tuple]:
        return self.db.execute(
            "SELECT status, attempts, delivery_attempts, last_error FROM schedules WHERE id=? AND owner=?",
            (task_id, owner)).fetchone()

    def due_tasks(self, now: float) -> list[tuple]:
        # Просроченные захваты: модель повторно не запускаем, отправку повторить безопасно.
        self.db.execute(
            "UPDATE schedules SET status=CASE kind WHEN 'once' THEN 'failed' ELSE 'pending' END, "
            "attempts=CASE kind WHEN 'once' THEN attempts ELSE 0 END, lease_until=NULL, last_error=? "
            "WHERE status='running' AND lease_until IS NOT NULL AND lease_until<=?",
            ("Время выполнения истекло.", now))
        self.db.execute(
            "UPDATE schedules SET status='delivery_pending', retry_at=?, lease_until=NULL "
            "WHERE status='delivering' AND lease_until IS NOT NULL AND lease_until<=?",
            (now, now))
        self.db.commit()
        return self.db.execute(
            "SELECT id, owner, kind, spec, prompt, next_run, status, retry_at "
            "FROM schedules WHERE (status='pending' AND "
            "((retry_at IS NOT NULL AND retry_at<=?) OR (retry_at IS NULL AND next_run<=?))) "
            "OR (status='delivery_pending' AND (retry_at IS NULL OR retry_at<=?)) ORDER BY next_run",
            (now, now, now)).fetchall()

    def claim_task(self, task_id: int, now: float, lease_seconds: float = 43200) -> Optional[tuple]:
        """Atomically claim a model run or a delivery retry; delivery never reruns the model."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            row = self.db.execute(
                "SELECT id, owner, kind, spec, prompt, next_run, status FROM schedules WHERE id=?",
                (task_id,)).fetchone()
            if not row:
                self.db.commit()
                return None
            tid, owner, kind, spec, prompt, next_run, status = row
            if status == "delivery_pending":
                cur = self.db.execute(
                    "UPDATE schedules SET status='delivering', delivery_attempts=delivery_attempts+1, "
                    "lease_until=? WHERE id=? AND status='delivery_pending' AND (retry_at IS NULL OR retry_at<=?)",
                    (now + lease_seconds, tid, now))
                mode = "deliver"
            elif status == "pending":
                cur = self.db.execute(
                    "UPDATE schedules SET status='running', attempts=attempts+1, retry_at=NULL, lease_until=? "
                    "WHERE id=? AND status='pending' AND ((retry_at IS NOT NULL AND retry_at<=?) "
                    "OR (retry_at IS NULL AND next_run<=?))",
                    (now + lease_seconds, tid, now, now))
                mode = "run"
            else:
                self.db.commit()
                return None
            if cur.rowcount != 1:
                self.db.commit()
                return None
            full = self.db.execute(
                "SELECT id, owner, kind, spec, prompt, next_run, status, attempts, result, delivery_attempts "
                "FROM schedules WHERE id=?", (tid,)).fetchone()
            self.db.commit()
            return (mode, *full)
        except Exception:
            self.db.rollback()
            raise

    def save_task_result(self, task_id: int, result: str) -> bool:
        cur = self.db.execute(
            "UPDATE schedules SET status='delivery_pending', result=?, delivery_attempts=0, "
            "retry_at=NULL, lease_until=NULL, last_error=NULL WHERE id=? AND status='running'",
            (result, task_id))
        self.db.commit()
        return cur.rowcount == 1

    def _give_up(self, task_id: int, kind: str, failed_status: str, error: str) -> str:
        """Разовая задача остаётся в списке с ошибкой, повторяющаяся ждёт следующего запуска."""
        if kind == "once":
            status, result = failed_status, "failed"
            self.db.execute("UPDATE schedules SET status=?, retry_at=NULL, lease_until=NULL, last_error=? WHERE id=?",
                            (status, error[:1000], task_id))
        else:
            result = "skipped"
            self.db.execute(
                "UPDATE schedules SET status='pending', attempts=0, delivery_attempts=0, result=NULL, "
                "retry_at=NULL, lease_until=NULL, last_error=? WHERE id=?", (error[:1000], task_id))
        self.db.commit()
        return result

    def retry_task(self, task_id: int, error: str, now: float, max_attempts: int = 3) -> str:
        """-> pending (повторим) | failed | skipped (до следующего запуска по расписанию) | missing"""
        row = self.db.execute("SELECT attempts, kind FROM schedules WHERE id=?", (task_id,)).fetchone()
        if not row:
            return "missing"
        attempts, kind = row
        if attempts >= max_attempts:
            return self._give_up(task_id, kind, "failed", error)
        retry_at = now + RETRY_DELAYS[min(max(attempts, 1), len(RETRY_DELAYS)) - 1]
        self.db.execute("UPDATE schedules SET status='pending', retry_at=?, lease_until=NULL, last_error=? WHERE id=?",
                        (retry_at, error[:1000], task_id))
        self.db.commit()
        return "pending"

    def retry_delivery(self, task_id: int, error: str, now: float, max_attempts: int = 3) -> str:
        row = self.db.execute("SELECT delivery_attempts, kind FROM schedules WHERE id=?", (task_id,)).fetchone()
        if not row:
            return "missing"
        attempts, kind = row
        if attempts >= max_attempts:
            return self._give_up(task_id, kind, "delivery_failed", error)
        retry_at = now + RETRY_DELAYS[min(max(attempts, 1), len(RETRY_DELAYS)) - 1]
        self.db.execute(
            "UPDATE schedules SET status='delivery_pending', retry_at=?, lease_until=NULL, last_error=? WHERE id=?",
            (retry_at, error[:1000], task_id))
        self.db.commit()
        return "delivery_pending"

    def disable_task(self, task_id: int, error: str) -> None:
        self.db.execute("UPDATE schedules SET status='failed', lease_until=NULL, last_error=? WHERE id=?",
                        (error, task_id))
        self.db.commit()

    def complete_task(self, task_id: int, now: float) -> bool:
        row = self.db.execute("SELECT kind FROM schedules WHERE id=? AND status='delivering'", (task_id,)).fetchone()
        if not row:
            return False
        if row[0] == "once":
            cur = self.db.execute("DELETE FROM schedules WHERE id=?", (task_id,))
        else:
            cur = self.db.execute(
                "UPDATE schedules SET status='pending', attempts=0, result=NULL, delivery_attempts=0, "
                "retry_at=NULL, lease_until=NULL, last_error=NULL, last_run=? WHERE id=?",
                (now, task_id))
        self.db.commit()
        return cur.rowcount == 1

    def recover_interrupted_tasks(self) -> list[tuple[int, int, str]]:
        """После перезапуска. Прерванные запуски модели не повторяет; повторяющиеся задачи остаются включёнными.
        Возвращает (id, владелец, вид) прерванных задач."""
        interrupted = self.db.execute("SELECT id, owner, kind FROM schedules WHERE status='running'").fetchall()
        self.db.execute(
            "UPDATE schedules SET status='failed', lease_until=NULL, last_error=? "
            "WHERE status='running' AND kind='once'", ("Прервана перезапуском бота.",))
        # заодно оживляем повторяющиеся задачи, отключённые прежней версией
        self.db.execute(
            "UPDATE schedules SET status='pending', attempts=0, delivery_attempts=0, result=NULL, retry_at=NULL, "
            "lease_until=NULL WHERE kind!='once' AND (status IN ('running','delivery_failed') "
            "OR (status='failed' AND IFNULL(last_error,'')!='Invalid schedule'))")
        self.db.execute(
            "UPDATE schedules SET status='delivery_pending', lease_until=NULL, retry_at=? WHERE status='delivering'",
            (time.time(),))
        self.db.commit()
        return interrupted

    def requeue_task(self, task_id: int, next_run: Optional[float] = None) -> bool:
        """Explicitly return a claimed task to the pending queue.

        Kept for compatibility with the earlier Store API and manual recovery.
        Only a task currently in ``running`` can be requeued; completed or
        delivery-pending tasks are never moved back into model execution.
        """
        when = time.time() if next_run is None else float(next_run)
        cur = self.db.execute(
            "UPDATE schedules SET status='pending', next_run=?, retry_at=NULL, "
            "lease_until=NULL, last_error=NULL WHERE id=? AND status='running'",
            (when, task_id),
        )
        self.db.commit()
        return cur.rowcount == 1

    def set_next(self, task_id: int, next_run: float, last_run: float) -> None:
        self.db.execute("UPDATE schedules SET next_run=?, last_run=? WHERE id=?", (next_run, last_run, task_id))
        self.db.commit()

    def delete_task(self, task_id: int, owner: Optional[int] = None) -> bool:
        if owner is None:
            cur = self.db.execute("DELETE FROM schedules WHERE id=?", (task_id,))
        else:
            cur = self.db.execute("DELETE FROM schedules WHERE id=? AND owner=?", (task_id, owner))
        self.db.commit()
        return cur.rowcount > 0

    def all_memories(self, owner: int) -> list[tuple[str, Optional[array]]]:
        out = []
        for text, blob in self.db.execute("SELECT text, emb FROM memories WHERE owner=?", (owner,)):
            vec = None
            if blob:
                vec = array("f")
                vec.frombytes(blob)
            out.append((text, vec))
        return out

