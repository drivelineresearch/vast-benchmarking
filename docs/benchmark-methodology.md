# Benchmark methodology

Vast Benchmarking answers a practical question: how much hardware can this rented
container actually use? Marketplace specifications provide context, but the dashboard
ranks measurements taken inside the container.

## Runtime contract

- The `standard` profile has a hard 540-second wall-clock budget.
- The `smoke` profile is a shorter environment and integration check.
- GPU CV uses synthetic tensors and a small convolution workload. It does not download a
  model or dataset.
- Each JSON result is portable and self-describing. SQLite normalizes that record for
  queries while retaining the raw payload.

## GPU workloads

The FP16 compute test runs matrix multiplication concurrently on every visible CUDA
device and reports aggregate TFLOP/s.

The CV test runs a synthetic convolution-shaped workload on every visible device at the
same time and reports aggregate images/s. It also records host-to-device transport,
utilization, power, temperature, and the outcome from each worker.

The GPU timer records a CUDA event every 16 operations and waits for the previous
batch. This keeps up to two batches in flight and limits the work left after the
timer expires. Older runs could spend longer draining the queue.

Aggregate GPU metrics are accepted only when every visible GPU returns its concurrent
worker result. Partial records remain inspectable, but do not enter a leaderboard.

## CPU workloads

Effective CPU cores are calculated as:

```text
min(process affinity CPUs, cgroup CPU quota)
```

The fractional value is preserved. Worker selection may round up to exercise fractional
capacity, but the reported capacity is not replaced with the host's advertised core
count.

The single-thread test runs SHA-256 with one worker. The multicore test runs SHA-256
across the container's effective concurrency. Torch matrix multiplication provides a
separate CPU compute measurement when PyTorch is installed. The `cpu` profile runs
these tests and the standard memory and disk tests without probing CUDA. Its
results can enter the corresponding CPU, memory and disk rankings.

## OpenFOAM on CPU

Use `cfd-14` or `cfd-32` to compare one case at a fixed MPI rank count. Each run
builds a synthetic 100 × 100 × 100 cell lid-driven cavity. OpenFOAM v2406 runs
`blockMesh`, partitions with Scotch through `decomposePar`, then runs double-precision
`pimpleFoam` with Open MPI. The case uses Euler time integration, two outer
correctors, two pressure correctors, one non-orthogonal correction and GAMG with
agglomeration caching off. It requires 32-bit labels and 64-bit scalars.

The host times each completed step with a monotonic clock as OpenFOAM prints
`ExecutionTime`. The first two steps warm up the solver. Throughput equals
36,000 divided by the elapsed seconds for the next ten steps. Dividing that
rate by the historical hourly price gives steps per dollar. Mesh generation and
decomposition have separate timings. The JSON includes the case file hash,
solver build and individual timed steps.

The worker counts distinct socket and core pairs inside Linux CPU affinity and
checks the cgroup quota, including visible parent limits on cgroup v2. An
undersized allocation returns a partial result. The worker uses one OpenMP
thread per rank and leaves placement to the OS. A missing solver, wrong mesh,
wrong rank count, incomplete pressure solve sequence, non-finite output or
timeout also excludes a run. The default budget is 540 seconds.

Compare hosts within a rank count. These rankings stay separate from the
general hardware score. The stationary laminar case exercises pressure solves
and communication. It omits turbulence models, sliding interfaces, field
writes and competing cases. Time a representative production mesh before
estimating a full campaign or deciding how many cases to pack on a host.

## Rotating baseball

The optional Baseball CFD page compares a rotating four-seam backspin case
from Driveline CFD. The standard CLI profiles use the synthetic cavity.
An operator with the original mesh runs the baseball study separately. No
mesh, private case files or remote credentials ship with this package.

The first study uses the WSU four-seam case, the transition model
`kOmegaSSTLM`, Euler time integration and a rotating AMI interface. Each
fresh run starts from matching field and mesh hashes. The Scotch partition
count changes between 14 and 32 MPI ranks. The worker checks the resolved
mesh, case dictionaries, OpenFOAM 2406.260127 build and rank count. It records
one monotonic wall time per command, including process startup and final I/O.

1. Partition with `decomposePar -force`.
2. Initialize with `potentialFoam -parallel -writephi`.
3. Solve the full timed interval with `pimpleFoam -parallel`.
4. Reconstruct the last written time with `reconstructPar -latestTime`.

The worker starts at 32 ranks and reverses the order on each repeat, up to
three pairs. It uses one OpenMP thread per MPI rank and leaves binding to
the operating system. Keep the matching logs and force history. Verify every
step, eight pressure solves per step, finite force records and successful
reconstruction before marking a run checked. A shorter local smoke test
cannot qualify as a full run. The mesh passed the default check but had
additional geometry warnings and failures. This study measures compute cost
and timing only. It makes no claim about forces or flight accuracy.

Case time sums the four phases. Case cost multiplies those seconds by the
historical hourly rate including disk and divides by 3,600. Rental charges
also include setup, common checks, idle time and transfers. Only matched
pairs enter medians. A missing partner leaves a trial visible in the log.
Once both machines have a complete pair, the page compares their median
times and costs separately at each rank count. The differences use unrounded
values. The two machines can run at different times and under different
background loads, so those gaps describe the observed rentals.
Throughput gain divides median 14-rank time by median 32-rank time. The
per-machine sign test compares the two timings in each pair and omits
ties. Its exact two-sided p-value uses equal odds under the null. The
Clopper-Pearson interval covers the chance that 32 ranks finish sooner,
conditional on unequal times. Both assume independent pairs. Reusing a
host can violate that assumption, and the small sample limits precision.

## Memory and disk

The memory tests report NumPy copy, fill, and scale bandwidth. They measure sustained
array movement in the container, not DIMM specifications.

The disk test performs sequential writes with `fsync` and cache-advised reads on the
selected path. Filesystem, mount, cache behavior, and remote storage can affect the
result. Compare disk results only when the tested paths are operationally similar.

## Acceptance and history

- A complete run must satisfy the schema and required workload checks.
- A GPU run is partial when any visible device worker is missing.
- Each ranking uses the newest complete run that measured that workload on the
  machine. A CPU-only run can update CPU, memory and disk results while the
  previous GPU measurements stay in the GPU rankings.
- History marks a complete run as superseded once newer runs cover all its rankings.
- Failures and incompatible attempts can be annotated without receiving a performance
  rating.

## Rankings and value

Raw category metrics are authoritative. The accepted category leader is 100%. Each
other machine receives:

```text
percent of best = machine metric / leader metric × 100
performance per dollar = machine metric / historical hourly rate
```

Performance per dollar is meaningful only within one metric category. It does not make
images/s, TFLOP/s, GB/s, or distinct workload families interchangeable.

Rental price is captured at benchmark time. It is historical context, not a live offer
or a promise that the machine can still be rented at that rate.

The price chart marks a machine as efficient when no other machine delivers at
least as much throughput for less, or greater throughput for the same price.
Sorting leaves each speed bar relative to the fastest machine in the selected
workload and filters.

For a fixed number of synthetic images, divide the image count by images per
second and by 3,600, then multiply by the hourly rate. For cavity steps, divide
the step count by steps per hour and multiply by the hourly rate. These
steady-state estimates exclude setup, idle time and network charges. The
inventory lists the actual charges separately when available. The 32 / 14
ratio uses completed tests on the same rented instance. A step-time range
describes within-run variation. Independent trials are needed to estimate
between-run uncertainty.

## Reproducibility limits

Treat close results as estimates rather than permanent hardware truths. Provider load,
clock behavior, thermals, container limits, driver/runtime combinations, and storage
topology can move a result. Record the benchmark version, profile, image, machine ID,
offer ID, instance ID, timestamp, and raw JSON when making a consequential comparison.
