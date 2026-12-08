# Local Opik traces

This stack uses the official [Opik 2.4.1](https://github.com/comet-ml/opik/releases/tag/2.4.1)
Compose deployment at commit `fcf1dd88f342ff71f74d2d815c85b1f4745aa9c2` with a local overlay.
The UI is [http://127.0.0.1:5173](http://127.0.0.1:5173), and the SDK API URL is
`http://127.0.0.1:5173/api/`. No account or API key is required.

Run from the application repository root:

```sh
python3 scripts/start_opik.py up
python3 scripts/start_opik.py health
python3 scripts/start_opik.py status
python3 scripts/start_opik.py logs
python3 scripts/start_opik.py stop
```

`health` checks the UI, backend dependency readiness and an actual trace-list query.
It exits nonzero when the database cannot serve traces, even if the liveness endpoint
still responds. `status` also shows each container's health state.

The launcher defaults to the separate `colima-opik` Docker context and never changes the
active context. Override it with `--docker-context NAME` or `OPIK_DOCKER_CONTEXT` for
Docker Desktop or another existing daemon. It explicitly selects the official base file,
avoiding upstream's optional port-mapping override. Only `127.0.0.1:5173` is published;
MySQL, Redis, ClickHouse, ZooKeeper, MinIO and the Java backend remain on the private
Compose network. Python evaluation, demo-data, guardrails and OpenTelemetry collectors
are not started. This is a local development deployment, not a public production service.

The dedicated Colima profile has 2 CPUs, 4 GiB RAM and a 20 GiB disk. ClickHouse has a
2 GiB memory limit; its earlier 1400 MiB limit caused database query failures after
sustained operation. The seven service limits add up to approximately 4.36 GiB, above
the VM's RAM: these are individual ceilings, not reservations. The 4 GiB VM is sufficient
for the measured light workload, but inspect actual usage and VM headroom before increasing
load. Server usage reports are disabled. Check current container usage with:

```sh
docker --context colima-opik stats --no-stream
```

Stop the stack when unused; to release the VM's memory too, use `colima stop opik`.
Restart with:

```sh
colima start opik --cpu 2 --memory 4 --disk 20 --activate=false --ssh-agent=false --ssh-config=false
python3 scripts/start_opik.py up
```

Data stays in named Docker volumes under the `deepsearch-opik` Compose project. Stopping
containers or the VM preserves it. Avoid `down --volumes` or deleting the Colima profile
unless you intend to delete those traces.

## Recreate the tooling

The official checkout and optional Compose executable live outside this repository,
under `../../opik/` (relative to this repository). These commands recreate the checkout:

```sh
git clone --depth 1 --branch 2.4.1 --single-branch https://github.com/comet-ml/opik.git ../../opik/vendor
```

An existing Docker Compose plugin or `docker-compose` executable is sufficient. The
current Mac uses the official standalone Compose v5.8.1 Darwin arm64 executable at
`../../opik/bin/docker-compose`, verified against its published SHA256:
`775ddf9cfad37b21a29dd83707481d3806c2a83ed2139bc5f19543857d341d81`.
Download it from the [Docker Compose release](https://github.com/docker/compose/releases/tag/v5.8.1)
and verify its checksum before marking it executable. The launcher also accepts
`--compose-binary /absolute/path` and `--vendor /absolute/path`.

The application exports through a standard-library REST client; no Opik SDK dependency
is required. It sends complete trace/span records with persisted UUIDv7 IDs because
Opik upserts replace the complete record. If adding an SDK integration, avoid immediate
`.end()`/`.update()` with batched creates; see the official
[batching guidance](https://www.comet.com/docs/opik/reference/python-sdk/troubleshooting/batching-and-updates).
Use a bounded flush timeout during worker shutdown and keep telemetry outside Temporal's
workflow sandbox.

## Native operations dashboard

From the repository root, using the application's Python environment:

```sh
python3 scripts/setup_opik_dashboard.py --backfill
python3 scripts/setup_opik_dashboard.py --check
```

The first command backfills available local task evidence, flushes for up to 30
seconds, and creates or updates **DeepSearch 运行看板**. Without `--backfill`, setup
only reconciles the dashboard. It reads the existing Opik URL, project, workspace,
and API key settings and never prints credentials. `--check` is read-only and
exits nonzero for a missing or changed managed dashboard; remaining export records
also cause `--backfill` to exit nonzero so delivery can be retried.

Only dashboards marked `managedBy=deepsearch-operating-dashboard` are updated;
same-name user dashboards and other dashboards are preserved. The printed URL
opens the native dashboard. The final explanation widget defines the completion and
task-level repair-recovery denominators. Costs are estimates across project spans,
including background work; this development project's charts also include tests.
