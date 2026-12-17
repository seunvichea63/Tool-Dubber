import warnings
warnings.filterwarnings("ignore")

from concurrent.futures import ThreadPoolExecutor, as_completed
import eel  # type: ignore
from gevent import get_hub
from gevent.threadpool import ThreadPool
import numpy as np # type: ignore
import os
import requests # type: ignore
import sys
import time
import threading
import traceback
import shutil
import subprocess
import wave
import urllib.parse
import uuid
from functools import wraps
import tkinter as tk
from tkinter import filedialog

# Windows DPI — កុំឱ្យ File Dialog មិនច្បាស់ / blur លើ Monitor ខ្នាតខ្ពស់
def _windows_dpi_aware():
    if sys.platform != "win32":
        return
    try:
        import ctypes
        # Per-monitor DPI v2 (Win10+) បន្ទាប់ Per-monitor v1 បន្ទាប់ System DPI
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(1)
            except Exception:
                try:
                    ctypes.windll.user32.SetProcessDPIAware()
                except Exception:
                    pass
    except Exception:
        pass

_windows_dpi_aware()


def _tk_filedialog_root():
    """Tk root សម្រាប់ dialog — topmost + លាក់ window ដើម"""
    root = tk.Tk()
    root.withdraw()
    try:
        root.attributes("-topmost", True)
    except Exception:
        pass
    try:
        root.update_idletasks()
    except Exception:
        pass
    return root
import whisper # type: ignore
import edge_tts # type: ignore
import asyncio
import re
import json
import gc
import torch # type: ignore
from moviepy import VideoFileClip # type: ignore
from google import genai
import voice_clone as vc
try:
    import voice_convert as vconv  # type: ignore  # Optional VoxCPM reference-voice utilities.
except Exception as _vconv_err:
    vconv = None
    print(f"[VoxCPM]: voice_convert.py មិនអាច Import បានទេ ({_vconv_err}) — "
          f"មុខងារ Reference Voice នឹងមិនអាចប្រើបាន")

_MAIN_GEVENT_HUB = get_hub()
_BACKEND_THREAD_POOL = ThreadPool(2)
_GPU_INFERENCE_LOCK = threading.Lock()


def _run_in_backend_thread(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        return _BACKEND_THREAD_POOL.apply(function, args, kwargs)
    return wrapped


# ១. ភ្ជាប់សោរ (API Keys) — គាំទ្រច្រើន Key
# ==========================================
# របៀបប្រើ៖ ចុចប៊ូតុង "🔑 API Keys" ក្នុង Tool ដើម្បីបន្ថែម/លុប/សាកល្បង Key
# (Key ត្រូវបានរក្សាទុកក្នុងឯកសារ api_keys.txt ក្នុង Folder ជាមួយ studio.py ហើយអាចកែដោយដៃបានដែរ)
# ឬដាក់ក្នុង Environment Variable ឈ្មោះ GEMINI_API_KEYS ដោយបំបែកដោយសញ្ញាក្បៀស
# កុំដាក់ Key ក្នុងកូដ ឬចែករំលែកឯកសារ api_keys.txt ឱ្យអ្នកដទៃ!
KEYS_FILE = "api_keys.txt"
KEYS_FILE_HEADER = "# Gemini API Keys — មួយជួរម្ដង (ជួរដែលចាប់ផ្ដើមដោយ # មិនត្រូវបានប្រើ)\n"
TRANSCRIPT_ROUTER_MODEL = "google/gemini-3.8-flash"
TRANSCRIPT_ROUTER_CONFIG_DIR = os.path.join(
    os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), ".config"),
    "Dubber AI",
)
TRANSCRIPT_ROUTER_KEY_FILE = os.path.join(
    TRANSCRIPT_ROUTER_CONFIG_DIR, "transcript_router_key.txt"
)


class OpenRouterError(RuntimeError):
    def __init__(self, message, status_code=None, transient=False):
        super().__init__(message)
        self.status_code = status_code
        self.transient = transient


def _dedupe_router_keys(keys):
    unique = []
    seen = set()
    for key in keys:
        key = str(key or "").strip()
        if key and not any(char.isspace() for char in key) and key not in seen:
            unique.append(key)
            seen.add(key)
    return unique


def _load_transcript_router_keys():
    env_values = [
        os.environ.get("TRANSCRIPT_ROUTER_KEYS", ""),
        os.environ.get("TRANSCRIPT_ROUTER_KEY", ""),
    ]
    env_keys = [
        key
        for value in env_values
        for key in re.split(r"[\s,;]+", value.strip())
        if key.strip()
    ]
    file_keys = _read_transcript_router_file_keys()
    return _dedupe_router_keys(env_keys + file_keys)


def _read_transcript_router_file_keys():
    try:
        with open(TRANSCRIPT_ROUTER_KEY_FILE, "r", encoding="utf-8") as key_file:
            return _dedupe_router_keys(
                [
                    line.split("#", 1)[0].strip()
                    for line in key_file
                    if line.split("#", 1)[0].strip()
                ]
            )
    except FileNotFoundError:
        return []


def _transcript_router_key_sources():
    env_values = [
        os.environ.get("TRANSCRIPT_ROUTER_KEYS", ""),
        os.environ.get("TRANSCRIPT_ROUTER_KEY", ""),
    ]
    env_keys = _dedupe_router_keys(
        key
        for value in env_values
        for key in re.split(r"[\s,;]+", value.strip())
        if key.strip()
    )
    sources = {key: "env" for key in env_keys}
    for key in _read_transcript_router_file_keys():
        sources.setdefault(key, "file")
    return sources


def _mask_transcript_router_key(key):
    return key[:5] + "…" + key[-4:] if len(key) > 10 else "****"


class OpenRouterKeyPool:
    RATE_LIMIT_COOLDOWN = 60
    SERVER_ERROR_COOLDOWN = 10

    def __init__(self, keys):
        self._lock = threading.RLock()
        self.keys = []
        self.cooldown_until = []
        self.disabled = []
        self.next_idx = 0
        self.reload(keys)

    def reload(self, keys):
        with self._lock:
            old = {
                key: (self.cooldown_until[i], self.disabled[i])
                for i, key in enumerate(self.keys)
            }
            self.keys = []
            self.cooldown_until = []
            self.disabled = []
            for key in _dedupe_router_keys(keys):
                cooldown, disabled = old.get(key, (0.0, False))
                self.keys.append(key)
                self.cooldown_until.append(cooldown)
                self.disabled.append(disabled)
            self.next_idx = self.next_idx % len(self.keys) if self.keys else 0

    def size(self):
        with self._lock:
            return len(self.keys)

    def status(self, sources=None):
        now = time.time()
        with self._lock:
            items = []
            for i, key in enumerate(self.keys):
                if self.disabled[i]:
                    state, wait = "disabled", 0
                elif self.cooldown_until[i] > now:
                    state, wait = "cooldown", int(self.cooldown_until[i] - now)
                else:
                    state, wait = "ok", 0
                item = {
                    "index": i,
                    "masked": _mask_transcript_router_key(key),
                    "state": state,
                    "wait": wait,
                    "source": (sources or {}).get(key, "file"),
                }
                items.append(item)
            return items

    def generate(self, prompt, temperature=0.25, on_attempt=None):
        with self._lock:
            count = len(self.keys)
            if not count:
                raise OpenRouterError("មិនទាន់កំណត់ OpenRouter API Key ទេ")
            start = self.next_idx
            self.next_idx = (self.next_idx + 1) % count
            now = time.time()
            candidates = [
                (index, self.keys[index])
                for offset in range(count)
                for index in [(start + offset) % count]
                if not self.disabled[index] and self.cooldown_until[index] <= now
            ]
            has_retryable_keys = any(
                not self.disabled[index] for index in range(count)
            )

        if not candidates:
            raise OpenRouterError(
                "OpenRouter Keys ទាំងអស់កំពុងជាប់ cooldown ឬត្រូវបានបិទ",
                transient=has_retryable_keys,
            )

        errors = []
        for index, key in candidates:
            with self._lock:
                if (
                    index >= len(self.keys)
                    or self.keys[index] != key
                    or self.disabled[index]
                    or self.cooldown_until[index] > time.time()
                ):
                    continue
            route = {
                "provider": "OpenRouter",
                "model": TRANSCRIPT_ROUTER_MODEL,
                "key_index": index + 1,
                "key_count": count,
            }
            if on_attempt:
                on_attempt(route)
            try:
                content = _openrouter_chat_completion(prompt, key, temperature)
                return content, route
            except OpenRouterError as exc:
                errors.append(exc)
                with self._lock:
                    if index < len(self.keys) and self.keys[index] == key:
                        if exc.status_code in (401, 403):
                            self.disabled[index] = True
                        elif exc.status_code == 429:
                            self.cooldown_until[index] = (
                                time.time() + self.RATE_LIMIT_COOLDOWN
                            )
                        elif exc.transient:
                            self.cooldown_until[index] = (
                                time.time() + self.SERVER_ERROR_COOLDOWN
                            )
            except Exception as exc:
                errors.append(OpenRouterError(str(exc), transient=True))
                with self._lock:
                    if index < len(self.keys) and self.keys[index] == key:
                        self.cooldown_until[index] = (
                            time.time() + self.SERVER_ERROR_COOLDOWN
                        )

        if not errors:
            raise OpenRouterError(
                "OpenRouter Keys ទាំងអស់ទើបតែជាប់ cooldown ឬត្រូវបានបិទ",
                transient=True,
            )
        retryable = any(error.transient for error in errors)
        raise OpenRouterError(
            "OpenRouter មិនអាចបកប្រែបាន៖ "
            + "; ".join(str(error)[:180] for error in errors),
            transient=retryable,
        )


_transcript_router_pool = OpenRouterKeyPool(_load_transcript_router_keys())
_transcript_route_context = threading.local()
_translation_job_context = threading.local()
_BATCH_TRANSLATION_LOCK = threading.Lock()
_BATCH_OUTPUT_LOCK = threading.Lock()
_WHISPER_INFERENCE_LOCK = threading.Lock()
_GLOSSARY_LOCK = threading.RLock()
BATCH_TRANSLATION_WORKERS = 2


def _emit_transcript_event(event):
    try:
        _MAIN_GEVENT_HUB.loop.run_callback_threadsafe(
            lambda: eel.transcript_router_progress(event)
        )
    except Exception as exc:
        print(f"[TranscriptRouter] Could not notify UI: {exc}")


def _report_translation_progress(state, **details):
    job = getattr(_translation_job_context, "current", None)
    if not job:
        return
    event = dict(job)
    event.update(details)
    event["state"] = state
    _emit_transcript_event(event)


def _openrouter_chat_completion(prompt, api_key, temperature=0.25):
    if not api_key:
        raise OpenRouterError("មិនទាន់កំណត់ OpenRouter API Key ទេ")
    try:
        response = requests.post(
            "https://openrouter.ai/api/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "X-Title": "Dubber AI",
            },
            json={
                "model": TRANSCRIPT_ROUTER_MODEL,
                "messages": [{"role": "user", "content": prompt}],
                "temperature": temperature,
                "max_tokens": 4096,
            },
            timeout=(15, 120),
        )
    except requests.RequestException as exc:
        raise OpenRouterError(f"OpenRouter network error: {exc}", transient=True) from exc
    if response.status_code != 200:
        raise OpenRouterError(
            f"OpenRouter HTTP {response.status_code}: {(response.text or '')[:500]}",
            status_code=response.status_code,
            transient=response.status_code == 429 or response.status_code >= 500,
        )
    try:
        payload = response.json()
        content = payload["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise OpenRouterError(
            f"OpenRouter returned an invalid response: {exc}"
        ) from exc
    if isinstance(content, list):
        content = "".join(
            part.get("text", "") for part in content if isinstance(part, dict)
        )
    if not isinstance(content, str) or not content.strip():
        raise RuntimeError("OpenRouter returned an empty response")
    return content.strip()


def _route_transcript_prompt(prompt, temperature=0.25, router_key=None):
    if router_key is not None:
        router_keys = [router_key] if router_key else []
    else:
        router_keys = _load_transcript_router_keys()
        _transcript_router_pool.reload(router_keys)
    if router_keys:
        if router_key is not None:
            route = {
                "provider": "OpenRouter",
                "model": TRANSCRIPT_ROUTER_MODEL,
                "key_index": 1,
                "key_count": 1,
            }
            _report_translation_progress("router_active", route=route)
            text = _openrouter_chat_completion(prompt, router_key, temperature)
            _transcript_route_context.last_route = route
            return text

        def _notify_attempt(route):
            _report_translation_progress("router_active", route=route)

        try:
            text, route = _transcript_router_pool.generate(
                prompt, temperature=temperature, on_attempt=_notify_attempt
            )
            _transcript_route_context.last_route = route
            print(
                f"[TranscriptRouter] OpenRouter model={route['model']} "
                f"account={route['key_index']}/{route['key_count']}"
            )
            return text
        except OpenRouterError as exc:
            if not exc.transient or key_pool.size() == 0:
                raise
            _report_translation_progress(
                "provider_fallback",
                route={"provider": "Google Gemini API", "model": PRO_MODEL_ID},
                message="OpenRouter ជាប់ limit/server; កំពុងប្តូរទៅ Google Gemini API",
            )
            print(
                "[TranscriptRouter] OpenRouter temporarily unavailable; "
                "falling back to Google Gemini API key pool"
            )
    if key_pool.size() == 0:
        raise RuntimeError(
            "មិនមាន OpenRouter Router Key ឬ Gemini API Key ទេ"
        )
    if not router_keys:
        print("[TranscriptRouter] Router Key មិនទាន់កំណត់ — ប្រើ Gemini API key")
    gemini_route = {
        "provider": "Google Gemini API",
        "model": PRO_MODEL_ID,
        "key_count": key_pool.size(),
    }
    _report_translation_progress("router_active", route=gemini_route)
    response = call_gemini(prompt, model=PRO_MODEL_ID, temperature=temperature)
    _transcript_route_context.last_route = getattr(
        _transcript_route_context, "last_route", gemini_route
    )
    return response

def _dedupe(keys):
    seen, unique = set(), []
    for k in keys:
        if k and k not in seen:
            seen.add(k)
            unique.append(k)
    return unique

def env_keys():
    """Key ពី Environment Variable GEMINI_API_KEYS"""
    return _dedupe([k.strip() for k in re.split(r"[,\s]+", os.environ.get("GEMINI_API_KEYS", "")) if k.strip()])

def read_file_keys():
    """Key ពីឯកសារ api_keys.txt (Key ដែលបន្ថែមតាម UI ក៏រក្សាទុកទីនេះ)"""
    keys = []
    if os.path.exists(KEYS_FILE):
        with open(KEYS_FILE, "r", encoding="utf-8") as f:
            for line in f:
                k = line.split("#")[0].strip()
                if k:
                    keys.append(k)
    return _dedupe(keys)

def write_file_keys(keys):
    with open(KEYS_FILE, "w", encoding="utf-8") as f:
        f.write(KEYS_FILE_HEADER)
        for k in keys:
            f.write(k + "\n")

def load_api_keys():
    return _dedupe(env_keys() + read_file_keys())


class GeminiKeyPool:
    """ប្តូរ API Key ស្វ័យប្រវត្តិ៖ ចែកបន្ទុកគ្នា (round-robin) ហើយរំលង Key ដែលអស់ Quota ឬមិនត្រឹមត្រូវ"""

    RATE_LIMIT_COOLDOWN = 65        # វិនាទី (Limit ក្នុងមួយនាទី)
    DAILY_LIMIT_COOLDOWN = 60 * 60  # វិនាទី (Quota ប្រចាំថ្ងៃ)
    OTHER_ERROR_COOLDOWN = 10       # វិនាទី (Server ជាប់រវល់ ។ល។)

    def __init__(self, keys):
        self._lock = threading.RLock()
        self.keys = []
        self.clients = []
        self.cooldown_until = []
        self.disabled = []
        self.next_idx = 0
        self.reload(keys)

    def reload(self, keys):
        """ផ្ទុក Key ឡើងវិញ ដោយរក្សាស្ថានភាព (cooldown/បិទ) របស់ Key ដែលមានស្រាប់"""
        with self._lock:
            old = {k: (self.cooldown_until[i], self.disabled[i], self.clients[i]) for i, k in enumerate(self.keys)}
            self.keys, self.clients, self.cooldown_until, self.disabled = [], [], [], []
            for k in keys:
                if k in old:
                    cd, dis, cl = old[k]
                else:
                    cd, dis, cl = 0.0, False, genai.Client(api_key=k)
                self.keys.append(k)
                self.clients.append(cl)
                self.cooldown_until.append(cd)
                self.disabled.append(dis)
            self.next_idx = self.next_idx % len(self.keys) if self.keys else 0

    @staticmethod
    def _mask(key):
        return key[:4] + "…" + key[-4:] if len(key) > 10 else "****"

    def size(self):
        with self._lock:
            return len(self.keys)

    def available_count(self):
        """ចំនួន Key ដែលអាចប្រើបានឥឡូវនេះ (មិនជាប់ Cooldown/Disabled)"""
        now = time.time()
        with self._lock:
            return sum(1 for i in range(len(self.keys)) if not self.disabled[i] and self.cooldown_until[i] <= now)

    def status(self):
        now = time.time()
        with self._lock:
            out = []
            for i, k in enumerate(self.keys):
                if self.disabled[i]:
                    state, wait = "disabled", 0
                elif self.cooldown_until[i] > now:
                    state, wait = "cooldown", int(self.cooldown_until[i] - now)
                else:
                    state, wait = "ok", 0
                out.append({"masked": self._mask(k), "state": state, "wait": wait})
            return out

    def _classify(self, e):
        msg = str(e).lower()
        code = getattr(e, "code", None)
        # ពេលខ្លះ error ស្ថិតក្នុង message dict string
        if code in (401, 403) or "api key not valid" in msg or "api_key_invalid" in msg or "permission_denied" in msg:
            return "invalid"
        if code == 429 or "resource_exhausted" in msg or "quota" in msg or "rate limit" in msg:
            if "perday" in msg.replace(" ", "").replace("_", "") or "per day" in msg:
                return "daily"
            return "rate"
        # 503 / high demand — ប្តូរ Key + retry ក្រោយៗ (មិនបិទ Key)
        if code == 503 or "unavailable" in msg or "high demand" in msg or "temporarily" in msg:
            return "unavailable"
        # model លែងមាន (404 NOT_FOUND) — កុំ cooldown Key (ប្តូរ model)
        if code == 404 or "not_found" in msg or "no longer available" in msg or "is not found" in msg:
            return "model_missing"
        return "other"

    def generate(self, prompt, model, temperature=0.3):
        if not self.clients:
            raise RuntimeError("មិនមាន Gemini API Key ទេ (សូមបន្ថែមតាមប៊ូតុង 🔑 API Keys)")

        with self._lock:
            n = len(self.clients)
            if not n:
                raise RuntimeError("មិនមាន Gemini API Key ទេ (សូមបន្ថែមតាមប៊ូតុង 🔑 API Keys)")
            start = self.next_idx
            self.next_idx = (self.next_idx + 1) % n
            now = time.time()
            candidates = [
                (i, self.keys[i], self.clients[i])
                for step in range(n)
                for i in [(start + step) % n]
                if not self.disabled[i] and self.cooldown_until[i] <= now
            ]

        last_error = None
        for i, key, client in candidates:
            with self._lock:
                current_index = next(
                    (idx for idx, current_key in enumerate(self.keys) if current_key == key),
                    None,
                )
                if (
                    current_index is None
                    or self.disabled[current_index]
                    or self.cooldown_until[current_index] > time.time()
                ):
                    continue
            try:
                route = {
                    "provider": "Google Gemini API",
                    "model": model,
                    "key_index": current_index + 1,
                    "key_count": self.size(),
                }
                _report_translation_progress("router_active", route=route)
                response = client.models.generate_content(
                    model=model,
                    contents=prompt,
                    config={"temperature": temperature}
                )
                if response and response.text:
                    _transcript_route_context.last_route = route
                    return response.text.strip()
                last_error = RuntimeError("Gemini ឆ្លើយទទេ")
            except Exception as e:
                last_error = e
                kind = self._classify(e)
                tag = self._mask(key)
                with self._lock:
                    current_index = next(
                        (idx for idx, current_key in enumerate(self.keys) if current_key == key),
                        None,
                    )
                    if current_index is not None:
                        if kind == "invalid":
                            self.disabled[current_index] = True
                        elif kind == "daily":
                            self.cooldown_until[current_index] = time.time() + self.DAILY_LIMIT_COOLDOWN
                        elif kind == "rate":
                            self.cooldown_until[current_index] = time.time() + self.RATE_LIMIT_COOLDOWN
                        elif kind == "other":
                            self.cooldown_until[current_index] = time.time() + self.OTHER_ERROR_COOLDOWN
                if kind == "invalid":
                    print(f"❌ [Key {tag}]: មិនត្រឹមត្រូវ -> បិទ Key នេះ")
                elif kind == "daily":
                    print(f"⚠️ [Key {tag}]: អស់ Quota ប្រចាំថ្ងៃ -> ប្តូរទៅ Key បន្ទាប់")
                elif kind == "rate":
                    print(f"⚠️ [Key {tag}]: ជាប់ Limit -> ប្តូរទៅ Key បន្ទាប់")
                elif kind == "unavailable":
                    print(f"⚠️ [Key {tag}]: Server រវល់ (503) -> សាក Key/Model បន្ទាប់")
                elif kind == "model_missing":
                    print(f"⚠️ [Key {tag}]: Model មិនមាន (404) — នឹងសាក model បន្ទាប់")
                else:
                    print(f"⚠️ [Key {tag}]: {e} -> ប្តូរទៅ Key បន្ទាប់")

        if last_error is None:
            raise RuntimeError("Key ទាំងអស់កំពុងជាប់ Limit ឬត្រូវបានបិទ — សូមពិនិត្យស្ថានភាពក្នុង 🔑 API Keys")
        raise RuntimeError(f"Key ទាំងអស់ប្រើមិនបាន៖ {last_error}")


API_KEYS = load_api_keys()
key_pool = GeminiKeyPool(API_KEYS)
if API_KEYS:
    print(f"🔑 បានផ្ទុក Gemini API Key ចំនួន {len(API_KEYS)}")
else:
    print("⚠️ រកមិនឃើញ API Key ទេ — ចុចប៊ូតុង 🔑 API Keys ក្នុង Tool ដើម្បីបន្ថែម")

def call_gemini(prompt, model=None, temperature=0.3):
    """ហៅ Gemini — ប្តូរ Key + ប្តូរ Model បើ 503/unavailable"""
    models = []
    if model:
        models.append(model)
    for m in GEMINI_MODEL_CANDIDATES:
        if m not in models:
            models.append(m)
    last_err = None
    for m in models:
        try:
            return key_pool.generate(prompt, m, temperature)
        except Exception as e:
            last_err = e
            msg = str(e).lower()
            if "503" in msg or "unavailable" in msg or "high demand" in msg:
                print(f"⚠️ [Gemini] model={m} រវល់ — សាក model បន្ទាប់...")
                time.sleep(2.0)
                continue
            if ("not found" in msg or "no longer available" in msg or "404" in msg
                    or ("invalid" in msg and "api key" not in msg)):
                print(f"⚠️ [Gemini] model={m} មិនប្រើបាន — សាក model បន្ទាប់...")
                continue
            raise
    raise RuntimeError(f"Gemini មិនអាចហៅបាន (គ្រប់ model)៖ {last_err}")

# ==========================================
# ២. ការកំណត់ម៉ូដែល Gemini
# ==========================================
# បញ្ជី model — បើ 503/unavailable នឹងសាក model បន្ទាប់
# Google 2026: gemini-2.5-flash លែងសម្រាប់ user ថ្មី → ប្រើ gemini-3.8-flash
GEMINI_MODEL_CANDIDATES = [
    "gemini-3.8-flash",
    "gemini-flash-latest",
    "gemini-2.5-flash",
    "gemini-2.0-flash",
    "gemini-3.6-flash",
]
PRO_MODEL_ID = GEMINI_MODEL_CANDIDATES[0]
FLASH_MODEL_ID = GEMINI_MODEL_CANDIDATES[0]
MODEL_ID = FLASH_MODEL_ID

# ៣. ផ្ទុក Whisper AI ទុកជាមុន
print("⏳ កំពុងដំណើរការម៉ូដែល Whisper AI...")
whisper_model = whisper.load_model("base")
print("✅ Whisper AI ត្រៀមខ្លួនរួចរាល់!")

# ៤. កំណត់ឱ្យ Eel ស្គាល់ Folder 'web'
eel.init('web')

# ==========================================
# មុខងារគ្រប់គ្រង API Keys (ហៅពី UI)
# ==========================================
def _sync_pool():
    key_pool.reload(load_api_keys())

import eel  # type: ignore
@eel.expose
def get_api_keys_status():
    file_keys = set(read_file_keys())
    items = key_pool.status()
    for i, it in enumerate(items):
        it["index"] = i
        it["source"] = "file" if key_pool.keys[i] in file_keys else "env"
    return {"status": "success", "keys": items}


@eel.expose
def get_transcript_router_status():
    keys = _load_transcript_router_keys()
    _transcript_router_pool.reload(keys)
    sources = _transcript_router_key_sources()
    return {
        "status": "success",
        "configured": bool(keys),
        "count": len(keys),
        "keys": _transcript_router_pool.status(sources),
        "model": TRANSCRIPT_ROUTER_MODEL,
    }


@eel.expose
def set_transcript_router_key(key):
    value = str(key or "").strip()
    if not value or any(char.isspace() for char in value):
        return {"status": "error", "message": "សូមបញ្ចូល OpenRouter API Key ឱ្យបានត្រឹមត្រូវ"}
    return _save_transcript_router_keys([value])


def _save_transcript_router_keys(keys):
    try:
        os.makedirs(TRANSCRIPT_ROUTER_CONFIG_DIR, exist_ok=True)
        with open(TRANSCRIPT_ROUTER_KEY_FILE, "w", encoding="utf-8") as key_file:
            for value in _dedupe_router_keys(keys):
                key_file.write(value + "\n")
        _transcript_router_pool.reload(_load_transcript_router_keys())
        print(f"[TranscriptRouter] Saved {len(keys)} OpenRouter key(s) locally")
        return {
            "status": "success",
            "configured": bool(_load_transcript_router_keys()),
            "count": len(_load_transcript_router_keys()),
            "model": TRANSCRIPT_ROUTER_MODEL,
        }
    except OSError as exc:
        return {"status": "error", "message": f"មិនអាចរក្សាទុក OpenRouter Keys បានទេ៖ {exc}"}


@eel.expose
def add_transcript_router_keys(text):
    values = [
        key
        for key in re.split(r"[\s,;]+", str(text or "").strip())
        if key.strip()
    ]
    valid = _dedupe_router_keys(values)
    if not valid:
        return {"status": "error", "message": "សូមបញ្ចូល OpenRouter API Key ឱ្យបានត្រឹមត្រូវ"}
    existing_file = _read_transcript_router_file_keys()
    existing = set(_load_transcript_router_keys())
    additions = [key for key in valid if key not in existing]
    saved = _save_transcript_router_keys(existing_file + additions)
    if saved["status"] == "success":
        saved["added"] = len(additions)
        saved["duplicates"] = len(values) - len(additions)
        saved["invalid"] = 0
    return saved


@eel.expose
def remove_transcript_router_key(index):
    try:
        index = int(index)
        keys = _load_transcript_router_keys()
        if index < 0 or index >= len(keys):
            return {"status": "error", "message": "OpenRouter Key មិនត្រឹមត្រូវ"}
        key = keys[index]
        if _transcript_router_key_sources().get(key) != "file":
            return {"status": "error", "message": "Environment Key មិនអាចលុបពី UI បានទេ"}
        file_keys = _read_transcript_router_file_keys()
        file_keys = [saved_key for saved_key in file_keys if saved_key != key]
        result = _save_transcript_router_keys(file_keys)
        if result["status"] == "success":
            result["removed"] = True
        return result
    except (TypeError, ValueError) as exc:
        return {"status": "error", "message": str(exc)}


@eel.expose
def clear_transcript_router_key():
    try:
        if os.path.isfile(TRANSCRIPT_ROUTER_KEY_FILE):
            os.remove(TRANSCRIPT_ROUTER_KEY_FILE)
        keys = _load_transcript_router_keys()
        _transcript_router_pool.reload(keys)
        return {
            "status": "success",
            "configured": bool(keys),
            "count": len(keys),
            "message": "បានលុប Local OpenRouter Keys; Environment Keys នៅតែដំណើរការ",
        }
    except OSError as exc:
        return {"status": "error", "message": f"មិនអាចលុប OpenRouter Key បានទេ៖ {exc}"}


@eel.expose
def test_transcript_router(index=None):
    keys = _load_transcript_router_keys()
    if not keys:
        return {"status": "error", "message": "សូមបញ្ចូល OpenRouter API Key ជាមុនសិន"}
    try:
        key_index = 0 if index is None else int(index)
        if key_index < 0 or key_index >= len(keys):
            return {"status": "error", "message": "OpenRouter Key មិនត្រឹមត្រូវ"}
        key = keys[key_index]
        reply = _openrouter_chat_completion(
            "Reply with exactly: TRANSCRIPT_ROUTER_OK",
            key,
            temperature=0.0,
        )
        return {
            "status": "success",
            "message": (
                f"OpenRouter Account {key_index + 1} ដំណើរការ "
                f"({TRANSCRIPT_ROUTER_MODEL})"
            ),
            "reply": reply[:80],
        }
    except Exception as exc:
        return {"status": "error", "message": f"OpenRouter បរាជ័យ៖ {exc}"}


import eel  # type: ignore
@eel.expose
def add_api_keys(text):
    try:
        tokens = [t.strip() for t in re.split(r"[\s,;]+", text or "") if t.strip()]
        existing = load_api_keys()
        file_keys = read_file_keys()
        added, duplicates, invalid = 0, 0, 0
        for t in tokens:
            if len(t) < 20 or not re.fullmatch(r"[A-Za-z0-9_\-\.]+", t):
                invalid += 1
            elif t in existing or t in file_keys:
                duplicates += 1
            else:
                file_keys.append(t)
                existing.append(t)
                added += 1
        if added:
            write_file_keys(file_keys)
            _sync_pool()
        return {"status": "success", "added": added, "duplicates": duplicates,
                "invalid": invalid, "total": key_pool.size()}
    except Exception as e:
        return {"status": "error", "message": str(e)}

import eel  # type: ignore
@eel.expose
def remove_api_key(index):
    try:
        index = int(index)
        if index < 0 or index >= key_pool.size():
            return {"status": "error", "message": "រកមិនឃើញ Key នេះទេ"}
        key = key_pool.keys[index]
        file_keys = read_file_keys()
        if key not in file_keys:
            return {"status": "error", "message": "Key នេះមកពី Environment Variable មិនអាចលុបពី UI បានទេ"}
        file_keys.remove(key)
        write_file_keys(file_keys)
        _sync_pool()
        return {"status": "success", "total": key_pool.size()}
    except Exception as e:
        return {"status": "error", "message": str(e)}

import eel  # type: ignore
@eel.expose
def test_api_key(index):
    """សាកល្បង Key មួយដោយផ្ញើសំណើតូចមួយទៅ Gemini"""
    try:
        index = int(index)
        if index < 0 or index >= key_pool.size():
            return {"status": "error", "message": "រកមិនឃើញ Key នេះទេ"}
        try:
            key_pool.clients[index].models.generate_content(
                model=FLASH_MODEL_ID,
                contents="Reply with the single word: OK",
                config={"temperature": 0}
            )
            key_pool.disabled[index] = False
            key_pool.cooldown_until[index] = 0.0
            return {"status": "success", "result": "ok", "message": "Key ដំណើរការ ✅"}
        except Exception as e:
            kind = key_pool._classify(e)
            if kind == "invalid":
                key_pool.disabled[index] = True
                return {"status": "success", "result": "invalid", "message": "Key មិនត្រឹមត្រូវ ❌"}
            if kind in ("rate", "daily"):
                return {"status": "success", "result": "limited",
                        "message": "Key ត្រឹមត្រូវ ប៉ុន្តែជាប់ Limit ឬអស់ Quota ⚠️"}
            return {"status": "success", "result": "error", "message": f"កំហុស៖ {e}"}
    except Exception as e:
        return {"status": "error", "message": str(e)}

# ==========================================
# Import Video File (ជ្រើសរើសច្រើន → Merge ស្វ័យប្រវត្តិ)
# ==========================================
def _link_or_copy(src, dest):
    """
    ដាក់វីដេអូចូល web/temp_media ឱ្យលឿន៖
    1) hardlink (លឿនបំផុត មិនចម្លង data)
    2) symlink
    3) copy2 តែបើចាំបាច់ — ហើយរំលងបើ size+mtime ដូចគ្នា
    """
    src = os.path.abspath(src)
    dest = os.path.abspath(dest)
    if os.path.isfile(dest):
        try:
            ss, sd = os.stat(src), os.stat(dest)
            if ss.st_size == sd.st_size and int(ss.st_mtime) == int(sd.st_mtime):
                return "exists"
        except OSError:
            pass
        try:
            os.remove(dest)
        except OSError:
            pass
    # hardlink
    try:
        os.link(src, dest)
        return "hardlink"
    except OSError:
        pass
    # symlink
    try:
        os.symlink(src, dest)
        return "symlink"
    except OSError:
        pass
    shutil.copy2(src, dest)
    return "copy"

# ==========================================
# Import Video File (ជ្រើសរើសច្រើន → Merge ស្វ័យប្រវត្តិ)
# ==========================================
import eel  # type: ignore
@eel.expose
def import_video_file():
    """
    Load Video — គាំទ្រជ្រើសច្រើន។
    ត្រឡប់បញ្ជីវីដេអូ (មិន Merge) ដើម្បីដាក់ជា Clip នៅលើ Timeline។
    """
    try:
        root = _tk_filedialog_root()
        file_paths = filedialog.askopenfilenames(
            parent=root,
            title="ជ្រើសរើសវីដេអូ (អាចជ្រើសច្រើន — ដាក់ជា Clip នៅលើ Timeline)",
            filetypes=[
                ("Video Files", "*.mp4 *.mov *.avi *.mkv *.webm *.m4v"),
                ("All files", "*.*"),
            ],
        )
        try:
            root.destroy()
        except Exception:
            pass

        if not file_paths:
            return {"status": "cancelled"}

        file_paths = list(file_paths)
        temp_dir = os.path.join("web", "temp_media")
        os.makedirs(temp_dir, exist_ok=True)

        videos = []
        for src in file_paths:
            src = os.path.abspath(src)
            if not os.path.isfile(src):
                continue

            filename = os.path.basename(src)
            dest_path = os.path.join(temp_dir, filename)
            mode = _link_or_copy(src, dest_path)
            print(f"[Load Video]: {mode} → {dest_path}")

            browser_url = "temp_media/" + urllib.parse.quote(filename)
            videos.append({
                "browser_url": browser_url,
                "real_path": dest_path,
                "filename": filename,
                "mode": mode,
            })

        if not videos:
            return {"status": "error", "message": "រកមិនឃើញឯកសារវីដេអូ"}

        # ត្រឡប់ទម្រង់ថ្មី (គាំទ្រច្រើន) + រក្សាទម្រង់ចាស់សម្រាប់ ១ ឯកសារ
        result = {
            "status": "success",
            "videos": videos,
            "count": len(videos),
        }
        # compatibility សម្រាប់ករណីតែ ១
        if len(videos) == 1:
            result.update(videos[0])

        return result

    except Exception as e:
        return {"status": "error", "message": str(e)}


@eel.expose
def choose_batch_translation_files():
    root = None
    try:
        root = _tk_filedialog_root()
        video_paths = filedialog.askopenfilenames(
            parent=root,
            title="ជ្រើសរើសភាគដែលត្រូវបកប្រែ (អាចជ្រើសច្រើន)",
            filetypes=[
                ("Video Files", "*.mp4 *.mov *.avi *.mkv *.webm *.m4v"),
                ("All files", "*.*"),
            ],
        )
        if not video_paths:
            return {"status": "cancelled"}
        output_dir = filedialog.askdirectory(
            parent=root,
            title="ជ្រើស Folder សម្រាប់រក្សាទុក Subtitle SRT",
            initialdir=os.path.dirname(video_paths[0]),
            mustexist=True,
        )
        if not output_dir:
            return {"status": "cancelled"}
        valid_paths = [os.path.abspath(path) for path in video_paths if os.path.isfile(path)]
        if not valid_paths:
            return {"status": "error", "message": "រកមិនឃើញឯកសារវីដេអូដែលបានជ្រើស"}
        return {
            "status": "success",
            "video_paths": valid_paths,
            "output_dir": os.path.abspath(output_dir),
        }
    except Exception as exc:
        return {"status": "error", "message": str(exc)}
    finally:
        if root is not None:
            try:
                root.destroy()
            except Exception:
                pass


# ==========================================
# ជ្រើសរើសច្រើន → Merge ស្វ័យប្រវត្តិ
# ==========================================

def _merge_videos_silent(paths):
    try:
        paths = [os.path.abspath(p) for p in paths]
        for p in paths:
            if not os.path.isfile(p):
                return {"status": "error", "message": f"រកមិនឃើញ: {os.path.basename(p)}"}

        os.makedirs(os.path.join("web", "temp_media"), exist_ok=True)
        stamp = int(time.time())
        output_path = os.path.join("web", "temp_media", f"merged_{stamp}.mp4")

        ffmpeg = _get_ffmpeg()
        list_file = os.path.join("web", "temp", "merge_list.txt")
        os.makedirs(os.path.dirname(list_file), exist_ok=True)

        with open(list_file, "w", encoding="utf-8") as f:
            for p in paths:
                # ប្រើ forward slash + escape ឲ្យត្រឹមត្រូវ
                safe = p.replace("\\", "/").replace("'", "'\\''")
                f.write(f"file '{safe}'\n")

        print(f"[Merge]: list_file content:")
        with open(list_file, "r", encoding="utf-8") as f:
            print(f.read())

        # Force re-encode (សុវត្ថិភាពជាង)
        cmd = [
            ffmpeg, "-y", "-f", "concat", "-safe", "0",
            "-i", list_file,
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
            "-c:a", "aac", "-b:a", "192k",
            "-pix_fmt", "yuv420p",
            "-movflags", "+faststart",
            output_path
        ]
        print(f"[Merge]: Running FFmpeg...")
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")

        if r.returncode != 0 or not os.path.isfile(output_path):
            print("[Merge Error stderr]:", r.stderr[-800:] if r.stderr else "")
            return {"status": "error", "message": (r.stderr or "")[-400:]}

        size_mb = round(os.path.getsize(output_path) / (1024 * 1024), 1)
        print(f"[Merge]: ជោគជ័យ → {output_path} ({size_mb} MB)")
        return {
            "status": "success",
            "path": output_path,
            "size_mb": size_mb,
            "count": len(paths)
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}
# ==========================================
# ==========================================
# Terminology Engine — Glossary (web/glossary.json)
# { "original": "khmer", ... }  persist លើ Disk
# Force-inject រាល់ Chunk Translate + Auto-Extract + Validation
# ==========================================
GLOSSARY_FILE = os.path.join("web", "glossary.json")


def load_glossary():
    """ត្រឡប់ dict {original_term: khmer_term} — ទទេបើគ្មានឯកសារ"""
    with _GLOSSARY_LOCK:
        try:
            if not os.path.isfile(GLOSSARY_FILE):
                return {}
            with open(GLOSSARY_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return {}
            out = {}
            for k, v in data.items():
                k = str(k).strip()
                v = str(v).strip()
                if k and v:
                    out[k] = v
            return out
        except Exception as e:
            print(f"[Glossary] Load error: {e}")
            return {}


def save_glossary(entries):
    """រក្សាទុក dict ទៅ web/glossary.json"""
    with _GLOSSARY_LOCK:
        os.makedirs(os.path.dirname(GLOSSARY_FILE) or "web", exist_ok=True)
        clean = {}
        if isinstance(entries, dict):
            for k, v in entries.items():
                k = str(k).strip()
                v = str(v).strip()
                if k and v:
                    clean[k] = v
        with open(GLOSSARY_FILE, "w", encoding="utf-8") as f:
            json.dump(clean, f, ensure_ascii=False, indent=2)
        return clean


def _format_glossary_block(glossary):
    """បង្កើត block បង្ខំសម្រាប់ Prompt — MUST use exact translations"""
    if not glossary:
        return ""
    lines = []
    # វែងជាងមុន (multi-word) មុន — កាត់ជាន់ខុស
    for orig in sorted(glossary.keys(), key=lambda x: (-len(x), x)):
        km = glossary[orig]
        lines.append(f'  "{orig}" → "{km}"')
    body = "\n".join(lines)
    return f"""
TERMINOLOGY GLOSSARY — MUST USE THESE EXACT TRANSLATIONS (do not invent alternatives):
{body}
Rules for glossary:
- Whenever the original term appears (full or as part of a name), use the exact Khmer form above.
- Do not translate glossary terms differently across lines.
- Keep glossary Khmer terms unchanged (no extra words around the term unless grammar requires a particle).
"""


def _apply_glossary_postcheck(km_text, glossary):
    """
    Post-validation ស្រាល៖ បើ original នៅសល់ក្នុង km (ចិន/EN មិនបានបក)
    និងមាន mapping → ជំនួស។ មិនប៉ះពាក្យខ្មែរដែលត្រឹមត្រូវហើយ។
    """
    if not km_text or not glossary:
        return km_text
    t = km_text
    for orig in sorted(glossary.keys(), key=lambda x: (-len(x), x)):
        km = glossary[orig]
        if orig and orig in t and km not in t:
            t = t.replace(orig, km)
    return t


def extract_glossary_with_gemini(segment_texts):
    """
    Gemini ស្រង់ឈ្មោះតួ / ទីកន្លែង / ពាក្យពិសេស
    segment_texts: list[str] ភាសាដើម
    ត្រឡប់ dict {original: suggested_khmer}
    """
    if not segment_texts:
        return {}
    # កាត់បន្ថយប្រវែង prompt
    sample = []
    total = 0
    for t in segment_texts:
        t = (t or "").strip()
        if not t or t in ("...", "…"):
            continue
        sample.append(t)
        total += len(t)
        if len(sample) >= 80 or total > 6000:
            break
    if not sample:
        return {}
    joined = "\n".join(f"- {s}" for s in sample)
    prompt = f"""You are a terminology extractor for Chinese/Asian drama dubbing into Khmer.

From the dialogue lines below, extract IMPORTANT terms that must stay CONSISTENT across the whole episode:
- Character names (人名)
- Place / realm / sect names (地名/门派)
- Special titles, weapons, techniques, unique nouns

For EACH term output suggested natural Khmer translation suitable for dubbing.

Return ONLY a JSON object (no markdown):
{{"原始词": "ខ្មែរ", "Name": "ឈ្មោះ", ...}}

If nothing important, return {{}}.

Lines:
{joined}
"""
    try:
        raw = _route_transcript_prompt(prompt, temperature=0.2)
        raw = (raw or "").strip()
        raw = re.sub(r"^```(?:json)?\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
        start = raw.find("{")
        end = raw.rfind("}")
        if start == -1 or end == -1:
            return {}
        data = json.loads(raw[start:end + 1])
        out = {}
        if isinstance(data, dict):
            for k, v in data.items():
                k, v = str(k).strip(), str(v).strip()
                if k and v and k != v:
                    out[k] = v
        print(f"[Glossary Extract]: រកឃើញ {len(out)} ពាក្យ")
        return out
    except Exception as e:
        print(f"[Glossary Extract Error]: {e}")
        return {}


import eel  # type: ignore
@eel.expose
def get_glossary():
    g = load_glossary()
    return {"status": "success", "glossary": g, "count": len(g)}


import eel  # type: ignore
@eel.expose
def save_glossary_entries(entries):
    """entries: dict ឬ list[{original, khmer}]"""
    try:
        if isinstance(entries, list):
            d = {}
            for item in entries:
                if not isinstance(item, dict):
                    continue
                o = str(item.get("original") or item.get("src") or "").strip()
                k = str(item.get("khmer") or item.get("km") or item.get("dst") or "").strip()
                if o and k:
                    d[o] = k
            entries = d
        clean = save_glossary(entries or {})
        return {"status": "success", "count": len(clean), "glossary": clean}
    except Exception as e:
        return {"status": "error", "message": str(e)}


import eel  # type: ignore
@eel.expose
def add_glossary_term(original, khmer):
    try:
        g = load_glossary()
        o, k = str(original or "").strip(), str(khmer or "").strip()
        if not o or not k:
            return {"status": "error", "message": "ត្រូវបំពេញពាក្យដើម និងខ្មែរ"}
        g[o] = k
        save_glossary(g)
        return {"status": "success", "glossary": g, "count": len(g)}
    except Exception as e:
        return {"status": "error", "message": str(e)}


import eel  # type: ignore
@eel.expose
def remove_glossary_term(original):
    try:
        g = load_glossary()
        o = str(original or "").strip()
        if o in g:
            del g[o]
            save_glossary(g)
        return {"status": "success", "glossary": g, "count": len(g)}
    except Exception as e:
        return {"status": "error", "message": str(e)}


import eel  # type: ignore
@eel.expose
def clear_glossary():
    try:
        save_glossary({})
        return {"status": "success", "glossary": {}, "count": 0}
    except Exception as e:
        return {"status": "error", "message": str(e)}


import eel  # type: ignore
@eel.expose
def extract_glossary_from_segments(texts, merge=True):
    """
    texts: list[str] ភាសាដើម (ពី Whisper ឬតារាង)
    merge=True → បញ្ចូលជាមួយ glossary ចាស់ (មិនជាន់លើពាក្យដែល user កែរួច បើមាន)
    """
    try:
        extracted = extract_glossary_with_gemini(texts or [])
        if not extracted:
            return {"status": "success", "glossary": load_glossary(), "extracted": {}, "count": 0, "message": "រកមិនឃើញពាក្យសំខាន់"}
        current = load_glossary()
        if merge:
            # មិន overwrite ពាក្យដែល user មានរួច
            for k, v in extracted.items():
                if k not in current:
                    current[k] = v
            save_glossary(current)
            return {"status": "success", "glossary": current, "extracted": extracted, "count": len(current)}
        save_glossary(extracted)
        return {"status": "success", "glossary": extracted, "extracted": extracted, "count": len(extracted)}
    except Exception as e:
        return {"status": "error", "message": str(e)}


# មុខងារបកប្រែ — ប្រើតែ Gemini មួយគត់ (មិនប្រើ Google Translate/English Fallback ទៀតទេ)
# បកប្រែជា Batch ធំៗ (មិនមែនម្ដងមួយឃ្លា) ដើម្បីឲ្យ Gemini យល់សាច់រឿងពេញលេញ
# ព្រមទាំងបំបែកជាដុំតូចៗ ដើម្បីជៀសវាង Token Limit ពេលវីដេអូមានឃ្លាច្រើន
# ==========================================
def _has_khmer(text):
    """ពិនិត្យថាអត្ថបទមានអក្សរខ្មែរពិតប្រាកដឬអត់"""
    return bool(re.search(r"[\u1780-\u17FF]", text or ""))

# ចងចាំមូលហេតុបរាជ័យចុងក្រោយ ដើម្បីបង្ហាញអ្នកប្រើ
translate_errors = {"gemini": ""}


def _translation_error_state():
    return getattr(_translation_job_context, "errors", translate_errors)


# ចំនួនឃ្លាក្នុង Batch មួយ — តូចល្មម ដើម្បីជៀស Token Limit
# ធំល្មម ដើម្បីរក្សា Context សាច់រឿងបានគ្រប់គ្រាន់
BATCH_SIZE_LINES = 35

def _split_json_array(text):
    """ដក JSON Array ចេញពីចម្លើយ Gemini (ជៀសករណី Markdown ```json Wrapping)"""
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    start = text.find("[")
    end = text.rfind("]")
    if start == -1 or end == -1:
        raise ValueError("Gemini មិនបានឆ្លើយជា JSON Array")
    return json.loads(text[start:end + 1])


def _gemini_translate_chunk(chunk_segments, story_context="", glossary=None):
    router_key_count = len(_load_transcript_router_keys())
    if router_key_count == 0 and key_pool.size() == 0:
        raise RuntimeError("មិនមាន Gemini API Key ទេ (សូមបន្ថែមតាមប៊ូតុង 🔑 API Keys)")

    lines_text = "\n".join(f'{s["id"]}: {s["text"]}' for s in chunk_segments)
    context_block = f"\n\nStory context so far (for reference only, do not translate this part):\n{story_context}\n" if story_context else ""
    glossary_block = _format_glossary_block(glossary or {})

    # ដើម្បីវិនិច្ឆ័យអារម្មណ៍ពិតប្រាកដតាមបរិបទ (មិនមែនគ្រាន់តែពាក្យក្នុងឃ្លានោះទេ)
    emotion_list = "neutral, happy, sad, angry, fearful, surprised, romantic, whisper, shouting, disgusted"
    prompt = f"""You are a senior Khmer dubbing scriptwriter for Chinese drama/anime.

Write spoken Khmer dialogue for VOICE ACTORS (not literary translation).

For EVERY line:
1. `km` = one natural spoken sentence matching THAT line's meaning.
   - If two source lines have DIFFERENT original text, `km` MUST be different words (never reuse the same Khmer sentence).
   - Only if originals are character-for-character identical may `km` match.
   - No stutter / doubled words (no ជាន់ពាក្យ like មិនមិន, អ្នកអ្នក).
   - Translate meaning of THIS line only — do not copy a previous line's translation.
   - Short, speakable, story-accurate. Consistent pronouns (ឯង/អ្នក/បង…).
   - MUST follow the TERMINOLOGY GLOSSARY exactly when those terms appear.
2. `emotion`: choose one of [{emotion_list}] for THIS line using its meaning, punctuation, and neighboring dialogue.
   - Do not label every line neutral; use neutral only when the character is genuinely calm or factual.
   - Distinguish fear, surprise, sadness, anger, affection, and joy from the actual story context; do not infer emotion from one keyword alone.
3. `intensity`: soft | normal | strong, matching how strongly the emotion should be performed (not how loud the recording is).

Output ONLY JSON array:
[{{"id": 0, "km": "...", "emotion": "angry", "intensity": "normal"}}, ...]
No markdown. Do not skip lines. "..." stays "..." with emotion neutral.{glossary_block}{context_block}
Lines (id: original text):
{lines_text}
"""

    last_err = None
    attempts = max(2, min(4, max(key_pool.size(), router_key_count)))
    for attempt in range(attempts):
        try:
            raw = _route_transcript_prompt(prompt, temperature=0.25)
            arr = _split_json_array(raw)
            result = {}
            for item in arr:
                if isinstance(item, dict) and "id" in item and "km" in item:
                    emo = str(item.get("emotion", "neutral")).strip().lower()
                    if emo not in emotion_list.replace(" ", "").split(","):
                        emo = "neutral"
                    intensity = str(item.get("intensity", "normal")).strip().lower()
                    if intensity not in ("soft", "normal", "strong"):
                        intensity = "normal"
                    result[int(item["id"])] = {
                        "km": str(item["km"]).strip(),
                        "emotion": emo,
                        "intensity": intensity,
                    }
            if result:
                return result
            last_err = "Gemini ឆ្លើយ JSON ទទេ ឬទ្រង់ទ្រាយខុស"
        except Exception as e:
            last_err = str(e)
            print(f"⚠️ [Gemini Batch Translate] Chunk ព្យាយាមទី {attempt + 1} បរាជ័យ: {e}")
            time.sleep(1.0)

    _translation_error_state()["gemini"] = str(last_err)[:300] if last_err else ""
    raise RuntimeError(f"Gemini Batch Translate បរាជ័យ សម្រាប់ Chunk នេះ: {last_err}")


def gemini_batch_translate(
    segments,
    chunk_size=BATCH_SIZE_LINES,
    progress_cb=None,
    glossary=None,
    auto_extract=True,
):
    result = {}
    failed_ids = []
    n = len(segments)
    chunks = [segments[i:i + chunk_size] for i in range(0, n, chunk_size)]
    prev_context = ""

    # Terminology Engine
    with _GLOSSARY_LOCK:
        gloss = dict(glossary) if isinstance(glossary, dict) else load_glossary()
    if auto_extract and segments:
        try:
            texts = [s.get("text", "") for s in segments]
            extracted = extract_glossary_with_gemini(texts)
            if extracted:
                with _GLOSSARY_LOCK:
                    latest_glossary = load_glossary()
                    for k, v in extracted.items():
                        if k not in latest_glossary:
                            latest_glossary[k] = v
                    gloss = save_glossary(latest_glossary)
                print(f"[Glossary]: ប្រើ {len(gloss)} ពាក្យ (extract+disk)")
        except Exception as e:
            print(f"[Glossary] auto-extract skip: {e}")
    elif gloss:
        print(f"[Glossary]: ប្រើ {len(gloss)} ពាក្យពី glossary.json")

    for ci, chunk in enumerate(chunks):
        print(f"[Gemini Batch Translate]: កំពុងបកប្រែ Chunk {ci + 1}/{len(chunks)} ({len(chunk)} ឃ្លា)...")
        try:
            chunk_result = _gemini_translate_chunk(chunk, story_context=prev_context, glossary=gloss)
            # Post-validation: ជំនួស original ដែលនៅសល់ក្នុង km
            for sid, entry in list(chunk_result.items()):
                if isinstance(entry, dict) and "km" in entry:
                    entry["km"] = _apply_glossary_postcheck(entry["km"], gloss)
            result.update(chunk_result)

            # 👉 NEW: chunk_result[id] ឥឡូវជា dict {"km":..., "emotion":...} — ត្រូវទាញ ["km"] ចេញ
            last_ids = [s["id"] for s in chunk[-3:]]
            prev_lines = [
                f'{s["text"]} -> {chunk_result[s["id"]]["km"]}'
                for s in chunk[-3:]
                if s["id"] in chunk_result
            ]
            if prev_lines:
                prev_context = "\n".join(prev_lines)

            for s in chunk:
                if s["id"] not in chunk_result:
                    failed_ids.append(s["id"])
        except Exception as e:
            print(f"❌ [Gemini Batch Translate] Chunk {ci + 1} បរាជ័យទាំងស្រុង: {e}")
            for s in chunk:
                failed_ids.append(s["id"])

        if progress_cb:
            try:
                progress_cb(ci + 1, len(chunks))
            except Exception:
                pass
        _report_translation_progress(
            "translating",
            done_chunks=ci + 1,
            total_chunks=len(chunks),
            route=getattr(_transcript_route_context, "last_route", None),
        )

    return result, failed_ids

# ==========================================
# ស្គាល់ភេទអ្នកនិយាយស្វ័យប្រវត្តិ (ប្រុស/ស្រី) ពីកម្ពស់សំឡេង (F0)
# ដើម្បីឱ្យ Make Dubbing ប្រើសំឡេងប្រុស/ស្រី ត្រូវតាមតួអង្គ
# ចំណាំ៖ ជាការប៉ាន់ស្មានតាមកម្ពស់សំឡេង អាចខុសខ្លះ — ចុចលើ Badge "Cast" ក្នុងតារាងដើម្បីកែ
# ==========================================
AUTO_DETECT_GENDER = True
# Anime ចិន៖ សំឡេងប្រុស F0 ខ្ពស់ងាយភាន់ Female — threshold ខ្ពស់ + default Male
# F0 របស់សំឡេងប្រុសវ័យក្មេង/Anime អាចខ្ពស់; កំណត់ threshold ខ្ពស់ និងសម្រេចតាមឃ្លា
GENDER_F0_THRESHOLD = 240.0   # Hz — តែខ្ពស់ខ្លាំងណាស់ទើប Female

def _load_mono16k(src_path, temp_path=None):
    """ទាញសំឡេងជា Mono 16kHz ត្រឡប់ (numpy array, sample_rate)"""
    os.makedirs(os.path.join("web", "temp"), exist_ok=True)
    tmp = temp_path or os.path.join("web", "temp", "_pitch_16k.wav")
    os.makedirs(os.path.dirname(tmp) or "web", exist_ok=True)
    cmd = [_get_ffmpeg(), "-y", "-i", src_path, "-vn", "-ac", "1", "-ar", "16000", tmp]
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="ignore")
    if r.returncode != 0 or not os.path.isfile(tmp):
        return None
    try:
        with wave.open(tmp, "rb") as w:
            sr = w.getframerate()
            raw = w.readframes(w.getnframes())
        data = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
        return data, sr
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass

def _median_f0(x, sr, fmin=70.0, fmax=350.0):
    """ប៉ាន់ស្មាន F0 មធ្យម (Hz) ដោយ autocorrelation ត្រឡប់ (f0 ឬ None, ចំនួន frame)"""
    frame = int(0.04 * sr)
    hop = int(0.02 * sr)
    if len(x) < frame * 2:
        return None, 0
    lag_min = int(sr / fmax)
    lag_max = int(sr / fmin)
    win = np.hanning(frame)
    nfft = 1 << (2 * frame - 1).bit_length()
    f0s = []
    for start in range(0, len(x) - frame, hop):
        fr = x[start:start + frame]
        if np.sqrt(np.mean(fr ** 2)) < 0.01:
            continue
        fr = (fr - fr.mean()) * win
        spec = np.fft.rfft(fr, nfft)
        ac = np.fft.irfft(spec * np.conj(spec))[:lag_max + 1]
        if ac[0] <= 0:
            continue
        ac = ac / ac[0]
        seg = ac[lag_min:lag_max + 1]
        peak = float(seg.max())
        if peak > 0.5:
            k = int(np.where(seg >= 0.9 * peak)[0][0])   # យក Lag តូចបំផុត (ជៀស Octave Error)
            f0s.append(sr / (lag_min + k))
    if len(f0s) < 5:
        return None, len(f0s)
    return float(np.median(f0s)), len(f0s)
GENDER_TO_ACTOR = {"Male": "Male", "Female": "Female"}

## Detect gender of each segment by analyzing pitch (F0) from audio##
def _detect_segment_casts(video_path, segments, temp_audio_path=None):
    """ត្រឡប់ (labels, genders) — labels = "Male"/"Female" សម្រាប់បង្ហាញក្នុង Cast Badge,
    genders = "Male"/"Female" ពិតប្រាកដសម្រាប់ Backend/Frontend ប្រើគណនា Default Voice
    ត្រឡប់ (None, None) បើបរាជ័យ"""
    try:
        stem = os.path.splitext(os.path.basename(video_path))[0]
        job = re.sub(r"[^\w\-]", "_", stem)[:60]
        vocals = os.path.join("web", "separated_output", DEMUCS_MODEL, job, "vocals.wav")
        src = vocals if os.path.isfile(vocals) else video_path
        print(f"[Gender]: វិភាគកម្ពស់សំឡេងពី {'vocals.wav (ស្អាត)' if src == vocals else 'សំឡេងវីដេអូ (មាន BGM អាចមិនសូវត្រឹមត្រូវ)'}")

        loaded = _load_mono16k(src, temp_path=temp_audio_path)
        if loaded is None:
            return None, None
        x, sr = loaded

        genders, last = [], None
        for seg in segments:
            a = int(max(0.0, seg["start"]) * sr)
            b = int(min(len(x) / sr, seg["end"]) * sr)
            f0, _ = _median_f0(x[a:b], sr) if (b - a) > 0.2 * sr else (None, 0)
            if f0 is None:
                genders.append(last)  # មិនច្បាស់ → ក្រោយ default Male
            else:
                # F0 ពី BGM/តន្ត្រី ច្រើនតែ >250 និងស្ថិតស្មើ — មិនជឿងាយ
                if f0 >= GENDER_F0_THRESHOLD:
                    last = "Female"
                else:
                    last = "Male"
                genders.append(last)
                print(f"  [Gender] {seg.get('start',0):.1f}s F0={f0:.0f}Hz → {last}")
        first_known = next((g for g in genders if g), None)
        genders = [g or first_known or "Male" for g in genders]
        labels = [GENDER_TO_ACTOR.get(g, g) for g in genders]
        n_f = genders.count("Female")
        n_m = genders.count("Male")
        print(f"[Gender]: Male {n_m} ឃ្លា • Female {n_f} ឃ្លា")
        return labels, genders
    except Exception:
        print(f"[Gender Error]: {traceback.format_exc()}")
        return None, None

def _separation_job(input_path):
    """job id ដូចគ្នានឹង py_separate_audio (stem + size + mtime hash)"""
    import hashlib
    st = os.stat(input_path)
    base = os.path.basename(input_path)
    safe = re.sub(r"[^a-zA-Z0-9\-]", "_", os.path.splitext(base)[0])
    safe = re.sub(r"_+", "_", safe).strip("_")
    if not safe or len(safe) < 2:
        safe = "vid"
    fp = hashlib.md5(f"{st.st_size}:{int(st.st_mtime)}:{base}".encode("utf-8", errors="ignore")).hexdigest()[:8]
    return f"{safe[:40]}_{fp}"

# ==========================================
# មុខងារទី ២៖ ស្ដាប់សំឡេង -> ចម្លងជាភាសាដើម (Transcribe) -> បកប្រែជា Batch ដោយ Gemini
# ==========================================
import eel  # type: ignore
def _analyze_video_audio(
    video_path,
    task_id=None,
    episode_index=1,
    total_episodes=1,
    batch_mode=False,
):
    task_id = str(task_id or uuid.uuid4().hex)
    safe_task_id = re.sub(r"[^a-zA-Z0-9_-]", "_", task_id)[:80] or uuid.uuid4().hex
    job_temp_dir = os.path.join(
        "web", "temp", "transcript_jobs", f"{safe_task_id}-{uuid.uuid4().hex[:8]}"
    )
    audio_path = os.path.join(job_temp_dir, "analysis.wav")
    raw_audio = os.path.join(job_temp_dir, "analysis_raw.wav")
    job_errors = {"gemini": ""}
    _transcript_route_context.last_route = None
    print(f"\n[Gemini AI Analyzer]: កំពុងស្វែងរកវីដេអូ: {video_path}")
    try:
        os.makedirs(job_temp_dir, exist_ok=True)
        video_path = video_path or ""
        if not os.path.exists(video_path):
            decoded_path = urllib.parse.unquote(video_path)
            video_path = (
                decoded_path
                if os.path.exists(decoded_path)
                else os.path.join("web", video_path)
            )

        _translation_job_context.current = {
            "task_id": task_id,
            "episode": os.path.basename(video_path),
            "episode_index": episode_index,
            "episode_total": total_episodes,
            "router_account_count": len(_load_transcript_router_keys()),
            "gemini_account_count": key_pool.size(),
        }
        _translation_job_context.errors = job_errors
        _report_translation_progress("transcribing", message="កំពុងទាញសំឡេង និងចម្លង Transcript")
        clip = VideoFileClip(video_path)
        try:
            video_duration = float(clip.duration or 0.0)
            if clip.audio is None:
                _report_translation_progress("failed", message="វីដេអូនេះគ្មានសំឡេង")
                return {"status": "error", "message": "វីដេអូនេះគ្មានសំឡេង (audio track)"}
            clip.audio.write_audiofile(raw_audio, logger=None)
        finally:
            clip.close()
        # កាត់ audio = ប្រវែងវីដេអូពិត (Whisper មិន hallucinate លើស)
        if video_duration > 0.2:
            ff = _get_ffmpeg()
            r = subprocess.run(
                [ff, "-y", "-i", raw_audio, "-t", f"{video_duration:.3f}",
                 "-ac", "1", "-ar", "16000", audio_path],
                capture_output=True, text=True, encoding="utf-8", errors="ignore",
            )
            if r.returncode != 0 or not os.path.isfile(audio_path):
                shutil.copy2(raw_audio, audio_path)
            try:
                os.remove(raw_audio)
            except OSError:
                pass
        else:
            shutil.move(raw_audio, audio_path)
        print(f"[Gemini AI Analyzer]: រយៈពេលវីដេអូ = {video_duration:.2f}s | {video_path}")

        print("[Gemini AI Analyzer]: Whisper AI កំពុងស្តាប់ និងចម្លងជាភាសាដើម (Transcribe)...")
        with _WHISPER_INFERENCE_LOCK:
            transcript = whisper_model.transcribe(audio_path, task="transcribe", fp16=False)

        # កាត់ឃ្លាឱ្យនៅក្នុងប្រវែងវីដេអូ (Whisper អាច hallucinate លើសពេលវីដេអូខ្លី)
        def _clamp_segments(segs, dur):
            out = []
            if dur <= 0:
                return list(segs or [])
            eps = 0.05
            for seg in (segs or []):
                st = float(seg.get("start") or 0.0)
                en = float(seg.get("end") or 0.0)
                if st >= dur - eps:
                    continue  # ចាប់ផ្តើមក្រោយចុងវីដេអូ → ទម្លាក់
                en = min(en, dur)
                if en - st < 0.12:
                    continue  # ខ្លីពេក
                text = (seg.get("text") or "").strip()
                if not text:
                    continue
                seg = dict(seg)
                seg["start"], seg["end"], seg["text"] = st, en, text
                out.append(seg)
            return out

        raw_whisper = transcript.get("segments") or []
        clamped = _clamp_segments(raw_whisper, video_duration)
        if len(clamped) < len(raw_whisper):
            print(f"[Whisper]: កាត់ឃ្លា {len(raw_whisper)} → {len(clamped)} (តាមរយៈពេល {video_duration:.1f}s)")
        transcript["segments"] = clamped

        job_errors["gemini"] = ""

        casts, genders = (
            _detect_segment_casts(
                video_path,
                transcript["segments"],
                temp_audio_path=os.path.join(job_temp_dir, "pitch.wav"),
            )
            if AUTO_DETECT_GENDER
            else (None, None)
        )

        raw_segments = [
            {"id": i, "text": seg["text"].strip()}
            for i, seg in enumerate(transcript["segments"])
        ]

        print(f"[Gemini AI Analyzer]: កំពុងបកប្រែទាំង {len(raw_segments)} ឃ្លា ជាមួយ Gemini Transcript Router / Gemini API (Batch {BATCH_SIZE_LINES} ឃ្លា/ដង)...")
        _report_translation_progress(
            "translating",
            message="កំពុងបកប្រែ Transcript",
            done_chunks=0,
            total_chunks=(len(raw_segments) + BATCH_SIZE_LINES - 1) // BATCH_SIZE_LINES,
        )

        def _progress(done_chunks, total_chunks):
            def _send_progress():
                try:
                    eel.translate_progress(done_chunks, total_chunks)
                except Exception:
                    pass
            try:
                _MAIN_GEVENT_HUB.loop.run_callback_threadsafe(_send_progress)
            except Exception:
                pass

        khmer_map = {}
        failed_ids = []
        translation_exception = ""
        try:
            khmer_map, failed_ids = gemini_batch_translate(
                raw_segments,
                progress_cb=None if batch_mode else _progress,
            )
        except Exception as e:
            translation_exception = str(e)
            print(f"❌ [Gemini Batch Translate Error]: {e}")

        if raw_segments and not khmer_map:
            if os.path.exists(audio_path):
                os.remove(audio_path)
            reason = job_errors["gemini"] or translation_exception or "Gemini មិនបានបកប្រែឃ្លាណាមួយទេ"
            _report_translation_progress("failed", message=reason)
            return {
                "status": "error",
                "message": f"ការបកប្រែ Gemini បរាជ័យ៖ {reason}",
                "stats": {"gemini": 0, "failed": len(failed_ids) or len(raw_segments)},
                "failed_ids": failed_ids or [s["id"] for s in raw_segments],
            }

        # កាត់បកជាន់៖ បើ source ខុសគ្នាតែ km ដូចគ្នា → សម្គាល់ (log)
        prev_raw, prev_km = None, None
        segments_data = []
        for i, seg in enumerate(transcript["segments"]):
            raw_text = seg["text"].strip()
            entry = khmer_map.get(i)
            khmer_txt = entry["km"] if entry else raw_text
            emotion = entry["emotion"] if entry else "neutral"
            intensity = entry.get("intensity", "normal") if entry else "normal"
            khmer_txt = _normalize_khmer_for_tts(khmer_txt)
            if prev_raw is not None and raw_text != prev_raw and khmer_txt == prev_km and khmer_txt not in ("...", "…"):
                print(f"  ⚠️ [Translate Dedupe warn] id={i} source ខុសគ្នាតែ km ដូច — ពិនិត្យសាច់រឿង")
            prev_raw, prev_km = raw_text, khmer_txt
            segments_data.append({
                "id": i,
                "start": seg["start"],
                "end": seg["end"],
                "text": khmer_txt,
                "cast": casts[i] if casts else "Male",
                "gender": genders[i] if genders else "Male",
                "emotion": emotion,
                "intensity": intensity,
            })
            tag = "gemini" if i in khmer_map else "FAILED"
            print(f" -> ឃ្លា {i+1} [{tag}]: {khmer_txt}")

        if os.path.exists(audio_path):
            os.remove(audio_path)

        stats = {"gemini": len(khmer_map), "failed": len(failed_ids)}
        print(f"[Translate]: សរុប {stats}")

        result = {
            "status": "success",
            "data": segments_data,
            "stats": stats,
            "errors": dict(job_errors),
            "video_duration": video_duration,
            "route": getattr(_transcript_route_context, "last_route", None),
        }
        if failed_ids:
            result["failed_ids"] = failed_ids
        if not batch_mode:
            _report_translation_progress(
                "partial" if failed_ids else "completed",
                message=(
                    f"បកប្រែបាន {stats['gemini']}/{len(raw_segments)} ឃ្លា"
                ),
                done_chunks=(len(raw_segments) + BATCH_SIZE_LINES - 1) // BATCH_SIZE_LINES,
                total_chunks=(len(raw_segments) + BATCH_SIZE_LINES - 1) // BATCH_SIZE_LINES,
                route=getattr(_transcript_route_context, "last_route", None),
            )
        return result
    except Exception as e:
        print(f"[Error]: {traceback.format_exc()}")
        _report_translation_progress("failed", message=str(e))
        return {"status": "error", "message": str(e)}
    finally:
        try:
            shutil.rmtree(job_temp_dir)
        except FileNotFoundError:
            pass
        except OSError as cleanup_error:
            print(f"[TranscriptRouter] មិនអាចសម្អាត temp របស់ job បាន៖ {cleanup_error}")
        for context_name in ("current", "errors"):
            if hasattr(_translation_job_context, context_name):
                delattr(_translation_job_context, context_name)


@eel.expose
@_run_in_backend_thread
def analyze_video_audio(video_path, task_id=None):
    return _analyze_video_audio(video_path, task_id=task_id)


@eel.expose
@_run_in_backend_thread
def translate_episode_batch(video_paths, output_dir, batch_id=None):
    if not _BATCH_TRANSLATION_LOCK.acquire(blocking=False):
        return {
            "status": "error",
            "message": "Batch Translate មួយកំពុងដំណើរការរួចហើយ",
        }
    try:
        paths = [
            os.path.abspath(str(path or ""))
            for path in (video_paths or [])
            if str(path or "").strip()
        ]
        missing_paths = [path for path in paths if not os.path.isfile(path)]
        if missing_paths:
            missing_names = ", ".join(os.path.basename(path) for path in missing_paths[:5])
            return {
                "status": "error",
                "message": f"រកមិនឃើញវីដេអូ៖ {missing_names}",
            }
        output_dir = os.path.abspath(str(output_dir or ""))
        if not paths:
            return {"status": "error", "message": "គ្មានវីដេអូសម្រាប់បកប្រែ"}
        if not os.path.isdir(output_dir):
            return {"status": "error", "message": "Folder រក្សាទុក Subtitle មិនត្រឹមត្រូវ"}

        batch_id = re.sub(
            r"[^a-zA-Z0-9_-]", "_", str(batch_id or uuid.uuid4().hex)
        )[:60]
        total = len(paths)
        results = [None] * total
        for index, path in enumerate(paths, 1):
            _emit_transcript_event({
                "task_id": f"{batch_id}-{index}",
                "batch_id": batch_id,
                "episode": os.path.basename(path),
                "episode_index": index,
                "episode_total": total,
                "router_account_count": len(_load_transcript_router_keys()),
                "gemini_account_count": key_pool.size(),
                "state": "queued",
                "message": "កំពុងរង់ចាំ",
            })

        def _process_episode(index, path):
            task_id = f"{batch_id}-{index + 1}"
            episode = os.path.basename(path)
            job = {
                "task_id": task_id,
                "batch_id": batch_id,
                "episode": episode,
                "episode_index": index + 1,
                "episode_total": total,
            }
            analyzed = _analyze_video_audio(
                path,
                task_id=task_id,
                episode_index=index + 1,
                total_episodes=total,
                batch_mode=True,
            )
            if analyzed.get("status") == "success" and not analyzed.get("data"):
                analyzed = {
                    "status": "error",
                    "message": "Whisper មិនរកឃើញឃ្លាសន្ទនាក្នុងវីដេអូនេះទេ",
                }
            if analyzed.get("status") != "success":
                event = dict(job)
                event.update({
                    "state": "failed",
                    "message": analyzed.get("message", "ការបកប្រែបរាជ័យ"),
                })
                _emit_transcript_event(event)
                return {
                    "episode": episode,
                    "status": "error",
                    "message": analyzed.get("message", "ការបកប្រែបរាជ័យ"),
                }

            event = dict(job)
            event.update({
                "state": "saving",
                "message": "កំពុងរក្សាទុក SRT",
                "route": analyzed.get("route"),
            })
            _emit_transcript_event(event)
            stem = os.path.splitext(episode)[0]
            with _BATCH_OUTPUT_LOCK:
                output_path = os.path.join(output_dir, f"{stem}.km.srt")
                suffix = 2
                while os.path.exists(output_path):
                    output_path = os.path.join(
                        output_dir, f"{stem}.km ({suffix}).srt"
                    )
                    suffix += 1
                cues = [
                    {
                        "start": segment.get("start", 0),
                        "end": segment.get("end", 0),
                        "text": segment.get("text", ""),
                    }
                    for segment in analyzed.get("data", [])
                ]
                _write_srt(output_path, cues)

            partial = bool(analyzed.get("stats", {}).get("failed"))
            event = dict(job)
            event.update({
                "state": "partial" if partial else "completed",
                "message": (
                    f"បានរក្សាទុក {len(cues)} ឃ្លា"
                    + (
                        f" · បរាជ័យ {analyzed['stats']['failed']} ឃ្លា"
                        if partial
                        else ""
                    )
                ),
                "output_path": output_path,
                "route": analyzed.get("route"),
            })
            _emit_transcript_event(event)
            return {
                "episode": episode,
                "status": "partial" if partial else "success",
                "path": output_path,
                "stats": analyzed.get("stats", {}),
            }

        with ThreadPoolExecutor(
            max_workers=min(BATCH_TRANSLATION_WORKERS, total)
        ) as executor:
            future_indexes = {
                executor.submit(_process_episode, index, path): index
                for index, path in enumerate(paths)
            }
            for future in as_completed(future_indexes):
                index = future_indexes[future]
                try:
                    results[index] = future.result()
                except Exception as exc:
                    path = paths[index]
                    result = {
                        "episode": os.path.basename(path),
                        "status": "error",
                        "message": str(exc),
                    }
                    results[index] = result
                    _emit_transcript_event({
                        "task_id": f"{batch_id}-{index + 1}",
                        "batch_id": batch_id,
                        "episode": result["episode"],
                        "episode_index": index + 1,
                        "episode_total": total,
                        "state": "failed",
                        "message": result["message"],
                    })

        successes = sum(1 for result in results if result["status"] in ("success", "partial"))
        failures = total - successes
        _emit_transcript_event({
            "task_id": batch_id,
            "batch_id": batch_id,
            "episode": "Batch Translate",
            "episode_index": total,
            "episode_total": total,
            "state": "partial" if failures else "completed",
            "message": f"បញ្ចប់ {successes}/{total} ភាគ · បរាជ័យ {failures}",
        })
        return {
            "status": "success" if successes else "error",
            "results": results,
            "output_dir": output_dir,
            "completed": successes,
            "failed": failures,
        }
    finally:
        _BATCH_TRANSLATION_LOCK.release()


# ==========================================
# មុខងារបំបែកសំឡេង៖ ដកសំឡេងតួអង្គនិយាយចេញ ទុកតែ Background Music
# ==========================================
DEMUCS_MODEL = "htdemucs_ft"

def _run_demucs(wav_path, output_dir, device):
    """ហៅ Demucs (two-stems=vocals) ត្រឡប់ CompletedProcess
    Windows: ត្រូវការ UTF-8 env កុំឱ្យ Demucs print ឈ្មោះចិន/ខ្មែរ → UnicodeEncodeError cp1252
    """
    cmd = [
        sys.executable, "-m", "demucs",
        "-n", DEMUCS_MODEL,
        "--two-stems=vocals",
        "--segment", "7",
        "-d", device,
        "-o", output_dir,
        wav_path,
    ]
    # បង្ហាញ path សុវត្ថិភាព (ASCII) ក្នុង log
    print("[Demucs]: " + " ".join(cmd).encode("ascii", "replace").decode("ascii"))
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    # បិទ force color / កាត់ print បញ្ហា encoding
    env["NO_COLOR"] = "1"
    env["TERM"] = "dumb"
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )

def _get_ffmpeg():
    try:
        import imageio_ffmpeg # type: ignore
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return "ffmpeg"

def _mux_video_with_bgm(video_path, bgm_wav, out_path):
    """យកវីដេអូដើម + សំឡេង BGM — ប្រវែង = វីដេអូដើម (-shortest / -t)"""
    ffmpeg = _get_ffmpeg()
    # រករយៈពេលវីដេអូដើម — កុំឱ្យ BGM វែងពន្យារវីដេអូ
    dur = None
    try:
        r = subprocess.run(
            [ffmpeg, "-i", video_path],
            capture_output=True, text=True, encoding="utf-8", errors="ignore",
        )
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+\.\d+)", r.stderr or "")
        if m:
            dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    except Exception:
        pass
    base = [ffmpeg, "-y", "-i", video_path, "-i", bgm_wav, "-map", "0:v:0", "-map", "1:a:0"]
    # -t តាមវីដេអូដើម បើដឹង — ការពារលោតទៅប្រវែង BGM វែង
    tail = ["-c:a", "aac", "-b:a", "192k", "-shortest"]
    if dur and dur > 0.2:
        tail = ["-t", f"{dur:.3f}", "-c:a", "aac", "-b:a", "192k"]
        print(f"[Separator]: mux duration lock = {dur:.2f}s")
    attempts = [
        base + ["-c:v", "copy"] + tail + [out_path],
        base + ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20"] + tail + [out_path],
    ]
    last_err = ""
    for cmd in attempts:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="ignore")
        if r.returncode == 0 and os.path.isfile(out_path):
            return True, ""
        last_err = r.stderr or ""
    return False, last_err[-500:]

def _measure_mean_volume(media_path):
    """វាស់កម្រិតសំឡេងជាមធ្យម (dB) នៃឯកសារ។ ត្រឡប់ None បើគ្មានសំឡេង/វាស់មិនបាន"""
    try:
        r = subprocess.run(
            [_get_ffmpeg(), "-i", media_path, "-vn", "-af", "volumedetect", "-f", "null", "-"],
            capture_output=True, text=True, encoding="utf-8", errors="ignore"
        )
        m = re.search(r"mean_volume:\s*(-?[\d\.]+|-inf)\s*dB", r.stderr or "")
        if not m:
            return None
        return float("-inf") if m.group(1) == "-inf" else float(m.group(1))
    except Exception:
        return None

import eel  # type: ignore
@eel.expose
@_run_in_backend_thread
def py_separate_audio(filename):
    try:
        # ១. ស្វែងរកឯកសារវីដេអូ — អាទិភាព path ពេញពី Frontend
        raw = urllib.parse.unquote(filename or "").strip()
        base = os.path.basename(raw)
        candidates = []
        if raw:
            candidates.append(raw)
            if not os.path.isabs(raw):
                candidates.append(os.path.join("web", "temp_media", base))
                candidates.append(os.path.join("web", raw.replace("\\", "/").lstrip("/")))
            candidates.append(os.path.join("web", "temp_media", base))
            candidates.append(os.path.join("web", base))
        # unique keep order
        seen = set()
        uniq = []
        for p in candidates:
            ap = os.path.abspath(p)
            if ap not in seen:
                seen.add(ap)
                uniq.append(p)
        input_path = next((p for p in uniq if os.path.isfile(p)), None)
        if not input_path:
            return {
                "status": "error",
                "message": "រកមិនឃើញឯកសារវីដេអូ។ សូមប្រើប៊ូតុង 'Load Video' ជំនួសការ Upload។"
            }
        input_path = os.path.abspath(input_path)
        st = os.stat(input_path)
        # job = stem + size + mtime → វីដេអូខ្លី/វែង ឈ្មោះដូចគ្នាមិនចែក cache
        import hashlib
        stem = os.path.splitext(base)[0]
        safe = re.sub(r"[^a-zA-Z0-9\-]", "_", stem)
        safe = re.sub(r"_+", "_", safe).strip("_")
        if not safe or len(safe) < 2:
            safe = "vid"
        fp = hashlib.md5(f"{st.st_size}:{int(st.st_mtime)}:{base}".encode("utf-8", errors="ignore")).hexdigest()[:8]
        job = f"{safe[:40]}_{fp}"

        output_dir = os.path.join("web", "separated_output")
        os.makedirs(output_dir, exist_ok=True)
        os.makedirs(os.path.join("web", "temp"), exist_ok=True)

        bgm_disk = os.path.join(output_dir, DEMUCS_MODEL, job, "no_vocals.wav")
        vocals_disk = os.path.join(output_dir, DEMUCS_MODEL, job, "vocals.wav")
        meta_path = os.path.join(output_dir, DEMUCS_MODEL, job, "source_meta.json")

        def _cache_ok():
            if not os.path.isfile(bgm_disk):
                return False
            try:
                if os.path.isfile(meta_path):
                    with open(meta_path, "r", encoding="utf-8") as f:
                        meta = json.load(f)
                    if int(meta.get("size", -1)) != int(st.st_size):
                        return False
                    if int(meta.get("mtime", -1)) != int(st.st_mtime):
                        return False
                # BGM មិនចាស់ជាង source
                if os.path.getmtime(bgm_disk) + 1 < st.st_mtime:
                    return False
            except Exception:
                return False
            return True

        # ២. បើ cache ត្រូវ source បច្ចុប្បន្ន → ប្រើឡើងវិញ
        if not _cache_ok():
            # ទាញសំឡេងចេញជា WAV ឈ្មោះ ASCII សុវត្ថិភាព (កុំប្រើឈ្មោះចិនក្នុង path Demucs)
            src_wav = os.path.join("web", "temp", f"{job}.wav")
            print("[Separator]: កំពុងទាញសំឡេងចេញពីវីដេអូ ...")
            clip = VideoFileClip(input_path)
            if clip.audio is None:
                clip.close()
                return {"status": "error", "message": "វីដេអូនេះគ្មានសំឡេងទេ។"}
            clip.audio.write_audiofile(src_wav, fps=44100, logger=None)
            clip.close()

            # ៣. Demucs — path ត្រូវ ASCII; env UTF-8 ការពារ print encoding
            device = "cuda" if torch.cuda.is_available() else "cpu"
            print(f"[Separator]: Demucs កំពុងបំបែកសំឡេងលើ {device} (job={job})...")
            if device == "cuda":
                with _GPU_INFERENCE_LOCK:
                    result = _run_demucs(src_wav, output_dir, device)
            else:
                result = _run_demucs(src_wav, output_dir, device)

            if result.returncode != 0 and device == "cuda":
                print("⚠️ [Separator]: GPU បរាជ័យ -> សាកល្បងលើ CPU...")
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
                gc.collect()
                result = _run_demucs(src_wav, output_dir, "cpu")

            if os.path.exists(src_wav):
                os.remove(src_wav)

            if result.returncode != 0:
                err = (result.stderr or result.stdout or "").strip()
                print(f"[Demucs Error]: {err}")
                return {"status": "error", "message": f"Demucs Error: {err[-500:]}"}

        if not os.path.isfile(bgm_disk):
            return {"status": "error", "message": "Demucs ដំណើរការរួច តែរកមិនឃើញ no_vocals.wav"}

        # ៤. បង្កើតវីដេអូថ្មី៖ រូបភាពដើម + BGM (ដកសំឡេងតួអង្គចេញ)
        media_dir = os.path.join("web", "temp_media")
        os.makedirs(media_dir, exist_ok=True)
        # រក្សា meta source → កុំ reuse cache ខុស file
        try:
            os.makedirs(os.path.dirname(meta_path), exist_ok=True)
            with open(meta_path, "w", encoding="utf-8") as f:
                json.dump({"size": int(st.st_size), "mtime": int(st.st_mtime), "path": input_path}, f)
        except Exception as e:
            print(f"[Separator] meta write: {e}")

        novocals_video = os.path.join(media_dir, f"{job}_novocals.mp4")
        # បង្កើតឡើងវិញ បើគ្មាន / BGM ថ្មី / source ថ្មីជាង novocals
        need_build = (
            (not os.path.isfile(novocals_video))
            or (os.path.getmtime(novocals_video) < os.path.getmtime(bgm_disk))
            or (os.path.getmtime(novocals_video) < st.st_mtime)
        )
        if need_build:
            print("[Separator]: កំពុងបញ្ចូល BGM ទៅក្នុងវីដេអូ (ដកសំឡេងតួអង្គចេញ)...")
            ok, err = _mux_video_with_bgm(input_path, bgm_disk, novocals_video)
            if not ok:
                print(f"[FFmpeg Error]: {err}")
                return {"status": "error", "message": f"FFmpeg Error: {err}"}

        # ៥. ត្រឡប់ path ទៅ JS (ធៀបនឹង Folder 'web' ហើយ encode ឈ្មោះ)
        def to_url(p):
            rel = os.path.relpath(p, "web").replace("\\", "/")
            return urllib.parse.quote(rel)

        level = _measure_mean_volume(novocals_video)
        print(f"[Separator]: កម្រិតសំឡេង BGM ក្នុងវីដេអូថ្មី = {level} dB")
        level_out = None if (level is None or level == float("-inf")) else round(level, 1)

        return {
            "status": "success",
            "message": "ដកសំឡេងតួអង្គចេញ ទុកតែ BGM ក្នុងវីដេអូបានដោយជោគជ័យ!",
            "bgm_level_db": level_out,
            "has_audio": level is not None and level != float("-inf"),
            "video_file": to_url(novocals_video),
            "video_name": os.path.basename(novocals_video),
            "bgm_file": to_url(bgm_disk),
            "vocals_file": to_url(vocals_disk) if os.path.isfile(vocals_disk) else None,
            "source_path": input_path,
            "source_size": int(st.st_size),
            "job": job,
        }
    except Exception as e:
        print(f"[Error]: {traceback.format_exc()}")
        return {"status": "error", "message": str(e)}

# ==========================================
# Voice FX — បង្កើតសំឡេងច្រើនបែបពី Edge-TTS ២ សំឡេង
# shift = ប្តូរ Pitch (Formant-preserving តាមរយៈ rubberband បើមាន)
# tone  = បន្ថែមពណ៌សំឡេង (EQ តែប៉ុណ្ណោះ — គ្មាន Echo ដើម្បីជៀសវាង "ត្បិតៗ")
# ==========================================

# ចាប់ពិនិត្យម្ដងតែប៉ុណ្ណោះថា ffmpeg នេះមាន librubberband ដែរឬទេ
# (rubberband = Phase-Vocoder ដែលរក្សា Formant បានល្អជាង asetrate/atempo ច្រើន
#  ជាពិសេសពេល shift ធំ ៗ — គ្មានវា នឹងស្តាប់ទៅដូចកណ្តុរ ឬត្បិតៗ)
_RUBBERBAND_CACHE = {"checked": False, "ok": False}

def _has_rubberband():
    if not _RUBBERBAND_CACHE["checked"]:
        try:
            r = subprocess.run([_get_ffmpeg(), "-hide_banner", "-filters"],
                               capture_output=True, text=True, encoding="utf-8", errors="ignore")
            ok = "rubberband" in (r.stdout or "")
            _RUBBERBAND_CACHE["ok"] = ok
            print(f"[Voice FX]: rubberband filter {'✅ មាន' if ok else '❌ គ្មាន'} — "
                  f"{'ប្តូរកម្ពស់សំឡេងនឹងស្អាតជាង' if ok else 'ប្រើវិធីចាស់ (អាចត្បិតៗ បើ shift ធំពេក)'}")
        except Exception:
            _RUBBERBAND_CACHE["ok"] = False
        _RUBBERBAND_CACHE["checked"] = True
    return _RUBBERBAND_CACHE["ok"]

# ដែនកំណត់ shift ដោយសុវត្ថិភាព — លើសពីនេះ សំឡេងចាប់ផ្ដើមខូចគុណភាព
# Voice FX approximation; VoxCPM voice references are available through the clone controls.
SHIFT_SAFE_MIN, SHIFT_SAFE_MAX = 0.82, 1.28

def _pitch_tempo_filter(shift, speed):
    """
    ត្រឡប់ filter មួយសម្រាប់ទាំងប្តូរកម្ពស់សំឡេង (shift) និងល្បឿន (speed) ក្នុង Pass តែមួយ
    ជៀសវាងការហៅ ffmpeg ២ដងគ្នា (ដែលជាមូលហេតុចម្បងធ្វើឱ្យសំឡេងខូច/ត្បិតៗ)
    """
    shift = max(SHIFT_SAFE_MIN, min(SHIFT_SAFE_MAX, float(shift or 1.0)))
    speed = max(0.5, min(2.0, float(speed or 1.0)))
    no_pitch = abs(shift - 1.0) < 0.01
    no_speed = abs(speed - 1.0) < 0.03

    if no_pitch and no_speed:
        return None

    if _has_rubberband():
        # rubberband ធ្វើបានទាំង ២ ក្នុង Pass តែមួយ ដោយរក្សា Formant បានល្អ
        return f"rubberband=pitch={shift:.4f}:tempo={speed:.4f}"

    # វិធីបម្រុង (គ្មាន rubberband)៖ asetrate ប្តូរកម្ពស់ + atempo តែម្ដងសម្រាប់ទាំងសង្សឹម
    # និងកែល្បឿន (មិនញែកជា ២ Pass ដូចមុនទេ — នោះជាមូលហេតុសំខាន់ធ្វើឱ្យសំឡេងខូច)
    if no_pitch:
        return f"atempo={speed:.4f}"
    sr = 44100
    combined_tempo = (1.0 / shift) * speed
    combined_tempo = max(0.5, min(2.0, combined_tempo))
    return f"asetrate={int(sr * shift)},aresample={sr},atempo={combined_tempo:.4f}"


# Tone EQ តែប៉ុណ្ណោះ (គ្មាន Echo/Reverb ធ្ងន់ៗ ដែលជាមូលហេតុចម្បងធ្វើឱ្យសំឡេងស្តាប់ទៅ
# "ត្បិតៗ" ពេលកូនកាត់លាយជាមួយ Pitch/Tempo ដែលបានប្តូររួច)
_VOICE_TONES = {
    "soft":   "equalizer=f=250:t=q:w=1:g=1.5,equalizer=f=3600:t=q:w=2:g=-2,"
              "acompressor=threshold=-18dB:ratio=2.5:attack=15:release=260",
    "noble":  "equalizer=f=140:t=q:w=1:g=3,equalizer=f=2800:t=q:w=2:g=-1.5,"
              "acompressor=threshold=-20dB:ratio=3:attack=10:release=300",
    "warm":   "equalizer=f=200:t=q:w=1:g=2,lowpass=f=7800",
    "old":    "equalizer=f=1800:t=q:w=2:g=1.5,lowpass=f=6400",
    "bright": "highpass=f=150,equalizer=f=4200:t=q:w=2:g=2",
    "drama":  "equalizer=f=180:t=q:w=1.2:g=2,"
              "equalizer=f=320:t=q:w=1.0:g=2.5,"
              "equalizer=f=1400:t=q:w=1.5:g=-1,"
              "equalizer=f=3600:t=q:w=1.8:g=-3,"
              "lowpass=f=7400,"
              "acompressor=threshold=-20dB:ratio=3:attack=12:release=280",
     "angry":     "equalizer=f=200:t=q:w=1.2:g=3,equalizer=f=2500:t=q:w=1.5:g=2,"
                 "acompressor=threshold=-16dB:ratio=4:attack=5:release=150",
    "sad":       "equalizer=f=180:t=q:w=1:g=1,lowpass=f=6800,"
                 "acompressor=threshold=-20dB:ratio=2:attack=20:release=350",
    "fearful":   "equalizer=f=1200:t=q:w=1.5:g=1.5,highpass=f=200,"
                 "acompressor=threshold=-18dB:ratio=2.5:attack=8:release=200",
    "romantic":  "equalizer=f=200:t=q:w=1:g=2,equalizer=f=3200:t=q:w=1.5:g=-1.5,lowpass=f=7600",
    "whisper":   "highpass=f=300,equalizer=f=4500:t=q:w=1.5:g=2,volume=0.7",
}

# Mapping Emotion Category (ពី Gemini) -> Tone Preset ដែលមានស្រាប់
_EMOTION_TO_TONE = {
    "happy": "bright", "sad": "sad", "angry": "angry", "fearful": "fearful",
    "romantic": "romantic", "whisper": "whisper", "shouting": "drama",
    "surprised": "bright", "disgusted": "old", "neutral": "",
}

# Pitch (Hz relative for Edge) + Speed multiplier + Pause style តាម Emotion
_EMOTION_PITCH_OFFSET = {
    "happy": 14, "sad": -12, "angry": 6, "fearful": 10, "surprised": 16,
    "romantic": -5, "whisper": -8, "shouting": 8, "disgusted": -6, "neutral": 0,
}
_EMOTION_SPEED = {
    "happy": 1.10, "sad": 0.82, "angry": 1.12, "fearful": 1.14, "surprised": 1.15,
    "romantic": 0.88, "whisper": 0.85, "shouting": 1.15, "disgusted": 0.92, "neutral": 1.0,
}
_INTENSITY_SPEED = {"soft": 0.94, "normal": 1.0, "strong": 1.06}
_INTENSITY_PITCH = {"soft": -3, "normal": 0, "strong": 4}

# AI Prosody — គ្រប់គ្រង Pitch / Tempo តាម Emotion + Intensity
_AI_PROSODY = {
    # emotion: (pitch_semitones, tempo_ratio)
    "neutral":   ( 0.0, 1.00),
    "happy":     ( 1.5, 1.06),
    "sad":       (-1.5, 0.92),
    "angry":     ( 0.8, 1.10),
    "fearful":   ( 1.2, 1.08),
    "surprised": ( 2.0, 1.12),
    "romantic":  (-0.5, 0.94),
    "whisper":   (-1.0, 0.90),
    "shouting":  ( 1.5, 1.15),
    "disgusted": (-0.8, 0.96),
}

_INTENSITY_SCALE = {
    "soft":   0.6,
    "normal": 1.0,
    "strong": 1.4,
}

def _ai_prosody(emotion, intensity="normal"):
    """ត្រឡប់ (pitch_semitones, tempo) សម្រាប់ FFmpeg asetrate/atempo"""
    emo = (emotion or "neutral").strip().lower()
    inten = (intensity or "normal").strip().lower()
    pitch, tempo = _AI_PROSODY.get(emo, (0.0, 1.00))
    scale = _INTENSITY_SCALE.get(inten, 1.0)
    pitch = max(-4.0, min(4.0, pitch * scale))
    tempo = max(0.85, min(1.20, 1.0 + (tempo - 1.0) * scale))
    return pitch, tempo


def _apply_ai_prosody_filter(pitch_st, tempo):
    """
    FFmpeg filter: pitch (asetrate+aresample) + tempo (atempo)
    pitch_st = semitones, tempo = speed ratio
    """
    parts = []
    if abs(pitch_st) > 0.05:
        # 12-TET: rate factor = 2^(st/12)
        factor = 2.0 ** (pitch_st / 12.0)
        parts.append(f"asetrate=44100*{factor:.6f},aresample=44100")
    if abs(tempo - 1.0) > 0.02:
        # atempo range 0.5–2.0
        t = max(0.5, min(2.0, tempo))
        parts.append(f"atempo={t:.4f}")
    return ",".join(parts) if parts else None

def _prosody_for(emotion, intensity="normal"):
    """ត្រឡប់ dict pitch_hz, speed, style_extra សម្រាប់ Controller"""
    emo = (emotion or "neutral").lower()
    inten = (intensity or "normal").lower()
    pitch = _EMOTION_PITCH_OFFSET.get(emo, 0) + _INTENSITY_PITCH.get(inten, 0)
    speed = _EMOTION_SPEED.get(emo, 1.0) * _INTENSITY_SPEED.get(inten, 1.0)
    speed = max(0.82, min(1.18, speed))
    return {"pitch": pitch, "speed": speed, "emotion": emo, "intensity": inten}

# ==========================================
# VoxCPM2 Native Style Control
# VoxCPM2 ប្រើ (instruction) មុនអត្ថបទ — មិនមាន parameter style_control ផ្លូវការទេ
# Reference audio = តើអ្នកណានិយាយ (timbre)
# (style tag) = តើនិយាយយ៉ាងណា (emotion / pace / style)
# ==========================================
# ==========================================
# កែលម្អការគ្រប់គ្រងសំឡេងខ្មែរ + Naturalness
# ==========================================
def _normalize_khmer_for_tts(text):
    """សម្អាតអត្ថបទខ្មែរឱ្យ TTS និយាយច្បាស់ / ធម្មជាតិជាង"""
    if not text:
        return ""
    t = str(text).strip()
    # ឯកសណ្ឋានសញ្ញា
    t = t.replace("…", "...").replace("។ល។", "...")
    t = t.replace("៕", "។").replace("៖", " ")
    # ដកឃ្លាស្ទួន
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"\.{4,}", "...", t)
    # ដកសញ្ញាមិនចាំបាច់នៅដើម/ចុង
    t = t.strip(" \t\"'“”‘’")
    # បន្ថែមចន្លោះស្រាលបន្ទាប់ពី ។ ? ! ដើម្បីឱ្យមានចង្វាក់ដកដង្ហើម
    t = re.sub(r"([។?!])([^\s])", r"\1 \2", t)
    t = re.sub(r"\b([\u1780-\u17FF]{2,})\s+\1\b", r"\1", t)  # កាត់ជាន់ពាក្យ
    return t.strip()


def _intensity_style_prefix(intensity):
    """AI intensity → បន្ថែមទៅ VoxCPM style"""
    intensity = (intensity or "normal").lower()
    if intensity == "soft":
        return "情绪表达轻柔克制，语速稍慢，保持自然清晰，"
    if intensity == "strong":
        return "情绪表达鲜明有层次，重点语气更清楚，但保持真实自然，不要过度夸张，"
    return ""


def _naturalize_audio_filter(is_neural=False, emotion="neutral"):
    """
    Post-process — ច្បាស់ មិនរ៉ែ
    Clone: កាត់ mud + presence consonants (2–5k) + air (6–8k)
    """
    parts = [
        "highpass=f=90",
        "afade=t=in:st=0:d=0.015",
    ]
    if is_neural:
        # Neural/VoxCPM output: avoid stacked EQ boosts that can exaggerate
        # metallic/raspy artifacts. Keep only gentle cleanup and peak protection.
        parts.append("volume=0.5dB")
    else:
        parts.append("equalizer=f=3000:t=q:w=1.0:g=1.5")
        parts.append("equalizer=f=5000:t=q:w=0.9:g=0.8")
    parts.append("alimiter=limit=0.98")
    return ",".join(parts)


# Style Control សម្រាប់ VoxCPM2 — instruction ស្អាត សម្រាប់ Dubbing ខ្មែរ
# កុំប្រើ [laughing]/[sigh] លើខ្មែរ — ធ្វើឱ្យសំឡេងមិនធម្មជាតិ / កខ្វក់
# ប្រើសារអារម្មណ៍មធ្យម (មិនហួសហេតុ) ដើម្បីរក្សាភាពច្បាស់ + ស្រដៀងសំឡេងដើម
_EMOTION_TO_VOXCPM_STYLE = {
    # Natural, story-context delivery; intensity adds emphasis without forcing caricature.
    "neutral":   "用自然平稳的语气说话，咬字清晰，语速中等",
    "happy":     "用愉快温暖的语气说话，带自然笑意，语调轻快上扬，不要过度兴奋",
    "sad":       "用低落柔和的语气说话，语速稍慢，句尾自然下沉，像在努力克制悲伤",
    "angry":     "用生气而坚定的语气说话，重点清楚有力，带克制的怒意，不要无故大喊",
    "fearful":   "用紧张不安的语气说话，声音略微发颤，节奏稍急但仍保持清楚",
    "surprised": "用惊讶的语气说话，开头稍有停顿，语调自然上扬，不要过度戏剧化",
    "romantic":  "用温柔亲密的语气说话，轻柔自然，语速稍慢，情感细腻",
    "whisper":   "用轻声耳语的方式说话，气息柔和，仍让每个词清楚可懂",
    "shouting":  "用响亮有力的呼喊语气说话，情绪明确，咬字清楚，不要刺耳或破音",
    "disgusted": "用冷淡嫌弃的语气说话，略带不耐烦和不屑，但不要过度表演",
}

_VOXCPM_DESIGN_EMOTION_STYLE = {
    "neutral": "natural, calm delivery with clear pronunciation",
    "happy": "warm, cheerful delivery with a light, upbeat tone",
    "sad": "soft, subdued delivery at a slightly slower pace",
    "angry": "firm, controlled anger without shouting",
    "fearful": "nervous, slightly hesitant delivery",
    "surprised": "surprised delivery with naturally rising intonation",
    "romantic": "gentle, affectionate delivery",
    "whisper": "soft whisper while keeping every word clear",
    "shouting": "strong, raised voice without harshness",
    "disgusted": "cool, displeased delivery without overacting",
}

def _auto_intensity(emotion, intensity="normal"):
    """បើ user/AI មិនកំណត់ strong — emotion ខ្លាំងប្រើ strong ស្វ័យ ឱ្យលឺខុសគ្នា"""
    inten = (intensity or "normal").strip().lower()
    if inten in ("soft", "strong"):
        return inten
    emo = (emotion or "neutral").strip().lower()
    if emo in ("angry", "shouting", "fearful", "surprised"):
        return "strong"
    if emo in ("sad", "romantic", "whisper"):
        return "soft"
    if emo in ("happy", "disgusted"):
        return "strong"
    return "normal"


_VOXCPM_VOICE_STYLE = {
    "natural": "用自然真实的口语表达，语气放松，发音清晰，不要夸张",
    "conversational": "像日常聊天一样自然亲切，语气灵活，发音清楚",
    "narration": "用清晰稳定的旁白语气说话，节奏平稳，句尾自然收住",
    "cinematic": "用有感染力的电影配音语气说话，情绪细腻，停顿自然，不要过度表演",
    "news": "用专业新闻播报的语气说话，清晰、稳重、节奏均匀",
    "gentle": "用柔和温暖的语气说话，声音放松，语速稍慢，发音清楚",
    "energetic": "用有活力的语气说话，节奏轻快，语调灵动，发音清楚",
    "serious": "用认真严肃的语气说话，语调稳重，重点清楚，不要夸张",
}

def _voice_style_instruction(style):
    """Return a safe, bounded VoxCPM instruction for a preset or custom Voice Style."""
    raw = str(style or "natural").strip()
    if not raw:
        raw = "natural"
    preset = _VOXCPM_VOICE_STYLE.get(raw.lower())
    if preset:
        return preset
    # Keep custom instructions short; remove delimiters/newlines to avoid breaking prompt structure.
    raw = re.sub(r"[()\r\n]+", " ", raw)
    raw = re.sub(r"\s+", " ", raw).strip()[:180]
    return raw

def _build_voxcpm_styled_text(text, emotion, intensity="normal", voice_style=None,
                              voice_design=None):
    """Keep Voice Design identity separate from the utterance and generic style prompts."""
    emo = (emotion or "neutral").strip().lower()
    inten = _auto_intensity(emo, intensity)
    style = _EMOTION_TO_VOXCPM_STYLE.get(emo, _EMOTION_TO_VOXCPM_STYLE.get("neutral", ""))
    clean = _normalize_khmer_for_tts(text)
    if not clean or clean in ("...", "…"):
        return clean
    if voice_design:
        design_instruction = _voice_style_instruction(voice_design)
        emotion_instruction = _VOXCPM_DESIGN_EMOTION_STYLE.get(
            emo, _VOXCPM_DESIGN_EMOTION_STYLE["neutral"]
        )
        intensity_instruction = {
            "soft": "keep the expression soft and restrained",
            "strong": "make the expression more pronounced but still natural",
        }.get(inten)
        instructions = [
            "Voice identity instructions only; do not speak, repeat, or translate them. "
            "Speak only the text after this instruction block.",
            f"Voice identity: {design_instruction}",
            emotion_instruction,
        ]
        if intensity_instruction:
            instructions.append(intensity_instruction)
        return f"({', '.join(instructions)}) {clean}"

    prefix = _intensity_style_prefix(inten)
    style_instruction = _voice_style_instruction(voice_style)
    # Avoid repeating the generic natural prompt when the chosen style is natural.
    if (voice_style or "natural").strip().lower() == "natural":
        style_instruction = ""
    full_style = (prefix + style + ("，" + style_instruction if style_instruction else "")).strip("，, ")
    if not full_style:
        return clean
    return f"({full_style}){clean}"

# ==========================================
# VoxCPM long-text chunking and per-emotion reference voices.
#
#   _split_long_text     : កាត់អត្ថបទវែងជាផ្នែកតូចៗ ដើម្បីសន្សំ VRAM
#   _vox_synthesize_text : ផលិត VoxCPM ជាផ្នែកៗ រួចភ្ជាប់ជាឯកសារតែមួយ
#   _pick_vox_ref        : ជ្រើសសំឡេងគំរូតាម Emotion បើមាន
#
# Mode ដែលគាំទ្រ៖
#   voxcpm = VoxCPM ទាំងអស់
#   edge   = Edge-TTS ប៉ុណ្ណោះ
#
# សំឡេងគំរូតាម Emotion៖ voice_spec អាចមាន  ref_angry=PATH|ref_sad=PATH|ref_romantic=PATH
#   ឧ. "VOXCPM_TTS|voxcpm_ref=A.wav|ref_angry=B.wav|ref_sad=C.wav"
# ==========================================
DUB_MODES = {"voxcpm", "edge"}

def _split_long_text(text, max_chars=110, max_words=20):
    """
    កាត់អត្ថបទវែងជាប្រយោគខ្លីៗ — សម្រាប់ VoxCPM លើ 4GB
    អតិបរមា ~110 តួអក្សរ ឬ ~20 ពាក្យ ក្នុងមួយដុំ
    ("..." ត្រូវបានការពារ មិនកាត់ជា ". . ." ទេ)
    """
    text = (text or "").strip()
    if not text:
        return []
    protected = text.replace("...", "…")
    parts = re.split(r'(?<=[។៕…\.!\?；;])\s*', protected)
    chunks = []
    current = ""
    for p in parts:
        p = p.strip()
        if not p:
            continue
        candidate = (current + " " + p).strip() if current else p
        words = candidate.split()
        if len(candidate) <= max_chars and len(words) <= max_words:
            current = candidate
        else:
            if current:
                chunks.append(current)
            if len(p) > max_chars or len(p.split()) > max_words:
                words = p.split()
                buf = []
                for w in words:
                    buf.append(w)
                    if len(" ".join(buf)) > max_chars or len(buf) >= max_words:
                        chunks.append(" ".join(buf))
                        buf = []
                if buf:
                    chunks.append(" ".join(buf))
                current = ""
            else:
                current = p
    if current:
        chunks.append(current)
    chunks = [c.replace("…", "...").strip() for c in chunks if c.strip()]
    return chunks or [text]


def _pick_vox_ref(opts, emotion):
    """ជ្រើសសំឡេងគំរូតាម Emotion (ref_<emotion>) បើមាន បើមិនដូច្នោះប្រើសំឡេងគំរូមូលដ្ឋាន"""
    refs = opts.get("voxcpm_refs") or {}
    emo = (emotion or "neutral").strip().lower()
    cand = refs.get(emo)
    if cand and os.path.isfile(cand):
        return cand
    base = opts.get("voxcpm_ref") or ""
    if base:
        return base
    for p in refs.values():
        if p and os.path.isfile(p):
            return p
    return ""


def _pick_vox_design(opts):
    """ត្រឡប់សេចក្ដីពិពណ៌នាសំឡេងសម្រាប់ Voice Design បើបានកំណត់"""
    return str((opts or {}).get("voxcpm_design") or "").strip()


def _concat_audio_files(paths, out_path):
    """ភ្ជាប់ឯកសារសំឡេងច្រើនជាមួយគ្នា (WAV 44.1kHz mono) ត្រឡប់ True បើជោគជ័យ"""
    paths = [p for p in (paths or []) if p and os.path.isfile(p)]
    if not paths:
        return False
    try:
        if os.path.isfile(out_path):
            os.remove(out_path)
    except OSError:
        pass
    if len(paths) == 1:
        shutil.copy2(paths[0], out_path)
        return os.path.isfile(out_path)
    list_file = out_path + ".txt"
    try:
        with open(list_file, "w", encoding="utf-8") as f:
            for p in paths:
                safe = os.path.abspath(p).replace("\\", "/").replace("'", "'\\''")
                f.write(f"file '{safe}'\n")
        r = subprocess.run(
            [_get_ffmpeg(), "-y", "-f", "concat", "-safe", "0", "-i", list_file,
             "-ar", "44100", "-ac", "1", out_path],
            capture_output=True, text=True, encoding="utf-8", errors="ignore"
        )
        return r.returncode == 0 and os.path.isfile(out_path) and os.path.getsize(out_path) > 2000
    finally:
        try:
            os.remove(list_file)
        except OSError:
            pass

# ==========================================
# VoxCPM Cloud Client (remote GPU)
# ==========================================
# Env:
#   VOXCPM_REMOTE_URL=https://xxxx.ngrok.io   (ឬ RunPod URL)
#   VOXCPM_API_KEY=your-secret
#   VOXCPM_REMOTE=1                          (ប្រើ remote តែពេលកំណត់ច្បាស់; default local)

_VOX_REMOTE_URL = (os.environ.get("VOXCPM_REMOTE_URL") or "").rstrip("/")
_VOX_API_KEY = os.environ.get("VOXCPM_API_KEY", "")
_VOX_REMOTE_MODE = (os.environ.get("VOXCPM_REMOTE", "local") or "local").lower()


def _vox_remote_enabled():
    if _VOX_REMOTE_MODE in ("0", "false", "local", "off"):
        return False
    if _VOX_REMOTE_MODE in ("1", "true", "remote", "on"):
        return bool(_VOX_REMOTE_URL)
    # auto
    return bool(_VOX_REMOTE_URL)


def _vox_synthesize_remote(text, ref_path, out_path, emotion="neutral",
                           intensity="normal", voice_style=None, fast=False,
                           voice_design=None):
    """ផ្ញើ text និង Reference Voice (បើមាន) ទៅ Cloud → ទទួល WAV"""
    if not _VOX_REMOTE_URL or (not ref_path and not voice_design):
        return False
    url = _VOX_REMOTE_URL + "/synthesize"
    headers = {}
    if _VOX_API_KEY:
        headers["X-API-Key"] = _VOX_API_KEY

    data = {
        "text": text,
        "emotion": emotion or "neutral",
        "intensity": intensity or "normal",
        "voice_style": voice_style or "",
        "voice_design": voice_design or "",
        "fast": str(bool(fast)).lower(),
    }
    try:
        if ref_path:
            with open(ref_path, "rb") as f:
                files = {"ref_audio": ("ref.wav", f, "audio/wav")}
                r = requests.post(url, headers=headers, data=data, files=files, timeout=180)
        else:
            r = requests.post(url, headers=headers, data=data, timeout=180)
        if r.status_code != 200:
            print(f"[VoxCPM Remote] HTTP {r.status_code}: {r.text[:200]}")
            return False
        if len(r.content) < 1000:
            print("[VoxCPM Remote] Empty audio")
            return False
        with open(out_path, "wb") as out:
            out.write(r.content)
        print(f"[VoxCPM Remote] OK → {out_path} ({len(r.content)/1024:.0f} KB)")
        return True
    except Exception as e:
        print(f"[VoxCPM Remote] Error: {e}")
        return False

def _vox_synthesize_text(text, emotion, intensity, ref_path, out_path, fast=False,
                         voice_style=None, voice_design=None):
    """
    ផលិតសំឡេង VoxCPM — Clone ត្រូវការ Reference; Voice Design អាចគ្មាន Reference
    """
    if not ref_path and not voice_design:
        return False

    chunks = _split_long_text(text)
    if not chunks:
        return False
    speakable_chunks = []
    for ci, chunk in enumerate(chunks):
        clean_chunk = _normalize_khmer_for_tts(chunk)
        if clean_chunk and clean_chunk not in ("...", "…") and any(char.isalnum() for char in clean_chunk):
            speakable_chunks.append(chunk)
        else:
            print(f"[VoxCPM] Skip non-speech chunk {ci + 1}/{len(chunks)}.")
    chunks = speakable_chunks
    if not chunks:
        print("[VoxCPM] No speakable text remains after normalization.")
        return False

    base = os.path.splitext(out_path)[0]
    parts = []
    use_remote = _vox_remote_enabled()

    try:
        for ci, chunk in enumerate(chunks):
            part = f"{base}_part{ci}.wav"
            styled = _build_voxcpm_styled_text(
                chunk, emotion, intensity, voice_style=voice_style, voice_design=voice_design
            )

            ok = False

            if use_remote:
                # Cloud only — មិន fallback local (ជៀស crash GPU 4GB)
                ok = _vox_synthesize_remote(
                    styled, ref_path, part,
                    emotion=emotion,
                    intensity=intensity,
                    voice_style=voice_style,
                    fast=fast,
                    voice_design=voice_design,
                )
                if not ok:
                    print(f"[VoxCPM] Remote failed — ដុំទី {ci + 1}/{len(chunks)} (មិន fallback local)")
            elif vconv is not None:
                # Local តែពេល VOXCPM_REMOTE=0 ឬគ្មាន URL
                try:
                    ok = vconv.synthesize(styled, ref_path or None, part, fast=fast)
                except TypeError:
                    try:
                        ok = vconv.synthesize(styled, ref_path or None, part)
                    except Exception as e:
                        print(f"[VoxCPM Local] {e}")
                        ok = False
                if torch.cuda.is_available():
                    try:
                        torch.cuda.empty_cache()
                    except Exception:
                        pass
            else:
                print("[VoxCPM] គ្មាន Remote URL និងគ្មាន vconv local")

            if not ok or not os.path.isfile(part):
                print(f"⚠️ [VoxCPM] ដុំទី {ci + 1}/{len(chunks)} បរាជ័យ")
                return False

            parts.append(part)

        if len(chunks) > 1:
            print(f"[VoxCPM]: កាត់ជា {len(chunks)} ដុំ → ភ្ជាប់ចូលគ្នា")
        ok_concat = _concat_audio_files(parts, out_path)
        if not ok_concat:
            return False

        # ===== ស្មើកម្រិតសំឡេង + ល្បឿនស្រាល =====
        normed = out_path + ".norm.wav"
        # loudnorm ស្មើ volume + atempo 1.0 (រក្សា) + limiter
        af = "loudnorm=I=-16:TP=-1.5:LRA=11,alimiter=limit=0.97"
        if _ffmpeg_filter(out_path, normed, af):
            try:
                os.replace(normed, out_path)
            except Exception:
                shutil.copy2(normed, out_path)
            print("[VoxCPM] loudnorm applied")
        return True
    finally:
        for p in parts:
            try:
                if os.path.isfile(p):
                    os.remove(p)
            except OSError:
                pass

def _custom_profiles():
    """អាន web/voice_profiles.json (Preset ដែលបានពី Clone Voice) ដោយមាន Cache"""
    try:
        m = os.path.getmtime(vc.PROFILES_JSON)
    except OSError:
        return {}
    if m != _PROFILE_CACHE["mtime"]:
        _PROFILE_CACHE["mtime"] = m
        _PROFILE_CACHE["data"] = vc.load_profiles()
    return _PROFILE_CACHE["data"]

_PROFILE_CACHE = {"mtime": 0, "data": {}}
def _tone_and_custom_chain(opts):
    """EQ/ពណ៌សំឡេង + Preset ផ្ទាល់ខ្លួន (មិនរួមបញ្ចូល Pitch/Tempo — ធ្វើនៅ Pass ដាច់ដោយឡែក)"""
    chain = []
    t = (opts.get("tone") or "").lower()
    if t in _VOICE_TONES:
        chain.append(_VOICE_TONES[t])
    fx_id = opts.get("fx") or ""
    if fx_id:
        custom = _custom_profiles().get(fx_id)
        if custom:
            chain.append(custom)
    return ",".join(chain) if chain else None

# Loudness normalization for Edge-TTS output.
# កាត់បន្ថយ Volume រួម (Single-pass loudnorm គ្រប់គ្រាន់សម្រាប់ឃ្លាខ្លីៗ)
_LOUDNORM_FILTER = "loudnorm=I=-18:TP=-1.5:LRA=9,alimiter=limit=0.95"

# Final loudness normalization for the generated line.
#
# 👉 NEW: កម្រិតសំឡេងឥឡូវអាចកំណត់តាមតួអង្គនីមួយៗបាន (0-100%, ស្រាល..ខ្លាំង)
# តាមរយៈ Slider "កម្រិតសំឡេង (Volume)" ក្នុង Manage Cast — ជួយដល់ករណី Voice Clone
# ណាមួយលឺតូចជាងគេ អាចដាក់ខ្លាំងជាងគេដោយឡែក ដោយមិនប៉ះពាល់ដល់សំឡេងគំរូ (Reference)
# ឬ Dataset ដើមទេ ព្រោះការកែនេះកើតឡើងតែនៅពេល Synthesis (បង្កើតសំឡេងចេញ) ប៉ុណ្ណោះ
def _vol_to_gain_db(vol):
    """បម្លែង Slider 0-100 ទៅ Gain (dB) — ចន្លោះធំជាង ដើម្បីលឺភាពខុសគ្នាច្បាស់:
    0   -> -18 dB (ស្រាលបំផុត)
    50  ->   0 dB (មធ្យម)
    100 -> +20 dB (ខ្លាំងបំផុត)
    """
    try:
        vol = max(0.0, min(100.0, float(vol if vol is not None else 50)))
    except (TypeError, ValueError):
        vol = 50.0
    if vol <= 50:
        return (vol - 50.0) / 50.0 * 18.0   # -18 .. 0
    return (vol - 50.0) / 50.0 * 20.0       # 0 .. +20


def _volume_filter(vol):
    """Filter volume ដែលលឺភាពខុសគ្នាច្បាស់ — មិនកំទេចដោយ limiter ខ្លាំងពេក"""
    gain_db = _vol_to_gain_db(vol)
    # ប្រើ volume តាម dB; limiter ស្រាលតែពេល boost ខ្លាំង
    if gain_db >= 6:
        return f"volume={gain_db:.1f}dB,alimiter=limit=0.99"
    if gain_db <= -6:
        return f"volume={gain_db:.1f}dB"
    return f"volume={gain_db:.1f}dB"


def _final_loudnorm_filter(vol=50):
    """Filter ចុងក្រោយ៖ Normalize គ្រប់សំឡេងឱ្យស្មើគ្នា (I=-16 LUFS ថេរ)
    រួចបន្ថែម Gain តាមតួអង្គដោយឡែកតាម Slider Volume (0-100%) —
    ធានាថាការកំណត់ Volume លឺច្បាស់ និងដំណើរការពិតប្រាកដជារៀងរាល់ដង"""
    gain_db = _vol_to_gain_db(vol)
    return f"loudnorm=I=-16:TP=-1.5:LRA=11,volume={gain_db:.1f}dB,alimiter=limit=0.97"


# ==========================================
# មុខងារទី ៤៖ Make Dubbing — Edge-TTS ឬ VoxCPM តាមជម្រើស
# ==========================================
def _get_audio_duration(path):
    try:
        r = subprocess.run(
            [_get_ffmpeg(), "-i", path],
            capture_output=True, text=True, encoding="utf-8", errors="ignore"
        )
        m = re.search(r"Duration:\s*(\d+):(\d+):([\d.]+)", r.stderr or "")
        if not m:
            return None
        h, mnt, s = m.groups()
        return int(h) * 3600 + int(mnt) * 60 + float(s)
    except Exception:
        return None

DEFAULT_VOICE = "km-KH-PisethNeural"
DEFAULT_VOICE_OPTS = {"rate": "-6%", "pitch": "+0Hz", "volume": "+0%"}
GAP_SECONDS = 0.15      # ចន្លោះស្ងាត់រវាងឃ្លា — កាត់បន្ថយនិយាយជាន់គ្នា
MIN_SPEED = 0.90       # យឺតបំផុត
MAX_SPEED = 1.35       # លឿនបំផុត — មិនលើស 1.35 ដើម្បីរក្សាភាពច្បាស់
TTS_CONCURRENCY = 4    # ផលិត TTS ស្របគ្នាប៉ុន្មានឃ្លា

_OPT_PATTERNS = {
    "rate": re.compile(r"^[+-]\d{1,3}%$"),
    "pitch": re.compile(r"^[+-]\d{1,3}Hz$"),
    "volume": re.compile(r"^[+-]\d{1,3}%$"),
}

def _parse_voice(spec):
    parts = str(spec or DEFAULT_VOICE).split("|")
    voice = parts[0].strip() or DEFAULT_VOICE
    # VoxCPM tags are not Edge-TTS voice names; use a valid voice if Edge-TTS is selected.
    if voice in {"VOXCPM_TTS", "VOXCPM_DESIGN"}:
        voice = DEFAULT_VOICE      # ប្រើជា Fallback បើ VoxCPM បរាជ័យ
    opts = dict(DEFAULT_VOICE_OPTS)
    opts["shift"], opts["tone"], opts["fx"], opts["voxcpm_ref"] = 1.0, "", "", ""
    opts["voxcpm_refs"] = {}   # 🆕 សំឡេងគំរូតាម Emotion: {"angry": path, "sad": path, ...}
    opts["voxcpm_design"] = ""
    opts["vol"] = 50   # 👈 NEW: កម្រិតសំឡេង 0-100% (Default 50% = មធ្យម, -14 LUFS)
    # Base Voice = voxcpm_ref (existing compatible field); Voice Style is optional.
    opts["voice_style"] = "natural"
    for p in parts[1:]:
        if "=" not in p:
            continue
        k, v = p.split("=", 1)
        k, v = k.strip().lower(), v.strip()
        if k in _OPT_PATTERNS and _OPT_PATTERNS[k].match(v):
            opts[k] = v
        elif k == "shift":
            try:
                opts["shift"] = max(0.75, min(1.35, float(v)))
            except ValueError:
                pass
        elif k == "vol":   # 👈 NEW: ដក/បន្ថែម Volume តាមតួអង្គ (0-100%)
            try:
                opts["vol"] = max(0.0, min(100.0, float(v)))
            except ValueError:
                pass
        elif k == "tone" and v.lower() in _VOICE_TONES:
            opts["tone"] = v.lower()
        elif k == "fx":
            opts["fx"] = re.sub(r"[^\w\-]", "", v)[:60]
        elif k == "voxcpm_ref":
            opts["voxcpm_ref"] = v   # Path មិនប្រែប្រួលព្រោះមកពី Backend ខ្លួនឯង
        elif k == "voice_design":
            opts["voxcpm_design"] = urllib.parse.unquote(v).strip()[:180]
        elif k.startswith("ref_") and k[4:] in _EMOTION_TO_VOXCPM_STYLE:
            opts["voxcpm_refs"][k[4:]] = v   # 🆕 សំឡេងគំរូតាម Emotion
        elif k in ("voice_style", "style"):
            # Supports preset names or URL-encoded custom instruction in voice_spec.
            try:
                style_value = urllib.parse.unquote(v).strip()
            except Exception:
                style_value = v.strip()
            opts["voice_style"] = style_value[:240] or "natural"
    return voice, opts


async def _edge_save(text, voice, opts, out_path):
    try:
        comm = edge_tts.Communicate(text, voice, rate=opts["rate"], volume=opts["volume"], pitch=opts["pitch"])
    except TypeError:   # edge-tts ចាស់ មិនគាំទ្រ pitch
        comm = edge_tts.Communicate(text, voice, rate=opts["rate"], volume=opts["volume"])
    await comm.save(out_path)

# កាត់ស្ងាត់ដើម/ចុងឃ្លា (Edge-TTS ទុកស្ងាត់ ~0.1-0.3វិ) + Fade ស្រាលៗកុំឱ្យមានសំឡេងគ្រិច
_TRIM_FILTER = (
    "silenceremove=start_periods=1:start_threshold=-45dB:start_silence=0.04,"
    "areverse,"
    "silenceremove=start_periods=1:start_threshold=-45dB:start_silence=0.04,"
    "areverse,"
    "afade=t=in:d=0.015,areverse,afade=t=in:d=0.015,areverse"
)

def _ffmpeg_filter(in_path, out_path, af):
    """ដំណើរការ FFmpeg filter ត្រឡប់ True បើជោគជ័យ (ចេញជា WAV ពិតប្រាកដ 44.1kHz mono)"""
    try:
        if os.path.isfile(out_path):
            os.remove(out_path)
    except OSError:
        pass
    cmd = [_get_ffmpeg(), "-y", "-i", in_path, "-af", af, "-ar", "44100", "-ac", "1", out_path]
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="ignore")
    return r.returncode == 0 and os.path.isfile(out_path) and os.path.getsize(out_path) > 2000

_BASELINE_TEXT = ("ជីវិតគឺជាដំណើរដ៏វែងឆ្ងាយ ដែលយើងត្រូវដើរដោយក្ដីសង្ឃឹម "
                  "និងស្នាមញញឹម។ រាល់ថ្ងៃថ្មីតែងនាំមកនូវក្ដីសង្ឃឹមថ្មី។")

def ensure_voice_baselines(force=False):
    """វាស់កម្ពស់ និងពណ៌សំឡេងដើមរបស់ Piseth/Sreymom (ធ្វើតែម្ដង រក្សាទុកក្នុង JSON)
    ត្រូវការជំហាននេះ ដើម្បីឱ្យ Clone Voice គណនា shift/EQ ត្រឹមត្រូវធៀបនឹងសំឡេងគោល"""
    base = vc.load_baselines()
    need = [v for v in (vc.BASE_FEMALE, vc.BASE_MALE) if force or v not in base]
    if not need:
        return base
    os.makedirs("web/temp", exist_ok=True)
    flat = {"rate": "+0%", "pitch": "+0Hz", "volume": "+0%"}
    for v in need:
        p = f"web/temp/_baseline_{v}.mp3"
        try:
            asyncio.run(_edge_save(_BASELINE_TEXT, v, flat, p))
            prof = vc.measure_profile(p)
            if prof:
                base[v] = prof
                print(f"[Baseline] {v}: F0 {prof['f0']}Hz")
        except Exception as e:
            print(f"[Baseline Error] {v}: {e}")
        finally:
            try:
                os.remove(p)
            except OSError:
                pass
    vc.save_baselines(base)
    return base

# ==========================================
import eel  # type: ignore
@eel.expose
def test_voice_tts(voice_spec, text, emotion=None, voice_style=None, mode="edge"):
    """សាកល្បងសំឡេង — emotion មកពី Manage Cast (Frontend) សម្រាប់ VoxCPM2 Native Style Control"""
    try:
        voice, opts = _parse_voice(voice_spec)
        os.makedirs("web/temp", exist_ok=True)

        # Emotion: អាទិភាព ១) argument ពី Frontend  ២) ក្នុង voice_spec opts  ៣) neutral
        test_emotion = (emotion or opts.get("emotion") or "neutral")
        if isinstance(test_emotion, str):
            test_emotion = test_emotion.strip().lower() or "neutral"

        mode = str(mode or "edge").strip().lower()
        if mode not in DUB_MODES:
            mode = "edge"
        vox_ref = _pick_vox_ref(opts, test_emotion)
        vox_design = _pick_vox_design(opts)
        if vox_design:
            mode = "voxcpm"
        if mode == "voxcpm" and not vox_ref and not vox_design:
            return {"status": "error", "message": "VoxCPM mode ត្រូវការ Reference Voice ឬ Voice Design សម្រាប់តួអង្គនេះ"}
        if mode == "voxcpm":
            out = "web/temp/test_voice.wav"
            vox_raw = "web/temp/test_voice_vox_raw.wav"
            # 👉 Native Style Control — ប្រើ Emotion ពី Manage Cast
            inten = _auto_intensity(test_emotion, "normal")
            test_text = text or "សួស្តី! នេះគឺជាការតេស្តសំឡេង។"
            style_used = voice_style or opts.get("voice_style", "natural")
            print(f"[Test Voice]: VoxCPM emotion={test_emotion} intensity={inten} "
                  f"ref={vox_ref or '(voice design)'}")
            print(f"[Test Voice]: style_text={_build_voxcpm_styled_text(test_text, test_emotion, inten, voice_style=style_used, voice_design=vox_design)[:140]!r}")
            # Quality path for Test Voice (fast=4 steps can sound unstable);
            # កាត់អត្ថបទវែងជាដុំៗ សន្សំ VRAM 4GB
            ok = _vox_synthesize_text(test_text, test_emotion, inten, vox_ref, vox_raw,
                                      fast=False, voice_style=style_used,
                                      voice_design=vox_design)
            if ok:
                vol = opts.get("vol", 50)
                gain_db = _vol_to_gain_db(vol)
                print(f"[Test Voice]: vol={vol}% → gain={gain_db:.1f}dB")
                # VoxCPM2 already generates pitch/emotion natively. Avoid a second
                # pitch/tempo pass and aggressive EQ, which can cause warbling/roughness.
                work = vox_raw
                vol_tmp = "web/temp/test_voice_vol.wav"
                safe_vox_filter = f"highpass=f=70,{_volume_filter(vol)},alimiter=limit=0.98"
                if not _ffmpeg_filter(work, vol_tmp, safe_vox_filter):
                    shutil.copy2(work, vol_tmp)
                if not _ffmpeg_filter(vol_tmp, out, "afade=t=in:st=0:d=0.012"):
                    shutil.copy2(vol_tmp, out)
                for tmp in (vox_raw, vol_tmp):
                    try:
                        if os.path.isfile(tmp) and os.path.abspath(tmp) != os.path.abspath(out):
                            os.remove(tmp)
                    except OSError:
                        pass
                return {"status": "success", "audio_url": "temp/test_voice.wav", "emotion": test_emotion, "intensity": inten}
            return {"status": "error", "message": "VoxCPM Generate បរាជ័យ — សូមពិនិត្យ Terminal Log"}

        # ---------- Edge-TTS Path ----------
        # 👉 អនុវត្ត Emotion ទៅ Pitch/Tone ផងដែរ (សម្រាប់សំឡេងមិនមែន VoxCPM)
        emo_pitch = _EMOTION_PITCH_OFFSET.get(test_emotion, 0)
        emo_shift_adj = 1.0 + (emo_pitch / 200.0)
        combined_shift = max(SHIFT_SAFE_MIN, min(SHIFT_SAFE_MAX,
                             float(opts.get("shift", 1.0) or 1.0) * emo_shift_adj))
        emo_tone = _EMOTION_TO_TONE.get(test_emotion, "")
        effective_opts = dict(opts)
        if emo_tone and not effective_opts.get("tone"):
            effective_opts["tone"] = emo_tone

        raw = "web/temp/test_voice_raw.mp3"
        asyncio.run(_edge_save(text or "សួស្តី! នេះគឺជាការតេស្តសំឡេង។", voice, opts, raw))

        trimmed = "web/temp/test_voice_trim.wav"
        work = raw
        if _ffmpeg_filter(raw, trimmed, _TRIM_FILTER):
            work = trimmed
        elif _ffmpeg_filter(raw, trimmed, "anull"):
            work = trimmed

        pitched = "web/temp/test_voice_pitch.wav"
        pt_af = _pitch_tempo_filter(combined_shift, 1.0)
        if pt_af and _ffmpeg_filter(work, pitched, pt_af):
            work = pitched

        toned = "web/temp/test_voice_tone.wav"
        tone_af = _tone_and_custom_chain(effective_opts)
        if tone_af and _ffmpeg_filter(work, toned, tone_af):
            work = toned

        final_out = "web/temp/test_voice.wav"
        # 👉 ប្រើកម្រិត vol ជាក់លាក់តាមតួអង្គ (ដូចគ្នានឹង Make Dubbing) ដើម្បីឱ្យស្តាប់
        # Test Voice ត្រូវនឹងកម្រិតលឺពិតប្រាកដដែលនឹងចេញនៅពេល Make Dubbing
        if _ffmpeg_filter(work, final_out, _final_loudnorm_filter(opts.get("vol", 50))):
            work = final_out
        else:
            shutil.copy2(work, final_out)

        for tmp in (raw, trimmed, pitched, toned):
            try:
                if os.path.isfile(tmp) and tmp != final_out:
                    os.remove(tmp)
            except OSError:
                pass

        return {"status": "success", "audio_url": "temp/test_voice.wav"}
    except Exception as e:
        print(f"[Test Voice Error]: {traceback.format_exc()}")
        return {"status": "error", "message": str(e)}
    
import eel  # type: ignore


def _mark_simultaneous_speech(items, min_overlap=0.08):
    """Mark source-time overlap groups containing at least two distinct casts."""
    groups = []
    current = []
    current_end = 0.0
    for item in items:
        start = max(0.0, float(item.get("start", 0.0)))
        end = max(start, float(item.get("end", start)))
        if current and start < current_end - min_overlap:
            current.append(item)
            current_end = max(current_end, end)
        else:
            if current:
                groups.append(current)
            current = [item]
            current_end = end
    if current:
        groups.append(current)

    group_id = 0
    for group in groups:
        has_multiple_casts = len({str(item.get("cast", "")) for item in group}) > 1
        if len(group) > 1 and has_multiple_casts:
            for item in group:
                item["simultaneous_group"] = group_id
            group_id += 1
        else:
            for item in group:
                item["simultaneous_group"] = None
    return group_id


def _schedule_dub_start(item, duration, prev_end, active_group, group_shift):
    group_id = item["simultaneous_group"]
    if group_id is not None:
        if group_id != active_group:
            group_shift = max(0.0, prev_end + GAP_SECONDS - item["start"])
            active_group = group_id
        place = item["start"] + group_shift
        prev_end = max(prev_end, place + duration)
    else:
        active_group = None
        place = max(item["start"], prev_end + GAP_SECONDS)
        prev_end = place + duration
    return place, prev_end, active_group, group_shift


@eel.expose
def generate_dubbing_audio(segments_data, cast_mapping=None, mode="edge"):
    """Generate dubbing with exactly one selected engine: Edge-TTS or VoxCPM."""
    print(f"\n[Dubbing Engine]: ចាប់ផ្ដើម Auto-Dubbing សម្រាប់ {len(segments_data)} ឃ្លា...")
    cast_mapping = cast_mapping or {}
    mode = str(mode or "edge").strip().lower()
    if mode not in DUB_MODES:
        mode = "edge"
    print(f"[Dubbing Engine]: mode={mode}")

    try:
        os.makedirs("web/temp", exist_ok=True)
        os.makedirs("web/outputs", exist_ok=True)

        # ---------- ១. រៀបចំបញ្ជីឃ្លា តាមលំដាប់ម៉ោង ----------
        items = []
        for pos, seg in enumerate(segments_data):
            text = (seg.get("text") or "").strip()
            if not text or text == "...":
                continue
            sid = seg.get("id", pos)
            start = float(seg.get("start", 0) or 0)
            end = float(seg.get("end", 0) or 0)
            cast = seg.get("cast", "Actor 1")
            voice, opts = _parse_voice(cast_mapping.get(cast))
            emotion = (seg.get("emotion") or "neutral").lower()
            intensity = (seg.get("intensity") or "normal").lower()
            text = _normalize_khmer_for_tts(text)

            vox_ref = _pick_vox_ref(opts, emotion)
            vox_design = _pick_vox_design(opts)
            use_vox = mode == "voxcpm"
            if use_vox and not vox_ref and not vox_design:
                return {
                    "status": "error",
                    "message": f"VoxCPM ត្រូវការ Reference Voice ឬ Voice Design សម្រាប់តួអង្គ {cast} (ឃ្លា {sid + 1})",
                }
            if vox_ref:
                # សំឡេង Fallback Edge-TTS ត្រូវតាមភេទតួអង្គ (មិនមែន Piseth ជានិច្ចទេ)
                if str(seg.get("gender") or "").strip().lower() == "female":
                    voice = vc.BASE_FEMALE

            items.append({
                "id": sid, "cast": cast, "text": text, "start": start, "end": end,
                "voice": voice, "opts": opts, "emotion": emotion,
                "intensity": intensity,
                "mode": mode,
                "vox_ref": vox_ref,
                "vox_design": vox_design,
                "use_vox": use_vox,
                "raw": f"web/temp/tts_{sid}.mp3",
                "ok": False,
            })
        items.sort(key=lambda it: it["start"])

        simultaneous_groups = _mark_simultaneous_speech(items)
        if simultaneous_groups:
            print(f"[Dubbing Engine]: រកឃើញ {simultaneous_groups} ក្រុមដែលមានតួអង្គនិយាយជាន់គ្នា")

        n_vox = sum(1 for it in items if it["use_vox"])
        print(f"[Dubbing Engine]: VoxCPM {n_vox} ឃ្លា • Edge-TTS {len(items) - n_vox} ឃ្លា")

        # ចន្លោះដែលអាចនិយាយបាន = ពីចាប់ផ្ដើមឃ្លានេះ ដល់ចាប់ផ្ដើមឃ្លាបន្ទាប់ (រួមទាំងចន្លោះស្ងាត់)
        for i, it in enumerate(items):
            orig = (it["end"] - it["start"]) if it["end"] > it["start"] else 0.0
            if it["simultaneous_group"] is not None:
                window = orig
            elif i + 1 < len(items):
                room = items[i + 1]["start"] - it["start"] - GAP_SECONDS
                window = max(orig, room)
            else:
                window = orig + 1.5
            it["window"] = window if window > 0.3 else None

        # ---------- ២. ផលិតសំឡេង Edge-TTS (ស្របគ្នា ៤ ឃ្លា) — តែឃ្លាដែលមិនប្រើ VoxCPM ----------
        async def _tts_all():
            sem = asyncio.Semaphore(TTS_CONCURRENCY)

            async def one(it):
                async with sem:
                    for attempt in range(2):
                        try:
                            await _edge_save(it["text"], it["voice"], it["opts"], it["raw"])
                            it["ok"] = os.path.isfile(it["raw"]) and os.path.getsize(it["raw"]) > 500
                            if it["ok"]:
                                return
                        except Exception as e:
                            print(f"⚠️ [Edge-TTS Error] ឃ្លា {it['id'] + 1} (ព្យាយាមទី {attempt + 1}): {e}")
                            await asyncio.sleep(0.6)

            await asyncio.gather(*(one(it) for it in items if not it["use_vox"]))

        asyncio.run(_tts_all())

        # ---------- ៣. កាត់ស្ងាត់ -> ធ្វើ Voice FX -> ទាញល្បឿន -> រៀបម៉ោងកុំឱ្យជាន់ ----------
        timings, warnings_list = [], []
        prev_end = -GAP_SECONDS   # ឃ្លាដំបូងអាចចាប់ផ្ដើមត្រង់ម៉ោងដើមបាន
        active_simultaneous_group = None
        simultaneous_group_shift = 0.0

        for it in items:
            if not it["ok"] and not it["use_vox"]:
                continue
            sid, cast = it["id"], it["cast"]
            trimmed = f"web/temp/tts_trim_{sid}.wav"
            pitched = f"web/temp/tts_pitch_{sid}.wav"
            toned = f"web/temp/tts_tone_{sid}.wav"
            normed = f"web/temp/tts_norm_{sid}.wav"
            voxcpm_out = f"web/temp/tts_voxcpm_{sid}.wav"
            voxcpm_trim = f"web/temp/tts_voxcpm_trim_{sid}.wav"
            voxcpm_speed = f"web/temp/tts_voxcpm_speed_{sid}.wav"
            final_out = f"web/outputs/dubbed_final_{sid}.wav"

            work = None
            dur = 0.0
            speed = 1.0
            neural_done = False
            # ---------- ៣.១ VoxCPM2 (ឃ្លាដែល Route ទៅ VoxCPM) ----------
            if it["use_vox"]:
                # 👉 កាត់អត្ថបទវែងជាដុំៗ (_split_long_text) + សំឡេងគំរូតាម Emotion
                ok_vox = _vox_synthesize_text(
                    it["text"], it["emotion"], it.get("intensity", "normal"),
                    it["vox_ref"], voxcpm_out, fast=False,
                    voice_style=it["opts"].get("voice_style", "natural"),
                    voice_design=it["vox_design"],
                )
                if ok_vox:
                    # កាត់ស្ងាត់ដើម/ចុង — កាត់បន្ថយរយៈពេល = កាត់បន្ថយជាន់គ្នា
                    if _ffmpeg_filter(voxcpm_out, voxcpm_trim, _TRIM_FILTER):
                        work = voxcpm_trim
                    else:
                        work = voxcpm_out
                    neural_done = True
                    dur = _get_audio_duration(work) or 0.0
                    # Keep VoxCPM2's native emotion/prosody. Do not pitch-shift it
                    # after generation; only apply a small tempo-only fit if necessary.
                    speed = 1.0
                    if it["window"] and dur > 0 and dur > it["window"] * 1.03:
                        required_speed = dur / max(0.1, it["window"])
                        speed = min(1.08, max(1.0, required_speed))
                        if speed > 1.01:
                            if _ffmpeg_filter(work, voxcpm_speed, f"atempo={speed:.4f}"):
                                work = voxcpm_speed
                                dur = _get_audio_duration(voxcpm_speed) or dur
                    print(f"[Prosody/Vox] id={sid} emo={it['emotion']} native-style=on tempo={speed:.2f} pitch=unchanged")
                else:
                    return {
                        "status": "error",
                        "message": f"VoxCPM បង្កើតសំឡេងបរាជ័យនៅឃ្លា {sid + 1}; មិនបានប្ដូរទៅ Edge-TTS ទេ។ សូមពិនិត្យ Terminal Log។",
                    }

            # ---------- ៣.២ Edge-TTS Path ----------
            if not neural_done:
                # កាត់ស្ងាត់ (បើបរាជ័យ គ្រាន់តែបម្លែងជា WAV)
                if not _ffmpeg_filter(it["raw"], trimmed, _TRIM_FILTER):
                    if not _ffmpeg_filter(it["raw"], trimmed, "anull"):
                        print(f"⚠️ ឃ្លា {sid + 1}: FFmpeg បម្លែងសំឡេងបរាជ័យ")
                        continue

                dur = _get_audio_duration(trimmed) or 0.0
                work = trimmed
                speed = 1.0
                if it["window"] and dur > 0:
                    speed = max(MIN_SPEED, min(MAX_SPEED, dur / it["window"]))
                    if abs(speed - 1.0) <= 0.03:
                        speed = 1.0

                # 👉 Pitch/Tone FX ប្រើតែពេល Edge-TTS (គ្មាន VoxCPM ឬ VoxCPM បរាជ័យ)
                pro = _prosody_for(it["emotion"], it.get("intensity", "normal"))
                emo_pitch = pro["pitch"]
                emo_shift_adj = 1.0 + (emo_pitch / 200.0)
                combined_shift = max(SHIFT_SAFE_MIN, min(SHIFT_SAFE_MAX,
                                     it["opts"].get("shift", 1.0) * emo_shift_adj))
                # Speed = window fit × emotion/intensity prosody
                speed = max(MIN_SPEED, min(MAX_SPEED, speed * pro["speed"]))
                print(f"[Prosody] id={sid} emo={pro['emotion']} inten={pro['intensity']} pitch={emo_pitch:+d} speed={speed:.2f}")

                pitch_st, tempo = _ai_prosody(emotion, intensity)
                prosody_f = _apply_ai_prosody_filter(pitch_st, tempo)
                if prosody_f:
                    # បញ្ចូលទៅ filter chain ដែលមានស្រាប់
                    # ឧ. filters = [prosody_f, loudnorm, ...]
                    print(f"[AI Prosody] emotion={emotion} pitch={pitch_st:+.1f}st tempo={tempo:.2f}x")

                pt_af = _pitch_tempo_filter(combined_shift, speed)
                if pt_af and _ffmpeg_filter(work, pitched, pt_af):
                    work = pitched
                    dur = _get_audio_duration(pitched) or dur

                emo_tone = _EMOTION_TO_TONE.get(it["emotion"], "")
                effective_opts = dict(it["opts"])
                if emo_tone and not effective_opts.get("tone"):
                    effective_opts["tone"] = emo_tone
                tone_af = _tone_and_custom_chain(effective_opts)
                if tone_af and _ffmpeg_filter(work, toned, tone_af):
                    work = toned

                # Normalize Edge-TTS output before final volume adjustment.
                if _ffmpeg_filter(work, normed, _LOUDNORM_FILTER):
                    work = normed

            used = "VoxCPM2" if neural_done else "Edge-TTS"
            shutil.copy2(work, final_out)

            # 👉 Naturalize + Final volume
            # 1) naturalize (fade + clarity)  2) volume តាមតួអង្គ
            naturalized = f"web/temp/tts_nat_{sid}.wav"
            nat_af = _naturalize_audio_filter(is_neural=neural_done, emotion=it["emotion"])
            if _ffmpeg_filter(final_out, naturalized, nat_af):
                shutil.copy2(naturalized, final_out)

            boosted = f"web/temp/tts_boost_{sid}.wav"
            vol = it["opts"].get("vol", 50)
            if neural_done:
                final_filter = _volume_filter(vol)
                print(f"[Dub] id={sid} vol={vol}% neural gain={_vol_to_gain_db(vol):.1f}dB")
            else:
                final_filter = _final_loudnorm_filter(vol)
            if _ffmpeg_filter(final_out, boosted, final_filter):
                shutil.move(boosted, final_out)
            else:
                print(f"⚠️ ឃ្លា {sid + 1}: Final Loudness Boost បរាជ័យ — ប្រើសំឡេងកម្រិតដើម")

            final_dur = _get_audio_duration(final_out) or dur

            # Keep genuine multi-cast source overlaps; serialize all other dubbed lines.
            place, prev_end, active_simultaneous_group, simultaneous_group_shift = (
                _schedule_dub_start(
                    it, final_dur, prev_end,
                    active_simultaneous_group, simultaneous_group_shift,
                )
            )
            drift = place - it["start"]

            if drift > 0.4:
                warnings_list.append(
                    f"ឃ្លា {sid + 1} ({cast}): ត្រូវរុញយឺត {drift:.1f}វិ ដើម្បីកុំឱ្យជាន់សំឡេងមុន"
                )
            elif it["window"] and final_dur > it["window"] + 0.25:
                warnings_list.append(
                    f"ឃ្លា {sid + 1} ({cast}): វែងជាងចន្លោះ ({final_dur:.1f}វិ / {it['window']:.1f}វិ) — គួរកែអត្ថបទឱ្យខ្លី"
                )

            timings.append({"id": sid, "start": round(place, 3), "duration": round(final_dur, 3)})
            print(f" -> ឃ្លា {sid + 1} [{cast}/{it['voice'].replace('km-KH-', '').replace('Neural', '')}]: {used} "
                  f"ល្បឿន x{speed:.2f} • {final_dur:.1f}វិ • ចាប់ផ្ដើម {place:.2f}វិ")

            # សម្អាតឯកសារបណ្ដោះអាសន្ន
            for tmp in (it["raw"], trimmed, pitched, toned, normed, boosted, naturalized,
                        voxcpm_out, voxcpm_trim, voxcpm_speed,
                        f"web/temp/tts_tempoonly_{sid}.wav", f"web/temp/tts_neural_{sid}.wav"):
                try:
                    if os.path.isfile(tmp):
                        os.remove(tmp)
                except OSError:
                    pass

        result = {"status": "success", "message": "Dubbing completed!", "timings": timings,
                  "mode": mode, "vox_lines": n_vox, "edge_lines": len(items) - n_vox}
        if warnings_list:
            result["warnings"] = warnings_list
        return result
    except Exception as e:
        print(f"[Error]: {traceback.format_exc()}")
        return {"status": "error", "message": str(e)}

# ==========================================
# Clone Voice — analyze speakers and save optional VoxCPM reference clips.
# ==========================================
import eel  # type: ignore
@eel.expose
def clone_voice_from_video(filename, max_speakers=4, force_k=0):
    """បំបែកសំឡេង (Demucs) -> វិភាគតួអង្គ -> បង្កើត Edge preset និង VoxCPM reference (បើមាន)"""
    try:
        sep = py_separate_audio(filename)
        if sep.get("status") != "success":
            return sep

        base = os.path.basename(filename)
        job = (re.sub(r"[^\w\-]", "_", os.path.splitext(base)[0]) or "video")[:60]
        vocals = os.path.join("web", "separated_output", DEMUCS_MODEL, job, "vocals.wav")
        if not os.path.isfile(vocals):
            return {"status": "error", "message": "រកមិនឃើញ vocals.wav — សូមដំណើរការ Extract BGM ម្ដងទៀត"}

        baselines = ensure_voice_baselines()
        vox_ok = vconv is not None and vconv.is_available()
        print(f"[Clone Voice]: កំពុងវិភាគតួអង្គពី {vocals} ... (VoxCPM: {'✅' if vox_ok else '❌'})")
        res = vc.analyze_speakers(vocals, job=job, max_speakers=int(max_speakers),
                                  force_k=int(force_k), baselines=baselines,
                                  keep_reference_clips=vox_ok)
        if res.get("status") == "success":
            for s in res["speakers"]:
                print(f" -> {s['name']}: F0 {s['f0']}Hz • {s['speech_minutes']} នាទី")
                clip = s.pop("_reference_clip", None)
                if vox_ok and clip and os.path.isfile(clip):
                    try:
                        ref_path = vconv.save_reference_clip(job, s["name"], clip)
                        s["voxcpm_spec"] = f"VOXCPM_TTS|voxcpm_ref={ref_path}"
                        print(f"    🎙️ VoxCPM Reference ត្រៀមរួច: {ref_path}")
                    except Exception as e:
                        s["voxcpm_warning"] = f"VoxCPM Reference បរាជ័យ: {e}"
                    finally:
                        try:
                            os.remove(clip)
                        except OSError:
                            pass
                elif clip and os.path.isfile(clip):
                    try:
                        os.remove(clip)
                    except OSError:
                        pass
        return res
    except Exception as e:
        print(f"[Clone Voice Error]: {traceback.format_exc()}")
        return {"status": "error", "message": str(e)}
##=======================
## Clone Voice ពីឯកសារសំឡេង (មិនចាំបាច់មានវីដេអូ)
##=======================
import eel  # type: ignore
@eel.expose
def clone_voice_from_audio_file(cast_name):
    """ជ្រើសឯកសារសំឡេងគំរូ — ចុះឈ្មោះទាំង Tier 1 Preset (Edge-TTS FX)
    និង VoxCPM2 Zero-Shot Clone (បើដំណើរការបាន) សម្រាប់តួអង្គនេះ"""
    try:
        root = _tk_filedialog_root()
        file_path = filedialog.askopenfilename(
            title=f"ជ្រើសឯកសារសំឡេងគំរូសម្រាប់ '{cast_name}' (Reference Audio)",
            filetypes=[("Audio Files", "*.wav *.mp3 *.m4a *.flac *.ogg")]
        )
        root.destroy()
        if not file_path:
            return {"status": "cancelled"}

        os.makedirs("web/temp", exist_ok=True)
        clean_wav = os.path.join("web", "temp", "_ref_clean.wav")
        r = subprocess.run(
            [_get_ffmpeg(), "-y", "-i", file_path, "-vn", "-ac", "1", "-ar", str(vc.SR), clean_wav],
            capture_output=True, text=True, encoding="utf-8", errors="ignore"
        )
        if r.returncode != 0 or not os.path.isfile(clean_wav):
            return {"status": "error", "message": "មិនអាចអានឯកសារសំឡេងនេះបានទេ"}

        prof = vc.measure_profile(clean_wav)
        if prof is None:
            return {"status": "error", "message": "ឯកសារនេះខ្លីពេក ឬគ្មានសំឡេងនិយាយច្បាស់លាស់"}

        # ---------- Tier 1: Edge-TTS FX Preset (ប្រើបានភ្លាម) ----------
        baselines = ensure_voice_baselines()
        safe_name = re.sub(r'[^\w\-]', '_', cast_name.strip())[:40] or "Character"
        pid = "clone_manual_" + safe_name.lower()
        spec, fx, _ = vc.build_preset(prof, baselines, pid)
        vc.save_profile(pid, fx)

        # ---------- Tier 2: VoxCPM2 Zero-Shot Clone (បើដំណើរការបាន) ----------
        voxcpm_spec = None
        voxcpm_warning = ""
        if vconv is not None and vconv.is_available():
            try:
                ref_path = vconv.save_reference_clip("manual", safe_name, clean_wav)
                voxcpm_spec = f"VOXCPM_TTS|voxcpm_ref={ref_path}"
            except Exception as e:
                voxcpm_warning = f"VoxCPM Reference រក្សាទុកបរាជ័យ: {e}"
        elif vconv is not None:
            voxcpm_warning = vconv.availability_error()

        warn = ""
        if voxcpm_warning:
            warn = (warn + " | " if warn else "") + voxcpm_warning

        try:
            os.remove(clean_wav)
        except OSError:
            pass

        return {
            "status": "success", "name": cast_name,
            "filename": os.path.basename(file_path), "f0": round(float(prof["f0"]), 1),
            "voice_spec": spec,
            "voxcpm_spec": voxcpm_spec,
            "warning": warn,
        }
    except Exception as e:
        print(f"[Clone From Audio Error]: {traceback.format_exc()}")
        return {"status": "error", "message": str(e)}

# ==========================================
# Cast Voice Profile — រក្សាទុកទៅ Disk ជាប់ Tool (មិនបាត់ពេល Reload)
# ==========================================
CAST_PROFILES_JSON = os.path.join("web", "cast_profiles.json")

def _load_cast_profiles_file():
    try:
        with open(CAST_PROFILES_JSON, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}

def _save_cast_profiles_file(data):
    os.makedirs(os.path.dirname(CAST_PROFILES_JSON), exist_ok=True)
    with open(CAST_PROFILES_JSON, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

import eel  # type: ignore
@eel.expose
def save_cast_voice_profile(name, profile):
    try:
        data = _load_cast_profiles_file()
        data[name] = profile
        _save_cast_profiles_file(data)
        return {"status": "success"}
    except Exception as e:
        return {"status": "error", "message": str(e)}

import eel  # type: ignore
@eel.expose
def get_cast_profiles():
    try:
        return {"status": "success", "profiles": _load_cast_profiles_file()}
    except Exception as e:
        return {"status": "error", "message": str(e)}
# ==========================================
# Voice Clone Names — រក្សាទុកឈ្មោះដែលអ្នកប្រើ Rename ទៅ Disk
# (ធានាថានៅតែឃើញឈ្មោះថ្មីបន្ទាប់ពីបិទ/បើក Tool ឡើងវិញ)
# ==========================================
VOICE_NAMES_FILE = os.path.join("web", "voice_clone_names.json")

def _load_voice_clone_names():
    try:
        with open(VOICE_NAMES_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}

def _save_voice_clone_names(data):
    os.makedirs(os.path.dirname(VOICE_NAMES_FILE), exist_ok=True)
    with open(VOICE_NAMES_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
import eel  # type: ignore
@eel.expose
def delete_voice_clone_name(voice_spec):
    """លុបឈ្មោះ Custom ចេញពី voice_clone_names.json (ប្រើពេលអ្នកចុចលុបសំឡេង Clone ក្នុង Dropdown)"""
    try:
        data = _load_voice_clone_names()
        if voice_spec in data:
            del data[voice_spec]
            _save_voice_clone_names(data)
        return {"status": "success"}
    except Exception as e:
        return {"status": "error", "message": str(e)}
import eel  # type: ignore
@eel.expose
def get_voice_clone_names():
    """ត្រឡប់ Dict { voice_spec: display_name } ដែលអ្នកប្រើប្ដូរឈ្មោះ — Persist លើ Disk"""
    try:
        return {"status": "success", "names": _load_voice_clone_names()}
    except Exception as e:
        return {"status": "error", "message": str(e)}

import eel  # type: ignore
@eel.expose
def save_voice_clone_name(voice_spec, display_name):
    """រក្សាទុកឈ្មោះថ្មីទៅ Disk ដើម្បីអោយនៅតែឃើញបន្ទាប់ពី Restart Tool"""
    try:
        data = _load_voice_clone_names()
        data[voice_spec] = display_name
        _save_voice_clone_names(data)
        return {"status": "success"}
    except Exception as e:
        return {"status": "error", "message": str(e)}

# ==========================================
# Delete an app-managed clone reference and its profile entry.
# Existing user datasets and model files are left untouched.
# ==========================================
import eel  # type: ignore
@eel.expose
def delete_cloned_voice_data(voice_spec):
    """Remove a stored VoxCPM reference and clear profiles that use the selected voice."""
    try:
        match = re.search(r"voxcpm_ref=([^\|]+)", voice_spec or "")
        if match:
            ref_path = os.path.normpath(match.group(1).strip())
            embeddings_root = os.path.abspath(os.path.join("web", "voice_embeddings"))
            absolute_ref = os.path.abspath(ref_path)
            try:
                is_managed_reference = os.path.commonpath([absolute_ref, embeddings_root]) == embeddings_root
            except ValueError:
                is_managed_reference = False
            if is_managed_reference:
                if os.path.isfile(ref_path):
                    os.remove(ref_path)

        fx_match = re.search(r"\|fx=([\w\-]+)", voice_spec or "")
        if fx_match:
            profiles = vc.load_profiles()
            profiles.pop(fx_match.group(1), None)
            os.makedirs(os.path.dirname(vc.PROFILES_JSON), exist_ok=True)
            with open(vc.PROFILES_JSON, "w", encoding="utf-8") as f:
                json.dump(profiles, f, ensure_ascii=False, indent=2)

        # សម្អាត cast_profiles.json — តួអង្គណាមួយកំពុងប្រើសំឡេងនេះ ត្រូវត្រឡប់ជា None វិញ
        # ដើម្បីកុំឱ្យ get_cast_profiles() បញ្ជូនសំឡេងដែលបានលុបនេះមកឱ្យ Frontend ម្ដងទៀត
        data = _load_cast_profiles_file()
        cleared_casts = []
        for name, p in data.items():
            if isinstance(p, dict) and p.get("voice") == voice_spec:
                p["voice"] = None
                cleared_casts.append(name)
        if cleared_casts:
            _save_cast_profiles_file(data)

        # សម្អាត voice_clone_names.json ជាថ្មីម្ដងទៀត (ធានា — ធម្មតា Frontend បានហៅ
        # delete_voice_clone_name() រួចទៅហើយ ប៉ុន្តែសម្អាតទីនេះទៀតដើម្បីសុវត្ថិភាព)
        names = _load_voice_clone_names()
        if voice_spec in names:
            del names[voice_spec]
            _save_voice_clone_names(names)

        return {
            "status": "success",
            "cleared_casts": cleared_casts,
        }
    except Exception as e:
        print(f"[Delete Cloned Voice Error]: {traceback.format_exc()}")
        return {"status": "error", "message": str(e)}

# ==========================================
# Subtitle — SRT ខ្មែរ + Burn-in លើវីដេអូ
# ==========================================
def _sec_to_srt_ts(sec):
    sec = max(0.0, float(sec or 0))
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = int(sec % 60)
    ms = int(round((sec - int(sec)) * 1000))
    if ms >= 1000:
        ms = 0
        s += 1
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _write_srt(path, cues):
    """cues = [{start, end, text}, ...]"""
    lines = []
    n = 0
    for c in cues:
        text = (c.get("text") or "").strip()
        if not text or text in ("...", "…"):
            continue
        start = float(c.get("start") or 0)
        end = float(c.get("end") or (start + 1.5))
        if end <= start:
            end = start + 1.2
        n += 1
        lines.append(str(n))
        lines.append(f"{_sec_to_srt_ts(start)} --> {_sec_to_srt_ts(end)}")
        lines.append(text.replace("\r", "").strip())
        lines.append("")
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8-sig") as f:
        f.write("\n".join(lines))
    return n


import eel  # type: ignore
@eel.expose
def export_khmer_srt(segments, default_name="khmer_subs.srt"):
    """រក្សាទុក SRT ខ្មែរពីតារាង Subtitle (JS ផ្ញើ segments)"""
    try:
        root = _tk_filedialog_root()
        path = filedialog.asksaveasfilename(
            title="រក្សាទុក Subtitle ខ្មែរ (SRT)",
            defaultextension=".srt",
            initialdir=_default_export_dir(),
            initialfile=default_name,
            filetypes=[("SubRip Subtitle", "*.srt")],
        )
        root.destroy()
        if not path:
            return {"status": "cancelled"}
        cues = []
        for s in (segments or []):
            cues.append({
                "start": s.get("start", 0),
                "end": s.get("end", 0),
                "text": s.get("text") or s.get("km") or "",
            })
        n = _write_srt(path, cues)
        return {"status": "success", "path": path, "count": n}
    except Exception as e:
        return {"status": "error", "message": str(e)}


def _burn_khmer_subs(video_in, srt_path, video_out, duration=None):
    """Burn SRT ខ្មែរលើវីដេអូ (force_style ងាយអាន)"""
    ffmpeg = _get_ffmpeg()
    # escape path for subtitles filter (Windows)
    sub = srt_path.replace("\\", "/").replace(":", "\\:")
    style = (
        "FontName=Khmer OS System,FontSize=22,PrimaryColour=&H00FFFFFF,"
        "OutlineColour=&H00000000,BorderStyle=3,Outline=2,Shadow=0,MarginV=28"
    )
    vf = f"subtitles='{sub}':force_style='{style}'"
    cmd = [
        ffmpeg, "-y", "-i", video_in,
        "-vf", vf,
        "-c:a", "copy",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
    ]
    if duration:
        cmd += ["-t", f"{float(duration):.3f}"]
    cmd += [video_out]
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0 or not os.path.isfile(video_out):
        return False, (r.stderr or r.stdout or "")[-500:]
    return True, ""


import eel  # type: ignore
@eel.expose
def burn_khmer_subtitles(options):
    """
    options = {
      video: rel path ក្នុង web/,
      segments: [{start,end,text}],
      output_path: absolute path (optional — បើគ្មាន សួរ Save As)
    }
    លុប soft-sub ចាស់មិនបានបើ hardsub ក្នុងរូបភាព — burn ខ្មែរ = សរសេរលើវីដេអូថ្មី
    """
    try:
        opts = options or {}
        video = _safe_web_file(opts.get("video"), "web")
        if not video:
            return {"status": "error", "message": "រកមិនឃើញវីដេអូ"}
        out_path = opts.get("output_path")
        if not out_path:
            root = tk.Tk()
            root.attributes("-topmost", True)
            root.withdraw()
            out_path = filedialog.asksaveasfilename(
                title="រក្សាទុកវីដេអូ + Subtitle ខ្មែរ",
                defaultextension=".mp4",
                initialdir=_default_export_dir(),
                initialfile="video_khmer_subs.mp4",
                filetypes=[("MP4", "*.mp4")],
            )
            root.destroy()
            if not out_path:
                return {"status": "cancelled"}
        cues = []
        for s in (opts.get("segments") or []):
            cues.append({
                "start": s.get("start", 0),
                "end": s.get("end", 0),
                "text": s.get("text") or s.get("km") or "",
            })
        srt_tmp = os.path.join("web", "temp", "burn_khmer.srt")
        n = _write_srt(srt_tmp, cues)
        if n == 0:
            return {"status": "error", "message": "គ្មានអត្ថបទខ្មែរសម្រាប់ Subtitle"}
        ok, err = _burn_khmer_subs(video, os.path.abspath(srt_tmp), out_path)
        if not ok:
            return {"status": "error", "message": f"Burn subtitle បរាជ័យ: {err}"}
        return {"status": "success", "path": out_path, "count": n}
    except Exception as e:
        print(traceback.format_exc())
        return {"status": "error", "message": str(e)}


# ==========================================
# Export Video — បញ្ចូលវីដេអូ + BGM + សំឡេងដាប់ ចូលគ្នាតាមម៉ោងលើ Timeline
# រក្សាទុកនៅទីតាំងដែលអ្នកប្រើជ្រើស
# ==========================================
_last_export_dir = None

def _default_export_dir():
    if _last_export_dir and os.path.isdir(_last_export_dir):
        return _last_export_dir
    videos = os.path.join(os.path.expanduser("~"), "Videos")
    return videos if os.path.isdir(videos) else os.path.expanduser("~")

import eel  # type: ignore
@eel.expose
def choose_export_path(default_name="dubbed_video.mp4"):
    """បើកប្រអប់ Save As ឱ្យអ្នកប្រើជ្រើសទីតាំង និងឈ្មោះឯកសារ"""
    global _last_export_dir
    try:
        root = _tk_filedialog_root()
        path = filedialog.asksaveasfilename(
            title="ជ្រើសទីតាំងរក្សាទុកវីដេអូ (Export)",
            defaultextension=".mp4",
            initialdir=_default_export_dir(),
            initialfile=default_name,
            filetypes=[("MP4 Video", "*.mp4"), ("MOV Video", "*.mov"), ("MKV Video", "*.mkv")]
        )
        root.destroy()
        if not path:
            return {"status": "cancelled"}
        _last_export_dir = os.path.dirname(path)
        return {"status": "success", "path": path}
    except Exception as e:
        return {"status": "error", "message": str(e)}

def _safe_web_file(rel, root_dir="web"):
    """បំប្លែង path ធៀបពី JS ទៅជា path ពិត ដោយធានាថាស្ថិតក្នុង Folder ដែលអនុញ្ញាត"""
    rel = urllib.parse.unquote((rel or "").split("?")[0]).lstrip("/\\")
    if not rel:
        return None
    full = os.path.abspath(os.path.join("web", rel))
    root = os.path.abspath(root_dir)
    if not (full == root or full.startswith(root + os.sep)):
        return None
    return full if os.path.isfile(full) else None

def _has_audio_stream(path):
    try:
        r = subprocess.run([_get_ffmpeg(), "-i", path], capture_output=True, text=True,
                           encoding="utf-8", errors="ignore")
        return bool(re.search(r"Stream #\d+:\d+.*Audio:", r.stderr or ""))
    except Exception:
        return False

def _read_export_progress(progress_path, total):
    """អាន -progress file របស់ FFmpeg ត្រឡប់ភាគរយ (0-99) ឬ None"""
    try:
        with open(progress_path, "r", encoding="utf-8", errors="ignore") as f:
            data = f.read()
        m = re.findall(r"out_time_(?:us|ms)=(\d+)", data)
        if not m or not total:
            return None
        sec = int(m[-1]) / 1_000_000.0
        return int(max(0, min(99, sec / total * 100)))
    except Exception:
        return None

def _run_export_cmd(cmd, duration, progress_path, log_path):
    creation = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    sleeper = getattr(eel, "sleep", time.sleep)
    try:
        if os.path.isfile(progress_path):
            os.remove(progress_path)
    except OSError:
        pass
    with open(log_path, "w", encoding="utf-8", errors="ignore") as errf:
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=errf, creationflags=creation)
        last = -1
        while proc.poll() is None:
            sleeper(0.4)   # ឱ្យ Eel ផ្ញើ Progress ទៅ UI បាន
            pct = _read_export_progress(progress_path, duration)
            if pct is not None and pct != last:
                last = pct
                try:
                    eel.export_progress(pct)
                except Exception:
                    pass
        rc = proc.returncode
    try:
        with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
            err = f.read()[-800:]
    except Exception:
        err = ""
    return rc, err

import eel  # type: ignore
@eel.expose
def export_video(options):
    """
    options = {
      video: "temp_media/xxx.mp4", video_duration: វិនាទី, output_path: "C:/.../out.mp4",
      clips: [{file: "outputs/dubbed_final_3.wav", start: វិនាទី}, ...],
      quality: "high" | "medium" | "copy", bgm_volume: 1.0, dub_volume: 1.0, ducking: true
    }
    """
    try:
        opts = options or {}

        video = _safe_web_file(opts.get("video"), "web")
        if not video:
            return {"status": "error", "message": "រកមិនឃើញវីដេអូ។ សូមប្រើប៊ូតុង 'Load Video' (មិនមែន Upload ធម្មតា)។"}

        out_path = opts.get("output_path")
        if not out_path:
            return {"status": "error", "message": "សូមជ្រើសទីតាំងរក្សាទុកជាមុនសិន"}
        out_path = os.path.abspath(out_path)
        if os.path.abspath(video) == out_path:
            return {"status": "error", "message": "មិនអាចរក្សាទុកជាន់លើវីដេអូដើមបានទេ សូមជ្រើសឈ្មោះផ្សេង"}
        out_dir = os.path.dirname(out_path)
        os.makedirs(out_dir, exist_ok=True)
        if not os.access(out_dir, os.W_OK):
            return {"status": "error", "message": f"មិនអាចសរសេរក្នុង Folder នេះបានទេ: {out_dir}"}

        quality = opts.get("quality", "high")
        clamp = lambda v: max(0.0, min(2.0, float(v)))
        bgm_vol = clamp(opts.get("bgm_volume", 1.0))
        dub_vol = clamp(opts.get("dub_volume", 1.0))
        ducking = bool(opts.get("ducking", True))

        # រយៈពេលវីដេអូ (គិតតាម Trim លើ Timeline ប៉ុន្តែមិនលើសវីដេអូពិត)
        full = _get_audio_duration(video) or 0.0
        duration = float(opts.get("video_duration") or 0)
        if duration <= 0 or (full and duration > full):
            duration = full
        if duration <= 0:
            return {"status": "error", "message": "មិនអាចអានរយៈពេលវីដេអូបានទេ"}

        # សំឡេងដាប់ (រំលងឯកសារដែលបាត់ ឬចាប់ផ្ដើមក្រោយវីដេអូចប់)
        clips = []
        for c in opts.get("clips") or []:
            f = _safe_web_file(c.get("file"), os.path.join("web", "outputs"))
            st = max(0.0, float(c.get("start", 0) or 0))
            if f and st < duration:
                clips.append((f, st))
        clips.sort(key=lambda x: x[1])

        has_bg = _has_audio_stream(video)
        ffmpeg = _get_ffmpeg()
        print(f"\n[Export]: វីដេអូ={os.path.basename(video)} • សំឡេងដាប់={len(clips)} • BGM={'មាន' if has_bg else 'គ្មាន'} • {duration:.1f}វិ")

        def build_cmd(use_norm):
            n_opt = ":normalize=0" if use_norm else ""
            std = "aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo"
            parts, labels = [], []

            if has_bg:
                parts.append(f"[0:a]{std},volume={bgm_vol:.3f}[bg]")
            for i, (_, st) in enumerate(clips):
                ms = int(round(st * 1000))
                parts.append(f"[{i + 1}:a]{std},adelay={ms}|{ms},volume={dub_vol:.3f}[d{i}]")
                labels.append(f"[d{i}]")

            mix_label = None
            if clips:
                if len(clips) == 1:
                    parts.append(f"{labels[0]}anull[dubmix]")
                else:
                    comp = "" if use_norm else f",volume={len(clips)}"
                    parts.append("".join(labels) + f"amix=inputs={len(clips)}{n_opt}:dropout_transition=0{comp}[dubmix]")

                if has_bg:
                    comp2 = "" if use_norm else ",volume=2"
                    if ducking:
                        # បន្ថយ BGM ស្វ័យប្រវត្តិពេលមានសំឡេងនិយាយ (ដូចវីដេអូ Dub ពិត)
                        parts.append("[dubmix]asplit=2[dmA][dmB]")
                        parts.append("[bg][dmA]sidechaincompress=threshold=0.02:ratio=6:attack=20:release=400[bgd]")
                        parts.append(f"[bgd][dmB]amix=inputs=2{n_opt}:duration=first{comp2}[mix]")
                    else:
                        parts.append(f"[bg][dubmix]amix=inputs=2{n_opt}:duration=first{comp2}[mix]")
                    mix_label = "[mix]"
                else:
                    mix_label = "[dubmix]"
            elif has_bg:
                mix_label = "[bg]"

            cmd = [ffmpeg, "-y", "-i", video]
            for f, _ in clips:
                cmd += ["-i", f]

            cmd += ["-map", "0:v:0"]
            if mix_label:
                parts.append(f"{mix_label}alimiter=limit=0.95[aout]")
                cmd += ["-filter_complex", ";".join(parts), "-map", "[aout]"]
            else:
                cmd += ["-an"]

            if quality == "copy":
                cmd += ["-c:v", "copy"]
            elif quality == "medium":
                cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p"]
            else:
                cmd += ["-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p"]

            if mix_label:
                cmd += ["-c:a", "aac", "-b:a", "192k"]
            cmd += ["-t", f"{duration:.3f}", "-movflags", "+faststart"]
            cmd += ["-progress", progress_path, "-nostats", "-loglevel", "error", out_path]
            return cmd

        os.makedirs("web/temp", exist_ok=True)
        progress_path = os.path.join("web", "temp", "export_progress.txt")
        log_path = os.path.join("web", "temp", "export_log.txt")

        rc, err = _run_export_cmd(build_cmd(True), duration, progress_path, log_path)
        if rc != 0 and "normalize" in err.lower():
            # FFmpeg ចាស់មិនស្គាល់ amix normalize=0 -> ប្រើវិធីជំនួស
            print("[Export]: FFmpeg ចាស់ -> សាកល្បងវិធីបង្គ្រប់")
            rc, err = _run_export_cmd(build_cmd(False), duration, progress_path, log_path)

        if rc != 0 or not os.path.isfile(out_path):
            print(f"[Export Error]: {err}")
            return {"status": "error", "message": f"FFmpeg Export បរាជ័យ: {err.strip()[-400:]}"}

        try:
            eel.export_progress(100)
        except Exception:
            pass
        size_mb = os.path.getsize(out_path) / (1024 * 1024)
        print(f"[Export]: ជោគជ័យ -> {out_path} ({size_mb:.1f} MB)")
        return {"status": "success", "path": out_path, "size_mb": round(size_mb, 1),
                "clips": len(clips), "has_bgm": has_bg}
    except Exception as e:
        print(f"[Export Error]: {traceback.format_exc()}")
        return {"status": "error", "message": str(e)}

import eel  # type: ignore
@eel.expose
def reveal_in_explorer(path):
    """បើក Folder ហើយជ្រើសឯកសារដែលបាន Export"""
    try:
        path = os.path.abspath(path or "")
        if not os.path.exists(path):
            return {"status": "error", "message": "រកមិនឃើញឯកសារ"}
        if os.name == "nt":
            subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", path])
        else:
            subprocess.Popen(["xdg-open", os.path.dirname(path)])
        return {"status": "success"}
    except Exception as e:
        return {"status": "error", "message": str(e)}

# ==========================================
# ផ្នែកបើកកម្មវិធី
# ==========================================
if __name__ == "__main__":
    print("កំពុងបើកដំណើរការ Tool Studio AI...")
    eel.start('index.html', size=(1300, 850), port=0)