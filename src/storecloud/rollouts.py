"""Software rollouts: one decision to bring a set of freezers to one version
(docs/features/remote-software-installation.md).

State lives in memory, shared by the HTTP API and the background worker within one app
instance and guarded by a lock (FastAPI sync handlers run in a threadpool while the worker
thread advances the rollout). A restart may leave the list empty; no recovery is needed.
"""
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx

from storecloud.storeapi import StoreApi, StoreApiError

log = logging.getLogger(__name__)

# Per-freezer states of a rollout, in the order they are reached.
PENDING = "pending"
SENT = "sent"
DOWNLOADING = "downloading"
INSTALLING = "installing"
INSTALLED = "installed"

# Rollout states.
RUNNING = "running"
COMPLETED = "completed"

# The store API's `install.state` mapped onto ours.
_STORE_STATES = {"downloading": DOWNLOADING, "installing": INSTALLING, "installed": INSTALLED}


class RolloutError(Exception):
    """The rollout is refused; `status` is the HTTP status the API answers with."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


@dataclass
class RolloutFreezer:
    freezer_id: str
    state: str = PENDING


@dataclass
class Rollout:
    id: int
    version: str
    state: str
    created_at: float
    freezers: list[RolloutFreezer] = field(default_factory=list)
    finished_at: float | None = None

    def snapshot(self) -> "Rollout":
        """A copy safe to read outside the lock."""
        return Rollout(id=self.id, version=self.version, state=self.state, created_at=self.created_at,
                       finished_at=self.finished_at,
                       freezers=[RolloutFreezer(f.freezer_id, f.state) for f in self.freezers])


class RolloutEngine:
    """The rollouts of one app instance. `api` and `clock` are injected; the worker advances them."""

    def __init__(self, api: StoreApi, clock: Callable[[], float]):
        self.api, self.clock = api, clock
        self.lock = threading.RLock()
        self.rollouts: list[Rollout] = []
        self._next_id = 1

    # -- the HTTP API of the service ---------------------------------------------------

    def create(self, version: str, freezer_ids: list[str] | None = None) -> Rollout:
        """Start a rollout. Raises `RolloutError` when it is refused.

        Default `freezer_ids`: every freezer not on `version` yet, in the store's order.
        """
        with self.lock:
            if any(r.state == RUNNING for r in self.rollouts):
                raise RolloutError(409, "another rollout is running")
            try:
                installable = {s.version for s in self.api.software()}
                states = self.api.freezers()
            except (StoreApiError, httpx.TransportError) as error:
                # An error answer, or the store is unreachable at transport level: the
                # documented 502 ("the store API cannot be read while starting the rollout").
                raise RolloutError(502, str(error)) from error
            if version not in installable:
                raise RolloutError(404, f"software {version} cannot be installed")
            by_id = {f.id: f for f in states}
            if freezer_ids is None:
                chosen = [f.id for f in states if f.software_version != version]
            else:
                if not freezer_ids:
                    # An empty list is refused rather than treated as a no-op rollout that
                    # briefly blocks a real one with 409: ask for the default set instead.
                    raise RolloutError(422, "freezer_ids must not be empty")
                unknown = [fid for fid in freezer_ids if fid not in by_id]
                if unknown:
                    raise RolloutError(422, f"unknown freezer(s): {', '.join(unknown)}")
                chosen = list(freezer_ids)
            rollout = Rollout(id=self._next_id, version=version, state=RUNNING, created_at=self.clock(),
                              freezers=[RolloutFreezer(freezer_id) for freezer_id in chosen])
            self._next_id += 1
            self.rollouts.append(rollout)
            return rollout.snapshot()

    def list(self) -> list[Rollout]:
        """Every rollout, newest first (highest id first)."""
        with self.lock:
            return [r.snapshot() for r in sorted(self.rollouts, key=lambda r: r.id, reverse=True)]

    def get(self, rollout_id: int) -> Rollout | None:
        with self.lock:
            rollout = next((r for r in self.rollouts if r.id == rollout_id), None)
            return rollout.snapshot() if rollout else None

    # -- background advancement --------------------------------------------------------

    def advance(self) -> None:
        """One pass: drive the active rollout's freezers toward `installed`."""
        with self.lock:
            rollout = next((r for r in self.rollouts if r.state == RUNNING), None)
            if rollout is None:
                return
            try:
                states = {f.id: f for f in self.api.freezers()}
            except StoreApiError as error:
                log.warning("rollout %s: cannot read the store: %s", rollout.id, error)
                return
            for entry in rollout.freezers:
                if entry.state != INSTALLED:
                    self._advance_freezer(rollout, entry, states.get(entry.freezer_id))
            if all(f.state == INSTALLED for f in rollout.freezers):
                rollout.state = COMPLETED
                rollout.finished_at = self.clock()
                log.info("rollout %s to %s completed", rollout.id, rollout.version)

    def _advance_freezer(self, rollout: Rollout, entry: RolloutFreezer, freezer) -> None:
        if freezer is None:
            return
        install = freezer.install
        ours_in_flight = (install is not None and install.version == rollout.version
                          and install.state in ("downloading", "installing"))
        if entry.state == PENDING:
            if freezer.software_version == rollout.version:
                entry.state = INSTALLED
            elif ours_in_flight:
                entry.state = SENT   # our install is already under way: follow it
            else:
                self._send_install(rollout, entry)
            return
        # Sent or later: follow the store's install of our version, and recover to `pending`
        # (so the next pass resends) when it fails or the store is busy with another version.
        if freezer.software_version == rollout.version:
            entry.state = INSTALLED
        elif install is not None and install.version == rollout.version:
            if install.state == "failed":
                entry.state = PENDING   # the store gave up on our version: send it again
            else:
                entry.state = _STORE_STATES.get(install.state, entry.state)
        elif install is None or install.state not in ("downloading", "installing"):
            # Nothing is installing (none, another version that ended, or a failed one):
            # go back to pending so the next pass sends ours.
            entry.state = PENDING

    def _send_install(self, rollout: Rollout, entry: RolloutFreezer) -> None:
        try:
            self.api.install(entry.freezer_id, rollout.version)
            entry.state = SENT
        except StoreApiError as error:
            if error.code == "already_installed":
                entry.state = INSTALLED
            elif error.code == "install_in_progress":
                entry.state = SENT   # follow the running install from the next pass
            else:
                log.warning("rollout %s: install on %s failed: %s", rollout.id, entry.freezer_id, error)
