# Self-hosting the dashboard

The dashboard is a read-only Flask view over a SQLite result database. A production
deployment should run Gunicorn on loopback and place TLS, authentication, and any URL
prefix at a reverse proxy.

## Portable layout

One conventional layout is:

```text
/opt/vast-benchmarking/          application checkout or virtual environment
/var/lib/vast-benchmarking/      benchmarks.sqlite and durable local state
```

Keep the database outside replaceable application directories, and back it up before
upgrading or changing the schema.

## Run with Gunicorn

```bash
uv sync --extra server
uv run gunicorn \
  --workers 2 \
  --bind 127.0.0.1:8080 \
  "vast_benchmarking.web:create_app('/var/lib/vast-benchmarking/benchmarks.sqlite')"
```

The tracked files in `deploy/` are portable examples. Review their user, group, paths,
port, and environment before installing them. They are examples, not a declaration of
how any particular host is configured.

## Campaign summaries

The dashboard works with the SQLite file alone. To include provider charges
and unsuccessful attempts, place an optional `benchmarks.campaign.json` beside
`benchmarks.sqlite`. Use the same filename stem as the database and replace the
summary atomically after ingesting results. Keep it with the database backup.

The summary is a JSON object. Its `id` must match `vast.campaign` on each run.
Include `title`, ISO UTC `checked`, `cost`, `budget`, `rate_cap`, `max_machines`,
`rented`, `active`, `missing_charges` and an `attempts` array. All prices are in USD.
Each entry needs `machine_id`, `offer_id`, `instance_id`, `pool` (`cpu` or `gpu`),
`location`, `hourly_rate`, `outcome` and `cost`. Use JSON null for unposted charges.
Optional fields include the public `specs`, measured `capacity`, `charges` broken
down by `gpu`, `disk`, `bwd` and `bwu`, and `started_at` and `ended_at`. Exclude
credentials, addresses, account balances and raw provider responses.

The default page ranks the current campaign. Use `?scope=archive` for previous
results. The JSON API returns the full history by default. Append
`?scope=latest` to request just the latest campaign. Inventory rows join
profiles by instance ID so repeated rentals of one host remain separate.
The numbers reflect the saved snapshot. Page views never call the provider.

To share a view, copy the address after changing the workload, ranking or
job size. For example, `?metric=cfd-32&pool=cpu&region=na&sort=value&job=1000`
compares North American CPU rentals by steps per dollar. Runtime and cost
estimates cover steady throughput only. The inventory CSV covers all rentals
in the selected campaign, including unsuccessful starts. Each per-GPU field
lists values in CUDA index order. The run JSON retains full precision.

The source distribution includes a fallback font. A branded deployment can
supply its licensed Gotham Office bold face, Lato regular and bold faces and
official logo under `static/brand/` using the filenames in `app.css` and
`templates/base.html`. These deployment assets stay out of the packages and
worker uploads.

## Baseball trials

To enable the separate baseball view, place `benchmarks.baseball.json` beside
`benchmarks.sqlite` using the matching filename stem. Replace the snapshot
atomically. Back up both files. The dashboard reads the snapshot on each
request and never starts a solver or a rental. The endpoints are
`/baseball`, `/baseball.csv` and `/api/baseball`.

The `baseball.v1` snapshot contains UTC `checked`, USD `budget`,
`rate_cap`, `prior_vast` and `model_estimate`, plus `case` and `hosts`.
Use the [synthetic fixture](../tests/test_baseball.py) for the complete
input structure. The API returns a derived report, so preserve the input
snapshot separately.

- Record the solver version, source revision, input hashes, split-specific
  hashes and the physical time interval in `case`.
- Each host has a machine ID, state and runs. Record the actual hourly rate,
  measured capacity, public specs and posted charge when available. Leave
  charges null until the provider posts them. While an invoice is incomplete,
  set `final_charge` to false and include a UTC `billed_at` timestamp. Use `failed_setup` for earlier
  attempts on that host. Count those fees separately from the current rental.
- Each run needs its pair, rank, UTC start and end, phase durations in seconds,
  solver clock, step counts and input identifiers. Mark it checked only after
  [reviewing the raw evidence](benchmark-methodology.md#rotating-baseball).
  The web process cannot perform that offline review.
- Keep the private rental ledger, SSH endpoints and raw logs out of the snapshot.

## Reverse proxy

Proxy an HTTPS route to the loopback listener. When serving below a path prefix such as
`/benchmarks/`, forward the original scheme, host, and prefix headers so Flask generates
correct links. Restrict access at the proxy if machine inventory or pricing data should
not be public.

## Verification

After a deployment:

1. Confirm the service is running as the intended unprivileged account.
2. Check loopback `/healthz`.
3. Check the externally routed `/healthz`.
4. Load representative HTML, JavaScript, CSS, fonts, artwork, and favicon assets.
5. Confirm the accepted/stored counts against the SQLite database.
6. Verify the durable database survived the application update.

The Docker Compose dashboard is suitable for local evaluation:

```bash
docker compose up dashboard
```

It binds port `8080` on the Docker host. Add an explicit firewall or loopback-only port
mapping when external access is not intended.
