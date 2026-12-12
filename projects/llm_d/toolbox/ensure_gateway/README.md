# ensure_gateway

Validates that the inference `Gateway` in `platform.gateway` can actually serve
the endpoint the benchmark will publish.

```bash
./bin/run_toolbox llm_d ensure_gateway \
  --config-dir projects/llm_d/orchestration/config.d \
  --namespace openshift-ingress \
  --name openshift-ai-inference \
  --gateway-class-name openshift-ai-inference \
  --status-address-name gateway-internal \
  --create-if-missing \
  --on-mismatch fail \
  --expected '{"protocol": "HTTPS", "port": 443, "tls": true, "internal_certificate_secret": "openshift-ai-inference-internal-tls"}'
```

Run from `prepare_phase.ensure_gateway()` with the values from
`platform.gateway`.

## Why this fails instead of repairing

The inference Gateway is an administrator/installer prerequisite, not an
operator operand: RHOAI documents the GatewayClass and Gateway, and KServe only
consumes the `kserveIngressGateway` name. The benchmark therefore must not
rewrite an admin-owned object. Silently patching listeners would also hide the
platform drift that caused the failure in the first place.

What it does instead:

1. Create the Gateway only when it is missing **and** plain HTTP was declared.
   A missing TLS Gateway is refused with the manifest and the certificate steps,
   because the internal certificate depends on a Service that only exists after
   the Gateway does.
2. Wait for `Programmed=True`.
3. Validate the live object against `expected` and raise a single, actionable
   error listing every mismatch, the actual Gateway, the expected Gateway, the
   current declaration, and how to override it.

## What is validated

- `spec.gatewayClassName` (the internal hostname is derived from it).
- A listener matching the declared hostname, protocol, port, and TLS mode.
- The listener certificate's SANs cover the expected hostname.
- `ResolvedRefs`, `Accepted`, and `Programmed` for that listener, and the
  Gateway's `Programmed` condition.
- Backing Service discovery: KServe publishes the internal address from the
  **alphabetically first** Service labelled
  `gateway.networking.k8s.io/gateway-name=<gateway>`. A stale duplicate Service
  is reported explicitly, because it silently redirects the published host even
  when the Gateway spec looks correct.

It does not dial the endpoint. A successful result means the declared shape can
serve the published host; a real request is still the only end-to-end proof.

## Configuration and overrides

```yaml
platform:
  gateway:
    namespace: openshift-ingress
    name: openshift-ai-inference
    gateway_class_name: openshift-ai-inference
    status_address_name: gateway-internal   # gateway-internal | gateway-external
    create_if_missing: true
    on_mismatch: fail                       # fail | warn
    expected:
      internal_hostname: null               # null derives <name>-<class>.<ns>.svc
      protocol: HTTPS
      port: 443
      tls: true
      internal_certificate_secret: openshift-ai-inference-internal-tls
      external_hostname: null               # required when status_address_name is gateway-external
      external_certificate_secret: null     # required for an external TLS listener
```

- Point the run at another Gateway with `namespace`, `name`, or
  `gateway_class_name`.
- Point it at a differently shaped listener with `expected.internal_hostname`,
  `expected.protocol`, `expected.port`, `expected.tls`, and the certificate
  secret names.
- `status_address_name: gateway-external` validates the external listener
  instead of the internal one.
- `on_mismatch: warn` logs the same report and continues. Use it only for a
  deliberate, temporary override; the run will still fail later if the endpoint
  cannot be served.
