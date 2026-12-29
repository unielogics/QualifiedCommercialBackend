"""Optional in-process hint to recheck QC's durable queue after commit.

Only an empty signal crosses this boundary. The consumer still has to reload
and reserve eligible work under QC policy. Keep the scheduled sweep for
restarts, missed signals, delayed jobs and events in other API processes.
"""

import asyncio
from contextlib import contextmanager, nullcontext

from sqlalchemy import event

from app.models.concierge import Event

active = None


def observe_request(db):
    return active.observe(db) if active else nullcontext()


class QueueWakeup:
    def __init__(self):
        self._ready = asyncio.Event()

    async def wait(self):
        """One consumer per event loop. A burst requires just one queue scan."""
        await self._ready.wait()
        self._ready.clear()

    @contextmanager
    def observe(self, db):
        """Observe a single async session for the lifetime of its transactions."""
        session = db.sync_session
        pending = set()

        def flushed(s, _context):
            if any(
                isinstance(item, Event)
                and item.kind in {"welcome", "inbound", "inactive"}
                and item.state in {"draft", "pending"}
                for item in s.new
            ):
                pending.add(s.get_nested_transaction() or s.get_transaction())

        def committed(s):
            tx = s.get_nested_transaction() or s.get_transaction()
            if tx not in pending:
                return
            if tx.parent is None:
                self._ready.set()
            else:
                pending.add(tx.parent)

        def ended(_s, tx):
            pending.discard(tx)

        hooks = (
            ("after_flush", flushed),
            ("after_commit", committed),
            ("after_transaction_end", ended),
        )
        for name, fn in hooks:
            event.listen(session, name, fn)
        try:
            yield
        finally:
            for name, fn in hooks:
                event.remove(session, name, fn)
