"""Windows hardware detection engine for FixAI.

Queries:
- System RAM via Win32 `GlobalMemoryStatusEx` (`ullTotalPhys`) and enforces the 16 GB RAM gate.
- 64-bit dedicated VRAM and GPU vendor IDs via DXGI (`IDXGIFactory1` / `IDXGIAdapter1.GetDesc1`),
  avoiding WMI 32-bit `AdapterRAM` truncation bugs.
- Form factor / battery status via Win32 `GetSystemPowerStatus`.
- Free disk space via Win32 `GetDiskFreeSpaceExW`.
- Inference backend availability (CUDA 13, CUDA 12, Vulkan, AVX2).
"""

import ctypes
from ctypes import POINTER, Structure, byref, c_int32, c_size_t, c_uint32, c_uint64, c_wchar, c_wchar_p
import os
from pathlib import Path
import sys
from typing import List, Optional, Tuple

from pydantic import BaseModel, Field

GIB_BYTES = 1024 ** 3
MIN_OFFLINE_RAM_GB = 16
MIN_OFFLINE_RAM_BYTES = MIN_OFFLINE_RAM_GB * GIB_BYTES
OFFLINE_RAM_GATE_MESSAGE = (
    "Requires 16 GB+ RAM. Please use Cloud AI or External Local Server."
)

VENDOR_NVIDIA = 0x10DE
VENDOR_AMD = 0x1002
VENDOR_INTEL = 0x8086
VENDOR_MICROSOFT = 0x1414

VENDOR_NAMES = {
    VENDOR_NVIDIA: "NVIDIA",
    VENDOR_AMD: "AMD",
    VENDOR_INTEL: "Intel",
    VENDOR_MICROSOFT: "Microsoft",
}

DXGI_ERROR_NOT_FOUND = 0x887A0002
DXGI_ADAPTER_FLAG_SOFTWARE = 0x2
PF_AVX2_INSTRUCTIONS_AVAILABLE = 40

# Threshold above which an AMD/Intel GPU is classified as discrete vs small iGPU buffer
DISCRETE_VRAM_THRESHOLD_BYTES = 1 * GIB_BYTES


class GPUInfo(BaseModel):
    """Enumerated DXGI graphics adapter descriptor."""

    name: str
    vendor_id: int
    vendor_name: str
    device_id: int = 0
    dedicated_vram_bytes: int = 0
    dedicated_vram_gb: float = 0.0
    shared_system_memory_bytes: int = 0
    is_discrete: bool = False
    is_software: bool = False


class HardwareInfo(BaseModel):
    """Normalized hardware capabilities and offline AI eligibility assessment."""

    total_ram_bytes: int = 0
    total_ram_gb: float = 0.0
    builtin_offline_eligible: bool = False
    offline_disabled_reason: Optional[str] = None
    gpus: List[GPUInfo] = Field(default_factory=list)
    primary_gpu: Optional[GPUInfo] = None
    max_dedicated_vram_bytes: int = 0
    max_dedicated_vram_gb: float = 0.0
    is_laptop: bool = False
    has_battery: bool = False
    disk_free_bytes: int = 0
    disk_total_bytes: int = 0
    cuda_available: bool = False
    cuda_version: Optional[str] = None
    vulkan_available: bool = False
    avx2_available: bool = False
    preferred_backend: str = "cpu"
    fallback_backend: str = "cpu"
    recommended_offline_tier: Optional[str] = None
    warnings: List[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Win32 / DXGI ctypes & comtypes definitions
# ---------------------------------------------------------------------------


class _MEMORYSTATUSEX(Structure):
    _fields_ = [
        ("dwLength", c_uint32),
        ("dwMemoryLoad", c_uint32),
        ("ullTotalPhys", c_uint64),
        ("ullAvailPhys", c_uint64),
        ("ullTotalPageFile", c_uint64),
        ("ullAvailPageFile", c_uint64),
        ("ullTotalVirtual", c_uint64),
        ("ullAvailVirtual", c_uint64),
        ("ullAvailExtendedVirtual", c_uint64),
    ]


class _SYSTEM_POWER_STATUS(Structure):
    _fields_ = [
        ("ACLineStatus", ctypes.c_ubyte),
        ("BatteryFlag", ctypes.c_ubyte),
        ("BatteryLifePercent", ctypes.c_ubyte),
        ("SystemStatusFlag", ctypes.c_ubyte),
        ("BatteryLifeTime", c_uint32),
        ("BatteryFullLifeTime", c_uint32),
    ]


class _LUID(Structure):
    _fields_ = [
        ("LowPart", c_uint32),
        ("HighPart", c_int32),
    ]


class DXGI_ADAPTER_DESC1(Structure):
    """Win32 DXGI_ADAPTER_DESC1 structure using 64-bit `c_size_t` VRAM fields."""

    _fields_ = [
        ("Description", c_wchar * 128),
        ("VendorId", c_uint32),
        ("DeviceId", c_uint32),
        ("SubSysId", c_uint32),
        ("Revision", c_uint32),
        ("DedicatedVideoMemory", c_size_t),
        ("DedicatedSystemMemory", c_size_t),
        ("SharedSystemMemory", c_size_t),
        ("AdapterLuid", _LUID),
        ("Flags", c_uint32),
    ]


def _classify_gpu(
    description: str,
    vendor_id: int,
    device_id: int,
    dedicated_vram_bytes: int,
    shared_system_memory_bytes: int,
    flags: int,
) -> GPUInfo:
    """Normalize raw DXGI adapter fields into a typed GPUInfo model."""
    is_software = bool(flags & DXGI_ADAPTER_FLAG_SOFTWARE) or vendor_id == VENDOR_MICROSOFT
    vendor_name = VENDOR_NAMES.get(vendor_id, f"0x{vendor_id:04X}")
    lower_name = description.lower()

    if is_software:
        is_discrete = False
    elif vendor_id == VENDOR_NVIDIA:
        is_discrete = True
    elif vendor_id == VENDOR_AMD:
        is_discrete = (
            dedicated_vram_bytes >= DISCRETE_VRAM_THRESHOLD_BYTES
            and "radeon(tm) graphics" not in lower_name
            and "radeon graphics" not in lower_name
        )
    elif vendor_id == VENDOR_INTEL:
        is_discrete = "arc" in lower_name or dedicated_vram_bytes >= DISCRETE_VRAM_THRESHOLD_BYTES
    else:
        is_discrete = dedicated_vram_bytes >= DISCRETE_VRAM_THRESHOLD_BYTES

    return GPUInfo(
        name=description.strip(),
        vendor_id=vendor_id,
        vendor_name=vendor_name,
        device_id=device_id,
        dedicated_vram_bytes=dedicated_vram_bytes,
        dedicated_vram_gb=round(dedicated_vram_bytes / GIB_BYTES, 2),
        shared_system_memory_bytes=shared_system_memory_bytes,
        is_discrete=is_discrete,
        is_software=is_software,
    )


def query_system_ram_bytes() -> int:
    """Query total physical system RAM in bytes via Win32 GlobalMemoryStatusEx."""
    if sys.platform != "win32":
        raise OSError("GlobalMemoryStatusEx is only supported on Windows.")
    status = _MEMORYSTATUSEX()
    status.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(byref(status)):
        raise ctypes.WinError()
    return int(status.ullTotalPhys)


def query_dxgi_adapters() -> List[GPUInfo]:
    """Enumerate GPU adapters and 64-bit DedicatedVideoMemory via DXGI."""
    if sys.platform != "win32":
        raise OSError("DXGI adapter enumeration is only supported on Windows.")

    from comtypes import COMError, COMMETHOD, GUID, HRESULT, IUnknown
    from ctypes import c_void_p

    class IDXGIObject(IUnknown):
        _iid_ = GUID("{aec22fb8-76f3-4639-9be0-28eb43a67a2e}")
        _methods_ = [
            COMMETHOD([], HRESULT, "SetPrivateData", (["in"], POINTER(GUID), "Name"), (["in"], c_uint32, "DataSize"), (["in"], c_void_p, "pData")),
            COMMETHOD([], HRESULT, "SetPrivateDataInterface", (["in"], POINTER(GUID), "Name"), (["in"], POINTER(IUnknown), "pUnknown")),
            COMMETHOD([], HRESULT, "GetPrivateData", (["in"], POINTER(GUID), "Name"), (["in", "out"], POINTER(c_uint32), "pDataSize"), (["out"], c_void_p, "pData")),
            COMMETHOD([], HRESULT, "GetParent", (["in"], POINTER(GUID), "riid"), (["out"], POINTER(c_void_p), "ppParent")),
        ]

    class IDXGIAdapter(IDXGIObject):
        _iid_ = GUID("{2411e7e1-12ac-4ccf-bd14-9798e8534dc0}")
        _methods_ = [
            COMMETHOD([], HRESULT, "EnumOutputs", (["in"], c_uint32, "Output"), (["out"], POINTER(c_void_p), "ppOutput")),
            COMMETHOD([], HRESULT, "GetDesc", (["out"], c_void_p, "pDesc")),
            COMMETHOD([], HRESULT, "CheckInterfaceSupport", (["in"], POINTER(GUID), "InterfaceName"), (["out"], POINTER(c_uint64), "pUMDVersion")),
        ]

    class IDXGIAdapter1(IDXGIAdapter):
        _iid_ = GUID("{29038f61-3839-4626-91fd-086879011a05}")
        _methods_ = [
            COMMETHOD([], HRESULT, "GetDesc1", (["out"], POINTER(DXGI_ADAPTER_DESC1), "pDesc")),
        ]

    class IDXGIFactory(IDXGIObject):
        _iid_ = GUID("{7b7166ec-21c7-44ae-b21a-c9ae321ae369}")
        _methods_ = [
            COMMETHOD([], HRESULT, "EnumAdapters", (["in"], c_uint32, "Adapter"), (["out"], POINTER(POINTER(IDXGIAdapter)), "ppAdapter")),
            COMMETHOD([], HRESULT, "MakeWindowAssociation", (["in"], c_void_p, "WindowHandle"), (["in"], c_uint32, "Flags")),
            COMMETHOD([], HRESULT, "GetWindowAssociation", (["out"], POINTER(c_void_p), "pWindowHandle")),
            COMMETHOD([], HRESULT, "CreateSwapChain", (["in"], POINTER(IUnknown), "pDevice"), (["in"], c_void_p, "pDesc"), (["out"], POINTER(c_void_p), "ppSwapChain")),
            COMMETHOD([], HRESULT, "CreateSoftwareAdapter", (["in"], c_void_p, "Module"), (["out"], POINTER(POINTER(IDXGIAdapter)), "ppAdapter")),
        ]

    class IDXGIFactory1(IDXGIFactory):
        _iid_ = GUID("{770aae78-f26f-4dba-a829-253c83d1b387}")
        _methods_ = [
            COMMETHOD([], HRESULT, "EnumAdapters1", (["in"], c_uint32, "Adapter"), (["out"], POINTER(POINTER(IDXGIAdapter1)), "ppAdapter")),
            COMMETHOD([], ctypes.c_int32, "IsCurrent"),
        ]

    dxgi = ctypes.windll.dxgi
    dxgi.CreateDXGIFactory1.argtypes = [POINTER(GUID), POINTER(POINTER(IDXGIFactory1))]
    dxgi.CreateDXGIFactory1.restype = HRESULT

    factory = POINTER(IDXGIFactory1)()
    hr = dxgi.CreateDXGIFactory1(byref(IDXGIFactory1._iid_), byref(factory))
    if hr < 0:
        raise ctypes.WinError(hr)

    adapters: List[GPUInfo] = []
    index = 0
    while True:
        try:
            adapter = factory.EnumAdapters1(index)
        except (COMError, OSError) as exc:
            # COMError when DXGI_ERROR_NOT_FOUND (0x887A0002) is returned
            hr_code = getattr(exc, "hresult", None)
            if hr_code is None and exc.args:
                hr_code = exc.args[0]
            if hr_code in (-2005270526, DXGI_ERROR_NOT_FOUND):
                break
            raise
        desc = adapter.GetDesc1()
        adapters.append(
            _classify_gpu(
                description=desc.Description,
                vendor_id=int(desc.VendorId),
                device_id=int(desc.DeviceId),
                dedicated_vram_bytes=int(desc.DedicatedVideoMemory),
                shared_system_memory_bytes=int(desc.SharedSystemMemory),
                flags=int(desc.Flags),
            )
        )
        index += 1

    return adapters


def _query_wmi_battery_present() -> Optional[bool]:
    """Query WMI Win32_Battery via comtypes SWbemLocator; returns None if WMI unavailable."""
    try:
        import comtypes
        import comtypes.client

        comtypes.CoInitialize()
        try:
            locator = comtypes.client.CreateObject("WbemScripting.SWbemLocator")
            svc = locator.ConnectServer(".", r"root\cimv2")
            batteries = svc.ExecQuery("SELECT BatteryStatus FROM Win32_Battery")
            return int(batteries.Count) > 0
        finally:
            comtypes.CoUninitialize()
    except Exception:
        return None


def query_battery_present() -> bool:
    """Return True if the system reports a physical battery via WMI Win32_Battery."""
    if sys.platform != "win32":
        return False
    wmi_result = _query_wmi_battery_present()
    if wmi_result is not None:
        return wmi_result
    power = _SYSTEM_POWER_STATUS()
    if not ctypes.windll.kernel32.GetSystemPowerStatus(byref(power)):
        raise ctypes.WinError()
    # BatteryFlag 128 = No system battery; 255 = Unknown status
    return power.BatteryFlag not in (128, 255) and (power.BatteryFlag & 128) == 0


def query_disk_space(target_path: Optional[Path] = None) -> Tuple[int, int]:
    """Query (free_bytes_available, total_bytes) via Win32 GetDiskFreeSpaceExW."""
    if sys.platform != "win32":
        return (0, 0)
    resolved = Path(target_path) if target_path is not None else Path(
        os.environ.get("LOCALAPPDATA", str(Path.home()))
    )
    while not resolved.exists() and resolved.parent != resolved:
        resolved = resolved.parent

    free_avail = c_uint64(0)
    total_bytes = c_uint64(0)
    total_free = c_uint64(0)
    ok = ctypes.windll.kernel32.GetDiskFreeSpaceExW(
        c_wchar_p(str(resolved)),
        byref(free_avail),
        byref(total_bytes),
        byref(total_free),
    )
    if not ok:
        raise ctypes.WinError()
    return (int(free_avail.value), int(total_bytes.value))


def _can_load_dll(dll_name: str) -> bool:
    """Attempt to load a Windows DLL by name without crashing."""
    try:
        ctypes.WinDLL(dll_name)
        return True
    except OSError:
        return False


def _detect_cuda_version() -> Tuple[bool, Optional[str]]:
    """Detect NVIDIA driver (`nvcuda.dll`) and CUDA 13/12 runtime presence."""
    if sys.platform != "win32":
        return (False, None)
    try:
        nvcuda = ctypes.WinDLL("nvcuda.dll")
    except OSError:
        return (False, None)

    # Query driver CUDA version via cuDriverGetVersion if available (e.g. 13000 = CUDA 13.0)
    try:
        driver_version = c_int32(0)
        if hasattr(nvcuda, "cuDriverGetVersion"):
            rc = nvcuda.cuDriverGetVersion(byref(driver_version))
            if rc == 0 and driver_version.value >= 13000:
                return (True, "cuda13")
            if rc == 0 and driver_version.value >= 12000:
                return (True, "cuda12")
    except Exception:
        pass

    for dll in ("cudart64_13.dll", "cudart64_130.dll"):
        if _can_load_dll(dll):
            return (True, "cuda13")
    for dll in ("cudart64_12.dll", "cudart64_120.dll"):
        if _can_load_dll(dll):
            return (True, "cuda12")

    # Driver present without matching runtime DLL; prefer cuda12 conservatively
    return (True, "cuda12")


def detect_backends(gpus: List[GPUInfo]) -> Tuple[bool, Optional[str], bool, bool]:
    """Probe CUDA, Vulkan, and AVX2 availability on the host."""
    has_nvidia = any(gpu.vendor_id == VENDOR_NVIDIA and not gpu.is_software for gpu in gpus)
    cuda_available, cuda_version = _detect_cuda_version() if has_nvidia else (False, None)
    vulkan_available = _can_load_dll("vulkan-1.dll") if sys.platform == "win32" else False
    avx2_available = (
        bool(ctypes.windll.kernel32.IsProcessorFeaturePresent(PF_AVX2_INSTRUCTIONS_AVAILABLE))
        if sys.platform == "win32"
        else False
    )
    return (cuda_available, cuda_version, vulkan_available, avx2_available)


def select_backend_preferences(
    gpus: List[GPUInfo],
    cuda_version: Optional[str],
    vulkan_available: bool,
) -> Tuple[str, str]:
    """Return (preferred_backend, fallback_backend) following the FixAI fallback order."""
    hardware_gpus = [gpu for gpu in gpus if not gpu.is_software]
    nvidia_gpu = next((g for g in hardware_gpus if g.vendor_id == VENDOR_NVIDIA), None)
    if nvidia_gpu is not None:
        preferred = cuda_version or ("vulkan" if vulkan_available else "cpu")
        fallback = "vulkan" if preferred.startswith("cuda") and vulkan_available else "cpu"
        return (preferred, fallback)

    amd_or_intel = next(
        (g for g in hardware_gpus if g.vendor_id in (VENDOR_AMD, VENDOR_INTEL)),
        None,
    )
    if amd_or_intel is not None:
        return ("vulkan", "cpu") if vulkan_available else ("cpu", "cpu")

    return ("cpu", "cpu")


def is_offline_ai_eligible(total_ram_bytes: int) -> bool:
    """Enforce the strict 16 GB minimum system RAM gate for Built-in Offline AI."""
    return total_ram_bytes >= MIN_OFFLINE_RAM_BYTES


def recommend_offline_tier(total_ram_bytes: int, max_vram_bytes: int) -> Optional[str]:
    """Select the highest offline GGUF tier matching RAM and 64-bit VRAM limits."""
    if not is_offline_ai_eligible(total_ram_bytes):
        return None

    ram_gb = total_ram_bytes / GIB_BYTES
    vram_gb = max_vram_bytes / GIB_BYTES

    if vram_gb >= 32 and ram_gb >= 64:
        return "vram_32gb"
    if vram_gb >= 24 and ram_gb >= 32:
        return "vram_24gb"
    if vram_gb >= 16 and ram_gb >= 32:
        return "vram_16gb"
    if vram_gb >= 12:
        return "vram_12gb"
    if vram_gb >= 8:
        return "vram_8gb"
    if vram_gb >= 6:
        return "vram_6gb"
    return "vram_4gb"


def _select_primary_gpu(gpus: List[GPUInfo]) -> Optional[GPUInfo]:
    """Choose the best hardware GPU (preferring discrete over integrated over software)."""
    hardware_gpus = [g for g in gpus if not g.is_software]
    if not hardware_gpus:
        return None
    return max(
        hardware_gpus,
        key=lambda g: (
            1 if g.is_discrete else 0,
            1 if g.vendor_id == VENDOR_NVIDIA else 0,
            g.dedicated_vram_bytes,
        ),
    )


def detect_hardware(target_path: Optional[Path] = None) -> HardwareInfo:
    """Collect hardware capabilities with resilient partial-failure fallbacks."""
    warnings: List[str] = []

    try:
        total_ram_bytes = query_system_ram_bytes()
    except Exception as exc:
        total_ram_bytes = 0
        warnings.append(f"RAM detection failed: {exc}")

    total_ram_gb = round(total_ram_bytes / GIB_BYTES, 2) if total_ram_bytes > 0 else 0.0
    offline_eligible = is_offline_ai_eligible(total_ram_bytes)
    offline_disabled_reason = None if offline_eligible else OFFLINE_RAM_GATE_MESSAGE

    try:
        gpus = query_dxgi_adapters()
    except Exception as exc:
        gpus = []
        warnings.append(f"DXGI GPU detection failed; falling back to CPU tier: {exc}")

    primary_gpu = _select_primary_gpu(gpus)
    max_vram_bytes = primary_gpu.dedicated_vram_bytes if primary_gpu else 0
    max_vram_gb = round(max_vram_bytes / GIB_BYTES, 2) if max_vram_bytes > 0 else 0.0

    try:
        has_battery = query_battery_present()
    except Exception as exc:
        has_battery = False
        warnings.append(f"Battery detection failed: {exc}")

    try:
        disk_free_bytes, disk_total_bytes = query_disk_space(target_path)
    except Exception as exc:
        disk_free_bytes, disk_total_bytes = (0, 0)
        warnings.append(f"Disk space detection failed: {exc}")

    try:
        cuda_available, cuda_version, vulkan_available, avx2_available = detect_backends(gpus)
    except Exception as exc:
        cuda_available, cuda_version, vulkan_available, avx2_available = (False, None, False, False)
        warnings.append(f"Backend probe failed; falling back to CPU: {exc}")

    preferred_backend, fallback_backend = select_backend_preferences(
        gpus, cuda_version, vulkan_available
    )
    recommended_tier = recommend_offline_tier(total_ram_bytes, max_vram_bytes)

    return HardwareInfo(
        total_ram_bytes=total_ram_bytes,
        total_ram_gb=total_ram_gb,
        builtin_offline_eligible=offline_eligible,
        offline_disabled_reason=offline_disabled_reason,
        gpus=gpus,
        primary_gpu=primary_gpu,
        max_dedicated_vram_bytes=max_vram_bytes,
        max_dedicated_vram_gb=max_vram_gb,
        is_laptop=has_battery,
        has_battery=has_battery,
        disk_free_bytes=disk_free_bytes,
        disk_total_bytes=disk_total_bytes,
        cuda_available=cuda_available,
        cuda_version=cuda_version,
        vulkan_available=vulkan_available,
        avx2_available=avx2_available,
        preferred_backend=preferred_backend,
        fallback_backend=fallback_backend,
        recommended_offline_tier=recommended_tier,
        warnings=warnings,
    )
