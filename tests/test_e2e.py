"""End-to-end tests that create real VMs on a cloud provider.

These tests require a real cloud provider environment and are NOT run as part of
the normal test suite. They must be invoked explicitly:

    uv run pytest tests/test_e2e.py -v

Provider selection:
    E2E_PROVIDER    - Provider name: "digital-ocean" (default), "vultr", or "gcp"

Required environment variables (all providers):
    E2E_SSH_KEY     - Name of an SSH key already registered with the provider
Required environment variables (DigitalOcean):
    E2E_DO_TOKEN    - DigitalOcean API token
    E2E_DO_DNS_ZONE - DNS zone hosted at DigitalOcean (e.g. "do.example.com")
    E2E_PROJECT     - DO project name to assign droplets to

Required environment variables (Vultr):
    E2E_VULTR_API_KEY  - Vultr API key
    E2E_VULTR_DNS_ZONE - DNS zone hosted at Vultr (e.g. "example.com")

Required environment variables (GCP):
    E2E_GCP_PROJECT_ID      - GCP project ID where test resources are created
    E2E_GCP_DNS_ZONE        - DNS zone hosted in Cloud DNS (e.g. "gcp.example.com")
Optional (GCP):
    E2E_GCP_CREDENTIALS_FILE - Path to a service account JSON key file
                               (if unset, Application Default Credentials are used)

Optional environment variables:
    E2E_REGION      - Region slug (default: provider-specific)
    E2E_IMAGE       - Image slug or ID (default: provider-specific)
    E2E_SIZE        - Machine size slug (default: provider-specific)

Firewall tests run on DigitalOcean only. The token needs the firewall and tag
scopes, and the host running the tests must be able to reach the machines' port
22 directly, from the address api.ipify.org reports for it.

Region fallback (stockout) tests, skipped unless E2E_STOCKOUT is set:
    E2E_STOCKOUT         - Set to run the TestRegionFallback tests
    E2E_STOCKOUT_REGION  - A region with no capacity for E2E_SIZE (default: one
                           the provider says doesn't offer it, if there is one)
"""

import ipaddress
import json
import os
import socket
import subprocess
import time
import urllib.request
import uuid

import pytest


# ---------------------------------------------------------------------------
# Provider configuration
# ---------------------------------------------------------------------------

E2E_PROVIDER = os.environ.get("E2E_PROVIDER", "digital-ocean")

_PROVIDER_DEFAULTS = {
    # The -intel variant rather than the vendor-less basic sizes, which DO is
    # retiring and which were often out of stock in nyc1. There's no 512mb
    # -intel size, so this is the smallest one.
    "digital-ocean": {
        "region": "nyc1",
        "image": "ubuntu-24-04-x64",
        "size": "s-1vcpu-1gb-intel",
    },
    "vultr": {
        "region": "ewr",
        "image": "2284",
        "size": "vc2-1c-1gb",
    },
    # us-east4-c / e2-small rather than the obvious us-central1-a / e2-micro:
    # the always-free tier covers one e2-micro in us-central1, us-east1 and
    # us-west1, so that combination is heavily oversubscribed and creates were
    # failing with ZONE_RESOURCE_POOL_EXHAUSTED (issue #109).
    "gcp": {
        "region": "us-east4-c",
        "image": "projects/ubuntu-os-cloud/global/images/family/ubuntu-2404-lts-amd64",
        "size": "e2-small",
    },
}

_defaults = _PROVIDER_DEFAULTS.get(E2E_PROVIDER, _PROVIDER_DEFAULTS["digital-ocean"])

E2E_SSH_KEY = os.environ.get("E2E_SSH_KEY")

# Per-provider DNS zones
E2E_DO_DNS_ZONE = os.environ.get("E2E_DO_DNS_ZONE")
E2E_VULTR_DNS_ZONE = os.environ.get("E2E_VULTR_DNS_ZONE")
E2E_GCP_DNS_ZONE = os.environ.get("E2E_GCP_DNS_ZONE")

# Select the DNS zone for the active provider
if E2E_PROVIDER == "digital-ocean":
    E2E_DNS_ZONE = E2E_DO_DNS_ZONE
elif E2E_PROVIDER == "vultr":
    E2E_DNS_ZONE = E2E_VULTR_DNS_ZONE
elif E2E_PROVIDER == "gcp":
    E2E_DNS_ZONE = E2E_GCP_DNS_ZONE
else:
    E2E_DNS_ZONE = None
# `or` rather than a get() default: a workflow input left blank arrives as "".
E2E_REGION = os.environ.get("E2E_REGION") or _defaults["region"]
E2E_IMAGE = os.environ.get("E2E_IMAGE") or _defaults["image"]
E2E_SIZE = os.environ.get("E2E_SIZE") or _defaults["size"]
E2E_STOCKOUT = os.environ.get("E2E_STOCKOUT")
E2E_STOCKOUT_REGION = os.environ.get("E2E_STOCKOUT_REGION")

# Provider-specific credentials
E2E_DO_TOKEN = os.environ.get("E2E_DO_TOKEN")
E2E_PROJECT = os.environ.get("E2E_PROJECT")
E2E_VULTR_API_KEY = os.environ.get("E2E_VULTR_API_KEY")
E2E_GCP_PROJECT_ID = os.environ.get("E2E_GCP_PROJECT_ID")
E2E_GCP_CREDENTIALS_FILE = os.environ.get("E2E_GCP_CREDENTIALS_FILE")


# ---------------------------------------------------------------------------
# Skip the entire module if credentials are not provided
# ---------------------------------------------------------------------------

pytestmark = pytest.mark.e2e

_MISSING = []
if not E2E_SSH_KEY:
    _MISSING.append("E2E_SSH_KEY")
if E2E_PROVIDER == "digital-ocean":
    if not E2E_DO_TOKEN:
        _MISSING.append("E2E_DO_TOKEN")
    if not E2E_DO_DNS_ZONE:
        _MISSING.append("E2E_DO_DNS_ZONE")
    if not E2E_PROJECT:
        _MISSING.append("E2E_PROJECT")
elif E2E_PROVIDER == "vultr":
    if not E2E_VULTR_API_KEY:
        _MISSING.append("E2E_VULTR_API_KEY")
    if not E2E_VULTR_DNS_ZONE:
        _MISSING.append("E2E_VULTR_DNS_ZONE")
elif E2E_PROVIDER == "gcp":
    if not E2E_GCP_PROJECT_ID:
        _MISSING.append("E2E_GCP_PROJECT_ID")
    if not E2E_GCP_DNS_ZONE:
        _MISSING.append("E2E_GCP_DNS_ZONE")
    # E2E_GCP_CREDENTIALS_FILE is optional — falls back to ADC.
else:
    _MISSING.append(f"E2E_PROVIDER (unknown provider: {E2E_PROVIDER})")

if _MISSING:
    pytestmark = [
        pytest.mark.e2e,
        pytest.mark.skip(reason=f"E2E env vars not set: {', '.join(_MISSING)}"),
    ]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _unique_name(prefix="e2etest"):
    """Generate a short unique instance name safe for DNS."""
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def _write_config(path, **overrides):
    """Write a minimal config file for the e2e test run."""
    if E2E_PROVIDER == "digital-ocean":
        cfg = {
            "access-token": E2E_DO_TOKEN,
            "ssh-key": E2E_SSH_KEY,
            "dns-zone": E2E_DNS_ZONE,
            "machine-size": E2E_SIZE,
            "image": E2E_IMAGE,
            "region": E2E_REGION,
            "project": E2E_PROJECT,
        }
        cfg.update(overrides)
        provider_lines = "\n".join(f"  {k}: {v}" for k, v in cfg.items())
        content = f"digital-ocean:\n{provider_lines}\nmachines:\n  e2e-basic:\n    new-user-name: e2euser\n"
    elif E2E_PROVIDER == "vultr":
        cfg = {
            "api-key": E2E_VULTR_API_KEY,
            "ssh-key": E2E_SSH_KEY,
            "dns-zone": E2E_DNS_ZONE,
            "machine-size": E2E_SIZE,
            "image": E2E_IMAGE,
            "region": E2E_REGION,
        }
        cfg.update(overrides)
        provider_lines = "\n".join(f"  {k}: {v}" for k, v in cfg.items())
        content = f"vultr:\n{provider_lines}\nmachines:\n  e2e-basic:\n    new-user-name: e2euser\n"
    elif E2E_PROVIDER == "gcp":
        cfg = {
            "project-id": E2E_GCP_PROJECT_ID,
            "ssh-key": E2E_SSH_KEY,
            "dns-zone": E2E_DNS_ZONE,
            "machine-size": E2E_SIZE,
            "image": E2E_IMAGE,
            "region": E2E_REGION,
        }
        if E2E_GCP_CREDENTIALS_FILE:
            cfg["credentials-file"] = E2E_GCP_CREDENTIALS_FILE
        cfg.update(overrides)
        provider_lines = "\n".join(f"  {k}: {v}" for k, v in cfg.items())
        content = f"gcp:\n{provider_lines}\nmachines:\n  e2e-basic:\n    new-user-name: e2euser\n"

    with open(path, "w") as f:
        f.write(content)


def run_machine(*args, config_file=None, session_id=None):
    """Run the machine CLI as a subprocess with the given arguments."""
    cmd = ["uv", "run", "machine"]
    if config_file:
        cmd += ["--config-file", str(config_file)]
    if session_id:
        cmd += ["--session-id", session_id]
    cmd += list(args)
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    return result


def _extract_instance_id(output_text):
    """Extract the instance ID from CLI output like 'New machine created with id: 12345'.

    Handles both numeric IDs (DigitalOcean) and UUID IDs (Vultr).
    """
    for line in output_text.splitlines():
        if "id:" in line.lower():
            parts = line.split("id:")
            if len(parts) >= 2:
                candidate = parts[-1].strip()
                if candidate:
                    return candidate
    return None


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def config_file(tmp_path_factory):
    """Write a config file that lives for the whole test module."""
    path = tmp_path_factory.mktemp("e2e") / "config.yml"
    _write_config(path)
    return path


@pytest.fixture(scope="module")
def session_id():
    """A unique session id shared across all tests in this module."""
    return uuid.uuid4().hex[:8]


# How long to keep looking for leaked instances after a failure, in seconds.
LEAK_CHECK_WAIT = 60


def _list_session_instances(config_file, session_id):
    """Return every instance this test session created that still exists.

    ``list`` without ``--all`` is already filtered to the machines tagged with
    this session id, so this sees exactly what the tests are responsible for.
    """
    result = run_machine("list", "--output", "json", config_file=config_file, session_id=session_id)
    if result.returncode != 0:
        return None  # cannot tell
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        return None


def _find_leftovers(config_file, session_id, wait):
    """List this session's instances, looking again for up to ``wait`` seconds
    while there are none. Failed listings are always retried for a while.

    Returns None if the provider never gave an answer.
    """
    start = time.monotonic()
    while True:
        instances = _list_session_instances(config_file, session_id)
        if instances:
            return instances
        if time.monotonic() - start >= (LEAK_CHECK_WAIT if instances is None else wait):
            return instances
        time.sleep(5)


@pytest.fixture(scope="module", autouse=True)
def leak_check(request, config_file, session_id):
    """Fail the run if any instance created by these tests outlives them.

    A destroy that quietly fails used to leave one VM running per CI run until
    the provider's instance limit was hit (issue #102).  The teardown below both
    cleans up whatever survived and makes the leak visible.

    A create that fails without a reply from the provider may still produce an
    instance, which can take a while to be listed, so after any failure keep
    looking for a minute before concluding that nothing was left behind.

    This can't help if the run is killed; tests/e2e_sweep.py covers that.
    """
    yield

    leftovers = _find_leftovers(config_file, session_id, wait=LEAK_CHECK_WAIT if request.session.testsfailed else 0)
    if leftovers is None:
        pytest.fail(f"Could not list instances to check for leaks. Look for any tagged machine:session:{session_id}.")
    if not leftovers:
        return

    names = [f"{i['name']} ({i['id']})" for i in leftovers]
    for leftover in leftovers:
        run_machine(
            "--verbose",
            "destroy",
            "--no-confirm",
            "--delete-dns",
            str(leftover["id"]),
            config_file=config_file,
            session_id=session_id,
        )
    still_there = _list_session_instances(config_file, session_id)
    if still_there is None:
        outcome = "Could not confirm that they were cleaned up — check manually."
    elif still_there:
        outcome = f"{len(still_there)} still running after cleanup — delete manually."
    else:
        outcome = "They were cleaned up by the leak check."
    pytest.fail(f"E2E tests leaked {len(leftovers)} instance(s): {', '.join(names)}. {outcome}")


# Markers seen in provider output when the provider itself is out of capacity for
# the requested size in the requested region, as opposed to anything being wrong
# with machine. Only the GCP wording is listed because that is the only one we
# have actually observed (issue #109); add others as they turn up.
_CAPACITY_EXHAUSTED_MARKERS = (
    "ZONE_RESOURCE_POOL_EXHAUSTED",
    "does not have enough resources available",
    "Size is not available in this region",
)


def _fail_if_capacity_exhausted(output):
    """Fail with an explanatory message if create failed because the provider is full.

    This is an infrastructure condition, not a test failure: the provider has no
    capacity for this size in this region right now. Called before the generic
    create assertion so the cause is obvious in the CI log.
    """
    for marker in _CAPACITY_EXHAUSTED_MARKERS:
        if marker.lower() in output.lower():
            pytest.fail(
                f"Provider is out of capacity for size '{E2E_SIZE}' in region '{E2E_REGION}' "
                f"({E2E_PROVIDER}). This is a provider-side stockout, not a bug in machine -- "
                f"retry later, or set E2E_REGION / E2E_SIZE to a less contended zone or machine "
                f"type. Provider output:\n{output}"
            )


@pytest.fixture(scope="class")
def instance(config_file, session_id):
    """Create a single instance with all features and destroy it after all tests.

    The instance is created with DNS, a machine type (cloud-init), a custom tag,
    and --wait-for-ip so that all aspects can be verified by individual tests.
    """
    name = _unique_name()
    custom_tag = f"e2e-tag-{uuid.uuid4().hex[:6]}"

    # ---- CREATE with all features ------------------------------------------
    result = run_machine(
        "create",
        "--name",
        name,
        "--type",
        "e2e-basic",
        "--update-dns",
        "--tag",
        custom_tag,
        "--wait-for-ip",
        config_file=config_file,
        session_id=session_id,
    )
    if result.returncode != 0:
        _fail_if_capacity_exhausted(result.stdout + result.stderr)
    assert result.returncode == 0, f"create failed: {result.stderr}"
    create_out = result.stdout + result.stderr
    instance_id = _extract_instance_id(create_out)
    assert instance_id, f"Could not find instance id in output:\n{create_out}"

    info = {
        "name": name,
        "id": instance_id,
        "custom_tag": custom_tag,
        "create_out": create_out,
    }

    yield info

    # ---- TEARDOWN: destroy with DNS cleanup --------------------------------
    destroy_result = run_machine(
        "--verbose",
        "destroy",
        "--no-confirm",
        "--delete-dns",
        instance_id,
        config_file=config_file,
        session_id=session_id,
    )
    if destroy_result.returncode != 0:
        # Do not fail here — the module-scoped leak_check fixture decides that,
        # after it has had a chance to clean up. But make the reason visible.
        print(f"TEARDOWN WARNING: destroy exited {destroy_result.returncode}", flush=True)
        print(f"  stdout: {destroy_result.stdout}", flush=True)
        print(f"  stderr: {destroy_result.stderr}", flush=True)


# ---------------------------------------------------------------------------
# Tests — one instance, many assertions
# ---------------------------------------------------------------------------


class TestCheck:
    """Verify the ``check`` subcommand validates config against the provider API."""

    def test_check_passes_with_valid_config(self, config_file, session_id):
        """Verify that check succeeds when all config values are valid."""
        result = run_machine("check", config_file=config_file, session_id=session_id)
        combined = result.stdout + result.stderr
        assert result.returncode == 0, f"check failed: {combined}"
        assert "All checks passed" in combined

    def test_check_reports_api_auth_pass(self, config_file, session_id):
        """Verify that check reports API authentication as passing."""
        result = run_machine("check", config_file=config_file, session_id=session_id)
        combined = result.stdout + result.stderr
        assert "PASS: API authentication" in combined

    def test_check_reports_ssh_key_pass(self, config_file, session_id):
        """Verify that check reports the configured SSH key as found."""
        result = run_machine("check", config_file=config_file, session_id=session_id)
        combined = result.stdout + result.stderr
        assert "PASS: SSH key" in combined

    def test_check_reports_dns_zone_pass(self, config_file, session_id):
        """Verify that check reports the configured DNS zone as found."""
        result = run_machine("check", config_file=config_file, session_id=session_id)
        combined = result.stdout + result.stderr
        assert "PASS: DNS zone" in combined

    def test_check_fails_with_bad_token(self, tmp_path, session_id):
        """Verify that check fails when the provider rejects the credentials.

        For GCP there is no single "token" field — credentials come from a
        service account file or ADC. We simulate a similar failure by pointing
        at a project the credentials cannot access, which causes the first
        API call (list_ssh_keys) to fail with a permission error.
        """
        cfg_path = tmp_path / "config.yml"
        if E2E_PROVIDER == "digital-ocean":
            _write_config(cfg_path, **{"access-token": "invalid-token-for-e2e-test"})
        elif E2E_PROVIDER == "vultr":
            _write_config(cfg_path, **{"api-key": "invalid-token-for-e2e-test"})
        elif E2E_PROVIDER == "gcp":
            _write_config(cfg_path, **{"project-id": f"nonexistent-project-{uuid.uuid4().hex[:8]}"})
        result = run_machine("check", config_file=cfg_path, session_id=session_id)
        combined = result.stdout + result.stderr
        assert result.returncode != 0, f"check should have failed with bad token: {combined}"
        assert "FAIL: API authentication" in combined

    def test_check_fails_with_bad_ssh_key(self, tmp_path, session_id):
        """Verify that check fails when the SSH key does not exist at the provider."""
        cfg_path = tmp_path / "config.yml"
        _write_config(cfg_path, **{"ssh-key": f"nonexistent-key-{uuid.uuid4().hex[:8]}"})
        result = run_machine("check", config_file=cfg_path, session_id=session_id)
        combined = result.stdout + result.stderr
        assert result.returncode != 0, f"check should have failed with bad SSH key: {combined}"
        assert "FAIL: SSH key" in combined

    def test_check_fails_with_bad_dns_zone(self, tmp_path, session_id):
        """Verify that check fails when the DNS zone does not exist at the provider."""
        cfg_path = tmp_path / "config.yml"
        bogus_zone = f"bogus-{uuid.uuid4().hex[:8]}.example"
        _write_config(cfg_path, **{"dns-zone": bogus_zone})
        result = run_machine("check", config_file=cfg_path, session_id=session_id)
        combined = result.stdout + result.stderr
        assert result.returncode != 0, f"check should have failed with bad DNS zone: {combined}"
        assert "FAIL: DNS zone" in combined


class TestDnsZonePreFlight:
    """Verify that create fails fast when the configured DNS zone does not exist."""

    def test_create_fails_for_nonexistent_dns_zone(self, tmp_path, session_id):
        bogus_zone = f"bogus-{uuid.uuid4().hex[:8]}.example"
        cfg_path = tmp_path / "config.yml"
        _write_config(cfg_path, **{"dns-zone": bogus_zone})

        result = run_machine(
            "create",
            "--name",
            _unique_name(),
            "--type",
            "e2e-basic",
            "--no-initialize",
            "--update-dns",
            config_file=cfg_path,
            session_id=session_id,
        )
        assert result.returncode != 0, "Expected create to fail for nonexistent DNS zone"
        combined = result.stdout + result.stderr
        assert bogus_zone in combined, f"Error should mention the bogus zone '{bogus_zone}'"
        assert "not found" in combined.lower(), "Error should indicate zone was not found"


class TestInstanceLifecycle:
    """Create one instance with all features and verify each aspect independently.

    A single instance is created (via the class-scoped ``instance`` fixture) with
    DNS, a machine type, and a custom tag.  Each test method verifies a different
    aspect so that failures are reported individually.  The instance is destroyed
    automatically after all tests complete.
    """

    def test_instance_appears_in_list(self, instance, config_file, session_id):
        """Verify the instance shows up in ``list`` with the correct name."""
        result = run_machine(
            "list",
            "--output",
            "json",
            config_file=config_file,
            session_id=session_id,
        )
        assert result.returncode == 0, f"list failed: {result.stderr}"
        instances = json.loads(result.stdout)
        matched = [i for i in instances if str(i["id"]) == instance["id"]]
        assert len(matched) == 1, f"Expected 1 instance with id {instance['id']}, got {len(matched)}"
        assert matched[0]["name"] == instance["name"]

    def test_instance_has_ip(self, instance, config_file, session_id):
        """Verify the instance was assigned an IP address."""
        result = run_machine(
            "list",
            "--output",
            "json",
            config_file=config_file,
            session_id=session_id,
        )
        assert result.returncode == 0
        instances = json.loads(result.stdout)
        matched = [i for i in instances if str(i["id"]) == instance["id"]]
        assert len(matched) == 1
        ip = matched[0]["ip"]
        assert ip is not None, "Instance has no IP address"
        assert ip != "0.0.0.0", "Instance IP is 0.0.0.0 (not yet assigned)"

    def test_dns_record_created(self, instance, config_file, session_id):
        """Verify that a DNS A record was created for the instance."""
        result = run_machine(
            "list-domain",
            "--name",
            instance["name"],
            "--output",
            "json",
            E2E_DNS_ZONE,
            config_file=config_file,
            session_id=session_id,
        )
        assert result.returncode == 0, f"list-domain failed: {result.stderr}"
        records = json.loads(result.stdout)
        a_records = [r for r in records if r.get("name") == instance["name"] and r.get("type") == "A"]
        assert len(a_records) >= 1, f"No A record found for {instance['name']}.{E2E_DNS_ZONE}"

    def test_dns_zone_in_create_output(self, instance):
        """Verify that DNS zone was mentioned in the create output."""
        assert E2E_DNS_ZONE in instance["create_out"], f"DNS zone not mentioned in output:\n{instance['create_out']}"

    def test_type_tag_applied(self, instance, config_file, session_id):
        """Verify that the machine type tag was applied and is filterable."""
        result = run_machine(
            "list",
            "--type",
            "e2e-basic",
            "--output",
            "json",
            config_file=config_file,
            session_id=session_id,
        )
        assert result.returncode == 0
        instances = json.loads(result.stdout)
        matched = [i for i in instances if str(i["id"]) == instance["id"]]
        assert len(matched) == 1, "Instance not found when filtering by type e2e-basic"
        assert matched[0]["type"] == "e2e-basic", "Type tag mismatch"

    def test_custom_tag_applied(self, instance, config_file, session_id):
        """Verify that the custom tag was applied and is filterable."""
        result = run_machine(
            "list",
            "--tag",
            instance["custom_tag"],
            "--output",
            "json",
            config_file=config_file,
            session_id=session_id,
        )
        assert result.returncode == 0
        instances = json.loads(result.stdout)
        matched = [i for i in instances if str(i["id"]) == instance["id"]]
        assert len(matched) == 1, f"Instance not found with tag {instance['custom_tag']}"


# ---------------------------------------------------------------------------
# Firewalls — DigitalOcean only
# ---------------------------------------------------------------------------


def _write_firewall_config(path, type_name, ssh_sources):
    """Write the e2e config plus a machine type whose firewall lets ssh in from
    ssh_sources only, and lets out only https and DNS."""
    _write_config(path)
    sources = ", ".join(f'"{s}"' for s in ssh_sources)
    with open(path, "a") as f:
        f.write(
            f"  {type_name}:\n"
            "    new-user-name: e2euser\n"
            "    firewall:\n"
            "      inbound:\n"
            "        - protocol: tcp\n"
            "          ports: 22\n"
            f"          sources: [{sources}]\n"
            "      outbound:\n"
            "        - protocol: tcp\n"
            "          ports: 443\n"
            '          destinations: [0.0.0.0/0, "::/0"]\n'
            "        - protocol: udp\n"
            "          ports: 53\n"
            '          destinations: [0.0.0.0/0, "::/0"]\n'
        )


def _do_manager():
    import digitalocean

    return digitalocean.Manager(token=E2E_DO_TOKEN)


def _get_firewalls(name):
    """The firewalls with this name, as the API returns them."""
    return [f for f in _do_manager().get_data("firewalls")["firewalls"] if f["name"] == name]


def _rules(rules, address_key):
    """A firewall's rules as comparable tuples, with addresses normalized: the
    API may not return them exactly as they were given."""
    return sorted(
        (
            r["protocol"],
            r.get("ports"),
            tuple(sorted(str(ipaddress.ip_network(a, strict=False)) for a in r[address_key]["addresses"])),
        )
        for r in rules
    )


def _port_answers(ip, port):
    """Whether something accepts a TCP connection. A port the firewall drops
    never answers, so this times out rather than being refused."""
    try:
        with socket.create_connection((ip, port), timeout=5):
            return True
    except OSError:
        return False


def _wait_for_port(ip, port, answers, timeout):
    """Wait for the port to answer (or to stop answering); False on timeout."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _port_answers(ip, port) == answers:
            return True
        time.sleep(5)
    return False


def _create_firewalled_machine(config_path, type_name, session_id):
    result = run_machine(
        "create",
        "--name",
        _unique_name(),
        "--type",
        type_name,
        "--no-initialize",
        "--no-update-dns",
        "--wait-for-ip",
        "--output",
        "json",
        config_file=config_path,
        session_id=session_id,
    )
    combined = result.stdout + result.stderr
    if result.returncode != 0:
        _fail_if_capacity_exhausted(combined)
    assert result.returncode == 0, f"create failed: {combined}"
    return json.loads(result.stdout), result.stderr


@pytest.mark.skipif(E2E_PROVIDER != "digital-ocean", reason="firewalls are supported on DigitalOcean only")
class TestFirewall:
    """Create a machine of a type with a firewall, then a second machine after
    changing the type's rules, and check what the firewall does to the first.

    The tests run in order and build on each other. The type name is unique to
    the run, so concurrent runs don't share a firewall.
    """

    @pytest.fixture(scope="class")
    def runner_ip(self):
        with urllib.request.urlopen("https://api.ipify.org", timeout=15) as response:
            return response.read().decode().strip()

    @pytest.fixture(scope="class")
    def firewalled(self, tmp_path_factory, session_id, runner_ip):
        type_name = f"e2e-fw-{uuid.uuid4().hex[:6]}"
        firewall_name = f"machine-{type_name}"
        tag = f"machine:type:{type_name}"
        config_path = tmp_path_factory.mktemp("e2e-fw") / "config.yml"
        # The documentation range is never seen, but makes the rule a list
        allowed = [f"{runner_ip}/32", "2001:db8::/32"]
        _write_firewall_config(config_path, type_name, allowed)
        info = {
            "type": type_name,
            "firewall_name": firewall_name,
            "tag": tag,
            "config_path": config_path,
            "allowed": allowed,
            "vm_ids": [],
        }
        try:
            vm, stderr = _create_firewalled_machine(config_path, type_name, session_id)
            info["vm_ids"].append(vm["id"])
            info["vm"] = vm
            info["create_err"] = stderr
            yield info
        finally:
            for vm_id in info["vm_ids"]:
                result = run_machine("destroy", "--no-confirm", str(vm_id), config_file=config_path, session_id=session_id)
                if result.returncode != 0:
                    print(f"TEARDOWN WARNING: destroy {vm_id} exited {result.returncode}: {result.stderr}", flush=True)
            # destroy leaves the firewall and the tag, so remove them here
            import digitalocean

            for firewall in _get_firewalls(firewall_name):
                try:
                    digitalocean.Firewall(token=E2E_DO_TOKEN, id=firewall["id"]).destroy()
                except Exception as e:
                    print(f"TEARDOWN WARNING: could not delete firewall {firewall_name}: {e}", flush=True)
            try:
                digitalocean.Tag(token=E2E_DO_TOKEN, name=tag).delete()
            except Exception as e:
                print(f"TEARDOWN WARNING: could not delete tag {tag}: {e}", flush=True)

    def test_create_reports_firewall(self, firewalled):
        assert f"Firewall: {firewalled['firewall_name']}" in firewalled["create_err"]

    def test_firewall_attached_to_type_tag(self, firewalled):
        firewalls = _get_firewalls(firewalled["firewall_name"])
        assert len(firewalls) == 1, f"expected one firewall named {firewalled['firewall_name']}, got {len(firewalls)}"
        assert firewalls[0]["tags"] == [firewalled["tag"]]
        assert firewalled["tag"] in firewalled["vm"]["tags"]

    def test_firewall_rules(self, firewalled):
        firewall = _get_firewalls(firewalled["firewall_name"])[0]
        assert _rules(firewall["inbound_rules"], "sources") == _rules(
            [{"protocol": "tcp", "ports": "22", "sources": {"addresses": firewalled["allowed"]}}], "sources"
        )
        everywhere = {"addresses": ["0.0.0.0/0", "::/0"]}
        assert _rules(firewall["outbound_rules"], "destinations") == _rules(
            [
                {"protocol": "tcp", "ports": "443", "destinations": everywhere},
                {"protocol": "udp", "ports": "53", "destinations": everywhere},
            ],
            "destinations",
        )

    def test_allowed_source_reaches_ssh(self, firewalled):
        assert _wait_for_port(firewalled["vm"]["ip"], 22, answers=True, timeout=300), (
            f"port 22 on {firewalled['vm']['ip']} never answered this host"
        )

    def test_changed_rules_apply_to_existing_machines(self, firewalled, session_id):
        """Creating another machine of the type with only a source this host
        isn't in replaces the rules, and the first machine stops answering."""
        _write_firewall_config(firewalled["config_path"], firewalled["type"], ["192.0.2.0/24"])
        vm, _ = _create_firewalled_machine(firewalled["config_path"], firewalled["type"], session_id)
        firewalled["vm_ids"].append(vm["id"])

        firewalls = _get_firewalls(firewalled["firewall_name"])
        assert len(firewalls) == 1, f"expected the firewall to be updated, got {len(firewalls)} firewalls"
        assert _rules(firewalls[0]["inbound_rules"], "sources") == _rules(
            [{"protocol": "tcp", "ports": "22", "sources": {"addresses": ["192.0.2.0/24"]}}], "sources"
        )
        assert _wait_for_port(firewalled["vm"]["ip"], 22, answers=False, timeout=180), (
            f"port 22 on {firewalled['vm']['ip']} still answers after the rules changed"
        )


# ---------------------------------------------------------------------------
# Region fallback — run on demand (E2E_STOCKOUT), not on every CI run
# ---------------------------------------------------------------------------


def _region_without_capacity():
    """A region the provider says has no capacity for E2E_SIZE, or None.

    A real stockout can't be arranged, so stand one in with a region the size
    isn't offered in: the provider rejects a create there the same way.
    """
    if E2E_STOCKOUT_REGION:
        return E2E_STOCKOUT_REGION
    if E2E_PROVIDER == "digital-ocean":
        from machine.providers.digitalocean import DigitalOceanProvider, VALID_REGIONS

        provider = DigitalOceanProvider({"access-token": E2E_DO_TOKEN})
    elif E2E_PROVIDER == "vultr":
        from machine.providers.vultr import VultrProvider, VALID_REGIONS

        provider = VultrProvider({"api-key": E2E_VULTR_API_KEY})
    else:
        return None  # GCP can't say which zones have capacity
    for region in VALID_REGIONS:
        region = region.lower()
        if region != E2E_REGION.lower() and provider.has_capacity(region, E2E_SIZE) is False:
            return region
    return None


@pytest.mark.skipif(not E2E_STOCKOUT, reason="E2E_STOCKOUT not set")
class TestRegionFallback:
    """Verify create falls back to the next region when the provider has no
    capacity for the size in a region."""

    @pytest.fixture(scope="class")
    def full_region(self):
        region = _region_without_capacity()
        if not region:
            pytest.skip(f"no region found without capacity for size '{E2E_SIZE}'; set E2E_STOCKOUT_REGION")
        print(f"Region standing in for a stockout: {region}", flush=True)
        return region

    def test_region_without_capacity_is_tried_last(self, tmp_path, session_id, full_region):
        """With the full region listed first, the machine is created in the next one."""
        cfg_path = tmp_path / "config.yml"
        _write_config(cfg_path, region=[full_region, E2E_REGION])
        name = _unique_name()
        result = run_machine(
            "create",
            "--name",
            name,
            "--no-initialize",
            "--no-update-dns",
            "--wait-for-ip",
            "--output",
            "json",
            config_file=cfg_path,
            session_id=session_id,
        )
        combined = result.stdout + result.stderr
        if result.returncode != 0:
            _fail_if_capacity_exhausted(combined)
        assert result.returncode == 0, f"create failed: {combined}"
        vm = json.loads(result.stdout)
        try:
            assert vm["region"].lower() == E2E_REGION.lower(), f"created in the wrong region: {combined}"
            assert f"Region {full_region} reports no capacity" in result.stderr
            assert f"Region: {vm['region']}" in result.stderr
        finally:
            run_machine("destroy", "--no-confirm", vm["id"], config_file=cfg_path, session_id=session_id)

    def test_capacity_error_from_create_is_recognized(self, tmp_path, session_id, full_region):
        """A create the provider refuses for lack of capacity is reported as
        such, not as some other API error. With a single region there is no
        capacity check beforehand, so this is the provider's own refusal."""
        cfg_path = tmp_path / "config.yml"
        _write_config(cfg_path, region=full_region)
        result = run_machine(
            "create",
            "--name",
            _unique_name(),
            "--no-initialize",
            "--no-update-dns",
            config_file=cfg_path,
            session_id=session_id,
        )
        combined = result.stdout + result.stderr
        if result.returncode == 0:
            instance_id = _extract_instance_id(combined)
            if instance_id:
                run_machine("destroy", "--no-confirm", instance_id, config_file=cfg_path, session_id=session_id)
            pytest.fail(f"create unexpectedly succeeded in {full_region}: {combined}")
        assert f"no capacity for size {E2E_SIZE} in any region tried: {full_region}" in result.stderr, combined
