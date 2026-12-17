"""
voice_clone.py — Clone Voice from Video (សម្រាប់ AI Dubber Pro Studio)
=====================================================================
មុខងារ ២ ជាន់៖

  ជាន់ទី ១ — Voice Match (ប្រើបានភ្លាម មិនត្រូវ Train)
      ស្តាប់សំឡេងតួអង្គក្នុងវីដេអូគំរូ -> បែងចែកអ្នកនិយាយ (Speaker Clustering)
      -> វាស់កម្ពស់សំឡេង (F0) និងពណ៌សំឡេង (LTAS)
      -> ផលិត Preset Edge-TTS + FX ដែលជិតបំផុតនឹងតួអង្គនោះ

ត្រូវការ៖ numpy, ffmpeg (តាម imageio_ffmpeg)។ មិនត្រូវការ Internet ទេ។
"""

import os
import re
import json
import wave
import subprocess

import numpy as np

# ==========================================
# ការកំណត់
# ==========================================
SR = 16000                      # Sample rate សម្រាប់វិភាគ
PROFILES_JSON = os.path.join("web", "voice_profiles.json")   # FX chain ផ្ទាល់ខ្លួន
BASELINE_JSON = os.path.join("web", "voice_baseline.json")   # ប្រវត្តិរូបសំឡេង Edge-TTS ដើម

# តំបន់ Frequency សម្រាប់វាស់ពណ៌សំឡេង
BANDS = [(80, 160), (160, 320), (320, 640), (640, 1280), (1280, 2560), (2560, 5000), (5000, 7800)]
REF_BAND = 3                    # 640-1280Hz ជាតំបន់យោង (0 dB)

MIN_SEG = 0.7                   # វិនាទី — ឃ្លាខ្លីជាងនេះមិនយក
MAX_GAP = 0.25                  # វិនាទី — ភ្ជាប់ឃ្លាដែលនៅជិតគ្នា


# ==========================================
# ឧបករណ៍ទូទៅ
# ==========================================
def _ffmpeg():
    try:
        import imageio_ffmpeg  # type: ignore
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return "ffmpeg"


def _run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="ignore")


def _load_mono(path, sr=SR):
    """ទាញសំឡេងជា Mono float32។ ត្រឡប់ None បើបរាជ័យ"""
    os.makedirs(os.path.join("web", "temp"), exist_ok=True)
    tmp = os.path.join("web", "temp", f"_vc_probe_{sr}.wav")
    r = _run([_ffmpeg(), "-y", "-i", path, "-vn", "-ac", "1", "-ar", str(sr), tmp])
    if r.returncode != 0 or not os.path.isfile(tmp):
        return None
    try:
        with wave.open(tmp, "rb") as w:
            raw = w.readframes(w.getnframes())
        return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


# ==========================================
# ១. វាស់កម្ពស់សំឡេង (F0) — កែកំហុស Octave
# ==========================================
def _f0_frame(fr, sr, fmin=70.0, fmax=400.0):
    lag_min, lag_max = int(sr / fmax), int(sr / fmin)
    n = len(fr)
    if n < lag_max + 2:
        return None
    fr = (fr - fr.mean()) * np.hanning(n)
    nfft = 1 << (2 * n - 1).bit_length()
    spec = np.fft.rfft(fr, nfft)
    ac = np.fft.irfft(spec * np.conj(spec))[: lag_max * 2 + 2]
    if ac[0] <= 0:
        return None
    ac = ac / ac[0]
    seg = ac[lag_min:lag_max + 1]
    pk = float(seg.max())
    if pk < 0.42:
        return None
    # យក Peak ដំបូង (Lag តូចបំផុត) ដែលឈានដល់ 85% នៃកំពូល
    idx = int(np.where(seg >= 0.85 * pk)[0][0])
    lag = lag_min + idx
    # កែកំហុស Octave ឡើងលើ៖ បើ Lag ទ្វេដងក៏ជាប់ខ្លាំងដែរ នោះ F0 ពិតគឺទាបជាងពាក់កណ្ដាល
    lag2 = lag * 2
    if lag2 < len(ac) and ac[lag2] >= 0.88 * ac[lag]:
        lag = lag2
    return sr / lag


def _frame_stats(x, sr, frame_s=0.04, hop_s=0.02):
    """ត្រឡប់ (times, rms, f0) សម្រាប់ Frame នីមួយៗ (f0 = 0 បើមិនមែនសំឡេងនិយាយ)"""
    frame, hop = int(frame_s * sr), int(hop_s * sr)
    times, rms, f0 = [], [], []
    for s in range(0, max(0, len(x) - frame), hop):
        fr = x[s:s + frame]
        r = float(np.sqrt(np.mean(fr ** 2)))
        times.append(s / sr)
        rms.append(r)
        f0.append(_f0_frame(fr, sr) or 0.0 if r > 0.012 else 0.0)
    return np.array(times), np.array(rms), np.array(f0)


# ==========================================
# ២. បែងចែកឃ្លា (VAD) និងវាស់ពណ៌សំឡេង
# ==========================================
def _voiced_segments(times, rms):
    thr = max(float(np.percentile(rms, 70)) * 0.22, 0.008)
    act = rms > thr
    segs, start = [], None
    gap_frames = int(MAX_GAP / 0.02)
    silence = 0
    for i, a in enumerate(act):
        if a:
            if start is None:
                start = i
            silence = 0
        elif start is not None:
            silence += 1
            if silence >= gap_frames:
                end = i - silence
                if (end - start) * 0.02 >= MIN_SEG:
                    segs.append((times[start], times[end]))
                start = None
    if start is not None and (len(act) - start) * 0.02 >= MIN_SEG:
        segs.append((times[start], times[-1]))
    return segs


def _ltas(x, sr):
    """ពណ៌សំឡេងជា dB ក្នុងតំបន់នីមួយៗ (យោងតាមតំបន់ 640-1280Hz)"""
    frame = int(0.04 * sr)
    hop = int(0.02 * sr)
    if len(x) < frame * 2:
        return None
    win = np.hanning(frame)
    nfft = 1 << (frame - 1).bit_length() + 1
    acc, cnt = None, 0
    for s in range(0, len(x) - frame, hop):
        fr = x[s:s + frame]
        if np.sqrt(np.mean(fr ** 2)) < 0.015:
            continue
        mag = np.abs(np.fft.rfft((fr - fr.mean()) * win, nfft))
        acc = mag if acc is None else acc + mag
        cnt += 1
    if not cnt:
        return None
    freqs = np.fft.rfftfreq(nfft, 1.0 / sr)
    spec = 20 * np.log10(acc / cnt + 1e-9)
    out = []
    for lo, hi in BANDS:
        m = (freqs >= lo) & (freqs < hi)
        out.append(float(spec[m].mean()) if m.any() else -90.0)
    ref = out[REF_BAND]
    return [round(v - ref, 2) for v in out]


def measure_profile(path):
    """វាស់ប្រវត្តិរូបសំឡេងនៃឯកសារមួយ -> {f0, ltas, syll_rate, speech_ratio}"""
    x = _load_mono(path)
    if x is None or len(x) < SR // 2:
        return None
    times, rms, f0 = _frame_stats(x, SR)
    voiced = f0[f0 > 0]
    if len(voiced) < 10:
        return None
    thr = max(float(np.percentile(rms, 70)) * 0.22, 0.008)
    act = rms > thr
    env = np.convolve(rms, np.ones(5) / 5, "same")
    d = np.diff(env)
    peaks = int(np.sum((d[:-1] > 0) & (d[1:] <= 0) & (env[1:-1] > thr)))
    speech_s = max(0.2, float(act.sum()) * 0.02)
    return {
        "f0": round(float(np.median(voiced)), 1),
        "f0_p25": round(float(np.percentile(voiced, 25)), 1),
        "f0_p75": round(float(np.percentile(voiced, 75)), 1),
        "ltas": _ltas(x, SR) or [0.0] * len(BANDS),
        "syll_rate": round(peaks / speech_s, 2),
        "speech_ratio": round(float(act.mean()), 2),
        "duration": round(len(x) / SR, 1),
    }


# ==========================================
# ៣. បែងចែកអ្នកនិយាយ (Speaker Clustering)
# ==========================================
def _kmeans(feat, k, iters=25, seed=0):
    rng = np.random.default_rng(seed)
    n = len(feat)
    if n <= k:
        return np.arange(n) % k
    # k-means++ (សាមញ្ញ)
    centers = [feat[rng.integers(n)]]
    for _ in range(k - 1):
        d = np.min([((feat - c) ** 2).sum(1) for c in centers], axis=0)
        p = d / (d.sum() + 1e-9)
        centers.append(feat[rng.choice(n, p=p)])
    C = np.array(centers)
    lab = np.zeros(n, dtype=int)
    for _ in range(iters):
        dist = ((feat[:, None, :] - C[None, :, :]) ** 2).sum(2)
        new = dist.argmin(1)
        if (new == lab).all():
            break
        lab = new
        for j in range(k):
            m = lab == j
            if m.any():
                C[j] = feat[m].mean(0)
    return lab


def _cluster_speakers(segfeat, max_k=4, force_k=0):
    """segfeat = array [[log2 f0, tilt, centroid], ...] (ធ្វើមាត្រដ្ឋានរួច)"""
    n = len(segfeat)
    if n < 4:
        return np.zeros(n, dtype=int), 1
    if force_k:
        k = max(1, min(force_k, min(max_k, n)))
        return _kmeans(segfeat, k), k

    best_lab, best_k, prev_within = np.zeros(n, dtype=int), 1, None
    for k in range(1, min(max_k, n) + 1):
        lab = _kmeans(segfeat, k) if k > 1 else np.zeros(n, dtype=int)
        within = 0.0
        for j in range(k):
            m = lab == j
            if m.any():
                within += float(((segfeat[m] - segfeat[m].mean(0)) ** 2).sum())
        if prev_within is None:
            prev_within = within
            continue
        # ទទួលយក k ថ្មី លុះត្រាតែបន្ថយការខ្ចាត់ខ្ចាយយ៉ាងតិច ៣០%
        if within < prev_within * 0.70:
            best_lab, best_k = lab, k
            prev_within = within
        else:
            break
    return best_lab, best_k


# ==========================================
# ៤. ផលិត Preset ឱ្យជិតនឹងសំឡេងគំរូ
# ==========================================
BASE_FEMALE = "km-KH-SreymomNeural"
BASE_MALE = "km-KH-PisethNeural"
GENDER_SPLIT = 168.0      # Hz


def _rate_from_syll(sr_syll):
    if sr_syll <= 0:
        return "-8%"
    if sr_syll < 4.2:
        return "-12%"
    if sr_syll < 5.2:
        return "-8%"
    if sr_syll < 6.2:
        return "-4%"
    return "+0%"


def _eq_chain(target_ltas, base_ltas, max_gain=5.0, min_gain=1.5):
    """ប្រៀបធៀបពណ៌សំឡេងគោលដៅនឹង Edge-TTS ដើម -> សង្វាក់ equalizer
    ចំណាំ៖ គ្មាន Echo/Reverb ទេ — Echo ជាមួយ Pitch-shift ធ្វើឱ្យសំឡេងឮទៅដូច "ត្បិតៗ"
    ព្រោះកន្សោមរលកកកិតគ្នា (constructive/destructive interference) កាន់តែធ្ងន់ធ្ងរ
    ពេលកម្ពស់សំឡេងត្រូវបានប្តូររួច"""
    parts = []
    for (lo, hi), t, b in zip(BANDS, target_ltas, base_ltas):
        g = float(np.clip(t - b, -max_gain, max_gain))
        if abs(g) < min_gain:
            continue
        f = int(round((lo * hi) ** 0.5))
        parts.append(f"equalizer=f={f}:t=q:w=1.1:g={g:.1f}")
    # បើតំបន់ខ្ពស់ស្រុតខ្លាំង បន្ថែម lowpass ឱ្យទន់
    if target_ltas[-1] - base_ltas[-1] < -6:
        parts.append("lowpass=f=7400")
    parts.append("acompressor=threshold=-20dB:ratio=2.5:attack=12:release=280")
    return ",".join(parts)


def build_preset(target, baselines, profile_id):
    """
    target    = measure_profile() នៃតួអង្គគំរូ
    baselines = {voice_name: measure_profile()} នៃសំឡេង Edge-TTS ដើម
    ត្រឡប់ (voice_spec, fx_chain, info)
    """
    base_name = BASE_FEMALE if target["f0"] >= GENDER_SPLIT else BASE_MALE
    base = baselines.get(base_name)
    if not base:
        # តម្លៃប៉ាន់ស្មាន បើមិនទាន់បាន Calibrate (សូមហៅ ensure_baselines() ជាមុន)
        base = {"f0": 205.0 if base_name == BASE_FEMALE else 118.0, "ltas": [0.0] * len(BANDS)}

    shift = float(np.clip(target["f0"] / max(60.0, base["f0"]), 0.90, 1.12))
    # បើគម្លាតតូច ប្រើ pitch របស់ edge-tts ជំនួស (រក្សាគុណភាពជាង)
    pitch_hz = 0
    if 0.97 <= shift <= 1.03:
        pitch_hz = int(round((target["f0"] - base["f0"]) / 2.0))
        pitch_hz = int(np.clip(pitch_hz, -12, 12))
        shift = 1.0

    fx = _eq_chain(target["ltas"], base["ltas"])
    spec = (f"{base_name}|rate={_rate_from_syll(target['syll_rate'])}"
            f"|pitch={pitch_hz:+d}Hz|shift={shift:.3f}|fx={profile_id}")
    info = {
        "base_voice": base_name,
        "gender": "Female" if base_name == BASE_FEMALE else "Male",
        "target_f0": target["f0"],
        "base_f0": base["f0"],
        "shift": round(shift, 3),
        "pitch": pitch_hz,
    }
    return spec, fx, info


# ==========================================
# ៥. ឃ្លាំង FX Profile (រក្សាទុកក្នុង web/voice_profiles.json)
# ==========================================
def load_profiles():
    try:
        with open(PROFILES_JSON, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_profile(profile_id, chain):
    data = load_profiles()
    data[profile_id] = chain
    os.makedirs(os.path.dirname(PROFILES_JSON), exist_ok=True)
    with open(PROFILES_JSON, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    return data


def load_baselines():
    try:
        with open(BASELINE_JSON, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_baselines(data):
    os.makedirs(os.path.dirname(BASELINE_JSON), exist_ok=True)
    with open(BASELINE_JSON, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


# ==========================================
# ៧. មុខងារមេ — វិភាគសំឡេងតួអង្គទាំងអស់ក្នុងវីដេអូគំរូ
# ==========================================
def analyze_speakers(vocals_path, job="ref", max_speakers=4, force_k=0,
                     baselines=None, keep_reference_clips=False):
    """
    vocals_path = ឯកសារសំឡេងតួអង្គសុទ្ធ (vocals.wav ពី Demucs)
    ត្រឡប់បញ្ជីតួអង្គ ព្រមទាំង Edge-TTS preset និង reference clip បើបានស្នើ
    """
    x = _load_mono(vocals_path)
    if x is None or len(x) < SR:
        return {"status": "error", "message": "មិនអាចអានសំឡេងបានទេ"}

    times, rms, f0 = _frame_stats(x, SR)
    segs = _voiced_segments(times, rms)
    if not segs:
        return {"status": "error", "message": "រកមិនឃើញសំឡេងនិយាយក្នុងឯកសារនេះទេ"}

    # លក្ខណៈពិសេសរបស់ឃ្លានីមួយៗ
    feats, keep = [], []
    for a, b in segs:
        i0, i1 = int(a / 0.02), int(b / 0.02)
        v = f0[i0:i1]
        v = v[v > 0]
        if len(v) < 6:
            continue
        chunk = x[int(a * SR):int(b * SR)]
        lt = _ltas(chunk, SR)
        if lt is None:
            continue
        tilt = lt[5] - lt[1]                    # ខ្ពស់ ដក ទាប = ភាពស្រួច
        body = lt[2] - lt[4]                    # សាច់សំឡេង
        feats.append([np.log2(np.median(v)), tilt / 6.0, body / 6.0])
        keep.append((a, b, float(np.median(v))))

    if len(feats) < 2:
        return {"status": "error", "message": "ឃ្លាសំឡេងតិចពេក មិនអាចវិភាគបានទេ"}

    F = np.array(feats, dtype=np.float64)
    F = (F - F.mean(0)) / (F.std(0) + 1e-6)
    labels, k = _cluster_speakers(F, max_k=max_speakers, force_k=force_k)

    baselines = baselines or load_baselines()
    speakers = []
    for j in range(k):
        idx = [i for i, l in enumerate(labels) if l == j]
        if not idx:
            continue
        sp_segs = [(keep[i][0], keep[i][1]) for i in idx]
        total_s = sum(b - a for a, b in sp_segs)
        med_f0 = float(np.median([keep[i][2] for i in idx]))

        # វាស់ប្រវត្តិរូបពីឃ្លាវែងជាងគេ ៣០ វិនាទី របស់តួអង្គនេះ
        merged = os.path.join("web", "temp", f"_vc_spk{j}.wav")
        _concat_segments(vocals_path, sp_segs, merged, limit=45.0)
        prof = measure_profile(merged) if os.path.isfile(merged) else None
        if prof is None:
            prof = {"f0": med_f0, "ltas": [0.0] * len(BANDS), "syll_rate": 5.0}

        # សុវត្ថិភាព៖ F0 ខ្ពស់ហួសហេតុ = ភ្លេងលាយ ឬកំហុស Octave
        warn = ""
        if prof["f0"] > 285:
            warn = ("កម្ពស់សំឡេងវាស់បាន %.0fHz ខ្ពស់ខុសធម្មតា — ប្រហែលនៅមានភ្លេងលាយ "
                    "ឬជាសំឡេងច្រៀង។ សូមប្រាកដថាបានប្រើ vocals.wav ពី Extract BGM") % prof["f0"]
        elif prof["f0"] < 80:
            warn = "កម្ពស់សំឡេងទាបខុសធម្មតា — លទ្ធផលអាចមិនត្រឹមត្រូវ"

        gender = "Female" if prof["f0"] >= GENDER_SPLIT else "Male"
        name = f"Actor {j + 1}"   # Sequential តាម Cluster (Actor 1, Actor 2 ...)
        pid = "clone_" + re.sub(r"[^\w]", "_", f"{job}_{name}").lower()

        spec, fx, info = build_preset(prof, baselines, pid)
        save_profile(pid, fx)
        if not warn and abs(info["shift"] - 1.0) > 0.18:
            warn = (f"កម្ពស់សំឡេងខុសពីសំឡេងគោល (Piseth/Sreymom) ច្រើន (shift={info['shift']:.2f}) — "
                    f"Voice FX នៅតែប្រើបាន ប៉ុន្តែអាចមិនស្រដៀងសំឡេងដើមពេញលេញ")

        speakers.append({
            "name": name,
            "gender": gender,
            "lines": int(len(idx)),
            "speech_minutes": round(float(total_s) / 60.0, 1),
            "f0": round(float(prof["f0"]), 1),
            "syll_rate": prof.get("syll_rate"),
            "warning": warn,
            "voice_spec": spec,
            "fx_id": pid,
            "info": info,
            "sample_start": round(float(sp_segs[0][0]), 2),
        })

        if keep_reference_clips and os.path.isfile(merged):
            speakers[-1]["_reference_clip"] = merged   # Caller (VoxCPM) លុបចោលក្រោយប្រើ
        else:
            try:
                os.remove(merged)
            except OSError:
                pass

    speakers.sort(key=lambda s: -s["speech_minutes"])
    return {"status": "success", "speakers": speakers, "segments": int(len(keep))}


def _concat_segments(src, segs, out_path, limit=45.0):
    """ភ្ជាប់ឃ្លារបស់តួអង្គមួយជាឯកសារតែមួយ (សម្រាប់វាស់ប្រវត្តិរូប)"""
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    picked, total = [], 0.0
    for a, b in sorted(segs, key=lambda s: -(s[1] - s[0])):
        picked.append((a, b))
        total += b - a
        if total >= limit:
            break
    if not picked:
        return False
    parts = "+".join(f"between(t,{a:.3f},{b:.3f})" for a, b in picked)
    r = _run([_ffmpeg(), "-y", "-i", src, "-vn", "-ac", "1", "-ar", str(SR),
              "-af", f"aselect='{parts}',asetpts=N/SR/TB", out_path])
    return r.returncode == 0 and os.path.isfile(out_path)

