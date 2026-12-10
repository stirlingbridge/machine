"""Destroy machines that e2e test runs left behind.

The e2e tests clean up after themselves, but can't if the run is cancelled or
the runner dies. This is run on a schedule by .github/workflows/e2e-cleanup.yml:

    uv run python tests/e2e_sweep.py [--dry-run] [--max-age-hours N]

It uses the same E2E_* environment variables as test_e2e.py. Only machines that
have the tests' name prefix, were created by this tool, and are older than any
running test could be are touched.

Exits non-zero if there was anything to destroy, so that a leak gets noticed.
"""

import argparse
import os
import sys
from datetime import datetime, timedelta, timezone

from machine.providers import create_provider
from machine.util import is_machine_created

NAME_PREFIX = "e2etest-"
DEFAULT_MAX_AGE_HOURS = 2.0

# Per provider: config key -> environment variable, and the DNS zone's variable
_PROVIDER_ENV = {
    "digital-ocean": ({"access-token": "E2E_DO_TOKEN"}, "E2E_DO_DNS_ZONE"),
    "vultr": ({"api-key": "E2E_VULTR_API_KEY"}, "E2E_VULTR_DNS_ZONE"),
    "gcp": ({"project-id": "E2E_GCP_PROJECT_ID"}, "E2E_GCP_DNS_ZONE"),
}


def _age(vm, now):
    """How long ago the machine was created, or None if that isn't known."""
    try:
        # fromisoformat doesn't accept a "Z" suffix before Python 3.11
        created = datetime.fromisoformat(vm.created_at.replace("Z", "+00:00"))
        return now - created
    except (AttributeError, TypeError, ValueError):
        return None


def find_stale(vms, max_age, now):
    """The test machines older than max_age, as (vm, age) pairs."""
    stale = []
    for vm in vms:
        if not vm.name.startswith(NAME_PREFIX) or not is_machine_created(vm):
            continue
        age = _age(vm, now)
        if age is None:
            print(f"Skipping {vm.name} ({vm.id}): can't tell its age from '{vm.created_at}'")
        elif age > max_age:
            stale.append((vm, age))
    return stale


def destroy(provider, vm, dns_zone):
    """Destroy the machine and its DNS record. Returns whether the machine went."""
    try:
        if not provider.destroy_vm(vm.id):
            return False
    except (Exception, SystemExit) as e:  # providers report errors by exiting
        print(f"  failed: {e!r}")
        return False
    if dns_zone:
        try:
            provider.delete_dns_record(dns_zone, vm.name)
        except (Exception, SystemExit) as e:
            print(f"  destroyed, but could not delete its DNS record: {e!r}")
    return True


def sweep(provider, dns_zone, max_age, dry_run=False, now=None):
    """Destroy stale test machines. Returns the process exit status."""
    stale = find_stale(provider.list_vms(), max_age, now or datetime.now(timezone.utc))
    if not stale:
        print("No leaked e2e machines found.")
        return 0

    failed = 0
    for vm, age in stale:
        hours = age.total_seconds() / 3600
        print(f"{'Would destroy' if dry_run else 'Destroying'} {vm.name} ({vm.id}, {vm.region}), {hours:.1f} hours old")
        if not dry_run and not destroy(provider, vm, dns_zone):
            failed += 1

    if dry_run:
        print(f"{len(stale)} leaked e2e machine(s) found.")
    else:
        print(f"{len(stale)} leaked e2e machine(s) found, {len(stale) - failed} destroyed, {failed} could not be.")
    return 1


def main():
    parser = argparse.ArgumentParser(description="Destroy machines that e2e test runs left behind")
    parser.add_argument("--dry-run", action="store_true", help="only report what would be destroyed")
    parser.add_argument("--max-age-hours", type=float, default=DEFAULT_MAX_AGE_HOURS)
    args = parser.parse_args()

    provider_name = os.environ.get("E2E_PROVIDER", "digital-ocean")
    if provider_name not in _PROVIDER_ENV:
        sys.exit(f"Unknown E2E_PROVIDER: {provider_name}")
    keys, zone_var = _PROVIDER_ENV[provider_name]
    missing = [var for var in keys.values() if not os.environ.get(var)]
    if missing:
        sys.exit(f"Not set: {', '.join(missing)}")
    config = {key: os.environ[var] for key, var in keys.items()}
    if provider_name == "gcp" and os.environ.get("E2E_GCP_CREDENTIALS_FILE"):
        config["credentials-file"] = os.environ["E2E_GCP_CREDENTIALS_FILE"]

    provider = create_provider(provider_name, config)
    sys.exit(sweep(provider, os.environ.get(zone_var), timedelta(hours=args.max_age_hours), args.dry_run))


if __name__ == "__main__":
    main()
