# Software rollouts

A **rollout** is one operator decision to bring a set of freezers to one software
version. The service carries it out in the background: it sends each freezer an
install command through the store API and follows the store's install to the end.
One rollout runs at a time.

This is the feature asked for in
[`features/remote-software-installation.md`](features/remote-software-installation.md);
this page describes how the service implements it.

## Operator flow

1. **See what is installed.** The dashboard shows the software version of every
   freezer on its card, and the installable versions in the rollout form.
2. **Pick a version.** The form lists the versions from `GET /software`. The first
   listed version is selected by default.
3. **Pick freezers.** Every freezer not already on the chosen version is selected by
   default. The operator can tick or untick freezers. If all are unticked, the request
   is sent without `freezer_ids`, so the service applies its own default again.
4. **Start the rollout.** The dashboard posts the choice and follows the rollout: each
   freezer moves through `pending` → `sent` → `downloading` → `installing` →
   `installed`, and the view refreshes every three seconds.

## Per-freezer states

The state of one freezer within a rollout. `downloading`, `installing` and `installed`
are the store API's own `install.state` values
([`store-api.md`](store-api.md#software)); the others belong to the rollout engine.

| State | Meaning |
|---|---|
| `pending` | Not sent yet, or an earlier install did not take and the command will be sent again. |
| `sent` | The install command was accepted by the store; the freezer has not reported progress yet or the store is already installing this version. |
| `downloading` | The freezer is fetching the software. |
| `installing` | The freezer is installing and restarting. |
| `installed` | Done. The freezer runs the rollout's version. |

Each pass of the background worker drives the active rollout's freezers one step:

- A `pending` freezer is left alone when it already runs the version (it becomes
  `installed`), follows a matching install already under way (it becomes `sent`), and
  is otherwise sent an install command. The store answering `already_installed` sets it
  to `installed`; `install_in_progress` sets it to `sent`.
- From `sent` on, the freezer follows the store's install of that version. If the store
  reports no install and the freezer is not on the version, the command did not take
  and the freezer returns to `pending` to be sent again.

## Rollout state

A rollout is `running` from creation until every freezer is `installed`, at which point
it becomes `completed` and `finished_at` is set. Only a `running` rollout blocks a new
one.

## In-memory state and restarts

Rollouts live in memory, shared by the HTTP API and the background worker of one app
instance and guarded by a lock. They are not written to the database, which is the
deliberate exception to the rule that state survives a restart
([`architecture.md`](architecture.md#design-rules)):

- After a service restart the rollout list may be **empty**. Interrupted rollouts are
  not resumed and their history is not restored.
- A restart never undoes software already installed on a freezer: the installed version
  lives in the store, not in this service, and the freezer list still shows it.

## HTTP API of the service

These calls are added to the service's API ([`architecture.md`](architecture.md#http-api-of-the-service)):

| Call | Returns |
|---|---|
| `GET /software` | Installable software, as listed by the store API |
| `GET /freezers`, `GET /freezers/{id}` | Include each freezer's `software_version` |
| `POST /rollouts` | Starts a rollout, `201` with the rollout |
| `GET /rollouts` | Every rollout, newest first |
| `GET /rollouts/{id}` | One rollout, or `404` |

### POST /rollouts

```json
{"version": "2.0.0", "freezer_ids": ["frys-01", "frys-02"]}
```

Only `version` is required. Without `freezer_ids`, every freezer not on `version` is
chosen, in the store's order. An explicit list is taken as given, in that order; an
empty list (`[]`) is refused with `422` rather than starting a no-op rollout. The
call answers at once with `201`; the background worker carries the rollout out.

```json
{
  "id": 1,
  "version": "2.0.0",
  "state": "running",
  "created_at": "2026-11-20T09:16:00Z",
  "finished_at": null,
  "freezers": [
    {"freezer_id": "frys-01", "state": "installed"},
    {"freezer_id": "frys-03", "state": "pending"}
  ]
}
```

`GET /rollouts` and `GET /rollouts/{id}` return the same shape; `GET /rollouts` sorts by
id, highest first (newest first).

### Refusals

| Status | When |
|---|---|
| `404` | The version is not in `GET /software`, or `GET /rollouts/{id}` names an unknown rollout |
| `409` | Another rollout is already `running` |
| `422` | A `freezer_ids` list is empty or names an unknown freezer, or the body is missing or malformed |
| `502` | The store API cannot be read while starting the rollout |
