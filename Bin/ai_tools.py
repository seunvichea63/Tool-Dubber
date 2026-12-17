"""
ai_tools.py — AI script generator + Auto subtitle (Whisper)

១. AI Script — ប្រើ Anthropic Claude API ជួយសរសេរ script សម្រាយរឿង
   ត្រូវការ API key (set ជា environment variable ANTHROPIC_API_KEY
   ឬ បញ្ចូលក្នុង app)

២. Auto Subtitle — ប្រើ Whisper បម្លែងសំឡេង → អក្សរ → .srt file
   ប្រើ faster-whisper (លឿន) បើមាន, បើអត់ ប្រើ openai-whisper
"""

import os
import json
import subprocess
import urllib.request


# ============================================================
# ផ្នែក ១: AI Script Generator
# ============================================================
def generate_script(topic, style="សម្រាយរឿង", length="មធ្យម",
                    language="ខ្មែរ", api_key=None):
    """
    បង្កើត script សម្រាយ/និទាន ដោយប្រើ Claude API

    topic: ប្រធានបទ ឬ សង្ខេបរឿង
    style: 'សម្រាយរឿង', 'review', 'និទាន', 'news recap'
    length: 'ខ្លី' (~150 ពាក្យ), 'មធ្យម' (~300), 'វែង' (~600)
    """
    api_key = api_key or os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        return {"ok": False, "message": "មិនមាន API key — សូមបញ្ចូល ANTHROPIC_API_KEY"}

    length_map = {"ខ្លី": "ប្រហែល 150 ពាក្យ", "មធ្យម": "ប្រហែល 300 ពាក្យ",
                  "វែង": "ប្រហែល 600 ពាក្យ"}
    word_guide = length_map.get(length, "ប្រហែល 300 ពាក្យ")

    prompt = f"""សូមសរសេរ script សម្រាប់ voiceover វីដេអូ {style} ជាភាសា{language}។
ប្រធានបទ៖ {topic}
ប្រវែង៖ {word_guide}

លក្ខខណ្ឌ៖
- សរសេរសម្រាប់និយាយ (voiceover) — ធម្មជាតិ ងាយស្ដាប់
- មាន hook ទាក់ទាញនៅដើម
- បែងចែកជាកថាខណ្ឌ ងាយសម្រាប់ថត
- កុំដាក់ stage direction ឬ label — គ្រាន់តែ script សុទ្ធ

សូមផ្ដល់តែ script ប៉ុណ្ណោះ។"""

    payload = {
        "model": "claude-sonnet-4-6",
        "max_tokens": 2000,
        "messages": [{"role": "user", "content": prompt}]
    }

    try:
        req = urllib.request.Request(
            "https://api.anthropic.com/v1/messages",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
            },
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        text = "".join(
            block.get("text", "") for block in data.get("content", [])
            if block.get("type") == "text"
        )
        return {"ok": True, "script": text.strip(), "message": "ជោគជ័យ"}
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "ignore")
        return {"ok": False, "message": f"API error {e.code}: {body[:200]}"}
    except Exception as e:
        return {"ok": False, "message": str(e)}


# ============================================================
# ផ្នែក ២: Auto Subtitle (Whisper)
# ============================================================
def _format_timestamp(seconds):
    """បម្លែងវិនាទី → format .srt (00:00:00,000)"""
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    ms = int((seconds - int(seconds)) * 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def transcribe_to_srt(media_path, srt_output, model_size="base",
                      language=None, progress_cb=None):
    """
    បម្លែងសំឡេង/វីដេអូ → subtitle .srt ដោយ Whisper

    model_size: 'tiny','base','small','medium','large'
                (ធំ = ត្រឹមត្រូវជាង តែយឺត)
    language: 'km' (ខ្មែរ), 'en', None (auto-detect)
    """
    def log(msg):
        if progress_cb:
            progress_cb(msg)

    # សាកល្បង faster-whisper មុន (លឿនជាង)
    try:
        from faster_whisper import WhisperModel
        log("⏳ កំពុង load faster-whisper...")
        model = WhisperModel(model_size, device="cpu", compute_type="int8")
        log("⏳ កំពុង transcribe...")
        segments, info = model.transcribe(media_path, language=language)
        _write_srt_faster(segments, srt_output, log)
        return {"ok": True, "message": f"ជោគជ័យ — subtitle: {srt_output}",
                "srt": srt_output}
    except ImportError:
        pass  # ងាកទៅ openai-whisper

    try:
        import whisper
        log("⏳ កំពុង load openai-whisper...")
        model = whisper.load_model(model_size)
        log("⏳ កំពុង transcribe...")
        result = model.transcribe(media_path, language=language)
        _write_srt_openai(result["segments"], srt_output)
        return {"ok": True, "message": f"ជោគជ័យ — subtitle: {srt_output}",
                "srt": srt_output}
    except ImportError:
        return {"ok": False,
                "message": "មិនមាន Whisper — សូម: pip install faster-whisper"}
    except Exception as e:
        return {"ok": False, "message": str(e)}


def _write_srt_faster(segments, out_path, log):
    with open(out_path, "w", encoding="utf-8") as f:
        for i, seg in enumerate(segments, 1):
            f.write(f"{i}\n")
            f.write(f"{_format_timestamp(seg.start)} --> "
                    f"{_format_timestamp(seg.end)}\n")
            f.write(f"{seg.text.strip()}\n\n")
            log(f"  segment {i}: {seg.text.strip()[:40]}")


def _write_srt_openai(segments, out_path):
    with open(out_path, "w", encoding="utf-8") as f:
        for i, seg in enumerate(segments, 1):
            f.write(f"{i}\n")
            f.write(f"{_format_timestamp(seg['start'])} --> "
                    f"{_format_timestamp(seg['end'])}\n")
            f.write(f"{seg['text'].strip()}\n\n")


def check_whisper_installed():
    """ពិនិត្យថា Whisper មាន install ឬអត់"""
    try:
        import faster_whisper
        return "faster-whisper"
    except ImportError:
        pass
    try:
        import whisper
        return "openai-whisper"
    except ImportError:
        return None
