"""The rollout engine, its HTTP API and the worker that advances it.

The fake store and a controlled clock: `advance()` moves time, `passes(n)` runs n worker
passes, so an install takes exactly as long as the store says and no wall time is spent.

The failure paths the fake store never produces (a store-reported `failed` install, an
install of a different version already in progress) are driven through `StubStoreApi`.
"""
from datetime import UTC, datetime

import httpx
import pytest
from fastapi.testclient import TestClient

from storecloud.app import create_app
from storecloud.config import Settings
from storecloud.rollouts import RolloutEngine, RolloutError
from storecloud.storeapi import FreezerState, Install, Software, StoreApiError

DOWNLOAD = 12.0   # the fake store's default: seconds spent downloading
INSTALL = 8.0     # ... and installing
NEW = "2.0.0"


def passes(worker, clock, count=1, step=0.0):
    for _ in range(count):
        if step:
            clock.advance(step)
        worker.run_once()


def create(client, **body):
    return client.post("/rollouts", json={"version": NEW} | body)


# -- creating a rollout ----------------------------------------------------------------


def test_default_covers_every_freezer_not_on_the_version(worker, client):
    rollout = create(client).json()
    assert rollout["state"] == "running" and rollout["finished_at"] is None
    assert rollout["version"] == NEW
    assert [f["freezer_id"] for f in rollout["freezers"]] == [f"frys-{n:02d}" for n in range(1, 11)]
    assert {f["state"] for f in rollout["freezers"]} == {"pending"}


def test_explicit_freezers_keep_the_order_given(worker, client):
    rollout = create(client, freezer_ids=["frys-04", "frys-02"]).json()
    assert [f["freezer_id"] for f in rollout["freezers"]] == ["frys-04", "frys-02"]


def test_freezers_already_on_the_version_are_left_out_by_default(worker, client, clock):
    first = create(client, freezer_ids=["frys-01"]).json()
    passes(worker, clock, count=1, step=0.0)                       # send
    passes(worker, clock, count=1, step=DOWNLOAD + INSTALL + 1)    # finish
    assert client.get(f"/rollouts/{first['id']}").json()["state"] == "completed"
    rollout = create(client).json()
    assert "frys-01" not in {f["freezer_id"] for f in rollout["freezers"]}
    assert len(rollout["freezers"]) == 9


def test_refused_requests(worker, client):
    assert create(client, version="9.9.9").status_code == 404
    assert create(client, freezer_ids=["frys-99"]).status_code == 422
    assert client.post("/rollouts", json={}).status_code == 422
    assert client.get("/rollouts/999").status_code == 404
    assert client.get("/rollouts").json() == []


def test_an_empty_freezer_list_is_refused(worker, client):
    # An explicit [] is not a no-op rollout; it is refused so it cannot briefly block a real one.
    response = create(client, freezer_ids=[])
    assert response.status_code == 422
    assert client.get("/rollouts").json() == []


def test_an_unreachable_store_when_starting_a_rollout_is_a_502():
    class UnreachableStoreApi:
        def software(self):
            raise httpx.ConnectError("cannot connect")

        def freezers(self):                     # pragma: no cover - software() fails first
            return []

    engine = RolloutEngine(UnreachableStoreApi(), clock=lambda: 0.0)
    with pytest.raises(RolloutError) as raised:
        engine.create(NEW)
    assert raised.value.status == 502


def test_an_unreachable_store_is_a_502_on_the_http_api():
    class UnreachableStoreApi:
        def software(self):
            raise httpx.ConnectError("cannot connect")

        def freezers(self):                     # pragma: no cover - software() fails first
            return []

    app = create_app(Settings(_env_file=None, database_url="sqlite://"),
                     store_api=UnreachableStoreApi(), clock=lambda: 0.0, background=False)
    with TestClient(app) as client:
        assert client.post("/rollouts", json={"version": NEW}).status_code == 502


def test_one_rollout_at_a_time(worker, client):
    create(client, freezer_ids=["frys-01"])
    assert create(client).status_code == 409


def test_newest_first(worker, client, clock):
    first = create(client, freezer_ids=["frys-01"]).json()
    passes(worker, clock, count=1, step=0.0)
    passes(worker, clock, count=1, step=DOWNLOAD + INSTALL + 1)
    second = create(client, freezer_ids=["frys-02"]).json()
    assert [r["id"] for r in client.get("/rollouts").json()] == [second["id"], first["id"]]


# -- the state machine of one freezer --------------------------------------------------


def test_a_freezer_moves_pending_sent_downloading_installing_installed(worker, client, clock):
    rollout_id = create(client, freezer_ids=["frys-01"]).json()["id"]

    def state():
        return client.get(f"/rollouts/{rollout_id}").json()["freezers"][0]["state"]

    assert state() == "pending"

    worker.run_once()                       # the install command is sent
    assert state() == "sent"

    passes(worker, clock, count=1, step=DOWNLOAD / 2)
    assert state() == "downloading"

    passes(worker, clock, count=1, step=DOWNLOAD / 2 + 1)
    assert state() == "installing"

    passes(worker, clock, count=1, step=INSTALL + 1)
    assert state() == "installed"

    rollout = client.get(f"/rollouts/{rollout_id}").json()
    assert rollout["state"] == "completed" and rollout["finished_at"] is not None


def test_every_freezer_is_sent_an_install_and_ends_installed(worker, client, store, clock):
    rollout_id = create(client).json()["id"]
    worker.run_once()
    assert {i.version for i in store.all_installs()} == {NEW}
    passes(worker, clock, count=1, step=DOWNLOAD + INSTALL + 1)
    rollout = client.get(f"/rollouts/{rollout_id}").json()
    assert rollout["state"] == "completed"
    assert {f["state"] for f in rollout["freezers"]} == {"installed"}
    assert {f.software_version for f in store.freezer_states()} == {NEW}


# -- recovery from a store install that is not progressing our version (R1) ------------
#
# The fake store always installs successfully, so these two failure paths are driven
# through a stub store the test controls: a store-reported `failed` install for the
# rollout version, and a different version already installing when the rollout starts.


class StubStoreApi:
    """The StoreApi surface the engine uses, with the freezers the test drives.

    `install()` behaves like the store API (refuses while another install is in progress,
    refuses a version already running, otherwise starts a `downloading` install). The test
    then uses `report()` to set the store's latest install to any version and state (e.g.
    `failed`, or an install of another version still `installing`) and `finish()` to let
    the current install complete.
    """

    def __init__(self, clock, versions=(NEW,), current=None):
        self.clock = clock
        self._software = [Software(version=v, released="2026-01-01", notes="") for v in versions]
        self._versions = dict(current or {"frys-01": "1.4.2"})
        self._installs: dict[str, Install] = {}
        self.install_calls: list[tuple[str, str]] = []
        self._seq = 0

    def software(self) -> list[Software]:
        return list(self._software)

    def freezers(self) -> list[FreezerState]:
        return [FreezerState(
            id=fid, name=fid, online=True, last_seen=datetime.fromtimestamp(self.clock(), UTC),
            software_version=version, temperature_c=-18.0, setpoint_c=-18.0, door_open=False,
            defrosting=False, install=self._installs.get(fid))
            for fid, version in self._versions.items()]

    def install(self, freezer_id: str, version: str) -> Install:
        self.install_calls.append((freezer_id, version))
        current = self._installs.get(freezer_id)
        if current is not None and current.state in ("downloading", "installing"):
            raise StoreApiError(409, "install_in_progress", f"{freezer_id} is already installing.")
        if self._versions[freezer_id] == version:
            raise StoreApiError(409, "already_installed", f"{freezer_id} already runs {version}.")
        return self._store(freezer_id, version, "downloading")

    def report(self, freezer_id: str, version: str, state: str) -> Install:
        """The store's latest install for the freezer, in the given version and state."""
        return self._store(freezer_id, version, state)

    def finish(self, freezer_id: str) -> Install:
        """The freezer's current install completes: it now runs that version."""
        install = self._installs[freezer_id]
        install.state, install.progress_pct = "installed", 100
        install.finished_at = datetime.fromtimestamp(self.clock(), UTC)
        self._versions[freezer_id] = install.version
        return install

    def _store(self, freezer_id: str, version: str, state: str) -> Install:
        self._seq += 1
        install = Install(id=f"inst-{self._seq:04d}", freezer_id=freezer_id, version=version, state=state,
                          progress_pct=0, started_at=datetime.fromtimestamp(self.clock(), UTC))
        self._installs[freezer_id] = install
        return install


def _freezer_state(engine, rollout_id=1, index=0):
    return engine.get(rollout_id).freezers[index].state


def test_a_store_reported_failed_install_is_resent_and_the_rollout_completes(clock):
    api = StubStoreApi(clock)
    engine = RolloutEngine(api, clock)
    engine.create(NEW)
    engine.advance()
    assert _freezer_state(engine) == "sent"
    assert api.install_calls == [("frys-01", NEW)]

    api.report("frys-01", NEW, "failed")      # the store reports our install failed
    engine.advance()
    assert _freezer_state(engine) == "pending"

    engine.advance()                          # a failed matching install is sent again
    assert api.install_calls == [("frys-01", NEW), ("frys-01", NEW)]
    assert _freezer_state(engine) == "sent"

    api.finish("frys-01")                     # the store now completes the install
    engine.advance()
    rollout = engine.get(1)
    assert rollout.state == "completed" and rollout.finished_at is not None
    assert rollout.freezers[0].state == "installed"


def test_a_different_version_install_in_progress_recovers_and_the_rollout_completes(clock):
    api = StubStoreApi(clock)
    api.report("frys-01", "1.5.0", "installing")   # another version is installing as we start
    engine = RolloutEngine(api, clock)
    engine.create(NEW)

    engine.advance()                          # install_in_progress -> follow it, do not resend
    assert _freezer_state(engine) == "sent"
    assert api.install_calls == [("frys-01", NEW)]

    engine.advance()                          # still installing: wait, do not wedge or resend
    assert _freezer_state(engine) == "sent"
    assert api.install_calls == [("frys-01", NEW)]

    api.finish("frys-01")                     # the other install ends; the freezer runs 1.5.0
    engine.advance()
    assert _freezer_state(engine) == "pending"

    engine.advance()                          # our version is sent again
    assert api.install_calls == [("frys-01", NEW), ("frys-01", NEW)]
    assert _freezer_state(engine) == "sent"

    api.finish("frys-01")
    engine.advance()
    rollout = engine.get(1)
    assert rollout.state == "completed"
    assert rollout.freezers[0].state == "installed"
