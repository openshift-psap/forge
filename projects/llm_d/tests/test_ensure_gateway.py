from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from projects.llm_d.toolbox.ensure_gateway.utils import (
    build_expectation,
    certificate_covers_hostname,
    collect_problems,
    derive_internal_hostname,
    format_mismatch_report,
    format_missing_report,
    format_tls_create_refusal,
    hostname_matches,
    published_internal_hostname,
    render_gateway,
    service_discovery_problems,
)

NAMESPACE = "openshift-ingress"
NAME = "openshift-ai-inference"
CLASS_NAME = "openshift-ai-inference"
INTERNAL_HOST = "openshift-ai-inference-openshift-ai-inference.openshift-ingress.svc.cluster.local"
INTERNAL_SECRET = "openshift-ai-inference-internal-tls"


def _expectation(**overrides):
    values = {
        "name": NAME,
        "namespace": NAMESPACE,
        "gateway_class_name": CLASS_NAME,
        "internal_hostname": None,
        "protocol": "HTTPS",
        "port": 443,
        "tls": True,
        "internal_certificate_secret": INTERNAL_SECRET,
        "external_hostname": None,
        "external_certificate_secret": None,
    }
    values.update(overrides)
    return build_expectation(**values)


def _listener(name=NAME, hostname=INTERNAL_HOST, port=443, protocol="HTTPS", secret=INTERNAL_SECRET):
    listener = {
        "name": name,
        "hostname": hostname,
        "port": port,
        "protocol": protocol,
    }
    if secret is not None:
        listener["tls"] = {
            "mode": "Terminate",
            "certificateRefs": [{"group": "", "kind": "Secret", "name": secret}],
        }
    return listener


def _gateway(listeners=None, *, class_name=CLASS_NAME, programmed="True", listener_status="True"):
    listeners = [_listener()] if listeners is None else listeners
    return {
        "spec": {"gatewayClassName": class_name, "listeners": listeners},
        "status": {
            "conditions": [{"type": "Programmed", "status": programmed}],
            "listeners": [
                {
                    "name": listener["name"],
                    "conditions": [
                        {"type": "ResolvedRefs", "status": listener_status},
                        {"type": "Accepted", "status": listener_status},
                        {"type": "Programmed", "status": listener_status},
                    ],
                }
                for listener in listeners
            ],
        },
    }


def _certificate(hostname: str) -> bytes:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "forge-test")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=30))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(hostname)]), critical=False)
        .sign(key, hashes.SHA256())
    )
    return certificate.public_bytes(serialization.Encoding.PEM)


def _certs(mapping):
    return lambda secret: mapping.get(secret)


def test_internal_hostname_is_derived_from_gateway_and_class():
    assert (
        derive_internal_hostname(NAME, CLASS_NAME, NAMESPACE)
        == "openshift-ai-inference-openshift-ai-inference.openshift-ingress.svc.cluster.local"
    )


def test_hostname_matching():
    assert hostname_matches(None, INTERNAL_HOST)
    assert hostname_matches(INTERNAL_HOST, INTERNAL_HOST)
    assert hostname_matches("*.apps.example.com", "gw.apps.example.com")
    assert not hostname_matches("*.apps.example.com", "apps.example.com")
    assert not hostname_matches("other.example.com", INTERNAL_HOST)


def test_certificate_sans_cover_hostname():
    covered, names = certificate_covers_hostname(_certificate(INTERNAL_HOST), INTERNAL_HOST)
    assert covered
    assert names == [INTERNAL_HOST]


def test_certificate_for_another_host_does_not_cover_it():
    covered, names = certificate_covers_hostname(
        _certificate("inference-gateway.apps.other.example.com"), INTERNAL_HOST
    )
    assert not covered
    assert names == ["inference-gateway.apps.other.example.com"]


def test_matching_gateway_has_no_problems():
    expectation = _expectation()
    gateway = _gateway()
    assert (
        collect_problems(
            gateway,
            expectation,
            read_certificate=_certs({INTERNAL_SECRET: _certificate(INTERNAL_HOST)}),
        )
        == []
    )


def test_gateway_class_mismatch_is_reported():
    problems = collect_problems(
        _gateway(class_name="data-science-gateway-class"),
        _expectation(),
        read_certificate=_certs({INTERNAL_SECRET: _certificate(INTERNAL_HOST)}),
    )
    assert any("gatewayClassName" in problem for problem in problems)
    assert any("data-science-gateway-class" in problem for problem in problems)


def test_missing_internal_listener_is_reported():
    problems = collect_problems(
        _gateway([_listener(name="https", hostname="inference-gateway.apps.example.com")]),
        _expectation(),
    )
    assert any(problem.startswith("internal listener") for problem in problems)


def test_wrong_listener_hostname_is_reported():
    problems = collect_problems(
        _gateway([_listener(hostname="inference-gateway.apps.example.com")]),
        _expectation(),
        read_certificate=_certs({INTERNAL_SECRET: _certificate(INTERNAL_HOST)}),
    )
    assert any("found no matching listener" in problem for problem in problems)


def test_missing_certificate_secret_is_reported():
    problems = collect_problems(_gateway(), _expectation(), read_certificate=_certs({}))
    assert any("not found" in problem and INTERNAL_SECRET in problem for problem in problems)


def test_certificate_sans_mismatch_is_reported():
    problems = collect_problems(
        _gateway(),
        _expectation(),
        read_certificate=_certs(
            {INTERNAL_SECRET: _certificate("inference-gateway.apps.other.example.com")}
        ),
    )
    assert any("does not cover" in problem for problem in problems)


def test_unprogrammed_listener_is_reported():
    problems = collect_problems(
        _gateway(listener_status="False"),
        _expectation(),
        read_certificate=_certs({INTERNAL_SECRET: _certificate(INTERNAL_HOST)}),
    )
    assert any("ResolvedRefs=False" in problem for problem in problems)


def test_unprogrammed_gateway_is_reported():
    problems = collect_problems(
        _gateway(programmed="False"),
        _expectation(),
        read_certificate=_certs({INTERNAL_SECRET: _certificate(INTERNAL_HOST)}),
    )
    assert any("Programmed=False" in problem for problem in problems)


def test_missing_gateway_is_reported():
    problems = collect_problems(None, _expectation())
    assert len(problems) == 1
    assert "does not exist" in problems[0]


def test_report_states_expected_configuration_and_override():
    expectation = _expectation()
    report = format_mismatch_report(expectation, _gateway(class_name="old-class"), [
        "gatewayClassName: expected 'openshift-ai-inference', found 'old-class'",
    ])

    assert "cannot serve the endpoint" in report
    assert "Actual Gateway:" in report
    assert "Expected Gateway:" in report
    assert "gatewayClassName: openshift-ai-inference" in report
    assert INTERNAL_SECRET in report
    assert "platform:" in report
    assert "on_mismatch" in report


def test_wildcard_listener_matches_expected_hostname():
    gateway = _gateway([_listener(hostname=None)])
    problems = collect_problems(
        gateway,
        _expectation(),
        read_certificate=_certs({INTERNAL_SECRET: _certificate(INTERNAL_HOST)}),
    )
    assert problems == []


def test_report_preserves_declared_internal_hostname():
    expectation = _expectation(internal_hostname="custom.internal.host")

    assert expectation.internal_hostname == "custom.internal.host"
    assert expectation.as_config()["expected"]["internal_hostname"] == "custom.internal.host"


def test_missing_report_contains_a_renderable_manifest():
    report = format_missing_report(_expectation())

    assert "create_if_missing is false" in report
    assert "kind: Gateway" in report
    assert INTERNAL_HOST in report


def test_tls_create_refusal_includes_service_ca_step():
    report = format_tls_create_refusal(_expectation())

    assert "serving-cert-secret-name" in report
    assert INTERNAL_SECRET in report
    assert "kind: Gateway" in report


def test_external_tls_create_refusal_requires_existing_secret():
    report = format_tls_create_refusal(
        _expectation(
            target="external",
            external_hostname="gw.apps.example.com",
            external_certificate_secret="external-tls",
        )
    )

    assert "must already exist" in report
    assert "external-tls" in report


def test_render_gateway_emits_declared_listeners():
    manifest = render_gateway(_expectation())

    assert manifest["spec"]["gatewayClassName"] == CLASS_NAME
    listeners = manifest["spec"]["listeners"]
    assert [listener["name"] for listener in listeners] == ["internal"]
    assert listeners[0]["hostname"] == INTERNAL_HOST
    assert listeners[0]["tls"]["mode"] == "Terminate"
    assert listeners[0]["tls"]["certificateRefs"][0]["name"] == INTERNAL_SECRET


def test_render_gateway_can_describe_plain_http():
    manifest = render_gateway(
        _expectation(tls=False, protocol="HTTP", port=80, internal_certificate_secret=None)
    )

    listener = manifest["spec"]["listeners"][0]
    assert listener["protocol"] == "HTTP"
    assert listener["port"] == 80
    assert "tls" not in listener


def test_invalid_port_is_rejected():
    with pytest.raises(ValueError, match="expected.port"):
        _expectation(port="not-a-port")


def test_single_backing_service_is_accepted():
    problems = service_discovery_problems(
        [f"{NAME}-{CLASS_NAME}"],
        namespace=NAMESPACE,
        gateway_name=NAME,
        declared_hostname=None,
    )
    assert problems == []


def test_multiple_backing_services_are_reported():
    stale = f"{NAME}-data-science-gateway-class"
    current = f"{NAME}-{CLASS_NAME}"
    problems = service_discovery_problems(
        sorted([stale, current]),
        namespace=NAMESPACE,
        gateway_name=NAME,
        declared_hostname=None,
    )

    assert any("multiple Services" in problem for problem in problems)
    # KServe picks the alphabetically first Service, which is the stale one.
    assert stale < current
    assert any(stale in problem for problem in problems)


def test_declared_hostname_must_match_published_hostname():
    problems = service_discovery_problems(
        [f"{NAME}-{CLASS_NAME}"],
        namespace=NAMESPACE,
        gateway_name=NAME,
        declared_hostname="some.other.host",
    )

    assert len(problems) == 1
    assert "some.other.host" in problems[0]
    assert published_internal_hostname(f"{NAME}-{CLASS_NAME}", NAMESPACE) in problems[0]


def test_missing_backing_service_is_reported():
    problems = service_discovery_problems(
        [],
        namespace=NAMESPACE,
        gateway_name=NAME,
        declared_hostname=None,
    )

    assert len(problems) == 1
    assert "no Service" in problems[0]


def test_external_target_requires_external_hostname():
    with pytest.raises(ValueError, match="external_hostname is required"):
        _expectation(target="external")


def test_external_target_requires_certificate_secret():
    with pytest.raises(ValueError, match="external_certificate_secret is required"):
        _expectation(target="external", external_hostname="gw.apps.example.com")


def test_external_target_validates_only_the_external_listener():
    expectation = _expectation(
        target="external",
        external_hostname="gw.apps.example.com",
        external_certificate_secret="external-tls",
    )
    assert [listener.name for listener in expectation.listeners] == ["external"]

    gateway = _gateway(
        [
            _listener(hostname="gw.apps.example.com", secret="external-tls"),
        ]
    )
    problems = collect_problems(
        gateway,
        expectation,
        read_certificate=_certs({"external-tls": _certificate("gw.apps.example.com")}),
    )
    assert problems == []


def test_external_target_reports_wrong_certificate():
    expectation = _expectation(
        target="external",
        external_hostname="gw.apps.example.com",
        external_certificate_secret="external-tls",
    )
    gateway = _gateway([_listener(hostname="gw.apps.example.com", secret="external-tls")])

    problems = collect_problems(
        gateway,
        expectation,
        read_certificate=_certs({"external-tls": _certificate("other.example.com")}),
    )
    assert any("does not cover" in problem for problem in problems)


def test_render_gateway_for_external_target():
    manifest = render_gateway(
        _expectation(
            target="external",
            external_hostname="gw.apps.example.com",
            external_certificate_secret="external-tls",
        )
    )

    listeners = manifest["spec"]["listeners"]
    assert [listener["name"] for listener in listeners] == ["external"]
    assert listeners[0]["hostname"] == "gw.apps.example.com"
    assert listeners[0]["tls"]["certificateRefs"][0]["name"] == "external-tls"
