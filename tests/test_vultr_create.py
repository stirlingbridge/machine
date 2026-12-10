"""Tests for Vultr creates that are slow to be answered.

Vultr can take more than the vultr package's 10 second timeout to answer a
create, and creates the instance regardless, which leaked VMs from e2e runs.
"""

import pytest
import requests
from requests.adapters import HTTPAdapter

from machine.providers.vultr import REQUEST_TIMEOUT, VultrProvider


def _create(provider):
    return provider.create_vm("vm1", "ewr", "2284", "vc2-1c-1gb", [], [], None)


def test_create_waits_longer_than_the_package_default(monkeypatch):
    timeouts = []

    def send(self, request, **kwargs):
        timeouts.append(kwargs["timeout"])
        response = requests.Response()
        response.status_code = 202
        response.headers["content-type"] = "application/json"
        response._content = b'{"instance": {"id": "abc", "label": "vm1", "date_created": "2026-01-01T00:00:00+00:00"}}'
        response.request = request
        response.url = request.url
        return response

    monkeypatch.setattr(HTTPAdapter, "send", send)
    vm = _create(VultrProvider({"api-key": "test-key"}))
    assert vm.id == "abc"
    assert vm.created_at == "2026-01-01T00:00:00+00:00"
    assert timeouts == [REQUEST_TIMEOUT]


def test_unanswered_create_warns_that_the_machine_may_exist(monkeypatch, capsys):
    def send(self, request, **kwargs):
        raise requests.ReadTimeout("Read timed out.")

    monkeypatch.setattr(HTTPAdapter, "send", send)
    with pytest.raises(SystemExit):
        _create(VultrProvider({"api-key": "test-key"}))
    err = capsys.readouterr().err
    assert "'vm1'" in err
    assert "may have been created anyway" in err
