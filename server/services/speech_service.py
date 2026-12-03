import atexit
import os
import re
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import requests
from config import config
from services import conversation_forecast

WHISPER_CLI   = config.WHISPER_CLI
WHISPER_MODEL = config.WHISPER_MODEL


def _vad_arguments():
    """Return the generic Silero gate used before Whisper transcription."""
    vad_model = (config.WHISPER_VAD_MODEL or "").strip()
    if not vad_model:
        return []
    return [
        "--vad",
        "--vad-model", vad_model,
        "--vad-threshold", str(config.WHISPER_VAD_THRESHOLD),
        "--vad-min-speech-duration-ms", str(config.WHISPER_VAD_MIN_SPEECH_MS),
        "--vad-min-silence-duration-ms", str(config.WHISPER_VAD_MIN_SILENCE_MS),
        "--vad-speech-pad-ms", str(config.WHISPER_VAD_SPEECH_PAD_MS),
    ]


def _clean_transcript(text: str) -> str:
    return re.sub(r'\[_[A-Z_0-9]+_\]', '', text or "").strip()


class SpeechService:
    """whisper.cpp ラッパー（whisper-server 遅延起動・アイドル解放 + whisper-cli フォールバック）"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._timer_lock = threading.Lock()
        self._idle_timer: threading.Timer | None = None
        self._proc: subprocess.Popen | None = None
        self._port: int | None = None
        self._loaded_model: str | None = None
        self._session = requests.Session()

    def _resolve_whisper_server_bin(self) -> str | None:
        if not getattr(config, "WHISPER_USE_SERVER", True):
            return None
        explicit = str(getattr(config, "WHISPER_SERVER_BIN", "") or "").strip()
        if explicit:
            p = Path(explicit).expanduser()
            if p.is_file() and os.access(p, os.X_OK):
                return str(p)
        cli = str(WHISPER_CLI or getattr(config, "WHISPER_CLI", "") or "").strip()
        if cli:
            candidate = Path(cli).expanduser().parent / "whisper-server"
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
        return None

    def _cancel_idle_timer(self) -> None:
        with self._timer_lock:
            if self._idle_timer is not None:
                self._idle_timer.cancel()
                self._idle_timer = None

    def _schedule_idle_timer(self) -> None:
        delay = float(getattr(config, "WHISPER_IDLE_UNLOAD_SECONDS", 180))
        with self._timer_lock:
            if self._idle_timer is not None:
                self._idle_timer.cancel()
                self._idle_timer = None
            if delay <= 0:
                return
            timer = threading.Timer(delay, self.shutdown)
            timer.daemon = True
            timer.name = "whisper-idle-unload"
            self._idle_timer = timer
            timer.start()

    @staticmethod
    def _allocate_loopback_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            return int(sock.getsockname()[1])

    def _stop_server_unlocked(self) -> bool:
        proc = self._proc
        self._proc = None
        self._port = None
        self._loaded_model = None
        if proc is None:
            return False
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=2)
                except Exception:
                    pass
        print("[SPEECH] 🧹 whisper-server を停止しました")
        return True

    def shutdown(self) -> bool:
        """常駐 whisper-server を停止してメモリを解放する。"""
        self._cancel_idle_timer()
        with self._lock:
            return self._stop_server_unlocked()

    def _ensure_server_running_unlocked(self, server_bin: str, model: str) -> int:
        if (
            self._proc is not None
            and self._proc.poll() is None
            and self._loaded_model == model
            and self._port is not None
        ):
            return self._port

        if self._proc is not None:
            self._stop_server_unlocked()

        port = self._allocate_loopback_port()
        command = [
            server_bin,
            "--host", "127.0.0.1",
            "--port", str(port),
            "-m", model,
            "--no-speech-thold", str(config.WHISPER_NO_SPEECH_THOLD),
            *_vad_arguments(),
        ]
        print(f"[SPEECH] 🚀 whisper-server 起動中 port={port} model={model!r}")
        proc = subprocess.Popen(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self._proc = proc
        self._port = port
        self._loaded_model = model

        deadline = time.monotonic() + 15.0
        health_url = f"http://127.0.0.1:{port}/"
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                self._stop_server_unlocked()
                raise RuntimeError(f"whisper-server exited early (code={proc.returncode})")
            try:
                resp = self._session.get(health_url, timeout=0.5)
                if resp.status_code == 200:
                    print(f"[SPEECH] ✅ whisper-server 準備完了 port={port}")
                    return port
            except requests.RequestException:
                pass
            time.sleep(0.05)

        self._stop_server_unlocked()
        raise TimeoutError("whisper-server startup timeout")

    def _transcribe_via_server(
        self,
        server_bin: str,
        audio_content: bytes,
        model: str,
        lang: str,
        prompt: str,
    ) -> tuple[bool, str | None]:
        """whisper-server 経由で文字起こし。サーバー障害時は (False, None) を返しCLIへフォールバック。"""
        self._cancel_idle_timer()
        with self._lock:
            self._cancel_idle_timer()
            try:
                port = self._ensure_server_running_unlocked(server_bin, model)
                resp = self._session.post(
                    f"http://127.0.0.1:{port}/inference",
                    files={"file": ("audio.wav", audio_content, "audio/wav")},
                    data={
                        "response_format": "json",
                        "language": lang,
                        "prompt": prompt,
                        "temperature": "0.0",
                    },
                    timeout=60,
                )
                resp.raise_for_status()
                payload = resp.json()
                transcript = _clean_transcript(str(payload.get("text", "")))
                return True, (transcript or None)
            except Exception as exc:
                print(f"[SPEECH] whisper-server 失敗、CLIへフォールバック: {exc}")
                self._stop_server_unlocked()
                return False, None
            finally:
                if self._proc is not None and self._proc.poll() is None:
                    self._schedule_idle_timer()

    def _transcribe_via_cli(self, audio_content: bytes, model: str, lang: str, prompt: str) -> str | None:
        tmp_16k = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
                f.write(audio_content)
                tmp_16k = f.name

            cli_bin = WHISPER_CLI or getattr(config, "WHISPER_CLI", "")
            command = [
                cli_bin,
                "-m", model,
                "-f", tmp_16k,
                "-l", lang,
                "--prompt", prompt,
                "--no-speech-thold", str(config.WHISPER_NO_SPEECH_THOLD),
            ]
            vad_arguments = _vad_arguments()
            if vad_arguments:
                command.extend(vad_arguments)
            else:
                print("[SPEECH] Silero VAD disabled: WHISPER_VAD_MODEL is empty")

            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=60,
                check=True,
            )
            if result.returncode != 0:
                print(f"[SPEECH] whisper.cpp stderr:\n{result.stderr}")

            output = result.stdout.strip()
            lines = [line.strip() for line in output.splitlines() if line.strip()]

            transcript = ""
            for line in lines:
                if line.startswith("[") and "-->" in line:
                    parts = line.split("]", 1)
                    if len(parts) > 1:
                        text = _clean_transcript(parts[1])
                        if text:
                            transcript += text + " "
            return transcript.strip() or None

        except subprocess.TimeoutExpired:
            print("[SPEECH] タイムアウト (60秒超)")
            return None
        except subprocess.CalledProcessError as e:
            print(f"[SPEECH] 実行エラー: {e.stderr[:200]}")
            return None
        except Exception as e:
            print(f"[SPEECH] 例外: {e}")
            return None
        finally:
            if tmp_16k and os.path.exists(tmp_16k):
                os.unlink(tmp_16k)

    def transcribe(self, audio_content: bytes, language_code: str = "ja-JP", use_english_model: bool = False):
        """音声データをテキストに変換"""
        try:
            lang = language_code.split("-")[0]
            bytes_len = len(audio_content) if audio_content else 0

            en_model = (config.WHISPER_MODEL_EN or "").strip()
            ja_model = (config.WHISPER_MODEL or WHISPER_MODEL or "").strip()

            if use_english_model and en_model:
                model = en_model
                lang = "en"
                prompt = "User talking to StackChan in English."
                stt_profile = "EN"
            else:
                model = ja_model
                prompt = conversation_forecast.decorate_stt_prompt("日本語の日常会話です。")
                stt_profile = "JA"
                if use_english_model and not en_model:
                    print(
                        "[SPEECH] use_english_model=True だが WHISPER_MODEL_EN が空のため JA にフォールバック"
                    )

            print(
                f"[SPEECH] start profile={stt_profile} "
                f"use_english_model={use_english_model} "
                f"lang={lang} "
                f"language_code={language_code!r} "
                f"bytes={bytes_len} "
                f"model={model!r}"
            )

            server_bin = self._resolve_whisper_server_bin()
            transcript: str | None = None
            handled = False
            if server_bin:
                handled, transcript = self._transcribe_via_server(
                    server_bin, audio_content, model, lang, prompt
                )
            if not handled:
                transcript = self._transcribe_via_cli(audio_content, model, lang, prompt)

            if not transcript:
                print(f"[SPEECH] No speech detected profile={stt_profile} lang={lang}")
                return None

            print(f"[SPEECH] ok profile={stt_profile} lang={lang} text={transcript!r}")
            return transcript

        except Exception as e:
            print(f"[SPEECH] 例外: {e}")
            return None


# グローバルインスタンス
speech_service = SpeechService()
atexit.register(speech_service.shutdown)
