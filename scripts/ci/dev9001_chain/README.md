# Offline 9001 isolation rehearsal

Use a disposable Linux test host with local Docker, cgroup v2, accessible loop
devices, user namespaces and a separate, shared ext4 filesystem for scratch data.
The direct volume guard uses SYS_ADMIN and publishes mounts under the new random
scratch directory. The caller must be an unprivileged owner of that parent and
have permission to use the local engine. Never use a live registry, an existing
workspace directory or an application data directory as scratch space.

Only the ordinary Python tests run in CI. The integration command below is
manual. It creates temporary PG16 databases, operating system identities inside
containers, real 3 GiB sparse filesystems with UID quotas, a supervisor, a private
alert inbox, and two HTTPS names on loopback inside a network namespace. The
runner uses existing images by digest with no pulls, no host listeners, no live
credentials and no external model. The browser receives only the fixture files,
programs, web assets and private sockets it needs.

## Inputs

Run at the repository root using Python 3.11 with assertions enabled. Put that
interpreter and Node 22 on PATH. Set CI_VENV to the absolute path of the
disposable uv-based test environment that provides the API and pinned numerical
dependencies. Install the frontend Playwright dependencies and Chromium in the
operator cache. The host needs bubblewrap, Nginx, OpenSSL and util-linux.
The Tg option requires the exact model and example entitlement policy hashes
checked in chain-pg.sh. The example policy only applies inside the disposable
database.

WEB points to the frozen three-bundle release for app.dev.test and agent.dev.test
on 9001 built at revision 7dc6b407. The runner verifies the trusted manifest
hash and every asset. Refresh the pins in run.py after an independent review if
the portal changes. MEDIA_PARENT is a canonical path to the scratch parent.
BROWSER_CPUS is a taskset CPU list for the client, proxy and router.

## HTTP development run on the original IP

For an explicitly selected HTTP build, use the candidate checkout and the independently recorded SHA-256 of its three-bundle manifest. Add `--http-dev --web-sha256 "$WEB_SHA256"` to both commands below. The HTTPS fixture can also use `--web-sha256` with current builds. Without either flag the original frozen HTTPS inputs still apply.

The HTTP runner creates a disconnected container using the local pinned
PostgreSQL base and the same system tools and browser mounts as the HTTPS
runner. It adds `114.214.255.154/32` only on that container's loopback
device, drops capabilities and runs the browser, router and Nginx as the
invoking user. The browser receives no TLS exception or DNS rule. There are
no published ports or changes to host networking. The 20-owner HTTP run
also checks that a neighbouring account cannot reuse a valid page cookie
together with its page key. Preserve the full temporary media preflight,
including quota reserves and the independent manager checks.

For the 20-owner HTTP browser run with `--pooled --stack-cpus 8`, use
`--worker-cores "$STACK_CORES"` to pin the API, PG and RF to eight distinct
physical cores on one NUMA node. Keep the client cores separate. The
four Chromium processes share the same login and prediction barriers.
The runner verifies the candidate's RF variables, eight login permits and
18 ordinary blocking threads. Compare cold preparation, entry and portal
Tg HTTP P95 to 30 s, 2 s and 5 s respectively. A successful functional
run alone does not establish the latency targets.

Run the native shared RF test separately with a fresh process and PG16.

```bash
PYTHONPATH=backend:. python ops/openscience-per-user-dev/dev9001/verify_runtime_rf.py --http-dev --twenty
```

Each wave has ten nine-property portal requests and ten delegated M3 Tg
requests. Reverse the roles for the second wave. Tool request latency
starts after delegation. This check exercises the native Unix listeners,
independent of Chromium, the workspace supervisor and M4 generation.

## Order of execution

Start with the two-user run. Continue to the separate 20-user run only after
the first process exits successfully, including teardown.

```bash
set -e
python -Bu scripts/ci/dev9001_chain/run.py --media-parent "$MEDIA_PARENT" \
  --web "$WEB" --cpus "$BROWSER_CPUS" --tg
python -Bu scripts/ci/dev9001_chain/run.py --media-parent "$MEDIA_PARENT" \
  --web "$WEB" --cpus "$BROWSER_CPUS" --tg --twenty --pooled --stack-cpus 8
```

The pair exercises an outstanding ticket, disabled membership binding, live
page rejection, re-enable, global closure, drain and cold backup after writes.
It restores both archives into a new registry with fresh filesystem UUIDs.
It checks ownership, modes, paths, hashes, rotated credentials, old grants and
fresh writes. This only covers small, quiescent fixture trees. The 96 MiB
archive limit, local temporary directory and test-only cutover are unsuitable
for a live backup or disaster recovery procedure.

The larger run creates 20 users and a non-enabled control. Login POSTs pause
inside their original documents until all are ready. The timer starts at
release, excluding the synthetic wait. Timing summaries use the nearest rank.
The runner requires positive overlap in both login and prediction requests,
380 directed cross-page denials, 380 cross-session denials, checks of adjacent
Tg grants, 20 distinct live instances and zero starts for the control. After
revocation it checks the remaining 19 owners and reads each same-name file
directly from its registered volume. It does not restore 20 archives.

The default combined CPU quota for the larger run is six cores. Eight is an
explicit comparison option. Both runs use eight numeric workers and twelve
waiting places. The pooled variant enables the normal app, auth and service
database pools. PG16, the portal API, authority and RF share a container here.
Pool and queue peaks are sampled. Intervals in the timing report can overlap.

## Scope and cleanup

The portal includes the real authentication and prediction routes in a test
ASGI application. Browser code explicitly submits the metered prediction,
updates the owner's real OpenScience session title and writes a receipt.
Additional grant checks in tg.py belong to the test fixture. These checks
cannot certify production endpoint enforcement, assistant tool delegation,
model-generated conversation, in-flight cancellation or a live 9001 cutover.

A successful run must show matching ticket counts, clean PG shutdown and final
resource removal. On failure wait for Linux and Docker cleanup. If the runner
reports retained directories, preserve the registry and volume manifest for
reconciliation. Never recursively delete a directory with live mounts or use
engine-wide prune operations. The runner deliberately retains scratch storage
when it cannot confirm that consumers and guards are gone.

## Assistant rehearsal

The separate `--assistant` mode uses the same temporary HTTPS names, login,
workspace manager and disks. With this option `--tg` provides the numeric model
and metering. The prediction starts inside a real assistant turn. The portal
does not submit a second prediction or restore disks in this mode. Both the
normal router and the ticket authority keep this integration off by default.
The extra migration under `openscience-dev` is restricted to the disposable
database and must stay outside platform migrations.

Preload the pinned native gateway and model worker images, the reviewed local
Qwen2.5-7B-Instruct directory and the NVIDIA container runtime. The station
checks the full UUID for idle capacity and pins CPU cores 48 through 51 for
the worker. Select other cores for the browser. The weight directory must be
a canonical absolute path. Never provide a remote provider key or a live DSN.

```bash
set -e
python -Bu scripts/ci/dev9001_chain/run.py --media-parent "$MEDIA_PARENT" \
  --web "$WEB" --cpus "$BROWSER_CPUS" --tg --assistant \
  --gpu "$GPU_UUID" --weights "$WEIGHTS"
python -Bu scripts/ci/dev9001_chain/run.py --media-parent "$MEDIA_PARENT" \
  --web "$WEB" --cpus "$BROWSER_CPUS" --tg --assistant \
  --gpu "$GPU_UUID" --weights "$WEIGHTS" --twenty --pooled --stack-cpus 8
```

The second run is conditional on all pair checks and cleanup passing. Its
extra portal member has no assistant binding. Each participating browser sends
a short question and then a polymer Tg prompt via the composer. Each wave
checks stored user text, the final rendered answer, a different owner's session
returning 404, and the expected number of foreground inference calls. The
prediction must match the requested structure, native tool arguments, unit,
value, and an independent serial reference. Only this property and the public
two-to-21-carbon test inputs are admitted. The local model still selects the
tool and property. Its schema exposes a literal `$current` reference to the
single explicit structure in that message. The authority resolves this before
emitting the native call and never corrects a mismatched structure. The
workspace shares the summary title computation within a single turn. Any
model queue rejection for capacity fails the exercise, including background
work. The model worker uses one stream for
the pair and up to two for twenty. The router allows two or eight RF calls,
respectively. These are limits. Count actual overlap separately.

### HTTP browser checks and evidence limits

The HTTP runner covers portal logins, workspace preparation, isolation,
revocation, recovery and RF. It rejects `--assistant` and cannot start
local inference. The original offline model rehearsal uses HTTPS only.

`dev9001_http_browser.test.mjs` uses intercepted browser requests to
check same-origin frame selection, chat navigation and the active composer's
Stop button. It exercises the UI contract without sending a model request.
`assistant_gate.py` can audit archived HTTP rehearsal logs independently.
Its pair and twenty modes require complete provider evidence. Entry mode
only checks login, entry and shutdown. Synthetic fixtures never qualify
as proof of inference, cancellation or sustained load.

### HTTPS stream interruption and reconciliation

Only after both timing waves, abort an in-progress response using the native
session stop request. Match the same foreground request to the provider's
non-EOS interruption and PG accounting. For two further checks the observer
delays forwarding real response headers to keep the available M4 slots busy.
Cancel one waiting turn, then revoke the next waiting member's binding. The
rejected turns must produce no model dispatch or ledger row. Confirm the other
authorized sessions and let the retained responses finish. The timing waves
exclude these controlled holds.

Read the first visible text and final answer timestamps relative to the
trusted submit click. A missing observation stays null. Header latency does
not count as visible text. Verify M3 owner, login, generation, session, turn,
call and arguments against the usage settlement. Match the input and output
token counts of every model request, including auxiliary title generation, with
the private SQLite receipts. Running jobs that are interrupted can still use
tokens. The harness does not certify an external provider, live migration,
RF saturation, durable compute job cancellation or the other native tools.

## Shared RF admission and sustained traffic

Run these opt-in exercises on the same isolated station after the assistant
rehearsal. Each command builds and removes its own disposable environment.
The second command requires a successful mixed run including teardown.

```bash
set -e
common=(--media-parent "$MEDIA_PARENT" --web "$WEB" --cpus "$BROWSER_CPUS"
        --tg --assistant --gpu "$GPU_UUID" --weights "$WEIGHTS"
        --twenty --pooled --stack-cpus 8)
python -Bu scripts/ci/dev9001_chain/run.py "${common[@]}" --mixed
python -Bu scripts/ci/dev9001_chain/run.py "${common[@]}" --soak
```

Only this offline profile connects the two authenticated ASGI listeners to
one PredictionQueue before metering. Each portal browser submits its own
authenticated HTTP request with its own handoff and CSRF token. The assistant
path starts in the visible composer and goes through M4, the delegated M3
gateway and the native prediction endpoint. The regular M3 admission queue
is bypassed in this profile so there is exactly one shared FIFO. The eight
processes share the API and PostgreSQL container's eight-CPU quota.

The first wave submits six assistant and fourteen portal predictions together.
Report actual tree traversal overlap separately from admission and request
latency. The dual wave starts both a portal POST and a composer submission
per owner at the same barrier, with no retries or inter-channel pacing.
Measure same-owner browser overlap through the final visible answer and
account for actual RF intervals separately. The controlled wave holds
four assistant and four portal workers at a
barrier before tree traversal. Confirm twelve distinct owners are waiting.
Stop B using the assistant abort endpoint and K using the portal queue DELETE.
Disable A's binding while the workers are held. Verify all three leave before
dispatch and never appear in the usage ledger. Verify retained FIFO order.
Release the eight workers together. Each must complete a real tree inside
the common interval. G pauses after 80 percent of its trees, then a portal
DELETE interrupts the worker before the remaining trees. Verify one rejected
task, one interrupted execution, released reservation, no returned prediction
and exactly one settlement. All other submitted values must match the pinned
Tg references. Barrier and cancellation waits are excluded from tree timings.
The deliberately stalled wave cannot measure normal throughput.

The soak starts with three same-session turns per user. The two follow-ups
omit the assigned word. Check the expected word, absence of other users'
words, the rendered answer, immutable history and a neighbor's 404 response.
Then sample all 20 users every three seconds for 30 minutes. Each of 12,000
samples must validate login and grants, list sessions and reread the original
conversation. Missed deadlines, failed reads and foreign responses count
against the fixed denominator. After 5, 15 and 25 minutes, add twenty portal
and twenty assistant predictions concurrently with those reads. Every user
uses both channels. Recheck revocation at the end. Reconcile actual
model token receipts and metered operations before disposal.

These checks cover a private test queue and a cooperative cancellation point
in one forest. They do not certify continuous eight-core occupancy, arbitrary
job interruption, an external provider, or a deployed 9001 configuration.
Keep raw logs and per-request evidence private. The latter is removed with
the disposable database. Only publish aggregate measurements.

To compare public schema validation overhead, run the same mixed command
again with `--catalog`. This optional variant pins the catalog validator in
the private API process to the disposable database on /m2pg. It uses the
existing twenty-owner catalog batching and pipelined queries, including the
shared row-lock path for authorizing prediction starts. Role, transaction,
per-owner tier, handoff and generation checks remain mandatory. The default
run leaves these options unset. Repeat the same options for the soak. Report the variants
separately, retaining all failed waves and the original resource budget.

In the disposable catalog trial, group schema probes of the same shape
by relation and keep per-relation ACL and role checks. Pipeline billing
registration and function permissions with the table checks. Retrieve
billing columns in relation and attribute order. A successful batch
says nothing about membership, which must still be read for each caller. The optional
`--parallel-metering` profile for mixed and soak enables independent
execution events in both collectors and the fresh portal RF HTTP task
write path. Retries still serialize on the existing idempotency path.
`NEXPOLY_CAPACITY20_RF_START` reuses one owner-bound checkout across
fresh reservation, submission and start acknowledgements. Each transition
keeps its own commit, with transaction-local owner binding restored after
commit. Cancellation waits for the durable state before cleanup. This
profile also limits concurrent portal password checks to eight. After
compute, use a new owner-bound transaction to read the frozen policy,
verify the result and settle. Wait for its commit and return the checkout
before revalidating the workspace for delivery. The request observation
reflects a final denial even if the underlying operation already settled. Use the
same switches throughout a series. They are off by default.

The shared API process limits blocking AnyIO work to 24 concurrent calls
before database checkout. Use 18 ordinary slots. Delivery and queue control
try four dedicated slots, then two shared with post-dispatch rechecks, then
the ordinary pool. Post-dispatch rechecks try ordinary capacity first and
then the two shared slots. Initial checks and polling use ordinary capacity.
The portal still allows 12 simultaneous checks, up to 10 ordinary.
With the 40-call framework default, the auth pool
can exceed its 32 waiting positions while physical connections are busy or
being reset. This limit applies to both mixed and sustained modes. Keep
the original browser submission pattern, 24/8/8 app/auth/service pool sizes
and three-second checkout timeout. Check each pool for zero request errors.

A warm model can reach native admission before the same user's portal
prediction finishes. In this private gate a single signed assistant request
can wait up to 15 seconds for its own login's portal POST to release the
owner ticket. It holds no FIFO place, worker or billing reservation during
that wait. Check the original grant on the wait loop and again on dispatch.
Report the independent same-owner wait count and maximum separately from
the shared FIFO. A second follower, a different login or a duplicate portal
request still cannot obtain a second owner ticket. Nothing retries the POST.

## Shared split execution and additional portal profiles

In the offline mixed profile the admission gate now passes its live ticket
to the native split predictor. The same queue admits up to 20 owners with
ten initial dispatch places and eight numeric permits. Once all numeric
permits are occupied, new arrivals stay in the cancellable FIFO. First
feature dispatch and the return of a numeric permit both wake eligible
waiters. Returning a permit waits for the actual worker call to finish. The original
owner stays registered through settlement and response delivery. Recheck
the login and workspace before first compute and after any permit wait.
The native service still checks the account tier. Poll queued grants once
per second. Report HTTP elapsed times separately from FIFO, initial checks,
worker overlap, same-owner wait and the rest of the request.

In the catalog trial the portal checks the common schema in the same
owner-bound app transaction before taking a login lock. At most twelve
concurrent such checks may borrow app connections. The tier read takes a
fresh snapshot with the user and login locked. Every role and owner,
including after a wait, retains its own identity and grant checks.

For the dual-channel acceptance sequence, redirect private logs and run
the independent checks below. Use the base `common` array above. Supply
the same twelve physical CPUs for all three runs as described under
peak login below. The gate needs the station's final
cleanup line. Inspect the summaries before progressing, including any
predictions above the per-wave P95 target.

```bash
set -eu
umask 077
chain=scripts/ci/dev9001_chain
extra=(--worker-cores "$WORKER_CORES" --catalog --parallel-metering)
run_checked() {
  local mode="$1"
  shift
  python -Bu "$chain/run.py" "${common[@]}" "${extra[@]}" "$@" >"$LOG_DIR/$mode.log" 2>&1
  python "$chain/dual_gate.py" --mode "$mode" "$LOG_DIR/$mode.log"
}
run_checked mixed --mixed
run_checked smoke --soak --business --smoke
run_checked business --soak --business
```

Use the same nearest-rank P95 for each unpaced wave. Require 5 seconds
for portal Tg, 45 seconds for first assistant tool text and 60 seconds for
the complete answer with a 120-second maximum. Require 20 simultaneous
same-owner browser request pairs in each dual wave. The controlled wave
uses the measured common computation interval, per-tree interruption,
cancellation, revocation, foreign-access checks and PG reconciliation.
Keep it out of the unpaced latency statistics. For each of the 13 regular
routes, at most floor(N / 20) requests may exceed 2 seconds. Subtract the
measured burst counts by route and owner, and show the burst timings
separately. Keep raw logs private.

In the mixed profile, acquire a portal check slot before offloading the
blocking work. Of the twelve slots, allow at most ten for ordinary
checks so final delivery and cancellation can still make progress.
Keep the synchronous catalog reader bound as a second guard. Every dispatch and final delivery still runs a live check.
`PASS RF phases` retains the original intervals. In the optimized portal
path, dispatch to start now includes wake, worker admission, catalog
validation, grant checks and loop resumption. The interval after compute
includes completion of the execution event, frozen policy and settlement,
response construction, final grant, delivery and terminal observations.
Use `settle_start_settled` for the time from scheduling the settlement
through commit and checkout return. `delivered_ended` starts after the
last ASGI body send returns. Neither is the full browser request time.
Keep per-stage percentiles separate.

Run the independent nine-property profile in a fresh disposable station.

```bash
python -Bu scripts/ci/dev9001_chain/run.py "${common[@]}" "${extra[@]}" --soak --nine
```

Both the business and nine-property profiles start with sixty assistant chat turns. The business
profile exercises 13 portal request types, 20 users every three seconds for
30 minutes and 60 additional requests every five minutes starting at minute
zero. At minutes 5, 15 and 25 start the dual scenario including its session
setup. These times describe scheduling. Use browser timestamps to assess
actual overlap. The one-minute smoke profile has one extra load wave and
one dual scenario. Reject incomplete or wrong-owner responses, including
errors embedded in successful overview responses. Verify final KET files,
revisions, standardization tasks and prediction usage in PostgreSQL. Only
synthetic fixtures are created in the disposable database.

### Combined thirty-minute business and nine-property rehearsal

Run one fresh station with the same resource limits and `common`, `extra`
and `chain` variables above. Keep both logs in a private directory.

```bash
set -euo pipefail
umask 077
python -Bu "$chain/run.py" "${common[@]}" "${extra[@]}" --soak --business-nine \
    >"$LOG_DIR/business-nine.log" 2>&1
python "$chain/business_nine_gate.py" "$LOG_DIR/business-nine.log" \
    >"$LOG_DIR/business-nine.gate.json"
```

This full-length profile keeps all 600 scheduled ticks, 12,000 regular
business requests, six bursts of 60 and the dual Tg bursts at elapsed
minutes 5, 15 and 25. Each owner submits three turns in the same chat
at minutes 3, 13 and 23, returning to it after working in other sessions.
Each chat wave starts a 20-owner nine-property wave on the first successful
foreground model response. Check actual browser network intervals, require
all 20 predictions to be in flight together and at least 19 to intersect a
foreground model stream. This measures overlap during ongoing work.
The separate login and click profile still checks entry at the actual click.

Use the existing business, dual Tg, chat and revocation limits. Each
nine-property wave must meet the 8-second P95 and verify all 180 values.
Reconcile 120 dual-channel Tg tasks plus 60 nine-property tasks against
180 settlements and 660 property executions. Each member must have nine
charges and no held reservations. Check the disabled control, owner-scoped
records, full shutdown and removal of test resources. A shortened
business smoke run cannot select this profile.

The independent nine-property run uses the pinned five oligomers. Run
three simultaneous 20-user waves for Tg and six for all nine properties,
without retries. Verify all 1,140 raw numbers, the nine frozen model
digests, deployed bundle unit metadata, task and execution records,
settlements and final quotas. Measure worker overlap from real intervals.
Do not infer numeric saturation from overlapping HTTP requests.

The mixed test process also enables `RF_PREDICTION_REUSE_IPC_POLYNOMIAL=1`.
With the pinned RDKit 2023.09.1 layout, AvgIpc and Ipc use the same graph
polynomial within one molecule. Keep the original summation order and
descriptor positions. Check bit equality of all 210 features before a
timed run. No vectors or values are reused between requests or users.
The setting is off by default outside this disposable profile.

### Login, entry, portal prediction and the foreground model

Use the same isolated station prerequisites and `common` arguments above.
Give Chromium enough CPU for up to 81 independent contexts. For the
nine-property joint runs (rounds 2 and 3) use four Chromium instances
within that same CPU set. Assign members round-robin by their immutable
fixture order, five per instance, and use a fresh browser context for
every login. Include the unauthorized control on the first instance.
Require 21/20/20/20 contexts with the supplemental wave. Do not split
the 20-user launch barriers, entry observers, RF or model infrastructure.
Keep the single-browser results separate when comparing client timings.
Other scenarios, including overload, retain one browser instance. Keep the
PG/API/RF CPU quota, model configuration and eight numeric workers fixed.
Run one station at a time. Retain its private log until shutdown, aggregation
and independent acceptance checks finish.

For the peak-login test, add `--worker-cores "$WORKER_CORES"` to
`common`. Supply twelve distinct physical CPU IDs on one NUMA node,
separate from the browser. The first eight are shared by PG, API and
the eight RF processes. After starting the workers, restrict the API loop
and its new threads to the first of these CPUs. During login, only the
password check temporarily uses the other seven shared CPUs, restoring
the worker mask before returning to the database. Keep the eight-login
limit and Argon2 parameters fixed. The last four CPUs serve the model process. Keep the CPU quota and placement unchanged for overload.
Only use CPU IDs verified on the host. The disposable twenty-owner fixture
reserves new instances under the lifecycle lock before starting them
under their owner locks. It checks disk headroom on every admission using
a dedicated offline read-only probe. Warm re-entry still verifies the
current container, mount and generation.

```bash
set -eu
umask 077
for round in 1 2 3; do
  python -Bu scripts/ci/dev9001_chain/run.py "${common[@]}" \
    --soak --catalog --parallel-metering --nine --joint-round "$round" --joint-extra \
    >"$LOG_DIR/joint-$round.log" 2>&1
done
python scripts/ci/dev9001_chain/joint_gate.py "$LOG_DIR"/joint-{1,2,3}.log
```

For three nine-property rounds, use the following sequence in place of
the Tg / nine / nine sequence above. Inputs 2 and 3 rotate the same five
reference structures across owners. Keep all settings and code fixed.
The repeated input group must use a new station. Preserve raw instant
timings and misses even when the independent supplemental wave passes.

```bash
set -euo pipefail
umask 077
chain=scripts/ci/dev9001_chain
fixtures=(2 3 2)
for i in 0 1 2; do
  python -Bu "$chain/run.py" "${common[@]}" --soak --catalog --parallel-metering \
    --nine --joint-round "${fixtures[i]}" --joint-extra >"$LOG_DIR/nine-$i.log" 2>&1
done
python "$chain/joint_gate.py" --all-nine "$LOG_DIR"/nine-{0,1,2}.log
```

Check all eight delivery subintervals in each portal wave. The total
`response_checked` covers admission to the worker, application checkout
and owner binding, catalog validation, authorization checkout, login
and handoff binding, membership read, transaction cleanup and event loop
resumption. A delivery can shorten the time spent gathering catalog readers.
It cannot join an in-progress validation or reuse any earlier decision.
The delivery audit preserves `response_final_worker` and splits it into
portal admission, the initial AnyIO checkpoint, thread capacity and entry
to the worker. If all eligible groups are busy, take whichever returns
first and cancel the remaining waits. In `final_routes`, reserved counts
both the four dedicated slots and the two shared with dispatch. The other
18 are ordinary. Queued requests are subsets of these counts. For each
owner, `delivery_samples` keeps the individual components of the same
request together. Percentiles of separate components cannot be added.
The entry and dequeue measurements include shared thread admission.
In the disposable nine-property profile with parallel metering, `prepare_ms`
splits the interval from dequeue authorization to feature calculation into
observation, fresh membership, durable metering, validation, reservation
and dispatch, worker entry and native preparation. The first two share
a thread dispatch and an application checkout. Commit the observation
and rebind the owner before the fresh membership transaction. Complete
metering and the terminal observation in order on one worker after successful
delivery, keeping separate transactions and joining on cancellation.
For already admitted
requests with a valid specification, use the reservation's own replay
checks. Keep the original preliminary lookup for legacy specifications.

Only after these rounds pass should the 40/80 rehearsal run. Its first
minute now checks all 13 regular routes, dual Tg overlap and tool latency
before the first baseline request.

For an independent diagnostic, use another clean station with the same
inputs. Keep it separate from the three acceptance logs.

```bash
python -Bu "$chain/run.py" "${common[@]}" --soak --catalog --parallel-metering \
  --nine --joint-round 2 --joint-extra --joint-continuous >"$LOG_DIR/continuous.log" 2>&1
```

With `--joint-continuous`, use fixture 2 or 3. The first three waves
remain unchanged. On the fourth login, start RF and model traffic with
the login cohort, without the supplemental offsets. Each owner submits
four consecutive nine-property requests using fresh IDs and the same
frozen input. After validating each complete result, include its request
ID in `X-Dev9001-Previous-Prediction` on the next authenticated POST.
Before a new admission the disposable gate verifies the owner, login,
handoff, successful delivery and actual release of the preceding ticket.
It can wait up to eight seconds outside the FIFO for pending cleanup.
Keep all fresh checks, accounting and server-side ordering assertions.
No extra status GET or POST retry is needed. Measure the network gap as
response end to JSON completion, validation and browser dispatch to the
next fetch, then fetch to network request start. Report time awaiting
server release separately, inside the next request.
Count a click only within a real HTTP
interval. Exclude gaps and record foreground model intervals separately.
Sequence numbers 1–4 name each owner's submissions, not synchronized
waves. Reconcile 140 portal requests, 20 delegated Tg calls, 1,280 property
executions and eight charges per owner. Verify that each prior request
ended before its owner's next admission. The diagnostic has no authority
to satisfy the single-request criterion. Both joint gates reject it.

Each round begins from zero residents. Twenty model clients create distinct
history markers, then a fresh cohort logs in for first entry and return.
The return check opens the saved conversation and verifies its visible answer.
For instant entry a new cohort clicks at the first hit-testable signed-in
button. Login POST, assistant submissions and portal RF start together in
the raw instant wave. The supplemental wave uses another 20 independent
logins, the same portal inputs and fresh operation IDs. In this supplemental
wave only, start two longer foreground questions with login. Submit the
other eighteen after the first successful foreground response headers.
Keep the actual model click, headers, release and uncovered intervals in
`Joint streams`. The raw instant wave starts all twenty answers as before.

For nine properties, observe the marked GET for the current login's own
session list after successful prewarm authorization. Ignore other sidebar
reads. `Joint prewarm` records anonymous network times for login, ticket,
exchange, authorization and that history GET, then the frame's array
validation, editable input, postMessage, parent receipt and, for immediate
entry, the first hit-testable button and trusted click. For each exchange,
retain only bounded, named durations from the observed offline router.
Separate redemption, attachment, final authorization, transport and total.
The attachment includes the supervisor RPC and binding. Within the RPC,
record the initial lock and registry load, inspection, layout, disk,
mount, quota, readiness, generation reload, readback, grant and other
time. Instance and storage are subtotals. An interim recheck can run
during attachment and must not be added to the outer span. Private
timing headers contain no identities and are never an authorization hint.

Use marked history headers or independent timers to release supplemental
predictions.
On the first marked history response, launch immediately. If no response
has arrived 700 ms after observing authorization, use a per-owner fallback.
Only a fallback starting a new burst can wait for a second distinct
eligibility signal (100 ms, or 700 ms when only one authorization was seen).
That owner's own history can end the wait but cannot form a pair.
Release later eligible owners
individually, up to ten early releases total. Start all remaining requests
450 ms after the first release. If four or more distinct owners have
been released within the first 300 ms, extend that span to 550 ms.
At 80 ms before the deadline, use successfully observed entry checks
in arrival order to fill any remaining places in the first eight. Mark
those releases as authorized. Preserve the ten early owner limit and
one final deadline regardless of missing checks. A delayed timer cannot
move the deadline. Only release events count toward the extension, regardless of the RF
pool state or result. Record each early signal, the number of
authorizations at the first signal, the wait and whether a pair formed.
An eleventh distinct eligible owner before that deadline releases the
whole remaining batch immediately. Record the triggering index and signal
time separately. Duplicates do not count. Use separate authenticated
portal sessions. Record the
authorization, history timing, login-prepared notification, release reason,
fetch, network interval, button and click. Neither the login-prepared
notification nor the clicks or RF responses control the schedule.
The raw instant wave only observes the same events.

Only in the disposable, isolated nine-property profile, return numeric
permits to existing waiters in FIFO order. The shared queue stops new
dispatch at full occupancy. Otherwise it fills up to eight preparation places
as feature calls start, without revoking any dispatched work. With the
pinned RDKit version and native descriptor identity checks, the three
neighbouring EState reductions use the atom indices computed by the first
descriptor on this fresh molecule only. No cross-request cache is used. Keep all eight hard permits, the twenty owner
tickets and fresh reauthorization after a wait. Measure queue, preparation,
permit wait and browser latency together to detect delays moving upstream.

Only for an existing twenty-owner 9001 generation, protect read-only Docker
pair inspection with the owner's command and probe locks, reloading the
registry and checking generation under the lifecycle lock before reuse or
recovery. Keep storage, layout, health, quota and authorization checks.
Load fixed manager modules before competing for the lifecycle lock. For
an already running pair in the disposable station, verify the live relay
peer against the inspected PID and UID/GID on each Unix connection before
sending either readiness GET. Fail closed on a conflicting identity. A
transient relay failure still requires the original fixture probe.
The edge may gzip its fixed main JavaScript bundle at startup. Login
responses and private content are excluded.
For Tg, keep the first session-list response plus 300 ms
and submit the second group 700 ms later. Require a measured network peak of twenty
in both waves. Neither clicks nor responses wait for the other traffic.

The first wave uses real delegated assistant Tg calls. Other model turns
check per-owner code words in persisted and rendered text. Twenty portal
session reads repeat every three seconds. Report the full fetch latency
and use only network requestStart through responseEnd for click overlap.
A foreground stream begins at successful upstream headers and ends at
release, including final delivery and settlement. Queue time and background
titles are excluded. The local provider has two slots. Separately measure
numeric worker overlap with model streams and delegated RF work on the
same host. Only aggregate values and anonymous indices belong in reports.

Require the joint gate to pass before proceeding. It uses per-wave P95
limits of 30 s cold login, 10 s resident login, 2 s entry and routine
reads, 5 s portal Tg and 8 s nine-property prediction. The assistant first
text limits are 45 s for delegated Tg and 30 s for ordinary questions.
Complete answers must meet P95 60 s and max 120 s. Require each click to
have its own portal request and a foreground model stream at least 19
times out of 20 per wave. A separate successful supplemental wave may cover
a lack of overlap during raw instant entry. Preserve both results and apply
all other checks to the original wave too. Each run also verifies grants,
owner identity, tool calls, numeric values, quota, accounting and revocation.

### Read overload and recovery

After passing the three-round joint check, start a fresh station.

```bash
python -Bu scripts/ci/dev9001_chain/run.py "${common[@]}" \
  --soak --catalog --parallel-metering --business --smoke --overload \
  >"$LOG_DIR/overload.log" 2>&1
```

This profile reuses the one-minute business test's verified logins and
records. Each of 20 owners issues two or four concurrent reads. The three
pressure waves cover mixed reads, overview and library list. Enforce actual
network overlap of 40 or 80 and P95 limits of 4 s and 7 s. This measures
in-flight HTTP requests, including gateway and application queues. It
does not measure concurrent SQL execution. Before each level, take three
20-read baseline waves. Immediately after load, repeat that mix at the
three-second cadence until two consecutive P95 values meet the largest
baseline P95 with 20% jitter allowance capped at 2 s. Recovery must finish
within 60 s. Check failures before increasing load. Keep the raw logs local.

For an isolated comparison, `--auth-pool 16` on a mixed or soak run changes
the temporary API authorization pool from 8 to 16 connections. App and
service pool bounds stay 24 and 8. The temporary database keeps its original
160 connection limit. Pass the same option to the joint gate. Never combine
rounds using different pool sizes or promote a diagnostic run into a pass
for another configuration.

### Controlled saturation probe

In the controlled mixed wave with explicit CPU placement, only the first
eight forest traversals pin each worker to a distinct CPU within the same
eight-core set. They synchronize immediately before the tree loop. Neither
the initial wait nor the cancellation barrier counts as computation.
Restore each worker's original CPU mask on return, interruption or error.
Require at least one complete tree per worker inside the common interval.
The unpaced and joint runs have no such barrier or per-worker pinning.

### First numeric permit in the nine-property rehearsal

With the disposable nine-property and parallel-metering switches and the
isolated billing policy, transfer returned numeric permits directly to
waiting callers in FIFO order. A caller that waited must still release the
permit before rechecking permission. The eight-permit bound covers feature
extraction and every forest. The synchronous portal path keeps one ordinary
worker token from the committed start transition through native prediction.
It releases database connections between the two calls and waits for any
in-progress worker before cancellation cleanup.
