"""Unit tests for 64-bit DXGI VRAM detection and the 16 GB RAM Built-in Offline AI gate."""

import ctypes

import pytest

from backend import hardware
from backend.hardware import (
    DXGI_ADAPTER_DESC1,
    GIB_BYTES,
    GPUInfo,
    OFFLINE_RAM_GATE_MESSAGE,
    VENDOR_AMD,
    VENDOR_INTEL,
    VENDOR_MICROSOFT,
    VENDOR_NVIDIA,
    detect_hardware,
    is_offline_ai_eligible,
    recommend_offline_tier,
    select_backend_preferences,
)


def test_dxgi_struct_uses_64bit_dedicated_video_memory_field():
    # On 64-bit Windows, SIZE_T DedicatedVideoMemory must be 8 bytes (no 32-bit 4 GB truncation)
    if ctypes.sizeof(ctypes.c_void_p) == 8:
        assert DXGI_ADAPTER_DESC1.DedicatedVideoMemory.size == 8

    desc = DXGI_ADAPTER_DESC1()
    twenty_four_gb = 24 * GIB_BYTES
    desc.DedicatedVideoMemory = twenty_four_gb
    assert desc.DedicatedVideoMemory == twenty_four_gb
    assert desc.DedicatedVideoMemory > 0xFFFFFFFF


@pytest.mark.parametrize(
    ("ram_gb", "expected_eligible"),
    [
        (4, False),
        (8, False),
        (15.9, False),
        (16, True),
        (32, True),
        (64, True),
    ],
)
def test_16gb_ram_gate(ram_gb: float, expected_eligible: bool):
    ram_bytes = int(ram_gb * GIB_BYTES)
    assert is_offline_ai_eligible(ram_bytes) is expected_eligible


def test_detect_hardware_enforces_16gb_gate_and_64bit_vram(monkeypatch):
    eight_gb_ram = 8 * GIB_BYTES
    twelve_gb_vram = 12 * GIB_BYTES

    monkeypatch.setattr(hardware, "query_system_ram_bytes", lambda: eight_gb_ram)
    monkeypatch.setattr(
        hardware,
        "query_dxgi_adapters",
        lambda: [
            GPUInfo(
                name="NVIDIA GeForce RTX 3060",
                vendor_id=VENDOR_NVIDIA,
                vendor_name="NVIDIA",
                dedicated_vram_bytes=twelve_gb_vram,
                dedicated_vram_gb=12.0,
                is_discrete=True,
                is_software=False,
            )
        ],
    )
    monkeypatch.setattr(hardware, "query_battery_present", lambda: False)
    monkeypatch.setattr(hardware, "query_disk_space", lambda _p=None: (100 * GIB_BYTES, 500 * GIB_BYTES))
    monkeypatch.setattr(hardware, "detect_backends", lambda _g: (True, "cuda12", True, True))

    info_low_ram = detect_hardware()
    assert info_low_ram.builtin_offline_eligible is False
    assert info_low_ram.offline_disabled_reason == OFFLINE_RAM_GATE_MESSAGE
    assert info_low_ram.recommended_offline_tier is None
    # 12 GB VRAM must not overflow 32-bit boundary
    assert info_low_ram.max_dedicated_vram_bytes == twelve_gb_vram
    assert info_low_ram.max_dedicated_vram_gb == 12.0

    # Now verify 32 GB RAM + 24 GB VRAM unlocks Built-in Offline AI and selects vram_24gb tier
    thirty_two_gb_ram = 32 * GIB_BYTES
    twenty_four_gb_vram = 24 * GIB_BYTES
    monkeypatch.setattr(hardware, "query_system_ram_bytes", lambda: thirty_two_gb_ram)
    monkeypatch.setattr(
        hardware,
        "query_dxgi_adapters",
        lambda: [
            GPUInfo(
                name="NVIDIA GeForce RTX 4090",
                vendor_id=VENDOR_NVIDIA,
                vendor_name="NVIDIA",
                dedicated_vram_bytes=twenty_four_gb_vram,
                dedicated_vram_gb=24.0,
                is_discrete=True,
                is_software=False,
            ),
            GPUInfo(
                name="Microsoft Basic Render Driver",
                vendor_id=VENDOR_MICROSOFT,
                vendor_name="Microsoft",
                dedicated_vram_bytes=0,
                dedicated_vram_gb=0.0,
                is_discrete=False,
                is_software=True,
            ),
        ],
    )

    info_high_ram = detect_hardware()
    assert info_high_ram.builtin_offline_eligible is True
    assert info_high_ram.offline_disabled_reason is None
    assert info_high_ram.max_dedicated_vram_bytes == twenty_four_gb_vram
    assert info_high_ram.primary_gpu is not None
    assert info_high_ram.primary_gpu.name == "NVIDIA GeForce RTX 4090"
    assert info_high_ram.preferred_backend == "cuda12"
    assert info_high_ram.fallback_backend == "vulkan"
    assert info_high_ram.recommended_offline_tier == "vram_24gb"


def test_backend_preference_order_and_tier_selection():
    amd_gpu = [GPUInfo(name="AMD Radeon RX 7800 XT", vendor_id=VENDOR_AMD, vendor_name="AMD", dedicated_vram_bytes=16 * GIB_BYTES, is_discrete=True)]
    assert select_backend_preferences(amd_gpu, None, vulkan_available=True) == ("vulkan", "cpu")
    assert select_backend_preferences(amd_gpu, None, vulkan_available=False) == ("cpu", "cpu")

    intel_gpu = [GPUInfo(name="Intel Arc A770", vendor_id=VENDOR_INTEL, vendor_name="Intel", dedicated_vram_bytes=16 * GIB_BYTES, is_discrete=True)]
    assert select_backend_preferences(intel_gpu, None, vulkan_available=True) == ("vulkan", "cpu")

    assert recommend_offline_tier(16 * GIB_BYTES, 8 * GIB_BYTES) == "vram_8gb"
    assert recommend_offline_tier(16 * GIB_BYTES, 4 * GIB_BYTES) == "vram_4gb"
    assert recommend_offline_tier(64 * GIB_BYTES, 32 * GIB_BYTES) == "vram_32gb"


def test_resilient_fallback_on_partial_probe_failure(monkeypatch):
    def _boom():
        raise RuntimeError("DXGI unavailable")

    monkeypatch.setattr(hardware, "query_system_ram_bytes", lambda: 16 * GIB_BYTES)
    monkeypatch.setattr(hardware, "query_dxgi_adapters", _boom)
    monkeypatch.setattr(hardware, "query_battery_present", _boom)
    monkeypatch.setattr(hardware, "query_disk_space", lambda _p=None: _boom())
    monkeypatch.setattr(hardware, "detect_backends", lambda _g: (False, None, False, False))

    info = detect_hardware()
    assert info.builtin_offline_eligible is True
    assert info.preferred_backend == "cpu"
    assert info.fallback_backend == "cpu"
    assert info.recommended_offline_tier == "vram_4gb"
    assert len(info.warnings) == 3


def test_live_windows_detect_hardware_smoke():
    info = detect_hardware()
    assert info.total_ram_bytes > 0
    assert info.preferred_backend in ("cuda13", "cuda12", "vulkan", "cpu")
