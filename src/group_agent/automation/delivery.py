"""Single low-priority writer. Authorizations and PNG buffers never survive a restart."""

import asyncio
import math

from .models import AutomationConfigError


class Dispatch:
    def __init__(self, store, sender, rate, busy):
        self.store, self.sender, self.rate, self.busy = store, sender, rate, busy
        self.pending = {}
        self.revoked = set()
        self.enabled = True

    def cancel_waiting(self, task_id=None):
        for key, (row, *_) in list(self.pending.items()):
            if task_id is None or task_id == row.task_id:
                self.store.finish_delivery(key, "cancelled", "Revoked")
                del self.pending[key]

    def enqueue(self, execution, content, guard, expires_at, **fields):
        now = self.store.clock()
        expiry = now + 120 if expires_at is None else expires_at
        if not math.isfinite(expiry) or expiry <= now:
            raise AutomationConfigError("expired delivery")
        reason = None
        if len(self.pending) >= 64:
            reason = "QueueFull"
        elif not self.sender.permits_automation(fields["group_id"], content.text):
            reason = "Refused"
        with self.store.con:
            self.store.con.execute("BEGIN IMMEDIATE")
            row = self.store.submit(execution, expires_at=min(expiry, now + 300), **fields)
        if row:
            if reason:
                self.store.finish_delivery(row.delivery_id, "cancelled", reason)
                return None
            self.pending[row.delivery_id] = (row, content.png, guard, expiry)
        return row

    async def drain(self):
        for key in list(self.pending):
            if key not in self.pending:
                continue
            row, png, guard, expiry = self.pending[key]
            now = self.store.clock()
            group = row.group_id
            if now >= min(expiry, self._deadline(key)):
                self.store.finish_delivery(key, "cancelled", "Expired")
                del self.pending[key]
                continue
            # Replies and owner commands share this limiter on the event-loop clock.
            # Only persisted deadlines and claims use wall time.
            tick = asyncio.get_running_loop().time()
            if self.busy() or self.rate.reserve(group, tick, immediate_only=True) > tick:
                continue
            claimed = self.store.con.execute(
                "UPDATE dispatch SET claimed_at=? WHERE delivery_id=? AND claimed_at IS NULL "
                "AND finished_at IS NULL AND expires_at>?",
                (now, key, now),
            )
            del self.pending[key]
            if not claimed.rowcount:
                continue

            async def before_write():
                return (
                    await guard()
                    and self.enabled
                    and row.task_id not in self.revoked
                    and self.store.clock() < self._deadline(key)
                )

            state, reason, message = "uncertain", "Interrupted", None
            try:
                if not await before_write():
                    state, reason = "cancelled", "Revoked"
                else:
                    result = await self.sender.proactive(group, row.text, png, before_write)
                    state, reason, message = result.status, result.error_kind, result.message_id
                    if reason == "revoked":
                        state = "cancelled"
            except Exception as exc:
                reason = type(exc).__name__
            finally:
                self.store.finish_delivery(key, state, reason, message)

    def _deadline(self, key):
        return self.store.con.execute(
            "SELECT expires_at FROM dispatch WHERE delivery_id=?", (key,)
        ).fetchone()[0]
