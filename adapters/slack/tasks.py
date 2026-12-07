"""Supervise the Slack sender with the existing durable card worker.

The Hermes Slack adapter rebuilds its native ``AsyncApp`` on an
in-process reconnect and re-runs the handler factory on the new app,
while the previous supervisor is still alive and holds the scope lock.
The newest supervisor for a scope therefore asks its in-process
predecessor to stop and waits for the lock: ``LOCK_WAIT_S`` for any
owner, and past it while that stopped predecessor is still settling (a
start-up backoff or a long tick), so the rebuilt app regains its MCS
handlers without a process restart (the Discord supervisor does the same
via ``bot.is_closed()``).
"""
from __future__ import annotations

import asyncio
import weakref

from adapters.common import paths as shared_paths
from adapters.common import registry
from adapters.common.worker import POLL_S, await_settled, hook_unload, retry_startup

from . import paths
from .actions import Actions
from .delivery import DeliveryWorker, SlackCardAdapter

# Handoff window: the predecessor stops between sends (every send
# re-checks the stop flag), then releases the lock when its tick ends.
LOCK_WAIT_S = POLL_S * 15

# scope key -> newest supervisor in this process
_LIVE: dict = {}
# host -> scope keys whose unload hook it already holds. Hosts keep their
# unload callbacks until they close, so one hook per host and scope stops the
# newest supervisor instead of pinning every superseded one; weak keys let a
# closed, dropped host go.
_HOOKED = weakref.WeakKeyDictionary()


def _hook_unload(ctx, key) -> None:
    # module globals are read at call time so a test may swap _HOOKED
    hook_unload(ctx, key, _LIVE, _HOOKED)


class Supervisor:
    def __init__(self, *, ctx, app, adapter, settings, log):
        self._ctx = ctx
        self._settings = settings
        self._log = log
        self._root = shared_paths.data_root(settings)
        self._dirs = paths.ensure_dirs(self._root)
        self._reg = registry.Registry(self._dirs["state"], scope=settings)
        self._worker_id = registry.new_worker_id()
        self._sender = SlackCardAdapter(
            app, native_adapter=adapter, team_id=settings["team_id"],
            application_id=settings["application_id"],
            channel_id=settings["channel_id"], profile=settings["profile"],
            root=self._root, settings=settings)
        self._worker = DeliveryWorker(
            sender=self._sender, settings=settings, root=self._root,
            reg=self._reg, worker_id=self._worker_id, log=log)
        self._delivery = getattr(ctx, "delivery_admission", None)
        self._delivery_identity = getattr(ctx, "delivery_identity", None)
        if self._delivery is not None:
            self._worker.send_admitted = lambda: self._delivery.send_allowed(self._delivery_identity)
        self._actions = Actions(
            app=app, settings=settings, dirs=self._dirs,
            reg=self._reg, sender=self._sender, log=log,
            native_admission=getattr(ctx, "native_admission", None))
        self._stopping = False
        self._task = None
        self._ready = False
        self._previous = None
        # True once _run ended while this was still the scope's newest
        # supervisor: no successor serves the scope (read by card_workers)
        self.abandoned = False

    def start(self):
        key = registry.scope_key(self._settings)
        previous = _LIVE.get(key)
        _LIVE[key] = self
        if previous is not None and previous is not self:
            previous.unload()          # superseded by a rebuilt app
            # weak: a superseded supervisor must not outlive its own task
            self._previous = weakref.ref(previous)
        self._task = self._ctx.spawn_task(
            self._run(), name=f"mcs-slack:{self._worker_id}")
        if self._task is None or self._task.done():
            if _LIVE.get(key) is self:
                del _LIVE[key]
            self._log("worker_start_failed")
            return False
        _hook_unload(self._ctx, key)
        return True

    def unload(self):
        self._stopping = True
        if self._delivery is not None:
            self._delivery.connector_closing(self._delivery_identity)
        self._worker.stop()
        self._actions.unload()

    def _predecessor_leaving(self) -> bool:
        previous = self._previous() if self._previous is not None else None
        task = getattr(previous, "_task", None)
        return (previous is not None and previous._stopping
                and task is not None and not task.done())

    async def _run(self):
        try:
            # wait out a superseded in-process predecessor
            if not await self._worker.wait_scope_lock(
                    LOCK_WAIT_S, lambda: self._stopping,
                    self._predecessor_leaving):
                return
            self._previous = None
            reconciled = False

            async def ready():
                nonlocal reconciled
                if not reconciled:
                    await self._worker.reload_reconcile()
                    reconciled = True
                if await self._sender.bind():
                    return True
                self._log("workspace_bind_failed")
                return False

            async def prepare():
                return await await_settled(ready(), on_cancel=self.unload)

            if not await retry_startup(prepare, lambda: self._stopping,
                                       self._log) or self._stopping:
                return
            self._actions.register()
            self._ready = True
            while not self._stopping:
                if self._delivery is not None and not self._delivery.begin_pass(self._delivery_identity):
                    await asyncio.sleep(POLL_S)
                    continue
                try:
                    await await_settled(self._pass(), on_cancel=self.unload)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._log("tick_error", error=type(exc).__name__)
                finally:
                    if self._delivery is not None:
                        self._delivery.end_pass(self._delivery_identity)
                await asyncio.sleep(POLL_S)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._log("worker_exit", error=type(exc).__name__)
            raise
        finally:
            self._ready = False
            if self._delivery is not None:
                self._delivery.connector_closing(self._delivery_identity)
            self._actions.unload()
            self._worker.release_scope_lock()
            key = registry.scope_key(self._settings)
            if _LIVE.get(key) is self:
                self.abandoned = True
                del _LIVE[key]

    async def _pass(self):
        await self._worker.tick()
        if not self._stopping and (self._delivery is None
                or self._delivery.send_allowed(self._delivery_identity)):
            await self._actions.sweep_followups()
