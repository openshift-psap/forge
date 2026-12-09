# Praxis STREAMED loadtest — configuration knobs reference

Source: the "Settings & errors by concurrency" tab of
`praxis-streamed-loadtest-report.html` (campaign 20–30 Nov 2026, cluster
`my-cluster.ibm.rhperfscale.org`, RHOAI 3.6.0-ea.2, STREAMED ext_proc,
`gpt-4o-openai`, prompt 100 / output 500, sim TTFT 1s / ITL 30ms, 300s per
level). Every "why" below is grounded in
[`maas-praxis-500-ext-proc-overflow.md`](maas-praxis-500-ext-proc-overflow.md)
(Findings 1–6) unless marked *best guess*.

Purpose: describe what each knob touched in the cluster, why it was moved, and
the values used per concurrency level — as the basis for making them forge
`ag_praxis` knobs. Each section leads with the **set** command and the
**verify** check (what proves the configured value is actually in effect),
then gives the context. A gap analysis of what forge already controls is at
the end.

**Verification principle (applies to every knob).** Never trust the object you
patched — read what the data plane actually runs. Envoy-side settings are
verified against the gateway's live `config_dump` (the CR / annotation only
*requests* a change; silent fallbacks and no-op merges exist). AuthPolicy
changes are verified against the *generated* AuthConfigs in `kuadrant-system`,
which are what Authorino evaluates. Every verify step below has a config check
(what is in effect) and, where possible, a runtime check (what the load
observes).

## The request path (where the knobs sit)

```
GuideLLM pods ──► Envoy gateway (openshift-ingress, istio-proxy)
                    ├─ ext_proc: payload-pre-processing-extproc   ──► pod #1 (odh-praxis-extproc)
                    ├─ ext_proc: payload-processing-extproc       ──► pod #2 (odh-praxis-extproc)
                    ├─ kuadrant wasm shim (in-process filter)
                    │    ├─ Check RPC ──► kuadrant-auth-service cluster ──► Authorino (kuadrant-system)
                    │    │                   └─ metadata: apiKeyValidation / subscription-info ──► maas-api ──► Postgres
                    │    └─ ratelimit-check-service ──► Limitador (kuadrant-system)
                    └─ inference-pool-* cluster ──► sim model pods (kserve)
```

All circuit-breaker and HTTP/2 settings below live **inside the gateway's Envoy
configuration** (clusters as listed), not on the Praxis/Authorino processes —
the report states this explicitly. "Cluster names are the Envoy upstreams."
"Envoy configuration" means the runtime config of the gateway pods' Envoy
process, assembled by istiod from the Gateway API objects plus EnvoyFilter CRs
— readable via `config_dump` from inside the gateway pod (Envoy admin on
`localhost:15000`; no curl in the container, use `pilot-agent request GET …`).

## Values used, per concurrency level

| Setting | c=100 | c=500 | c=1000 | c=2000 | c=3000 | c=5000 ic |
|---|---|---|---|---|---|---|
| ext_proc response `processing_mode` | STREAMED | STREAMED | STREAMED | STREAMED | STREAMED | STREAMED |
| ext_proc CB — `max_connections` / `max_pending_requests` / `max_requests` (both payload clusters) | 1024 | 1024 | 1024 | 2048 | 10500 | 10500 |
| `http2.max_concurrent_streams` (both payload clusters) | 1024 | 1024 | 1024 | 2048 | 2048 | 2048 |
| `kuadrant-auth-service` CB — all three fields | — | — | — | 2048 | 10500 | 10500 |
| WASM `auth-service` timeout | — | 2s | 2s | 5s | 5s | 5s |
| Authorino cache TTL | — | 3600s | 3600s | 3600s | 3600s | 3600s |
| Authorino replicas | — | — | — | — | 2 | 4 |
| Authorino cache pre-warm | — | — | — | — | c=1 (8 reqs) | c=10 then c=80, 2 pods |
| maas-api `DB_MAX_OPEN_CONNS` / `DB_MAX_IDLE_CONNS` | — | — | — | 100 / 25 | 100 / 25 | 100 / 25 |
| Postgres `POSTGRESQL_MAX_CONNECTIONS` | — | — | — | 200 | 200 | 200 |
| rhods-operator / ai-gateway-operator replicas | 0 | 0 | 0 | 0 | 0 | 0 |
| maas-controller replicas | — | 0 | 0 | 0 | 0 | 0 |
| ai-gateway-controller / odh-model-controller replicas | — | — | — | 0 | 0 | 0 |

"—" = not changed for that level (platform default in effect). All CB values
move together per cluster: the report shows one value per level, applied to
`max_connections`, `max_pending_requests` and `max_requests` alike.

---

## 1. Envoy — ext_proc response `processing_mode` = STREAMED

**How to set it.** On builds after ai-gateway-controller PRs #249/#250 (the
report's cluster):

```sh
oc annotate maastenantconfig default-tenant -n models-as-a-service \
    maas.opendatahub.io/experimental-extproc-response-body-mode=STREAMED --overwrite
```

On older builds there is no CR knob: patch the ext_proc filters'
`processing_mode.response_body_mode` via an EnvoyFilter (same MERGE-on-filter
approach as the circuit-breaker fallback in §2).

**How to verify.** Config check — the live filter config must show
`response_body_mode: STREAMED` (Finding 2 read exactly this field):

```sh
oc exec -n openshift-ingress deploy/maas-default-gateway-openshift-default -- \
    pilot-agent request GET config_dump | grep -B2 -A6 response_body_mode
```

Runtime check — BUFFERED delivers the whole body at once after full
generation; STREAMED shows the client receiving SSE chunks progressively
(TTFT ≈ 1s + path latency, then ~30ms inter-chunk gaps). A single burst at
~16s means it is still buffered.

**What it is.** How the gateway's ext_proc filters
(`envoy.filters.http.ext_proc.ipp-pre` / `.ipp`) hand the *response* body to
the praxis payload processors: `BUFFERED` (whole body collected first) or
`STREAMED` (chunks forwarded as they arrive).

**Where it lives.** The ext_proc HTTP filters run in the Envoy process of the
`maas-default-gateway` pods (`openshift-ingress`). That runtime configuration
is not a single object: the ai-gateway-controller applies an EnvoyFilter CR in
`openshift-ingress` (rendered from its vendored `praxis-extproc` overlay,
upstream `opendatahub-io/praxis-extproc`), and istiod merges it into the pods'
live Envoy config — observed in the gateway's `config_dump` during the
investigation (Finding 1).

**Why.** With SSE responses (500 tokens, ~16s at ITL 30ms), BUFFERED holds the
entire response in gateway memory and delays delivery to the client; STREAMED
is the mode that makes the gateway a pass-through for token streams (TTFT and
ITL reach the client unmodified — the in-cluster levels show p50 latency
16.3s ≈ the 16s simulator floor). This is the mode under test in the whole
campaign (report title: "STREAMED ext_proc").

**Consequences to know.**
- Each in-flight streaming request **holds an ext_proc stream for its full
  response duration**, so the admission ceiling is `budget / duration` —
  this is what makes the circuit-breaker budget (§2) the dominant
  knob: 256 / 6.5s ≈ 40 rps, 10500 / 16.3s ≈ 640 rps.
- Token metering fails open on this path (Finding 2): the wasm shim's
  JSON-path extraction (`/usage/total_tokens`) cannot parse a `data:` event
  stream, so the huge token quota on the MaaSSubscription is never counted.
  Fine for perf runs; wrong for quota-focused runs.

## 2. Envoy — circuit breakers on the two payload ext_proc clusters

(`payload-pre-processing-extproc`, `payload-processing-extproc`)

**How to set it.** The supported knob, valid range 1–1024:

```sh
oc annotate maastenantconfig default-tenant -n models-as-a-service \
    maas.opendatahub.io/experimental-extproc-max-requests=1024 --overwrite
```

Caveats:
- **Out-of-range values are silently rejected and fall back to 8** — not
  clamped. Annotating 2048 gives you 8 again, with only a controller log line.
- Annotation-only changes may wait for the controller's resync (PR #250 added
  annotation-watching only for the response-body-mode key) — budget for a
  reconcile delay or trigger one.

For values **above 1024** (2048 / 10500), the annotation cannot be used. The
documented fallback is the hand-applied EnvoyFilter in
[`ext-proc-circuit-breakers.yaml`](ext-proc-circuit-breakers.yaml) (CLUSTER
MERGE on both payload clusters; the operator does not own the object, so it
survives reconcile — and with the ai-gateway-controller scaled to 0, §11,
nothing rewrites it). ⚠️ **Open question**: the report shows 2048/10500 in
effect; whether they were set by this EnvoyFilter or by a build with a raised
`MaxExtProcMaxRequests` ceiling is unverified — confirm from the run
logs/operator before automating.

**How to verify.** Config check — read the *effective* Envoy config, not the
annotation:

```sh
./show-active-rules.sh payload
# expect: max_requests=max_pending=max_connections=<N> on BOTH clusters,
# and exactly ONE thresholds entry per cluster
```

The single-entry check matters: an EnvoyFilter MERGE **appends** to repeated
fields — two `thresholds` entries means the original 8 may still be in force.
Runtime check — under load, the Envoy access log must show zero
`ext_proc_error_gRPC_error_14 … overflow` 500s, and throughput must no longer
pin at `budget / extproc_latency`.

**What the fields mean** (Envoy cluster circuit breakers, per priority):
- `max_connections` — cap on TCP connections Envoy opens to the cluster.
- `max_pending_requests` — cap on requests queued waiting for a connection
  (the pending pool).
- `max_requests` — cap on total in-flight requests (HTTP/2 streams) across the
  cluster, regardless of connection count.

When any cap is exceeded the cluster "overflows": Envoy resets the request
before it reaches the upstream and synthesizes an instant empty HTTP 500 —
`ext_proc_error_gRPC_error_14{...reset_reason:_overflow...}`, sub-millisecond
TTFB, auth never runs (Finding 1).

**Where it lives.** The two synthetic clusters in the gateway's live Envoy
config. They have **no Istio service host**, so DestinationRules cannot reach
them — only the MaasTenantConfig annotation or a direct EnvoyFilter can.

**Why the values.** The budget must exceed the peak in-flight ext_proc streams.
In closed-loop, in-flight ≈ concurrency c (each request holds a stream ~16s),
plus retry amplification when anything sheds. Hence:
- 1024 for c ≤ 1000 (also the annotation ceiling — the largest supported value),
- 2048 for c=2000 (~1× concurrency),
- 10500 for c=3000/5000 (~2× concurrency headroom for warmup traffic and
  retries; 10500 ≈ 5000 × 2 + 500).

The operator default is **8** (deliberate "ExtProc concurrency budget, paired
with max_body_bytes 10 MiB") — with it, throughput is pinned at
`8 / extproc_latency` and everything above fails instantly (Finding 1: 8 users
pass, 16 fail).

## 3. Envoy — `http2.max_concurrent_streams` on both payload clusters

**How to set it.** The §2 annotation writes this fourth limit too (same 1024
ceiling). Above that, the EnvoyFilter fallback sets it under
`typed_extension_protocol_options` → `explicit_http_config` →
`http2_protocol_options.max_concurrent_streams` (the exact shape is in
[`ext-proc-circuit-breakers.yaml`](ext-proc-circuit-breakers.yaml)).

**How to verify.** Config check — grep the live config for the field, and
check **where** it landed:

```sh
oc exec -n openshift-ingress deploy/maas-default-gateway-openshift-default -- \
    pilot-agent request GET 'config_dump?resource=dynamic_active_clusters' \
    | grep -A8 '"name": "payload-processing-extproc"'
# expect max_concurrent_streams under typed_extension_protocol_options
```

⚠️ Trap (Finding 4 method notes): patching the legacy top-level
`http2_protocol_options` field when Envoy stores the config under
`typed_extension_protocol_options` is a **silent no-op** — the patch never
appears in `config_dump`. Runtime check — Envoy cluster stats
(`pilot-agent request GET clusters`, `cx_active`/`rq_active` on the payload
clusters): in-flight streams must be able to exceed the per-connection cap,
i.e. rq_active can climb past `max_concurrent_streams` only if connections
grow.

**What it is.** Cap on concurrent HTTP/2 streams **per connection** from the
gateway to the ext_proc gRPC server (each ext_proc call = one stream).

**Where it lives.** The clusters' protocol options in the gateway's live Envoy
config. Stock value 8 (set with the budget in the vendored overlay).

**Why the values.** With few long-lived gRPC connections between gateway and
ext_proc pods, the per-connection stream cap can bind before the cluster-level
`max_requests` does: streams per connection × connections = effective budget.
Keeping it equal to the cluster budget (1024/2048) ensures the per-connection
limit never becomes the hidden ceiling. It stayed at 2048 for c=3000/5000
while the cluster breaker went to 10500 — implying ≥6 connections in practice,
so 2048 × connections ≥ 10500.

## 4. Envoy — circuit breakers on `kuadrant-auth-service`

**How to set it.** EnvoyFilter MERGE against the cluster — the matching rules
that were proven to work are documented in
[`auth-connection-spread.yaml`](auth-connection-spread.yaml):
- mirror the operator's own ADD match (a **service** match on
  `authorino-authorino-authorization.kuadrant-system.svc.cluster.local` —
  a name-only match does not reach clusters ADDed by another EnvoyFilter);
- the filter's **name must sort after** `kuadrant-auth-maas-default-gateway`
  (istiod applies EnvoyFilters in name order; a filter sorting before the ADD
  is a silent no-op);
- direct edits of the operator's EnvoyFilter are reverted by reconcile.

**How to verify.** Config check — the thresholds must appear in the live
config_dump for `kuadrant-auth-service` (if the MERGE never lands, the known
MERGE-on-ADD limitation is in force and the upstream fix is required).
Runtime check — from inside the gateway pod:

```sh
pilot-agent request GET clusters | grep -A15 kuadrant-auth-service
# cx_active / cx_total / rq_active / rq_timeout / rq_success
```

During load: no overflow-signature 500s attributed to the auth stage, and
`rq_active` no longer plateaus just under the per-connection stream limit.

**What it is.** Same three Envoy CB fields, but on the cluster the kuadrant
wasm shim uses for its Check RPCs to Authorino (`kuadrant-system`, port 50051).

**Where it lives.** This cluster is ADDed by the kuadrant operator's own
EnvoyFilter (`kuadrant-auth-maas-default-gateway` in `openshift-ingress`).
Stock: Envoy defaults (1024 each). Not raised until c=2000.

**Why.** The shim sends **one Check RPC per request** — even with Authorino's
evaluation cache, every request crossing the gateway occupies an in-flight
auth stream for the RPC duration. In-flight auth ≈ request rate × auth
latency; at ~300 rps with slow (cold) auth plus closed-loop retries, the
default 1024 could overflow and shed requests at the auth hop — a 500 with the
same overflow signature but attributed to the auth cluster (the c=2000 error
list shows exactly this: "Envoy Authorino overflow (1770)").

**Related levers** not in the report table but likely in play (Finding 4):
- `max_requests_per_connection` on the same cluster — forces connection
  cycling so kube-proxy can spread auth across Authorino replicas. All auth
  otherwise rides 2 long-lived HTTP/2 connections pinned to one pod.
- The RHCL 1.5 headless-Authorino fix (kuadrant-operator PR #2281) is the
  proper upstream resolution.

## 5. WASM `auth-service` timeout (2s → 5s)

**How to set it.** Already a forge knob — `platform.praxis.auth_timeout`
(default `5s`): `enable_maas_praxis` patches the kuadrant operator's OLM
Subscription `spec.config.env` with `AUTH_SERVICE_TIMEOUT` and touches the
operator to trigger a reconcile (RHOAIENG-71638 is Red Hat's documented
`AUTH_SERVICE_TIMEOUT=2s` workaround). `null` removes the override and
restores the 200ms platform baseline.

**How to verify.** Config check — forge does this already:
`enable_maas_praxis`'s `verify_auth_timeout` task reads the gateway's live
listener `config_dump` (wasm shim config → `services.auth-service.timeout`)
and **fails the run** on mismatch, after waiting for the operator re-render
and the istiod push. Manually:

```sh
oc exec -n openshift-ingress deploy/maas-default-gateway-openshift-default -- \
    pilot-agent request GET config_dump | grep -B3 -A3 '"auth-service"'
# expect "timeout": "5s" in the wasm shim's services block
```

Runtime check — auth overruns no longer surface as empty 500/503s whose
latency sits at ~the timeout value; `kuadrant_wasm_shim` errors disappear
from the gateway log.

**What it is.** The deadline of the kuadrant wasm shim's Check RPC to
Authorino. On overrun the shim fails **closed** (`failureMode: deny`) and the
gateway returns an empty-details HTTP 500/503.

**Where it lives.** The wasm shim config inside the gateway's Envoy listener,
regenerated by the RHCL kuadrant-operator from the `AUTH_SERVICE_TIMEOUT`
environment variable on the operator Deployment — set through the operator's
OLM Subscription `spec.config.env`, the source of truth. RHCL default:
**200ms**.

**Why the values.** The timeout must absorb Authorino's per-Check latency at
the level's concurrency: 2s held to c=1000; from c=2000 the auth stage slows
(cache-miss stampedes, connection pinning) and 5s kept overruns from turning
into 500s ("WASM timeout (1428)" appears in the c=2000 *failing* run's error
list; the passing run had none). Scope note from the report: the timeout
covers **only the Check RPC**, not TTFT.

## 6. Authorino — cache TTL 3600s

**How to set it.** JSON-patch the AuthPolicy's rule cache stanzas —
[`auth-review-caching.sh`](auth-review-caching.sh) is the working
implementation (idempotent `apply` / `revert` / `show`; walk-the-whole-spec
rule discovery so any layout works):

```sh
# shape of the patch (the script computes the exact /spec/... pointer per rule):
oc patch authpolicy maas-gateway-auth -n openshift-ingress --type json -p \
  '[{"op":"add","path":"/spec/<rule>/cache",
     "value":{"ttl":3600,"key":{"selector":"<key expression>"}}}]'
```

Caveats:
- Generated object — a maas-controller reconcile can revert it. The script is
  idempotent: re-run after MaaS reconciles and before each campaign; with
  maas-controller scaled to 0 (§11) the patch is stable.
- The c=3000 note "also fixed cache expressions on cluster" = the cache-key
  CEL selectors were corrected so entries actually store and serve —
  CONNLINK-2020 territory: freecache silently refuses entries larger than
  1/1024 of `evaluatorCacheSize`, and malformed keys no-store with no log or
  metric.
- The bigger cache needs `spec.evaluatorCacheSize` raised (the script sets 3)
  or large keys store nothing.

**How to verify.** Config check — the *generated* AuthConfigs, not the
AuthPolicy:

```sh
./auth-review-caching.sh show
# the kuadrant-system AuthConfigs must show the new ttl once kuadrant
# reconciles; if they still say 60, the patch did not propagate
```

Safety check (mandatory after any cache change) — the caches are keyed per
credential, so prove it: a garbage bearer token must still get **401** and a
legitimately-denied request **403**, never 200. A 200 means one cached
identity is served to every caller — `revert` immediately. Runtime check —
authorino CPU per successful request drops sharply after the first request
per key (the `report_auth_saturation` caliper report's "CPU per successful
request" is the before/after indicator).

**What it is.** The `cache.ttl` on the evaluation rules of the
`maas-gateway-auth` AuthPolicy (`openshift-ingress`, generated by
maas-controller). Kuadrant translates it into ~18 hash-named AuthConfigs in
`kuadrant-system`, which are what Authorino actually evaluates — patch the
AuthPolicy, never the AuthConfigs. maas-controller ships ttl **60**.

**Why.** The workload uses **one shared API key**, so with ttl 3600 the full
auth pipeline (CEL compiles, OPA, maas-api metadata hops) runs once per hour
and every other Check is a cheap cache hit. This is a *perf-run* choice:
auth-focused runs must lower it (one cache exercise per TTL = the auth path is
basically unmeasured). Scope subtlety (report note): the wasm shim still sends
a Check per request — the TTL caches the *evaluation inside Authorino*, it
does not remove the RPC.

## 7. Authorino — replicas (2 → 4)

**How to set it.**

```sh
oc patch authorino <authorino-cr-name> -n kuadrant-system --type merge \
    -p '{"spec":{"replicas":4}}'
```

(`spec.replicas` on the Authorino CR is the supported path — Finding 4.)

**How to verify.** Config check — `oc get authorino -n kuadrant-system` (and
the Deployment) shows 4/4 ready. The *real* check is spreading, not count:
during a load run, from inside the gateway pod:

```sh
pilot-agent request GET clusters | grep -A15 kuadrant-auth-service
```

`cx_total` must exceed 2 and climb (connections cycling), and the authorino
pods must share CPU (Prometheus / `oc adm top pod`) instead of one pod burning
alone. Four ready replicas with `cx_total: 2` is two idle pods — the
pre-fix state of Finding 4.

**What / where.** `spec.replicas` on the Authorino CR / Deployment
(`kuadrant-system`). Default 1; unbounded resources (BestEffort — peak 3.47
cores / 14.8 GiB at c=5000 ic, no limits).

**Why.** Authorino's per-Check CPU cost is the auth ceiling (Findings 3/5:
`AuthPipeline.evaluateAuthConfig` 84.7% of CPU; `metricLabels` 72–88% — CEL
recompilation + JSON→Struct per request). More replicas add auth capacity —
but **only once connections actually spread** across pods (Finding 4: all auth
rides 2 long-lived HTTP/2 connections; scaling 1→3 left two pods at 1m CPU).
The c=5000 ic success at 4 replicas implies spreading was working by then.

## 8. Authorino — cache pre-warm (c=1 / c=10 then c=80)

**How to set it.** Procedure, not a patch — run the benchmark tool itself at
tiny concurrency first (e.g. `guidellm-praxis-repro.sh 1 8`, or the forge
workload at c=1 with a small max-requests constraint), against the **same API
key** the real level will use, then start the real level.

**How to verify.** There is no direct cache-contents metric (authorino exports
no `authorino_*` metrics on :8080), so verify by behavior:
- the real level's **first seconds** show zero WASM-timeout 500s (a cold cache
  shows a start stampede against the deadline — the c=3000 report note
  describes exactly this failure without warmup);
- authorino CPU ramps smoothly instead of a goroutine pile-up;
- first-request latency for the warmed key is high, all following requests
  fast.

**What / where.** Not a cluster setting — a *run procedure*: issue a handful
of requests at tiny concurrency (same API key as the load run) before starting
the real level.

**Why.** A cold Authorino cache + a c-thousand simultaneous start burst means
every first Check pays the full pipeline while racing the 5s WASM deadline;
and a freshly started Authorino pod **never warms** under that load — the
request that would populate the cache entry cannot complete before its
deadline, a vicious cycle (Finding 5 profile: 2,734 goroutines, ~1 rps
completing). Pre-warming populates the evaluation-cache entry (and JITs the
CEL paths) at a concurrency the system can absorb. c=3000 needed c=1 (8 reqs);
c=5000 ic used a stepped warmup — c=10 then c=80 from both GuideLLM pods.

## 9. maas-api — `DB_MAX_OPEN_CONNS` / `DB_MAX_IDLE_CONNS` (100 / 25)

**How to set it.**

```sh
oc set env deploy/maas-api -n models-as-a-service \
    DB_MAX_OPEN_CONNS=100 DB_MAX_IDLE_CONNS=25
```

(Exact deployment name/namespace per the tenant install — check
`oc get deploy -n models-as-a-service`.)

**How to verify.** Config check — `oc set env deploy/maas-api -n
models-as-a-service --list` shows both vars, and the pod has restarted onto
the new spec. Runtime check — from inside the Postgres pod,
`SELECT count(*) FROM pg_stat_activity;` stays within the expected bounds
under load (≈ pool size + other clients), and maas-api logs show no
connection-exhaustion errors or latency spikes on the metadata hop.

**What / where.** Environment variables on the maas-api Deployment
(`models-as-a-service` tenant namespace), sizing its Go `database/sql`
connection pool to Postgres. Go defaults: **unlimited** open connections,
2 idle.

**Why** (*best guess, consistent with the path*). Authorino's
`apiKeyValidation` and `subscription-info` metadata rules call maas-api, which
queries Postgres. On cache misses / TTL expiry under load, unbounded pool
growth (many Authorino goroutines × metadata calls) can exhaust Postgres
connections and add tail latency; 100 open / 25 idle bounds the pool so the
metadata hop degrades gracefully instead of collapsing the DB. Introduced at
c=2000 — exactly when the auth stage (and thus metadata volume) first became
a pressure point.

## 10. Postgres — `POSTGRESQL_MAX_CONNECTIONS` (200)

**How to set it.** Set the env on the Postgres cluster definition (CrunchyData
CR / postgres Deployment, per the tenant install) — the value takes effect
when Postgres restarts, so plan the change before the run:

```sh
oc set env deploy/<postgres-deploy> -n <postgres-namespace> \
    POSTGRESQL_MAX_CONNECTIONS=200
```

**How to verify.** Config check — ask Postgres itself, not the manifest:

```sh
oc exec -n <postgres-namespace> <postgres-pod> -- psql -c 'SHOW max_connections;'
# expect 200
```

Runtime check — no `FATAL: too many connections` / `53300` errors in the
Postgres logs during the load window.

**What / where.** The MaaS Postgres cluster's connection cap (env on the
postgres pods / CrunchyData CR, `models-as-a-service`-related namespace).
Default 100.

**Why.** Companion to §9: the maas-api pool alone can now hold up to 100
connections; with the other clients (maas-controller when alive, operators,
maintenance) the default 100 would be exhausted. 200 gives headroom. The
paired introduction at c=2000 confirms they move as a set.

## 11. Operators scaled to 0

**How to set it.**

```sh
oc scale deploy/rhods-operator -n redhat-ods-operator --replicas=0
oc scale deploy/ai-gateway-operator -n <its-namespace> --replicas=0
oc scale deploy/maas-controller -n <its-namespace> --replicas=0
oc scale deploy/ai-gateway-controller -n <its-namespace> --replicas=0
oc scale deploy/odh-model-controller -n <its-namespace> --replicas=0
```

**How to verify.** Config check — `oc get deploy -n <ns>` shows `0/0` for
each. The check that matters is the *purpose*: after the run window, re-run
the §6 `auth-review-caching.sh show` and the §2/§3 `show-active-rules.sh`
checks and confirm nothing reverted — with controllers alive those patches
drift; at 0 they must be bit-identical.

**What / where.** Deployment replicas → 0 for, progressively:
- `rhods-operator` (redhat-ods-operator) and `ai-gateway-operator` — from
  c=100, i.e. the whole campaign,
- `maas-controller` — from c=500,
- `ai-gateway-controller` and `odh-model-controller` — from c=2000.

**Why** (*best guess — three reasons, all documented as pain in the
investigation*):
1. **Patch stability.** Most settings above live in *generated* objects
   (AuthPolicy from maas-controller; EnvoyFilters and env from the kuadrant
   and ai-gateway operators). A mid-run reconcile reverts them — the
   investigation repeats "a reconcile can revert the patch; re-apply before
   each campaign". Scaling the owning controllers to 0 freezes the patched
   state for the duration of the run.
2. **Measurement hygiene.** Controllers burn CPU on the shared workers and
   cause pod churn; during earlier campaigns the whole
   gateway/authorino/limitador stack was pod-replaced mid-run and operators
   were reinstalled at the end of a window. Removing them removes that noise
   from the 300s measurement windows.
3. **No reconciliation needed mid-run** — the platform is stable at that point
   (everything is already deployed and patched).

**Cost.** Nothing self-heals for the run's duration — a drifted or deleted
object stays that way. Acceptable for a benchmark window, not for a
steady-state cluster.

---

## How the levers stack

The campaign is essentially a ladder of ceilings, each one raised after the
previous became binding (this ordering is the "why" behind the values):

1. **ext_proc budget / response duration** — admission ceiling ≈ budget /
   avg-response-latency (Finding 5 campaign: cliff measured exactly there).
   Default 8 → 1024 → 2048 → 10500.
2. **Auth deadline** — overruns of the Check RPC become empty 500s (fail
   closed). 200ms default → 2s → 5s.
3. **Authorino CPU per Check** — CEL recompilation dominates; attacked by
   identity-metrics off (already a forge knob, applied throughout),
   cache TTL 3600 + key-expression fixes, pre-warm, and replicas 2→4.
4. **Connection pinning** — auth capacity only materializes across replicas
   when connections spread (cycling / headless service upstream).
5. **maas-api / Postgres** — the metadata backend behind uncached auth; pool
   and connection caps sized at c=2000.

## Gap analysis — what forge `ag_praxis` already controls vs not

| Setting | Current forge knob |
|---|---|
| ext_proc budget (≤1024, annotation) | ✅ `platform.praxis.extproc_max_requests` (verified live) |
| ext_proc response body mode STREAMED | ❌ (build default post-#250; annotation exists) |
| CB values >1024 + `http2.max_concurrent_streams` (EnvoyFilter) | ❌ |
| `kuadrant-auth-service` CB / connection spread | ❌ (PoC manifest only) |
| WASM auth-service timeout | ✅ `platform.praxis.auth_timeout` (verified live) |
| Authorino identity metrics off | ✅ `platform.praxis.identity_metrics` |
| Authorino cache TTL + key expressions | ❌ (PoC script only, TTL 60 default) |
| Authorino replicas | ❌ |
| Authorino cache pre-warm | ❌ (run procedure, not automated) |
| maas-api DB pool / Postgres max_connections | ❌ |
| Operator scale-to-0 during runs | ❌ (rhods-operator *install* is config'd, not run-time scaling) |

Verification tooling that already exists and should back the new knobs:
`show-active-rules.sh` (effective Envoy CB limits via config_dump),
`auth-review-caching.sh show` (generated AuthConfigs), and
`enable_maas_praxis`'s `verify_extproc_limits` / `verify_auth_timeout`
patterns (poll live config, fail loudly on mismatch — the silent-fallback
traps in §2/§3 make post-apply verification mandatory, never optional).
