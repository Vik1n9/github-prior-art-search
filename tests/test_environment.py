import json

import pytest

from conftest import NOW_TS, iso_days_ago
from scripts.common import ScriptFailure
from scripts.environment import (assemble_environment, build_environment_context,
                                 capability_hints, collect_environment,
                                 extract_version, iso_from_ts, render_environment,
                                 validate_environment)


def hardware(memory_gb=32.0, gpus=None, collected_at=None):
    return {
        "collected_at": collected_at if collected_at is not None else iso_days_ago(1),
        "os": {"system": "Linux", "distribution": "Omarchy", "release": "6.12",
               "kernel": "6.12", "machine": "x86_64"},
        "cpu": {"model": "AMD Ryzen 9 5900X", "physical_cores": 12,
                "logical_cores": 24},
        "memory": {"total_gb": memory_gb},
        "gpus": gpus if gpus is not None else [
            {"vendor": "NVIDIA", "name": "GeForce RTX 3080", "vram_gb": 10.0,
             "driver": "550.1", "source": "nvidia-smi"}],
        "gpu_detection": {"method": "nvidia-smi", "status": "found"},
        "disk": {"path": "/home/user/project", "total_gb": 1000.0, "free_gb": 500.0},
        "data_gaps": [],
    }


def software(tools=None, packages=None, collected_at=None):
    return {
        "collected_at": collected_at if collected_at is not None else iso_days_ago(0),
        "python_runtime": {"executable": "/usr/bin/python3", "version": "3.12.4",
                           "implementation": "CPython"},
        "tools": tools if tools is not None else [
            {"name": "ffmpeg", "category": "media", "status": "installed",
             "version": "6.1.1", "path": "/usr/bin/ffmpeg",
             "version_output": "ffmpeg version 6.1.1"},
            {"name": "python3", "category": "language", "status": "installed",
             "version": "3.12.4", "path": "/usr/bin/python3",
             "version_output": "Python 3.12.4"},
            {"name": "go", "category": "language", "status": "missing",
             "version": None, "path": None, "version_output": None},
        ],
        "python_packages": packages if packages is not None else [
            {"name": "torch", "status": "installed", "version": "2.5.1"},
            {"name": "music21", "status": "missing", "version": None},
        ],
    }


def environment_data(config, hardware_kwargs=None, software_kwargs=None):
    return assemble_environment(hardware(**(hardware_kwargs or {})),
                                software(**(software_kwargs or {})), config)


class TestVersionParsing:
    @pytest.mark.parametrize("text,expected", [
        ("git version 2.43.0", "2.43.0"),
        ("ffmpeg version 6.1.1-3ubuntu5", "6.1.1-3ubuntu5"),
        ('openjdk version "21.0.2" 2024-01-16', "21.0.2"),
        ("Python 3.12.4", "3.12.4"),
        ("no digits here", None),
    ])
    def test_extract_version(self, text, expected):
        assert extract_version(text) == expected


class TestCapabilityHints:
    def test_gpu_and_ram_hints(self, config):
        hints = capability_hints(hardware(), software(), config)
        joined = "\n".join(hints)
        assert "GeForce RTX 3080" in joined
        assert "生成式" in joined
        assert "32.0 GB" in joined

    def test_no_gpu_prefers_cpu_or_cloud(self, config):
        hints = capability_hints(hardware(gpus=[]), software(), config)
        assert any("無獨立 GPU" in hint for hint in hints)

    def test_small_gpu_gets_modest_hint(self, config):
        gpu = {"vendor": "NVIDIA", "name": "GTX 1050", "vram_gb": 2.0,
               "driver": None, "source": "nvidia-smi"}
        hints = capability_hints(hardware(gpus=[gpu]), software(), config)
        assert any("偏小" in hint for hint in hints)

    def test_tool_and_package_hints(self, config):
        hints = capability_hints(hardware(), software(), config)
        assert any("ffmpeg" in hint for hint in hints)
        assert any("PyTorch" in hint for hint in hints)


class TestCollect:
    @staticmethod
    def probe(calls):
        def run(_config):
            calls.append(1)
            data = hardware()
            data.pop("collected_at")
            return data
        return run

    def test_recent_hardware_is_cached(self, config):
        calls = []
        env = collect_environment(
            config, previous={"hardware": hardware(collected_at=iso_days_ago(2))},
            now_ts=NOW_TS, probe=self.probe(calls), tools=[], packages=[])
        assert calls == []
        assert env["hardware"]["source"] == "cache"
        assert env["hardware"]["collected_at"] == iso_days_ago(2)
        assert env["hardware"]["cached_age_days"] == 2.0

    def test_refresh_hardware_probes_again(self, config):
        calls = []
        env = collect_environment(
            config, previous={"hardware": hardware(collected_at=iso_days_ago(2))},
            refresh_hardware=True, now_ts=NOW_TS, probe=self.probe(calls),
            tools=[], packages=[])
        assert calls == [1]
        assert env["hardware"]["source"] == "probe"
        assert env["hardware"]["collected_at"] == iso_from_ts(NOW_TS)

    def test_stale_hardware_probes_again(self, config):
        calls = []
        env = collect_environment(
            config, previous={"hardware": hardware(collected_at=iso_days_ago(400))},
            now_ts=NOW_TS, probe=self.probe(calls), tools=[], packages=[])
        assert calls == [1]
        assert env["hardware"]["source"] == "probe"

    def test_software_is_always_recollected(self, config):
        env = collect_environment(
            config, previous={"hardware": hardware(collected_at=iso_days_ago(2)),
                              "software": software(collected_at=iso_days_ago(30))},
            now_ts=NOW_TS, probe=self.probe([]), tools=[], packages=[])
        assert env["software"]["collected_at"] == iso_from_ts(NOW_TS)


class TestRendering:
    def test_markdown_has_spec_sections(self, config):
        text = render_environment(environment_data(config))
        assert text.startswith("# 本機規格表")
        assert "GeForce RTX 3080" in text
        assert "ffmpeg" in text
        assert "搜尋能力提示" in text
        assert "Python 套件" in text

    def test_validate_accepts_generated_spec(self, config):
        data = environment_data(config)
        assert validate_environment(data) is data

    def test_validate_rejects_incomplete_spec(self):
        with pytest.raises(ScriptFailure) as exc:
            validate_environment({"schema_version": 1})
        assert exc.value.reason_code == "invalid_environment"


class TestContext:
    def test_missing_environment(self, config):
        record = build_environment_context(None, None, config, NOW_TS)
        assert record["status"] == "missing"
        assert record["warnings"][0]["type"] == "environment_missing"

    def test_ok_environment(self, config):
        record = build_environment_context(
            environment_data(config), "/tmp/environment.json", config, NOW_TS)
        assert record["status"] == "ok"
        assert record["summary"]["memory_gb"] == 32.0
        assert record["summary"]["gpus"][0]["name"] == "GeForce RTX 3080"
        assert record["sha256"]
        assert record["capability_hints"]

    def test_stale_software_is_flagged(self, config):
        data = environment_data(
            config, software_kwargs={"collected_at": iso_days_ago(30)})
        record = build_environment_context(data, "/tmp/environment.json",
                                           config, NOW_TS)
        assert record["status"] == "stale"
        assert any(w["type"] == "environment_software_stale"
                   for w in record["warnings"])

    def test_invalid_environment(self, config):
        record = build_environment_context({"schema_version": "x"}, None,
                                           config, NOW_TS)
        assert record["status"] == "invalid"
        assert record["warnings"][0]["type"] == "environment_invalid"


class TestCli:
    def test_env_command_writes_files_and_reuses_hardware_cache(
            self, tmp_path, monkeypatch, config):
        import main
        from scripts import environment

        def probe(_config):
            data = hardware()
            data.pop("collected_at")
            return data

        monkeypatch.setattr(environment, "probe_hardware", probe)
        monkeypatch.setattr(environment, "collect_tools",
                            lambda _config: software()["tools"])
        monkeypatch.setattr(environment, "collect_python_packages",
                            lambda _config: software()["python_packages"])

        assert main.main(["env", "--output-dir", str(tmp_path)]) == 0
        first = json.loads((tmp_path / "environment.json").read_text(encoding="utf-8"))
        assert first["hardware"]["source"] == "probe"
        assert first["summary"]["memory_gb"] == 32.0
        assert (tmp_path / "environment.md").read_text(
            encoding="utf-8").startswith("# 本機規格表")

        assert main.main(["env", "--output-dir", str(tmp_path)]) == 0
        second = json.loads((tmp_path / "environment.json").read_text(encoding="utf-8"))
        assert second["hardware"]["source"] == "cache"
