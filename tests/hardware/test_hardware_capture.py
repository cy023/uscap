"""Opt-in hardware integration tests (run via: pytest -m hardware tests/hardware/)."""

from __future__ import annotations

import os
import time

import pytest

from uscap.capture import CaptureConfig, CaptureSession

pytestmark = pytest.mark.hardware


def test_hardware_dual_layer_capture_smoke() -> None:
    """Capture 1 second of live dual-layer traffic on USCAP_TEST_DEV."""
    target_dev = os.environ.get("USCAP_TEST_DEV")
    if not target_dev:
        pytest.skip("Set USCAP_TEST_DEV (e.g. 1.12 or /dev/sda) after running setup_env.sh")

    session = CaptureSession(CaptureConfig(dev=target_dev, snaplen=64))
    session.start()
    try:
        time.sleep(1.0)
    finally:
        stats = session.stop()

    assert stats.duration_ms >= 500.0
