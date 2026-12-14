"""A deliberately flaky test, used to demonstrate flaky-failure detection.

It only runs when the repository variable FLAKY_DEMO is set to "1"
(Settings > Secrets and variables > Actions > Variables). It then fails about
half the time on the same commit, which is exactly what a flaky test looks like.
"""

import os
import random

import pytest


@pytest.mark.skipif(os.environ.get("FLAKY_DEMO") != "1", reason="flaky demo disabled")
def test_inventory_service_responds_in_time():
    simulated_latency_ms = random.randint(50, 150)
    assert simulated_latency_ms < 100, f"inventory service took {simulated_latency_ms} ms"
