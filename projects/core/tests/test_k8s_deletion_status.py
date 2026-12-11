"""Unit tests for oc_deletion_status — the delete-and-wait state helper.

oc_deletion_status complements oc_resource_exists: instead of a bool it
reports how a lingering resource is lingering (gone / present / terminating
with finalizers), so wait tasks can fail fast with an actionable reason.
Inputs are mocked at the ``oc`` boundary.
"""

from __future__ import annotations

from types import SimpleNamespace

import projects.core.dsl.utils.k8s as k8s


def _mock_oc(monkeypatch, stdout: str):
    """Replace k8s.oc with a stub returning ``stdout``; record call args."""
    calls = []

    def fake_oc(*args, check=False, **kwargs):
        calls.append(args)
        return SimpleNamespace(stdout=stdout, returncode=0)

    monkeypatch.setattr(k8s, "oc", fake_oc)
    return calls


def test_gone_when_resource_absent(monkeypatch):
    """Empty oc output (``--ignore-not-found``) means the resource is fully deleted."""
    _mock_oc(monkeypatch, "")
    assert k8s.oc_deletion_status("maassubscription", "gone", namespace="ns") is None


def test_present_when_no_deletion_in_progress(monkeypatch):
    """Existing object without deletionTimestamp: the jsonpath prints only the separator."""
    _mock_oc(monkeypatch, "|")
    status = k8s.oc_deletion_status("maasmodelref", "ref", namespace="ns")
    assert status == "still present (no deletion in progress)"


def test_whitespace_only_output_means_gone(monkeypatch):
    """Whitespace-only output counts as gone: a present resource always prints at
    least the '|' separator from the jsonpath literal."""
    _mock_oc(monkeypatch, "  \n")
    assert k8s.oc_deletion_status("maasmodelref", "ref", namespace="ns") is None


def test_terminating_reports_timestamp_and_finalizers(monkeypatch):
    """Terminating object: reason carries the deletionTimestamp and finalizers."""
    _mock_oc(monkeypatch, "2026-12-09T16:44:11Z|maas.opendatahub.io/subscription-cleanup")
    status = k8s.oc_deletion_status("maassubscription", "sub", namespace="tenant")
    assert status == (
        "deleting since 2026-12-09T16:44:11Z (finalizers: maas.opendatahub.io/subscription-cleanup)"
    )


def test_terminating_multiple_finalizers(monkeypatch):
    """All finalizers are listed, comma-separated."""
    _mock_oc(monkeypatch, "2026-12-09T16:44:11Z|f1.opendatahub.io/cleanup f2.other/cleanup")
    status = k8s.oc_deletion_status("maassubscription", "sub", namespace="tenant")
    assert (
        status
        == "deleting since 2026-12-09T16:44:11Z (finalizers: f1.opendatahub.io/cleanup, f2.other/cleanup)"
    )


def test_terminating_no_finalizers_left(monkeypatch):
    """deletionTimestamp set but no finalizers: deletion is imminent, reported as such."""
    _mock_oc(monkeypatch, "2026-12-09T16:44:11Z|")
    status = k8s.oc_deletion_status("maassubscription", "sub", namespace="tenant")
    assert status == "deleting since 2026-12-09T16:44:11Z (no finalizers left)"


def test_namespaced_resource_query(monkeypatch):
    """Namespace is passed through as -n, and lookups tolerate absence (check=False)."""
    calls = _mock_oc(monkeypatch, "")
    k8s.oc_deletion_status("maassubscription", "sub", namespace="tenant")
    assert calls[0][:6] == ("get", "maassubscription", "sub", "-n", "tenant", "--ignore-not-found")


def test_cluster_scoped_resource_query(monkeypatch):
    """Without a namespace, no -n flag is added."""
    calls = _mock_oc(monkeypatch, "")
    k8s.oc_deletion_status("namespace", "ns-name")
    assert "-n" not in calls[0]
    assert calls[0][:3] == ("get", "namespace", "ns-name")
