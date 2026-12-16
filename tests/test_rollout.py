"""The rollout engine, its HTTP API and the worker that advances it.

The fake store and a controlled clock: `advance()` moves time, `passes(n)` runs n worker
passes, so an install takes exactly as long as the store says and no wall time is spent.
"""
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
