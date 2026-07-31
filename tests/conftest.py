"""Shared pytest + Hypothesis configuration for the receipt-to-spreadsheet suite.

Registers two Hypothesis profiles:

* ``default`` — 100 examples, no per-example deadline, used for local runs.
* ``ci``      — 500 examples, used in continuous integration for deeper search.

Select a profile with ``HYPOTHESIS_PROFILE=ci pytest`` or by calling
``hypothesis.settings.load_profile("ci")``. The ``default`` profile is loaded
automatically unless ``HYPOTHESIS_PROFILE`` names another registered profile.
"""

from __future__ import annotations

import os

from hypothesis import HealthCheck, settings

settings.register_profile(
    "default",
    max_examples=100,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)

settings.register_profile(
    "ci",
    max_examples=500,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)

settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "default"))
