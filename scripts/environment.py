"""Collect the local hardware/software environment into a spec sheet.

Hardware changes rarely, so it is cached between runs. Development tools and
their versions change often, so the software section is always re-collected.
The resulting hints are meant to steer query design: a machine with a GPU and
enough VRAM can run generative models locally, a small machine should prefer
CPU-friendly or hosted alternatives.
"""
import calendar
import copy
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
from importlib import metadata
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .common import ScriptFailure, load_config

ENV_SCHEMA_VERSION = 1
ENV_JSON = "environment.json"
ENV_MD = "environment.md"
TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
VERSION_RE = re.compile(r"\d+(?:\.\d+){1,3}(?:[-+~][0-9A-Za-z][0-9A-Za-z.]*)?")
GPU_KEYWORDS = ("vga compatible", "3d controller", "display controller")
LANGUAGES = ("python3", "node", "go", "rustc", "java", "dotnet", "ruby",
             "php", "swift", "kotlinc", "R", "julia", "zig")


def iso_from_ts(ts: float) -> str:
    return time.strftime(TIME_FORMAT, time.gmtime(ts))


def _age_days(timestamp: Any, now_ts: float) -> Optional[float]:
    if not isinstance(timestamp, str) or not timestamp:
        return None
    try:
        parsed = calendar.timegm(time.strptime(timestamp, TIME_FORMAT))
    except (TypeError, ValueError):
        return None
    return max((now_ts - parsed) / 86400.0, 0.0)


def _gb(value: Optional[int]) -> Optional[float]:
    return round(value / (1024 ** 3), 1) if value else None


def _as_int(value: Any) -> Optional[int]:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _read_text(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def run_command(command: List[str], timeout: int) -> Optional[Dict[str, Any]]:
    """Run one probe command. Missing binaries and timeouts are not errors."""
    executable = shutil.which(command[0])
    if not executable:
        return None
    env = dict(os.environ, LC_ALL="C", LANG="C")
    try:
        proc = subprocess.run([executable] + command[1:], capture_output=True,
                              text=True, timeout=timeout, check=False, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return None
    output = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    first_line = next((line.strip() for line in output.splitlines() if line.strip()), "")
    return {"path": executable, "exit_code": proc.returncode,
            "output": output[:8000], "first_line": first_line[:300]}


def _command_output(command: List[str], timeout: int) -> Optional[str]:
    result = run_command(command, timeout)
    return result["first_line"] if result else None


def extract_version(text: str) -> Optional[str]:
    match = VERSION_RE.search(text or "")
    return match.group(0) if match else None


def _vendor(name: str) -> str:
    lowered = (name or "").lower()
    for key, vendor in (("nvidia", "NVIDIA"), ("geforce", "NVIDIA"), ("quadro", "NVIDIA"),
                        ("amd", "AMD"), ("radeon", "AMD"), ("intel", "Intel"),
                        ("apple", "Apple")):
        if key in lowered:
            return vendor
    return "unknown"


# --- hardware probes -------------------------------------------------------

def _cpu_probe(timeout: int) -> Dict[str, Any]:
    info: Dict[str, Any] = {"model": platform.processor() or "unknown",
                           "physical_cores": None,
                           "logical_cores": os.cpu_count()}
    system = platform.system()
    if system == "Linux":
        text = _read_text("/proc/cpuinfo")
        models = [m.strip() for m in re.findall(r"^model name\s*:\s*(.+)$", text, re.M)]
        if models:
            info["model"] = models[0]
        pairs = set()
        physical = core = None
        for line in text.splitlines():
            if line.startswith("processor"):
                if physical is not None and core is not None:
                    pairs.add((physical, core))
                physical = core = None
            elif line.startswith("physical id"):
                physical = line.partition(":")[2].strip()
            elif line.startswith("core id"):
                core = line.partition(":")[2].strip()
        if physical is not None and core is not None:
            pairs.add((physical, core))
        if pairs:
            info["physical_cores"] = len(pairs)
    elif system == "Darwin":
        brand = _command_output(["sysctl", "-n", "machdep.cpu.brand_string"], timeout)
        if brand:
            info["model"] = brand
        info["physical_cores"] = _as_int(
            _command_output(["sysctl", "-n", "hw.physicalcpu"], timeout))
        info["logical_cores"] = _as_int(
            _command_output(["sysctl", "-n", "hw.logicalcpu"], timeout)) \
            or info["logical_cores"]
    return info


def _memory_probe(timeout: int) -> Dict[str, Any]:
    system = platform.system()
    total = None
    if system == "Linux":
        match = re.search(r"^MemTotal:\s*(\d+)\s*kB", _read_text("/proc/meminfo"), re.M)
        total = int(match.group(1)) * 1024 if match else None
    elif system == "Darwin":
        total = _as_int(_command_output(["sysctl", "-n", "hw.memsize"], timeout))
    elif system == "Windows":
        total = _as_int(_command_output(
            ["powershell", "-NoProfile", "-Command",
             "(Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory"], timeout))
    return {"total_gb": _gb(total)}


def _parse_size_gb(text: str, default_unit: str = "MB") -> Optional[float]:
    match = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*(TB|GB|MB|B)?", text or "", re.I)
    if not match:
        return None
    value = float(match.group(1))
    unit = (match.group(2) or default_unit).upper()
    factor = {"B": 1024 ** 3, "MB": 1024, "GB": 1, "TB": 1 / 1024}[unit]
    return round(value / factor, 1)


def _nvidia_gpus(timeout: int) -> List[Dict[str, Any]]:
    result = run_command(["nvidia-smi", "--query-gpu=name,memory.total,driver_version",
                          "--format=csv,noheader,nounits"], timeout)
    if not result or result["exit_code"] != 0:
        return []
    gpus = []
    for line in result["output"].splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 2 or not parts[0]:
            continue
        vram = None
        try:
            vram = round(float(parts[1]) / 1024, 1)
        except ValueError:
            pass
        gpus.append({"vendor": _vendor(parts[0]), "name": parts[0], "vram_gb": vram,
                     "driver": parts[2] if len(parts) > 2 else None,
                     "source": "nvidia-smi"})
    return gpus


def _rocm_gpus(timeout: int) -> List[Dict[str, Any]]:
    result = run_command(["rocm-smi", "--showproductname", "--showmeminfo", "vram",
                          "--json"], timeout)
    if not result or result["exit_code"] != 0:
        return []
    try:
        data = json.loads(result["output"])
    except ValueError:
        return []
    gpus = []
    for card in data.values() if isinstance(data, dict) else []:
        if not isinstance(card, dict):
            continue
        name = next((str(v) for k, v in card.items()
                     if "series" in k.lower() or "sku" in k.lower()), None)
        vram = None
        for key, value in card.items():
            if "vram total" in key.lower():
                digits = re.sub(r"[^0-9]", "", str(value))
                if digits:
                    raw = int(digits)
                    vram = round(raw / 1024 ** 3, 1) if raw > 1024 ** 2 else round(raw / 1024, 1)
        if name:
            gpus.append({"vendor": _vendor(name), "name": name, "vram_gb": vram,
                         "driver": None, "source": "rocm-smi"})
    return gpus


def _lspci_gpus(timeout: int) -> List[Dict[str, Any]]:
    result = run_command(["lspci", "-nn"], timeout)
    if not result:
        return []
    gpus = []
    for line in result["output"].splitlines():
        if any(keyword in line.lower() for keyword in GPU_KEYWORDS):
            name = line.split(": ", 1)[-1].strip()
            gpus.append({"vendor": _vendor(name), "name": name, "vram_gb": None,
                         "driver": None, "source": "lspci"})
    return gpus


def _macos_gpus(timeout: int) -> List[Dict[str, Any]]:
    result = run_command(["system_profiler", "SPDisplaysDataType"], max(timeout, 15))
    if not result:
        return []
    gpus: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None
    for line in result["output"].splitlines():
        stripped = line.strip()
        if stripped.startswith("Chipset Model:"):
            if current:
                gpus.append(current)
            name = stripped.partition(":")[2].strip()
            current = {"vendor": _vendor(name), "name": name, "vram_gb": None,
                       "driver": None, "source": "system_profiler"}
        elif current and stripped.startswith("VRAM (Total):"):
            current["vram_gb"] = _parse_size_gb(stripped.partition(":")[2].strip())
        elif current and stripped.startswith("Vendor:"):
            current["vendor"] = stripped.partition(":")[2].strip() or current["vendor"]
    if current:
        gpus.append(current)
    return gpus


def _windows_gpus(timeout: int) -> List[Dict[str, Any]]:
    result = run_command(
        ["powershell", "-NoProfile", "-Command",
         "Get-CimInstance Win32_VideoController | "
         "Select-Object Name,AdapterRAM | ConvertTo-Json"], max(timeout, 15))
    if not result:
        return []
    try:
        data = json.loads(result["output"])
    except ValueError:
        return []
    entries = data if isinstance(data, list) else [data]
    gpus = []
    for entry in entries:
        if not isinstance(entry, dict) or not entry.get("Name"):
            continue
        gpus.append({"vendor": _vendor(entry["Name"]), "name": entry["Name"],
                     "vram_gb": _gb(_as_int(entry.get("AdapterRAM"))),
                     "driver": None, "source": "powershell"})
    return gpus


def _dedupe_gpus(gpus: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    seen: Dict[str, Dict[str, Any]] = {}
    for gpu in gpus:
        key = (gpu.get("name") or "").lower()
        if key not in seen or (seen[key].get("vram_gb") is None
                               and gpu.get("vram_gb") is not None):
            seen[key] = gpu
    return list(seen.values())


def _gpu_probe(timeout: int) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    system = platform.system()
    candidates: List[Tuple[str, Any]] = [("nvidia-smi", _nvidia_gpus),
                                         ("rocm-smi", _rocm_gpus)]
    if system == "Linux":
        candidates.append(("lspci", _lspci_gpus))
    elif system == "Darwin":
        candidates.append(("system_profiler", _macos_gpus))
    elif system == "Windows":
        candidates.append(("powershell", _windows_gpus))

    tried = []
    for name, probe in candidates:
        if shutil.which(name) is None:
            continue
        tried.append(name)
        gpus = probe(timeout)
        if gpus:
            return _dedupe_gpus(gpus), {"method": name, "status": "found",
                                        "sources_tried": tried}
    return [], {"method": None,
                "status": "none" if tried else "unavailable",
                "sources_tried": tried}


def _os_probe() -> Dict[str, Any]:
    release = platform.release()
    info = {"system": platform.system(), "release": release, "kernel": release,
            "version": platform.version(), "machine": platform.machine(),
            "distribution": None, "platform": platform.platform()}
    if info["system"] == "Linux":
        for line in _read_text("/etc/os-release").splitlines():
            if line.startswith("PRETTY_NAME="):
                info["distribution"] = line.partition("=")[2].strip().strip('"')
    elif info["system"] == "Darwin":
        info["distribution"] = "macOS"
    elif info["system"] == "Windows":
        info["distribution"] = "Windows"
    return info


def _disk_probe() -> Dict[str, Any]:
    target = Path.cwd()
    try:
        usage = shutil.disk_usage(str(target))
    except OSError:
        return {"path": str(target), "total_gb": None, "free_gb": None}
    return {"path": str(target), "total_gb": _gb(usage.total),
            "free_gb": _gb(usage.free)}


def probe_hardware(config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    config = config or load_config()
    timeout = int(config["environment"]["command_timeout_seconds"])
    gpus, detection = _gpu_probe(timeout)
    hardware = {
        "os": _os_probe(),
        "cpu": _cpu_probe(timeout),
        "memory": _memory_probe(timeout),
        "gpus": gpus,
        "gpu_detection": detection,
        "disk": _disk_probe(),
    }
    gaps = []
    if hardware["memory"].get("total_gb") is None:
        gaps.append("memory")
    if hardware["cpu"].get("model") in (None, "", "unknown"):
        gaps.append("cpu_model")
    if detection["status"] == "unavailable":
        gaps.append("gpu")
    hardware["data_gaps"] = gaps
    return hardware


# --- software probes -------------------------------------------------------

def collect_tools(config: Dict[str, Any]) -> List[Dict[str, Any]]:
    timeout = int(config["environment"]["command_timeout_seconds"])
    tools = []
    for spec in config["environment"]["tools"]:
        command = list(spec["command"])
        outcome = run_command(command, timeout)
        entry = {"name": spec["name"], "category": spec.get("category", "tool"),
                 "command": " ".join(command), "status": "missing",
                 "version": None, "path": None, "version_output": None}
        if outcome:
            version = extract_version(outcome["output"])
            version_line = next(
                (line.strip() for line in outcome["output"].splitlines()
                 if extract_version(line)), outcome["first_line"])
            entry.update(status="installed", path=outcome["path"],
                         version_output=version_line, version=version,
                         exit_code=outcome["exit_code"])
        tools.append(entry)
    return tools


def collect_python_packages(config: Dict[str, Any]) -> List[Dict[str, Any]]:
    packages = []
    for name in config["environment"]["python_packages"]:
        try:
            version = metadata.version(name)
        except metadata.PackageNotFoundError:
            packages.append({"name": name, "status": "missing", "version": None})
        else:
            packages.append({"name": name, "status": "installed", "version": version})
    return packages


def collect_software(config: Dict[str, Any], tools: Optional[List[Dict[str, Any]]] = None,
                     packages: Optional[List[Dict[str, Any]]] = None,
                     now_iso: Optional[str] = None) -> Dict[str, Any]:
    return {
        "collected_at": now_iso or iso_from_ts(time.time()),
        "python_runtime": {"executable": sys.executable,
                           "version": platform.python_version(),
                           "implementation": platform.python_implementation()},
        "tools": tools if tools is not None else collect_tools(config),
        "python_packages": packages if packages is not None
        else collect_python_packages(config),
    }


# --- assembly, hints and rendering -----------------------------------------

def _max_vram(gpus: List[Dict[str, Any]]) -> Optional[float]:
    values = [gpu["vram_gb"] for gpu in gpus
              if isinstance(gpu.get("vram_gb"), (int, float))]
    return max(values) if values else None


def capability_hints(hardware: Dict[str, Any], software: Dict[str, Any],
                     config: Optional[Dict[str, Any]] = None) -> List[str]:
    config = config or load_config()
    limits = config["environment"]
    hints: List[str] = []

    gpus = hardware.get("gpus") or []
    if gpus:
        for gpu in gpus[:3]:
            if gpu.get("vram_gb") is not None:
                hints.append(f"GPU {gpu['name']}（{gpu['vram_gb']} GB VRAM）可用。")
        max_vram = _max_vram(gpus)
        tiers = sorted((float(t) for t in limits["gpu_vram_tiers_gb"]), reverse=True)
        if max_vram is None:
            hints.append("無法取得 GPU 顯存：設計查詢時同時準備 CPU／量化與雲端方案。")
        else:
            tier = next((t for t in tiers if max_vram >= t), None)
            if tier is None:
                hints.append("GPU 顯存偏小：優先小型或量化模型。")
            elif tier >= 24:
                hints.append("顯存 ≥ 24 GB：可考慮大型生成式模型（音樂、影像、語音、LLM）"
                             "的本機推論與微調。")
            elif tier >= 12:
                hints.append("顯存 ≥ 12 GB：可考慮中型以上生成式模型（音樂、影像、語音）"
                             "的本機推論；大型模型需量化。")
            elif tier >= 8:
                hints.append("顯存 ≥ 8 GB：可考慮中小型生成式模型（音樂、影像、語音）"
                             "的本機推論；大型模型需量化或雲端。")
            else:
                hints.append("顯存 ≥ 4 GB：僅適合小型或量化模型；大型生成式模型建議雲端。")
    else:
        hints.append("無獨立 GPU：優先 CPU 友善或雲端 API 方案；生成式模型需量化且速度較慢。")

    memory_gb = (hardware.get("memory") or {}).get("total_gb")
    if memory_gb is None:
        hints.append("無法取得記憶體容量：設計查詢時保留低記憶體方案。")
    else:
        tiers = sorted((float(t) for t in limits["ram_tiers_gb"]), reverse=True)
        # Usable RAM is a little below the installed size (kernel/firmware
        # reservations), so allow 1 GB of slack when matching a tier.
        tier = next((t for t in tiers if memory_gb + 1 >= t), None)
        if tier is None:
            hints.append(f"記憶體 {memory_gb} GB：避免一次載入多個大型模型。")
        elif tier >= 64:
            hints.append(f"記憶體 {memory_gb} GB：可處理大型資料集與多個模型並行。")
        elif tier >= 32:
            hints.append(f"記憶體 {memory_gb} GB：可做中型模型推論、音訊／影像處理與多工具並行。")
        else:
            hints.append(f"記憶體 {memory_gb} GB：適合小型模型與一般開發；大型模型需量化。")

    installed = {tool["name"] for tool in software.get("tools") or []
                 if tool.get("status") == "installed"}
    for name, hint in (limits.get("tool_hints") or {}).items():
        if name in installed:
            hints.append(hint)

    packages = {package["name"] for package in software.get("python_packages") or []
                if package.get("status") == "installed"}
    for name, hint in (limits.get("python_package_hints") or {}).items():
        if name in packages:
            hints.append(hint)

    working = {tool["name"] for tool in software.get("tools") or []
               if tool.get("status") == "installed" and tool.get("version")}
    languages = [name for name in LANGUAGES if name in working]
    if languages:
        hints.append("已安裝的開發語言／執行環境：" + "、".join(languages) + "。")
    return hints[:int(limits.get("max_hints", 14))]


def environment_summary(hardware: Dict[str, Any],
                        software: Dict[str, Any]) -> Dict[str, Any]:
    os_info = hardware.get("os") or {}
    cpu = hardware.get("cpu") or {}
    return {
        "os": os_info.get("distribution") or os_info.get("system"),
        "cpu": cpu.get("model"),
        "logical_cores": cpu.get("logical_cores"),
        "memory_gb": (hardware.get("memory") or {}).get("total_gb"),
        "gpus": [{"name": gpu.get("name"), "vram_gb": gpu.get("vram_gb")}
                 for gpu in hardware.get("gpus") or []],
        "installed_tool_count": len([tool for tool in software.get("tools") or []
                                     if tool.get("status") == "installed"]),
        "python": (software.get("python_runtime") or {}).get("version"),
    }


def assemble_environment(hardware: Dict[str, Any], software: Dict[str, Any],
                         config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    config = config or load_config()
    return {
        "schema_version": ENV_SCHEMA_VERSION,
        "generated_at": software.get("collected_at"),
        "hardware": hardware,
        "software": software,
        "summary": environment_summary(hardware, software),
        "capability_hints": capability_hints(hardware, software, config),
    }


def collect_environment(config: Optional[Dict[str, Any]] = None,
                        previous: Optional[Dict[str, Any]] = None,
                        refresh_hardware: bool = False,
                        now_ts: Optional[float] = None,
                        probe: Optional[Any] = None,
                        tools: Optional[List[Dict[str, Any]]] = None,
                        packages: Optional[List[Dict[str, Any]]] = None
                        ) -> Dict[str, Any]:
    config = config or load_config()
    now_ts = time.time() if now_ts is None else now_ts
    now_iso = iso_from_ts(now_ts)
    limits = config["environment"]

    previous_hardware = (previous or {}).get("hardware") \
        if isinstance(previous, dict) else None
    hardware = None
    if previous_hardware and not refresh_hardware:
        age = _age_days(previous_hardware.get("collected_at"), now_ts)
        if age is not None and age <= float(limits["hardware_cache_days"]):
            hardware = copy.deepcopy(previous_hardware)
            hardware["source"] = "cache"
            hardware["cached_age_days"] = round(age, 1)
    if hardware is None:
        hardware = (probe or probe_hardware)(config)
        hardware["source"] = "probe"
        hardware["collected_at"] = now_iso
        hardware.pop("cached_age_days", None)

    software = collect_software(config, tools, packages, now_iso)
    return assemble_environment(hardware, software, config)


def validate_environment(data: Any) -> Dict[str, Any]:
    errors: List[str] = []
    if not isinstance(data, dict):
        raise ScriptFailure("環境規格表必須是 JSON 物件", "invalid_environment")
    if not isinstance(data.get("schema_version"), int):
        errors.append("schema_version 必須是整數")
    hardware = data.get("hardware")
    if not isinstance(hardware, dict):
        errors.append("hardware 必須是物件")
    else:
        for key in ("os", "cpu", "memory", "gpus"):
            if key not in hardware:
                errors.append(f"hardware.{key} 缺少")
        if not isinstance(hardware.get("gpus"), list):
            errors.append("hardware.gpus 必須是陣列")
    software = data.get("software")
    if not isinstance(software, dict):
        errors.append("software 必須是物件")
    elif not isinstance(software.get("tools"), list):
        errors.append("software.tools 必須是陣列")
    if errors:
        raise ScriptFailure("環境規格表校驗失敗：\n- " + "\n- ".join(errors),
                            "invalid_environment")
    return data


def build_environment_context(data: Optional[Dict[str, Any]], path: Optional[Path],
                              config: Optional[Dict[str, Any]] = None,
                              now_ts: Optional[float] = None) -> Dict[str, Any]:
    config = config or load_config()
    now_ts = time.time() if now_ts is None else now_ts
    limits = config["environment"]
    location = str(path) if path else None
    if data is None:
        return {"status": "missing", "path": location, "summary": None,
                "capability_hints": [], "warnings": [{
                    "type": "environment_missing",
                    "detail": "尚未收集本機環境：先執行 `python3 main.py env`，"
                              "或用 `--env` 指定 environment.json；"
                              "否則查詢不會考慮本機 GPU／RAM／開發工具。"}]}
    try:
        validate_environment(data)
    except ScriptFailure as failure:
        return {"status": "invalid", "path": location, "summary": None,
                "capability_hints": [], "warnings": [{
                    "type": "environment_invalid", "detail": str(failure)}]}

    hardware = data["hardware"]
    software = data["software"]
    hardware_age = _age_days(hardware.get("collected_at"), now_ts)
    software_age = _age_days(software.get("collected_at"), now_ts)
    warnings = []
    if hardware_age is None:
        warnings.append({"type": "environment_hardware_unknown_age",
                         "detail": "硬體資料沒有收集時間，無法判斷是否過期。"})
    elif hardware_age > float(limits["hardware_cache_days"]):
        warnings.append({"type": "environment_hardware_stale",
                         "detail": f"硬體資料已 {hardware_age:.0f} 天未更新"
                                   f"（上限 {limits['hardware_cache_days']} 天）；"
                                   "可執行 `main.py env --refresh-hardware`。"})
    if software_age is None:
        warnings.append({"type": "environment_software_unknown_age",
                         "detail": "軟體資料沒有收集時間，無法判斷是否過期。"})
    elif software_age > float(limits["software_max_age_days"]):
        warnings.append({"type": "environment_software_stale",
                         "detail": f"軟體／開發工具資料已 {software_age:.1f} 天未更新"
                                   f"（上限 {limits['software_max_age_days']} 天）；"
                                   "請重跑 `main.py env`。"})

    canonical = json.dumps(data, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return {
        "status": "stale" if warnings else "ok",
        "path": location,
        "sha256": hashlib.sha256(canonical).hexdigest(),
        "generated_at": data.get("generated_at"),
        "hardware_collected_at": hardware.get("collected_at"),
        "software_collected_at": software.get("collected_at"),
        "hardware_age_days": round(hardware_age, 1) if hardware_age is not None else None,
        "software_age_days": round(software_age, 1) if software_age is not None else None,
        "hardware_source": hardware.get("source"),
        "summary": environment_summary(hardware, software),
        "capability_hints": capability_hints(hardware, software, config),
        "warnings": warnings,
    }


def render_environment(env: Dict[str, Any]) -> str:
    hardware = env["hardware"]
    software = env["software"]
    os_info = hardware.get("os") or {}
    cpu = hardware.get("cpu") or {}
    memory = hardware.get("memory") or {}
    disk = hardware.get("disk") or {}
    source = hardware.get("source", "probe")
    cache_note = f"（快取 {hardware['cached_age_days']} 天）" \
        if hardware.get("cached_age_days") is not None else ""

    lines = ["# 本機規格表", "",
             f"> 產生於 {env.get('generated_at')}｜硬體：{source}{cache_note}"
             f"｜軟體：重新收集 {software.get('collected_at')}", "",
             "## 硬體（不常變動）", "",
             "| 項目 | 內容 |", "|---|---|",
             f"| 作業系統 | {os_info.get('distribution') or os_info.get('system')} |",
             f"| 核心 | {os_info.get('kernel') or '未知'} |",
             f"| 架構 | {os_info.get('machine') or '未知'} |",
             f"| CPU | {cpu.get('model') or '未知'} |",
             f"| 核心數 | 實體 {cpu.get('physical_cores') or '未知'}／"
             f"邏輯 {cpu.get('logical_cores') or '未知'} |",
             f"| 記憶體 | {memory.get('total_gb') or '未知'} GB |",
             f"| 磁碟 | {disk.get('path') or ''}："
             f"{disk.get('free_gb') or '?'}／{disk.get('total_gb') or '?'} GB 可用 |",
             "", "### GPU", ""]
    gpus = hardware.get("gpus") or []
    if gpus:
        lines.extend(["| 顯示卡 | 廠牌 | VRAM | 驅動 | 來源 |", "|---|---|---:|---|---|"])
        for gpu in gpus:
            lines.append(f"| {gpu.get('name')} | {gpu.get('vendor')} | "
                         f"{gpu.get('vram_gb') if gpu.get('vram_gb') is not None else '未知'} GB | "
                         f"{gpu.get('driver') or '—'} | {gpu.get('source')} |")
    else:
        detection = hardware.get("gpu_detection") or {}
        lines.append(f"（未偵測到獨立 GPU；偵測方式：{detection.get('method') or '無可用工具'}）")

    installed = [tool for tool in software["tools"] if tool["status"] == "installed"]
    missing = [tool["name"] for tool in software["tools"] if tool["status"] != "installed"]
    runtime = software["python_runtime"]
    lines.extend(["", "## 軟體與開發工具（每次重新收集）", "", "### 執行環境", "",
                  f"- Python：{runtime.get('version')}（{runtime.get('implementation')}，"
                  f"`{runtime.get('executable')}`）", "",
                  "### 已安裝工具", "", "| 工具 | 版本 | 類別 | 路徑 |",
                  "|---|---|---|---|"])
    for tool in installed:
        lines.append(f"| {tool['name']} | {tool.get('version') or '未知'} | "
                     f"{tool.get('category')} | `{tool.get('path')}` |")
    if missing:
        lines.extend(["", f"未安裝：{'、'.join(missing)}"])

    packages = software.get("python_packages") or []
    if packages:
        lines.extend(["", "### Python 套件（僅檢查執行腳本的解譯器）", "",
                      "| 套件 | 版本 |", "|---|---|"])
        for package in packages:
            lines.append(f"| {package['name']} | {package.get('version') or '未安裝'} |")

    lines.extend(["", "## 搜尋能力提示", ""])
    hints = env.get("capability_hints") or []
    lines.extend([f"- {hint}" for hint in hints] or ["（無）"])
    gaps = hardware.get("data_gaps") or []
    if gaps:
        lines.extend(["", "## 資料缺口", ""] + [f"- {gap}" for gap in gaps])
    lines.append("")
    return "\n".join(lines)
