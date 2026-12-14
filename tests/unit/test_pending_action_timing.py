from datetime import timedelta

from server.config import settings
from server.services import pending_actions


def test_quiet_period_outlasts_the_lease_the_grace_and_one_provider_call():
    # "failed" is only safe once no attempt can still be running or landing:
    # the lease, then the sweep's grace, then one provider call that began just before.
    slowest_attempt = (
        pending_actions.PROCESSING_LEASE
        + pending_actions.SWEEP_GRACE
        + timedelta(seconds=settings.PROVIDER_TIMEOUT_SECONDS)
    )
    assert pending_actions.RECONCILE_QUIET_PERIOD > slowest_attempt
