"""最適化ポイント（キャッシュ・帰宅連絡抽出・フック・パイプ変換・ローカルWAV直読）の検証。"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import sys
import types
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "server"


def _load(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, SERVER / rel_path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_member_loader_caches_by_mtime_and_reloads_on_change(monkeypatch, tmp_path):
    import member_loader

    member_path = tmp_path / "member.json"
    member_path.write_text(
        json.dumps(
            {
                "master": {"name": ["太郎"], "notes": ""},
                "family": [{"name": ["花子"], "call": ["お母さん"], "notes": ""}],
                "friends": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(member_loader, "_MEMBER_JSON_PATH", member_path)
    member_loader.clear_member_cache()

    read_count = 0
    original_load = member_loader.json.load

    def counting_load(fp):
        nonlocal read_count
        read_count += 1
        return original_load(fp)

    monkeypatch.setattr(member_loader.json, "load", counting_load)

    assert member_loader.mask_names("太郎と花子") == "[マスター]と[家族1]"
    assert member_loader.unmask_names("[マスター]と[家族1]") == "太郎とお母さん"
    assert member_loader.load_member_data()["master"]["name"] == ["太郎"]
    assert read_count == 1

    prev_ns = member_path.stat().st_mtime_ns
    member_path.write_text(
        json.dumps(
            {
                "master": {"name": ["次郎"], "notes": ""},
                "family": [],
                "friends": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    os.utime(member_path, ns=(prev_ns + 2_000_000, prev_ns + 2_000_000))

    assert member_loader.mask_names("次郎") == "[マスター]"
    assert read_count == 2


def test_llm_client_separates_system_prompt_reuses_client_and_fires_hook(monkeypatch):
    cfg = types.SimpleNamespace(
        AI_PROVIDER="openai",
        AI_CHAT_MODEL="default_model",
        AI_CHAT_TEMPERATURE=0.8,
        AI_SUMMARY_PROVIDER="openai",
        AI_SUMMARY_MODEL="default_model",
        AI_SUMMARY_TEMPERATURE=0.3,
        AI_SEARCH_PROVIDER="gemini",
        AI_SEARCH_MODEL="gemini-2.5-flash",
        AI_SEARCH_TEMPERATURE=0.3,
        AI_MAX_OUTPUT_TOKENS=1200,
        OPENAI_BASE_URL="http://127.0.0.1:8080/v1",
        THINKING_STRIP_PATTERNS=[],
    )
    fake_config = types.ModuleType("config")
    fake_config.config = cfg
    monkeypatch.setitem(sys.modules, "config", fake_config)

    create = MagicMock(
        return_value=types.SimpleNamespace(
            choices=[types.SimpleNamespace(message=types.SimpleNamespace(content="返答"))]
        )
    )
    sdk_client = types.SimpleNamespace(
        chat=types.SimpleNamespace(completions=types.SimpleNamespace(create=create))
    )
    factory = MagicMock(return_value=sdk_client)
    monkeypatch.setitem(sys.modules, "openai", types.SimpleNamespace(OpenAI=factory))
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:8080/v1")

    client = _load("isolated_public_opt_llm", "llm_client.py")

    hook_calls = []
    client.register_llm_used_hook(lambda: hook_calls.append("fired"))

    assert client.call_summary("要約して") == "返答"
    assert hook_calls == []

    assert client.call("おはよう", system_prompt="静的ルール", max_tokens=200) == "返答"
    assert hook_calls == ["fired"]
    assert factory.call_count == 1
    assert create.call_args.kwargs["messages"] == [
        {"role": "system", "content": "静的ルール"},
        {"role": "user", "content": "おはよう"},
    ]
    assert create.call_args.kwargs["max_tokens"] == 200


def test_openai_routes_reads_local_wav_directly_and_pipes_ffmpeg(monkeypatch, tmp_path):
    import openai_compat_routes as routes

    monkeypatch.setattr(routes.config, "VOICE_STORAGE_DIR", str(tmp_path))
    wav_file = tmp_path / "123_abcd.wav"
    wav_file.write_bytes(b"RIFFdemoWAVE")

    assert routes._read_local_voice_wav("http://127.0.0.1:5001/voice/123_abcd") == b"RIFFdemoWAVE"
    assert routes._read_local_voice_wav("http://127.0.0.1:5001/voice/cache_hello") is None
    assert routes._read_local_voice_wav("http://127.0.0.1:5001/voice/missing") is None

    monkeypatch.setattr(routes, "_resolve_ffmpeg", lambda: "/usr/bin/ffmpeg")
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return types.SimpleNamespace(stdout=b"ID3mp3")

    monkeypatch.setattr(routes.subprocess, "run", fake_run)
    assert routes._wav_to_mp3(b"RIFFdemoWAVE") == b"ID3mp3"
    assert "pipe:0" in captured["cmd"]
    assert "pipe:1" in captured["cmd"]
    assert captured["kwargs"]["input"] == b"RIFFdemoWAVE"


def test_voice_cache_catalog_caches_by_mtime_and_updates_on_save(monkeypatch, tmp_path):
    from services import voice_cache_catalog

    catalog_path = tmp_path / "voice_cache_catalog.json"
    catalog_path.write_text(
        json.dumps(
            {"pc_cache": [{"id": "k1", "text": "こんにちは", "filename": "f1"}], "stack_sd": []}
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(voice_cache_catalog, "CATALOG_PATH", catalog_path)
    monkeypatch.setattr(voice_cache_catalog, "_catalog_cache_key", None)
    monkeypatch.setattr(voice_cache_catalog, "_catalog_cache_data", None)

    reads = 0
    original_read_text = Path.read_text

    def counting_read(self, *args, **kwargs):
        nonlocal reads
        if self == catalog_path:
            reads += 1
        return original_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counting_read)

    assert voice_cache_catalog.get_pc_cache_text("k1") == "こんにちは"
    assert voice_cache_catalog.get_pc_cache_text("k1") == "こんにちは"
    assert reads == 1

    voice_cache_catalog.save_catalog(
        {"pc_cache": [{"id": "k1", "text": "こんばんは", "filename": "f1"}], "stack_sd": []}
    )
    assert voice_cache_catalog.get_pc_cache_text("k1") == "こんばんは"
    assert reads == 1
