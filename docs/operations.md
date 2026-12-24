# Operations

What to do when something is wrong, before an upgrade, and once a month. Commands run in the
repository's directory on the host.

## Watch the engine itself

The engine pages about everything else, so something else must watch the engine. The
repository has the rules for a Prometheus that scrapes it:

1. Add the two jobs of [monitoring/scrape.example.yml](../monitoring/scrape.example.yml)
   (the API needs `secrets/metrics_token`; the worker is only reachable on the Docker
   network).
2. Load [monitoring/aiops-engine.rules.yml](../monitoring/aiops-engine.rules.yml).
   `make check-rules` validates and unit-tests it.
3. Route alerts with `team="aiops"` to a receiver that does **not** go through the engine:
   e-mail, or Alertmanager's own Telegram receiver.

| Alert | What it means | First look |
|---|---|---|
| `AiopsEngineDown` | The API or the worker cannot be scraped | `make ps`, `make logs SERVICE=worker` |
| `AiopsNotificationsStuck` | A message has had no outcome for 15 minutes | `make logs SERVICE=n8n`; is Telegram reachable from the host? |
| `AiopsNotificationsFailing` | The channel refused messages; they are sent again for half an hour | The `error` in the incident's notification (`GET /api/v1/incidents/{id}`), `make telegram-test` |
| `AiopsNotificationsGivenUp` | Nobody was told, and nobody will be | Read the incidents, repair the channel, then `make requeue` (below) |
| `AiopsDeadLetters` | A message's retries ran out | `make requeue` lists them |
| `AiopsOutboxStuck` | Incidents are stored, but the worker does not get them | Redis: `make logs SERVICE=redis` |
| `AiopsAnalysisSlow` | The model is down, or slower than the alerts come in | The model host; pages are not affected |
| `AiopsAlertsRejected` | Alertmanager sent an alert the engine cannot read | The API log line `malformed alerts rejected` names the field |
| `AiopsPagesHeldBack` | An alert storm: later pages arrived without sound | The chat; raise `AIOPS_PAGE_BURST_LIMIT` if that was wrong |

## Retry what was given up

```bash
make requeue                                         # the dead letters, newest first
make requeue REQUEUE_ARGS="notification <id>"        # send one failed notification again
make requeue REQUEUE_ARGS="incident <id>"            # repeat a failed or missing analysis
make requeue REQUEUE_ARGS="clear-dead"               # once they are dealt with
```

The IDs are in the incident (`GET /api/v1/incidents/{id}`). Every retry leaves a line in the
incident's timeline.

## Backups

`make backup` writes both databases (incidents, and n8n with its encrypted credentials) to
`backups/<UTC time>/`, readable for you only, and keeps the newest 14 (`BACKUP_KEEP`). Run it
from cron, and copy the directory to another machine:

```cron
15 3 * * *  cd /path/to/aiops-n8n-incident-engine && make backup && make backup-check
```

`make backup-check` restores the newest one into throwaway databases, counts the rows and
drops them again; it does not touch the stack's data.

**Not in the backup:** `./secrets`. Keep it elsewhere, apart from the dumps: without
`n8n_encryption_key` the credentials in n8n's dump cannot be read (`make n8n-setup` writes
them anew from the secrets). Redis is not in it either; it only holds messages on their way.

`make restore` (or `make restore BACKUP=backups/<time>`) **replaces** both databases after
asking, runs the migrations and starts the services again. Incidents that were waiting for
an analysis when the backup was made need `make requeue REQUEUE_ARGS="incident <id>"`.

## Upgrade and roll back

```bash
make backup backup-check
docker image tag aiops-n8n-incident-engine:local aiops-n8n-incident-engine:previous
git pull && make up smoke
```

To go back to the version before:

1. If the upgrade brought migrations, undo them while the new image is still there. The
   revision to go back to is the newest file in `src/aiops/migrations/versions` of the old
   version:

   ```bash
   docker compose stop api worker
   docker compose run --rm migrate alembic downgrade <revision>
   ```

2. Check out the old version and start the old image without building:

   ```bash
   git checkout <old tag>
   docker image tag aiops-n8n-incident-engine:previous aiops-n8n-incident-engine:local
   docker compose up --detach --no-build --wait
   ```

A downgrade drops what only the new schema can hold (each migration's `downgrade` says
what). When in doubt, restore the backup instead.

PostgreSQL's major version is part of the data directory: a new major needs a dump and a
restore into a fresh volume, not a new image tag.

## Several workers

`docker compose up --detach --scale worker=2` works: messages, outbox rows and stuck
notifications are each taken by one replica. Two things are per process and so add up: the
limit on alert deliveries (per API replica), and the count of pages in a storm, which may be
off by one when two workers page in the same instant.
