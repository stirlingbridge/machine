"""Tests for the cleanup of machines leaked by e2e runs (tests/e2e_sweep.py)."""

from datetime import datetime, timedelta, timezone

import pytest

from machine.provider import VM
from tests.e2e_sweep import find_stale, sweep

NOW = datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc)
MAX_AGE = timedelta(hours=2)
OLD = "2026-01-01T12:00:00+00:00"


def _vm(name="e2etest-1", tags=("machine:created",), created_at=OLD):
    return VM(id=f"id-{name}", name=name, tags=list(tags), region="r", ip_address="", status="", created_at=created_at)


class FakeProvider:
    def __init__(self, vms, undestroyable=()):
        self.vms = vms
        self.undestroyable = undestroyable
        self.destroyed = []
        self.dns_deleted = []

    def list_vms(self, tag=None):
        return self.vms

    def destroy_vm(self, vm_id):
        if vm_id in self.undestroyable:
            raise SystemExit(1)
        self.destroyed.append(vm_id)
        return True

    def delete_dns_record(self, zone, name):
        self.dns_deleted.append((zone, name))
        return True


@pytest.mark.parametrize(
    "created_at",
    [
        "2026-01-02T09:59:00+00:00",  # Vultr
        "2026-01-02T09:59:00Z",  # DigitalOcean
        "2026-01-02T01:59:00.123-08:00",  # GCP
    ],
)
def test_old_test_machine_is_stale(created_at):
    assert len(find_stale([_vm(created_at=created_at)], MAX_AGE, NOW)) == 1


@pytest.mark.parametrize(
    "vm",
    [
        _vm(name="production"),
        _vm(name="my-e2etest-1"),
        _vm(tags=()),
        _vm(created_at="2026-01-02T10:01:00Z"),
        _vm(created_at=""),
        _vm(created_at=None),
        _vm(created_at="2026-01-01T12:00:00"),  # no timezone
    ],
)
def test_anything_else_is_left_alone(vm):
    assert find_stale([vm], MAX_AGE, NOW) == []


def test_nothing_to_do():
    assert sweep(FakeProvider([]), "example.com", MAX_AGE, now=NOW) == 0


def test_destroys_machine_and_dns_record():
    provider = FakeProvider([_vm(), _vm(name="production")])
    assert sweep(provider, "example.com", MAX_AGE, now=NOW) == 1
    assert provider.destroyed == ["id-e2etest-1"]
    assert provider.dns_deleted == [("example.com", "e2etest-1")]


def test_one_failure_does_not_stop_the_rest():
    provider = FakeProvider([_vm(), _vm(name="e2etest-2")], undestroyable=["id-e2etest-1"])
    assert sweep(provider, "example.com", MAX_AGE, now=NOW) == 1
    assert provider.destroyed == ["id-e2etest-2"]
    assert provider.dns_deleted == [("example.com", "e2etest-2")]


def test_dry_run_destroys_nothing():
    provider = FakeProvider([_vm()])
    assert sweep(provider, "example.com", MAX_AGE, dry_run=True, now=NOW) == 1
    assert provider.destroyed == []
