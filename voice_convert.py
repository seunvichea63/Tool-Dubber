"""VoxCPM2 zero-shot TTS for AI Dubber Pro Studio.

Compatibility goals:
- Preserve the legacy API: is_available, availability_error, current_device,
  preload, unload_model, save_reference_clip, synthesize(text, ref, out, style_control=None, fast=False).
- Reference cloning uses a WAV (not a separately computed speaker embedding); Voice Design can omit it.
- Emotion and Voice Style are prompt instructions; Khmer text remains unchanged.
- Keep VRAM use conservative and retry low-step inference after CUDA OOM.

Optional environment variables:
  VOXCPM_DEVICE=auto|cuda|cpu (default auto)
  VOXCPM_FAST_STEPS=4       (default 4)
  VOXCPM_QUALITY_STEPS=8    (default 8)
  VOXCPM_CPU_FALLBACK=1     (default 1)
"""
from __future__ import annotations
import os, gc, re, shutil, subprocess, traceback, threading
from pathlib import Path

try:
    from voxcpm import VoxCPM
    _VOXCPM_AVAILABLE = True
    _IMPORT_ERROR = ""
except Exception as exc:
    VoxCPM = None
    _VOXCPM_AVAILABLE = False
    _IMPORT_ERROR = str(exc)

_vox_model = None
_vox_device = None
_model_lock = threading.RLock()
_gen_lock = threading.Lock()

_EMOTION_INSTRUCTIONS = {
    "neutral": "用自然平稳的语气说话，咬字清晰，语速中等，情绪自然克制",
    "happy": "用开心温暖的语气说话，带一点笑意，语调轻快上扬，但不要夸张，咬字清晰",
    "sad": "用悲伤低落的语气说话，声音柔和低沉，语速稍慢，句尾自然下沉，仍然清晰",
    "angry": "用愤怒而坚定的语气说话，重点词更有力，语速稍快，保持清楚，不要破音",
    "fearful": "用紧张害怕的语气说话，声音略微发颤，节奏急一些但仍要清楚",
    "surprised": "用惊讶的语气说话，语调明显上扬，节奏灵活，发音清楚",
    "romantic": "用温柔深情的语气说话，轻柔、亲近、语速稍慢，情感细腻而自然",
    "whisper": "用轻声耳语的方式说话，气息轻柔，但每个词仍然要听清",
    "shouting": "用有力的大声呼喊语气说话，情绪强烈、重点清楚，不要刺耳或破音",
    "disgusted": "用冷淡嫌弃的语气说话，表达不耐烦和不屑，但咬字清楚",
}
_VOICE_STYLES = {
    "natural": "用自然真实的口语表达，语气放松，发音清晰，不要夸张",
    "conversational": "像日常聊天一样自然亲切，语气灵活，发音清楚",
    "narration": "用清晰稳定的旁白语气说话，节奏平稳，句尾自然收住",
    "cinematic": "用有感染力的电影配音语气说话，情绪细腻，停顿自然，不要过度表演",
    "news": "用专业新闻播报的语气说话，清晰稳重，节奏均匀",
    "gentle": "用柔和温暖的语气说话，声音放松，语速稍慢，发音清楚",
    "energetic": "用有活力的语气说话，节奏轻快，语调灵动，发音清楚",
    "serious": "用认真严肃的语气说话，语调稳重，重点清楚，不要夸张",
}


def is_available():
    return _VOXCPM_AVAILABLE


def availability_error():
    if _VOXCPM_AVAILABLE:
        return ""
    return "មិនអាច Import voxcpm បានទេ (pip install voxcpm)" + (f" — {_IMPORT_ERROR}" if _IMPORT_ERROR else "")


def current_device():
    return _vox_device or "មិនទាន់ Load"


def _torch():
    try:
        import torch
        return torch
    except Exception:
        return None


def _cuda_empty():
    torch = _torch()
    try:
        if torch and torch.cuda.is_available():
            torch.cuda.empty_cache()
            try:
                torch.cuda.ipc_collect()
            except Exception:
                pass
    except Exception:
        pass
    gc.collect()


def _is_oom(err):
    s = str(err).lower()
    return "out of memory" in s or ("cuda" in s and "memory" in s)


def _device_preference():
    pref = os.getenv("VOXCPM_DEVICE", "auto").strip().lower()
    return pref if pref in {"auto", "cuda", "cpu"} else "auto"


def _find_cached_model_snapshot():
    from huggingface_hub import scan_cache_dir

    cache_info = scan_cache_dir()
    repo = next((item for item in cache_info.repos if item.repo_id == "openbmb/VoxCPM2"), None)
    if repo is None:
        return None

    required_files = {"config.json", "audiovae.pth", "model.safetensors"}
    revisions = sorted(repo.revisions, key=lambda item: item.last_modified, reverse=True)
    for revision in revisions:
        files = {item.file_name: item for item in revision.files}
        if not required_files.issubset(files):
            continue

        snapshot = Path(revision.snapshot_path)
        complete = True
        for name in required_files:
            path = snapshot / name
            expected_size = files[name].size_on_disk
            if not path.is_file() or path.stat().st_size != expected_size:
                complete = False
                break
        if complete:
            print(f"[VoxCPM2] Using complete cached snapshot {revision.commit_hash}.")
            return str(snapshot)
    return None


def _resolve_model_snapshot():
    cached_path = _find_cached_model_snapshot()
    if cached_path:
        return cached_path

    from huggingface_hub import snapshot_download

    print("[VoxCPM2] No complete local snapshot found; downloading the model once...")
    return snapshot_download("openbmb/VoxCPM2")


def _load_on(device, model_path):
    # Use torch.device context for CPU fallback (compatible with the original loader).
    # Keep the known-compatible VoxCPM2 arguments and avoid loading the denoiser.
    torch = _torch()
    try:
        if torch is not None:
            with torch.device(device):
                try:
                    return VoxCPM.from_pretrained(model_path, load_denoiser=False)
                except TypeError:
                    return VoxCPM.from_pretrained(model_path)
        try:
            return VoxCPM.from_pretrained(model_path, load_denoiser=False)
        except TypeError:
            return VoxCPM.from_pretrained(model_path)
    except Exception:
        raise


def _get_model(force_reload=False):
    global _vox_model, _vox_device
    if not _VOXCPM_AVAILABLE:
        return None
    with _model_lock:
        if _vox_model is not None and not force_reload:
            return _vox_model
        if force_reload:
            _vox_model = None
            _vox_device = None
            _cuda_empty()
        torch = _torch()
        pref = _device_preference()
        can_cuda = bool(torch and torch.cuda.is_available() and pref != "cpu")
        attempts = (["cuda", "cpu"] if can_cuda and pref == "auto" else
                    ["cuda"] if can_cuda and pref == "cuda" else ["cpu"])
        try:
            model_path = _resolve_model_snapshot()
        except Exception as exc:
            print(f"[VoxCPM2] Could not resolve a complete model snapshot: {exc}")
            return None

        last_err = None
        for device in attempts:
            try:
                _cuda_empty()
                print(f"[VoxCPM2] Loading model (preferred device={device}; denoiser disabled)...")
                model = _load_on(device, model_path)
                # VoxCPM versions differ in how they place model weights. This records the
                # selected inference mode without assuming a .to() API that may not exist.
                _vox_model, _vox_device = model, device
                if device == "cuda" and torch:
                    try:
                        free_b, total_b = torch.cuda.mem_get_info()
                        print(f"[VoxCPM2] CUDA ready; free={free_b/1024**3:.2f} GiB / total={total_b/1024**3:.2f} GiB")
                    except Exception:
                        pass
                print(f"[VoxCPM2] Model ready on {device}.")
                return _vox_model
            except Exception as exc:
                last_err = exc
                print(f"[VoxCPM2] Load on {device} failed: {exc}")
                _vox_model = None
                _vox_device = None
                _cuda_empty()
        if last_err:
            print("[VoxCPM2] All model loading attempts failed.\n" + traceback.format_exc())
        return None


def preload():
    """Load once, only when user starts a VoxCPM task (avoid taking VRAM at app startup)."""
    return _get_model() is not None


def unload_model():
    """Release model references and cached CUDA allocations; safe to call repeatedly."""
    global _vox_model, _vox_device
    with _model_lock:
        _vox_model = None
        _vox_device = None
        _cuda_empty()
    print("[VoxCPM2] Model unloaded; unused VRAM cache cleared.")


def save_reference_clip(job, speaker_name, clip_path):
    """Create a mono 16 kHz reference WAV, capped at 12 seconds, for Base Voice."""
    if not os.path.isfile(clip_path):
        raise FileNotFoundError(f"Reference clip not found: {clip_path}")
    safe_job = re.sub(r"[^\w-]", "_", str(job or "voice"))[:60] or "voice"
    safe_speaker = re.sub(r"[^\w-]", "_", str(speaker_name or "speaker"))[:60] or "speaker"
    out_dir = Path("web") / "voice_embeddings" / safe_job
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{safe_speaker}.wav"
    # Prefer imageio-ffmpeg if installed, then system ffmpeg.
    ffmpeg = None
    try:
        import imageio_ffmpeg
        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("រកមិនឃើញ FFmpeg សម្រាប់រៀបចំ Base Voice reference")
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(clip_path),
           "-t", "12", "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(out_path)]
    result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="ignore")
    if result.returncode != 0 or not out_path.is_file() or out_path.stat().st_size < 1000:
        try:
            out_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise RuntimeError("បម្លែង Base Voice reference បរាជ័យ: " + (result.stderr[-500:] if result.stderr else "FFmpeg error"))
    return str(out_path)


def _build_final_text(text, style_control=None, voice_style=None):
    clean = str(text or "").strip()
    if not clean:
        return clean
    # studio.py already sends a composed prompt like (emotion instruction) Khmer text.
    # Do not double-prefix it.
    if clean.startswith("(") and ")" in clean[:400]:
        return clean
    emotion = str(style_control or "neutral").strip().lower()
    instruction = _EMOTION_INSTRUCTIONS.get(emotion)
    style = str(voice_style or "natural").strip()
    style_instruction = _VOICE_STYLES.get(style.lower())
    if not style_instruction and style.lower() not in ("", "natural"):
        style_instruction = re.sub(r"[()\r\n]+", " ", style)[:180].strip()
    pieces = [x for x in (instruction, style_instruction) if x]
    return f"({'，'.join(pieces)}){clean}" if pieces else clean


def _postprocess_output(path):
    """Apply conservative cleanup only (low rumble cut, tiny fade, peak limiting).

    Never changes pitch or tempo; if FFmpeg is unavailable/fails, keep original WAV.
    """
    path = Path(path)
    ffmpeg = None
    try:
        import imageio_ffmpeg
        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not path.is_file():
        return False
    tmp = path.with_name(path.stem + "_clean_tmp.wav")
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", str(path),
           "-af", "highpass=f=65,alimiter=limit=0.97,afade=t=in:st=0:d=0.008",
           "-ac", "1", "-c:a", "pcm_s16le", str(tmp)]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="ignore")
        if result.returncode == 0 and tmp.is_file() and tmp.stat().st_size > 1000:
            os.replace(tmp, path)
            return True
    except Exception as exc:
        print(f"[VoxCPM2] Optional post-processing skipped: {exc}")
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
    return False


def synthesize(text, reference_wav_path, out_path, style_control=None, fast=False, voice_style=None):
    """Synthesize speech from a reference voice, or design a new voice from prompt text.

    Legacy positional signature remains valid. ``style_control`` accepts an emotion key;
    ``voice_style`` accepts a preset (natural/conversational/narration/cinematic/news/
    gentle/energetic/serious) or a short custom instruction. A missing reference selects
    VoxCPM's no-reference voice-design path.
    """
    if not _VOXCPM_AVAILABLE:
        print(f"[VoxCPM2] {availability_error()}")
        return False
    ref = str(reference_wav_path or "")
    if ref and not os.path.isfile(ref):
        print(f"[VoxCPM2] Base Voice reference not found: {ref}")
        return False
    final_text = _build_final_text(text, style_control, voice_style)
    if not final_text:
        print("[VoxCPM2] Empty input text.")
        return False
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    torch = _torch()
    fast_steps = max(2, int(os.getenv("VOXCPM_FAST_STEPS", "4")))
    quality_steps = max(fast_steps, int(os.getenv("VOXCPM_QUALITY_STEPS", "8")))
    steps = fast_steps if fast else quality_steps
    try:
        import soundfile as sf
    except Exception as exc:
        print(f"[VoxCPM2] soundfile is required: {exc}")
        return False

    def _generate(model, n_steps):
        kwargs = dict(
            text=final_text,
            cfg_value=2.5 if final_text.startswith("(") else 2.0,
            inference_timesteps=n_steps,
        )
        if ref:
            kwargs["reference_wav_path"] = ref
        # Serialize generation because one model instance should not be used concurrently.
        with _gen_lock:
            if _vox_device == "cuda" and torch:
                try:
                    with torch.inference_mode():
                        return model.generate(**kwargs)
                except TypeError:
                    # Some model releases don't support a subset of kwargs; only retry
                    # without cfg_value if that is the incompatible argument.
                    kwargs.pop("cfg_value", None)
                    with torch.inference_mode():
                        return model.generate(**kwargs)
            if torch:
                with torch.inference_mode():
                    return model.generate(**kwargs)
            return model.generate(**kwargs)

    with _model_lock:
        model = _get_model()
        if model is None:
            return False
        try:
            print(f"[VoxCPM2] device={_vox_device}, steps={steps}, fast={fast}, chars={len(final_text)}")
            _cuda_empty()
            wav = _generate(model, steps)
        except Exception as exc:
            if not _is_oom(exc):
                print(f"[VoxCPM2] Generate failed: {exc}\n{traceback.format_exc()}")
                _cuda_empty()
                return False
            # Preserve reasonable speech quality on small GPUs: if a quality run
            # OOMs, reduce in smaller steps first instead of immediately dropping to 2.
            retry_steps = max(2, min(6, steps - 2))
            print(f"[VoxCPM2] CUDA OOM; clearing cache and retrying with {retry_steps} steps...")
            _cuda_empty()
            try:
                wav = _generate(model, retry_steps)
            except Exception as retry_exc:
                if _is_oom(retry_exc) and _vox_device == "cuda" and os.getenv("VOXCPM_CPU_FALLBACK", "1") == "1":
                    print("[VoxCPM2] GPU still out of memory; releasing GPU model and retrying on CPU (slower).")
                    unload_model()
                    os.environ["VOXCPM_DEVICE"] = "cpu"
                    model = _get_model(force_reload=True)
                    if model is None:
                        return False
                    try:
                        wav = _generate(model, max(4, retry_steps))
                    except Exception as cpu_exc:
                        print(f"[VoxCPM2] CPU fallback failed: {cpu_exc}")
                        _cuda_empty()
                        return False
                else:
                    print(f"[VoxCPM2] Retry failed: {retry_exc}")
                    _cuda_empty()
                    return False
        try:
            if hasattr(wav, "detach"):
                wav = wav.detach().float().cpu().numpy()
            # VoxCPM generally returns a mono array; normalize only shape, not loudness.
            import numpy as np
            wav = np.asarray(wav).squeeze()
            if wav.ndim > 1:
                wav = wav.reshape(-1)
            if wav.size < 100:
                print("[VoxCPM2] Model returned an empty/too-short waveform.")
                return False
            sample_rate = int(getattr(getattr(model, "tts_model", None), "sample_rate", 44100) or 44100)
            sf.write(str(out), wav, sample_rate, subtype="PCM_16")
            ok = out.is_file() and out.stat().st_size > 1000
            if ok:
                _postprocess_output(out)  # safe cleanup only; no pitch/tempo processing
            print(f"[VoxCPM2] {'Success' if ok else 'Output validation failed'}: {out}")
            return ok
        except Exception as exc:
            print(f"[VoxCPM2] Saving output failed: {exc}\n{traceback.format_exc()}")
            return False
        finally:
            _cuda_empty()


# Legacy OpenVoice hooks used by older studio.py builds. VoxCPM2 is a TTS engine, not
# OpenVoice tone-color conversion; return a clean fallback instead of raising AttributeError.
def get_source_se(*args, **kwargs):
    return None

def get_target_se_from_path(*args, **kwargs):
    return None

def convert(*args, **kwargs):
    return False
