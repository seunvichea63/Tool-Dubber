"""
VoxCPM2 Cloud TTS Server
រត់លើ GPU 16–24GB (Colab/Kaggle free ឬ RunPod/Vast)
"""
from __future__ import annotations
import os, io, tempfile, traceback
from pathlib import Path

from fastapi import FastAPI, File, Form, UploadFile, HTTPException, Header
from fastapi.responses import Response
import uvicorn

# ===== VoxCPM =====
try:
    from voxcpm import VoxCPM
    _model = None
except Exception as e:
    raise SystemExit(f"VoxCPM import failed: {e}")

API_KEY = os.environ.get("VOXCPM_API_KEY", "change-me-please")
HOST = os.environ.get("VOXCPM_HOST", "0.0.0.0")
PORT = int(os.environ.get("VOXCPM_PORT", "7860"))
FAST_STEPS = int(os.environ.get("VOXCPM_FAST_STEPS", "4"))
QUALITY_STEPS = int(os.environ.get("VOXCPM_QUALITY_STEPS", "8"))

app = FastAPI(title="VoxCPM2 Cloud TTS")

def _get_model():
    global _model
    if _model is None:
        print("[Server] Loading VoxCPM2...")
        try:
            _model = VoxCPM.from_pretrained("openbmb/VoxCPM-0.5B", load_denoiser=False)
        except TypeError:
            _model = VoxCPM.from_pretrained("openbmb/VoxCPM-0.5B")
        print("[Server] VoxCPM2 ready")
    return _model

def _check_key(x_api_key: str | None):
    if API_KEY and API_KEY != "change-me-please":
        if not x_api_key or x_api_key != API_KEY:
            raise HTTPException(401, "Invalid API key")

@app.get("/health")
def health():
    return {"status": "ok", "model_loaded": _model is not None}

@app.post("/synthesize")
async def synthesize(
    text: str = Form(...),
    emotion: str = Form("neutral"),
    intensity: str = Form("normal"),
    voice_style: str = Form(""),
    voice_design: str = Form(""),
    fast: bool = Form(False),
    ref_audio: UploadFile | None = File(None),
    x_api_key: str | None = Header(None),
):
    """
    text          : អត្ថបទខ្មែរ (ឬ styled text រួច)
    emotion       : neutral/happy/sad/angry/...
    intensity     : soft/normal/strong
    voice_style   : optional style string
    voice_design  : natural-language voice description for no-reference synthesis
    fast          : True = fewer steps
    ref_audio     : optional reference WAV (Base Voice)
    """
    _check_key(x_api_key)

    if not text.strip():
        raise HTTPException(400, "Empty text")

    if ref_audio is None and not voice_design.strip():
        raise HTTPException(400, "A reference audio or voice design description is required")
    if ref_audio is None and voice_design.strip() and not text.lstrip().startswith("("):
        text = f"({voice_design.strip()[:180]}) {text}"

    ref_path = None
    out_path = None
    try:
        if ref_audio is not None:
            suffix = Path(ref_audio.filename or "ref.wav").suffix or ".wav"
            with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
                tmp.write(await ref_audio.read())
                ref_path = tmp.name

        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
            out_path = tmp.name

        model = _get_model()
        steps = FAST_STEPS if fast else QUALITY_STEPS

        generate_kwargs = {"text": text, "inference_timesteps": steps}
        if ref_path:
            generate_kwargs["reference_wav_path"] = ref_path
            try:
                wav = model.generate(**generate_kwargs)
            except TypeError:
                generate_kwargs.pop("reference_wav_path")
                generate_kwargs["prompt_wav_path"] = ref_path
                try:
                    wav = model.generate(**generate_kwargs)
                except TypeError:
                    wav = model.generate(text, ref_path)
        else:
            try:
                wav = model.generate(**generate_kwargs)
            except TypeError:
                wav = model.generate(text)

        import soundfile as sf
        import numpy as np
        sr = int(getattr(getattr(model, "tts_model", None), "sample_rate", 44100) or 44100)
        if hasattr(wav, "cpu"):
            wav = wav.cpu().numpy()
        wav = np.asarray(wav).squeeze()
        sf.write(out_path, wav, sr, subtype="PCM_16")

        data = Path(out_path).read_bytes()
        if len(data) < 1000:
            raise HTTPException(500, "Empty waveform")
        return Response(content=data, media_type="audio/wav")
    except HTTPException:
        raise
    except Exception as e:
        print(traceback.format_exc())
        raise HTTPException(500, str(e)[:400])
    finally:
        for p in (ref_path, out_path):
            if not p:
                continue
            try:
                os.remove(p)
            except OSError:
                pass

if __name__ == "__main__":
    _get_model()  # preload
    uvicorn.run(app, host=HOST, port=PORT)

