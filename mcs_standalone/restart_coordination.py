"""常駐ホストの再起動予約・中継・実行・受動計画の応答を所有者スレッドで調整する。"""
from __future__ import annotations

import copy
import fcntl
import os
from pathlib import Path
import stat
import threading
import time

import safe_io
import update_journal
from writer_lock import UPDATE_MARKER_NAME

from . import config, service
from .restart_transport import RestartCarrier


class RestartCoordination:
    """Restart reservation, exchange, execution and planning for Runtime."""

    # ---------------------------------------------------- local reservation

    def _reservation_owner(self):
        if threading.get_ident() != self._reservation_owner_thread:
            raise RuntimeError("standalone_restart_owner_required")

    def _reservation_config_current(self, expected):
        try:
            return self.cfg == expected and config.load(self.root) == expected
        except (OSError, ValueError, TypeError):
            return False

    def _reservation_idle(self):
        from .runtime import _Adopted

        native = self.native_admission.snapshot()
        return (not native["queued"] and not native["running"]
                and not self.delivery_admission.snapshot()["active_passes"]
                and self._delivery_owner_ready()
                and not any(job in self.children for job in ("cmd", "cmd_int", "update", "lineworks"))
                and not self.orphan_candidates and self.identity_probe is None
                and not any(isinstance(row["process"], _Adopted) for row in self.children.values()))

    def _delivery_owner_ready(self):
        delivery = self.delivery_admission.snapshot()
        transport = (self.cfg.get("notify") or {}).get("interactive")
        if transport in ("slack", "discord"):
            return (self._delivery_identity is not None and delivery["ready"]
                    and self.connector["state"] == "running")
        return (not transport and self._delivery_identity is None
                and delivery["state"] == "off" and self.connector["state"] == "off")

    def _restart_update_ready(self, row):
        try:
            held, current = os.fstat(row["fd"]), os.lstat(self.data / "update.lock")
            if (held.st_dev, held.st_ino) != (current.st_dev, current.st_ino):
                raise RuntimeError("standalone_restart_update_lock_unknown")
        except (OSError, TypeError):
            raise RuntimeError("standalone_restart_update_lock_unknown") from None
        try:
            os.lstat(self.data / UPDATE_MARKER_NAME)
        except FileNotFoundError:
            pass
        except OSError:
            raise RuntimeError("standalone_restart_update_marker_unknown") from None
        else:
            raise RuntimeError("standalone_restart_update_pending")
        state = update_journal.load_state(self.data / "update_state.json")
        if state.get("_corrupt") or state.get("applying") or state.get("stages"):
            raise RuntimeError("standalone_restart_update_pending")

    def reserve_restart(self):
        """Pause local admission with one live RAM reservation, without authorizing a restart.

        Configured chat owners need actual connector readiness. No grant, SPENT, HTTP,
        durable continuation or drain is created. A returned object is valid
        only on this Runtime's synchronous owner thread and current generation.
        """
        from .runtime import _try_lock

        self._reservation_owner()
        if self._restart_reservation is not None or self._restart_reservation_uncertain or self.restarting:
            raise RuntimeError("standalone_restart_reservation_busy")
        if not self._reservation_config_current(self.cfg):
            raise RuntimeError("standalone_restart_configuration_changed")
        if not self._delivery_owner_ready():
            raise RuntimeError("native_owner_unknown")
        if not self.native_admission.snapshot()["open"] or not self.delivery_admission.snapshot()["open"]:
            raise RuntimeError("standalone_restart_admission_closed")
        handle = object()
        row = {"handle": handle, "generation": self.generation, "config": copy.deepcopy(self.cfg),
               "admission": self.native_admission, "delivery": self.delivery_admission,
               "delivery_identity": self._delivery_identity, "fd": None}
        self._restart_reservation = row
        self.native_admission.close()
        self.delivery_admission.close()
        try:
            if not self._reservation_idle():
                raise RuntimeError("standalone_restart_reservation_busy")
            try:
                row["fd"] = _try_lock(self.data / "update.lock", require_known=True)
            except OSError:
                self._restart_reservation_uncertain = True
                raise RuntimeError("standalone_restart_update_lock_unknown") from None
            if row["fd"] is None:
                raise RuntimeError("standalone_restart_update_busy")
            self._restart_update_ready(row)
            if (self.restarting or self._restart_requested(time.time())
                    or not self._reservation_config_current(row["config"]) or not self._reservation_idle()):
                raise RuntimeError("standalone_restart_reservation_busy")
            return handle
        except BaseException:
            self.release_restart(handle)
            raise

    def release_restart(self, handle):
        """Retire this exact local reservation; reopen only a proven unchanged, unstopped owner.

        Returning True means local admission reopened, never restart permission.
        Uncertain descriptor retirement keeps admission closed until owner exit.
        """
        self._reservation_owner()
        row = self._restart_reservation
        if row is None or row["handle"] is not handle:
            raise RuntimeError("standalone_restart_reservation_invalid")
        if self._restart_carrier is not None and self._restart_carrier.busy:
            raise RuntimeError("standalone_restart_transport_busy")
        if self._restart_execution_owner is not None:
            raise RuntimeError("standalone_restart_execution_busy")
        self._restart_reservation = None  # Revoke the live capability before fd retirement.
        fd, row["fd"] = row["fd"], None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                self._restart_reservation_uncertain = True
                raise RuntimeError("standalone_restart_retirement_unknown") from None
        current = (row["generation"] == self.generation and row["admission"] is self.native_admission
                   and row["delivery"] is self.delivery_admission
                   and row["delivery_identity"] is self._delivery_identity
                   and self._reservation_config_current(row["config"]))
        if not current or self._restart_requested(time.time()):
            self.restarting = True
        if current and not self.restarting and not self._restart_reservation_uncertain:
            self.native_admission.open()
            self.delivery_admission.open()
            return True
        return False

    def _restart_exchange_owner(self, handle):
        self._reservation_owner()
        row = self._restart_reservation
        if row is None or row["handle"] is not handle:
            raise RuntimeError("standalone_restart_reservation_invalid")
        if (row["generation"] != self.generation or row["admission"] is not self.native_admission
                or row["delivery"] is not self.delivery_admission
                or row["delivery_identity"] is not self._delivery_identity
                or self.restarting or self._restart_reservation_uncertain
                or self._restart_requested(time.time())
                or not self._reservation_config_current(row["config"])
                or not self._reservation_idle()
                or self.native_admission.snapshot()["open"]
                or self.delivery_admission.snapshot()["open"]):
            raise RuntimeError("standalone_restart_owner_changed")

    async def restart_exchange(self, handle, endpoint, path, raw, headers, *, deadline):
        """Borrow this live reservation for one bounded request, not restart authority.

        The caller supplies independently approved endpoint and signed request;
        it must validate the returned evidence and current permission separately.
        Cancellation waits for actual child retirement before the handle can be
        released. No request, response or execution continuation is persisted.
        """
        self._restart_exchange_owner(handle)
        if self._restart_carrier is None:
            self._restart_carrier = RestartCarrier()
        result = await self._restart_carrier.send(endpoint, path, raw, headers, deadline=deadline)
        self._restart_exchange_owner(handle)
        return result

    async def _close_restart_transport(self):
        if self._restart_execution_owner is not None:
            owner = self._restart_execution_owner
            owner.cancel()
            await owner.wait_closed()
        if self._restart_carrier is not None:
            self._restart_carrier.cancel()
            await self._restart_carrier.wait_closed()

    async def restart_execute(self, store, *, operation_envelope, approval, acceptance,
                              authority_supplier, deadline, verifier=None,
                              clock=time.time, monotonic=time.monotonic):
        """Run one live restart; authority joins its fresh read_credential callback each time."""
        from .restart_owner import execute
        return await execute(self, store, operation_envelope=operation_envelope,
                             approval=approval, acceptance=acceptance,
                             authority_supplier=authority_supplier, deadline=deadline,
                             verifier=verifier, clock=clock, monotonic=monotonic)

    def _restart_execution_check(self, owner, handle):
        if self._restart_execution_owner is not owner:
            raise RuntimeError("standalone_restart_execution_owner_changed")
        self._restart_exchange_owner(handle)
        self._restart_update_ready(self._restart_reservation)

    def _restart_support_start(self, owner, handle, *, operation_id, receipt_id,
                               start_receipt_id, started_at):
        self._restart_execution_check(owner, handle)
        if self._support_restart is not None:
            raise RuntimeError("standalone_restart_execution_spent")
        # A support cause exists only after its SPENT barrier, never for a signal/config stop.
        self._support_restart = {"operation_id": operation_id, "receipt_id": receipt_id,
                                 "start_receipt_id": start_receipt_id, "started_at": started_at}
        self.restarting = True
        if self._restart_signal_seen:
            self._support_restart = None
            raise RuntimeError("standalone_restart_owner_changed")
        return started_at

    def _restart_signal(self, _signal, _frame):
        self._restart_signal_seen = True
        self.restarting = True

    # ---------------------------------------------------- passive planning

    def _planning_owner_ready(self, expected_config, expected_generation):
        self._reservation_owner()
        if (self._planning_host_fd is None or self.restarting or self._restart_signal_seen
                or self._restart_reservation is not None or self._restart_reservation_uncertain
                or self._restart_execution_owner is not None
                or self.generation != expected_generation
                or not self._reservation_config_current(expected_config)
                or not self.native_admission.snapshot()["open"]
                or not self.delivery_admission.snapshot()["open"]
                or not self._reservation_idle()):
            raise RuntimeError("standalone_restart_planning_unavailable")
        held = os.fstat(self._planning_host_fd)
        current = os.lstat(self.data / "standalone.lock")
        if (not stat.S_ISREG(current.st_mode) or current.st_uid != os.getuid()
                or current.st_mode & 0o077 or current.st_nlink != 1
                or (held.st_dev, held.st_ino) != (current.st_dev, current.st_ino)):
            raise RuntimeError("standalone_restart_planning_unavailable")

    def _planning_controls_clear(self):
        from adapters.sdc.protocol import strict_json

        for generation in (None, self.generation):
            path = service.restart_request_path(self.root, generation)
            try:
                request = service.read_restart_request(path)
            except FileNotFoundError:
                if os.path.lexists(path):
                    raise RuntimeError("standalone_restart_planning_unavailable") from None
            else:
                if generation is not None or request["generation"] == self.generation:
                    raise RuntimeError("standalone_restart_planning_unavailable")
        # No O_CREAT: a missing lock is unknown, not evidence of an idle updater.
        fd = os.open(self.data / "update.lock", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
        try:
            held = os.fstat(fd)
            if (not stat.S_ISREG(held.st_mode) or held.st_uid != os.getuid()
                    or held.st_mode & 0o077 or held.st_nlink != 1):
                raise ValueError
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                os.lstat(self.data / UPDATE_MARKER_NAME)
            except FileNotFoundError:
                pass
            else:
                raise ValueError
            try:
                state = strict_json(safe_io.read_private_bytes(self.data / "update_state.json", 1024 * 1024))
            except FileNotFoundError:
                state = update_journal.default_state()
            if (not update_journal.valid_state(state) or state.get("_corrupt")
                    or state.get("applying") is not None or state.get("stages")):
                raise ValueError
            current = os.lstat(self.data / "update.lock")
            if (held.st_dev, held.st_ino) != (current.st_dev, current.st_ino):
                raise ValueError
        finally:
            os.close(fd)

    def _restart_planning_preflight(self, request):
        """Observe this serving owner once; no reservation, cleanup or execution authority."""
        from adapters.sdc.restart_contract import EXPECTED_FIELDS, _preflight

        try:
            fields = {"request_id", "planning_owner", "phase", "expected_generation", "expires_at", "expected"}
            now = time.time() * 1000
            if (type(request) is not dict or set(request) != fields
                    or type(request["expected"]) is not dict
                    or set(request["expected"]) != set(EXPECTED_FIELDS) - {"service_revision", "params"}
                    or request["phase"] not in ("sample", "refresh", "confirm")
                    or type(request["expires_at"]) is not int
                    or not 0 <= now < request["expires_at"] <= 2**53 - 1
                    or (request["expected_generation"] is None and request["phase"] != "sample")
                    or request["expected_generation"] not in (None, self.generation)):
                raise ValueError
            expected_config, generation = copy.deepcopy(self.cfg), self.generation
            self._planning_owner_ready(expected_config, generation)
            self._planning_controls_clear()
            self._planning_owner_ready(expected_config, generation)
            observed_at = int(time.time() * 1000)
            if observed_at >= request["expires_at"]:
                raise ValueError
            return _preflight({"schema_version": "sdc.support.restart-preflight.v1", "product": "hermes-mcs",
                **{k: request["expected"][k] for k in ("tenant", "installation", "device_id", "environment", "case_id")},
                "service_id": "mcs.standalone", "runtime_generation": generation,
                "started_at": int(self.started_at * 1000), "observed_at": observed_at, "owner_alive": True,
                "update_in_progress": False, "command_intake_in_progress": False, "restarting": False}, observed_at)
        except Exception:
            raise RuntimeError("standalone_restart_planning_unavailable") from None

    def _respond_restart_planning(self, restart_provision):
        if self.restarting or restart_provision is not None and not callable(restart_provision):
            return False
        try:
            settings = self.cfg.get("sdc")
            if type(settings) is not dict or type(settings.get("state_root")) is not str or not settings["state_root"]:
                return False
            if restart_provision is None:
                for name in ('provision-state.json', 'restart-planning.json'):
                    marker = os.stat(Path(settings['state_root']) / name, follow_symlinks=False)
                    if not stat.S_ISREG(marker.st_mode):
                        return False
            self._reservation_owner()
            from adapters.sdc import provision
            from adapters.sdc.restart_planning import respond_once
            from adapters.sdc.storage import Store

            with Store(settings["state_root"]) as store:
                if restart_provision is None:
                    provision.profile_snapshot(store, profile='restart', now_ms=int(time.time() * 1000))
                # Only local metadata is read; the injected provider is never called.
                return respond_once(store, sample=self._restart_planning_preflight,
                                    now=lambda: int(time.time() * 1000))
        except Exception:
            # An unavailable metadata response must not stop the normal Runtime.
            return False

    def _restart_requested(self, now):
        for generation in (self.generation, None):
            try:
                value = service.read_restart_request(service.restart_request_path(self.root, generation))
                if (value["generation"] == self.generation
                        and -2 <= now - value["requested_at"] <= service.STATUS_TTL):
                    return True
            except (OSError, ValueError, KeyError, TypeError, RecursionError, OverflowError):
                continue
        return False
