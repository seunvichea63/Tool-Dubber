# Video Studio Pro — សេចក្ដីណែនាំ

ឧបករណ៍ desktop (Windows) សម្រាប់ធ្វើ video **content ដើមផ្ទាល់ខ្លួន** ដោយ UI ស្អាងបែប professional។

---

## ⚖️ ការប្រើប្រាស់ស្របច្បាប់

ឧបករណ៍នេះសម្រាប់ធ្វើ **content ដើម** ដែលអ្នកមានសិទ្ធិ៖
- ✅ សំឡេង voiceover ផ្ទាល់ខ្លួន (បងប្អូនអ្នកថត)
- ✅ រូបភាព/clips ដែលមាន license (Pexels, Pixabay, Creative Commons)
- ✅ footage ដែលអ្នកថតផ្ទាល់

❌ **កុំ** យកវីដេអូ/footage របស់អ្នកដទៃ (download ពី YouTube/FB/TikTok គេ) មក re-upload រកលុយ — បំពាន copyright, account ban, monetize មិនបាន។

---

## 📂 File ក្នុង project

| File | តួនាទី |
|------|--------|
| `studio.py` | **App មេ (run នេះ)** — UI Pro ពេញលេញ |
| `engine.py` | core FFmpeg (merge, trim, convert, watermark, subtitle, slideshow) |
| `ai_tools.py` | AI script (Claude API) + Auto subtitle (Whisper) |
| `timeline_widget.py` | Timeline drag-drop |
| `app.py` | UI សាមញ្ញ (backup) |
| `build.bat` | build ទៅ .exe |

---

## 🎯 មុខងារ (Features)

### មុខងារកែវីដេអូ
- **🎙 Voiceover** — បញ្ចូលសំឡេងបងប្អូនអ្នកចូលវីដេអូ
- **🔗 Merge** — បន្ត clips ច្រើនជាប់គ្នា
- **🖼 Slideshow** — បង្កើត video ពីរូបភាព + voiceover
- **✂ កាត់ត (Trim)** — កាត់វីដេអូតាមពេលវេលា
- **⚙ Convert** — ប្ដូរ resolution/format

### មុខងារ AI / កម្រិតខ្ពស់ (ថ្មី!)
- **✨ AI Script** — Claude ជួយសរសេរ script សម្រាយ/និទាន (ត្រូវការ API key)
- **💬 Auto Subtitle** — Whisper បម្លែងសំឡេង → subtitle .srt ស្វ័យប្រវត្តិ
- **🎬 Drag-drop Timeline** — ចុច media → បន្ថែម timeline → drag ផ្លាស់/កាត់
- **▶ Preview ពិត** — លេងវីដេអូក្នុង app

---

## 📦 តម្រូវការ

1. **Python 3.10+** — [python.org](https://www.python.org/downloads/) (ធីក "Add to PATH")
2. **FFmpeg** — ដាក់ `ffmpeg.exe` + `ffprobe.exe` ក្នុង folder `bin/`

---

## 🚀 Setup

```bash
pip install -r requirements.txt
python studio.py
```

### Feature ស្រេចចិត្ត (បើចង់ប្រើ)

**Auto Subtitle** (ត្រូវ install Whisper — ~1GB)៖
```bash
pip install faster-whisper
```

**AI Script** (ត្រូវ Anthropic API key)៖
- ទិញ key នៅ [console.anthropic.com](https://console.anthropic.com)
- ក្នុង app៖ Menu → AI → កំណត់ API key
- ឬ set environment variable `ANTHROPIC_API_KEY`

---

## 🔨 Build ទៅ .exe (ចែកឲ្យបងប្អូន)

នៅលើ **Windows**៖
```
build.bat
```
`.exe` នៅក្នុង folder `dist/` → `Video Studio Pro.exe`

---

## 📖 Workflow សម្រាយរឿង

1. **AI Script** → បង្កើត script សម្រាយ → រក្សាទុក
2. ឲ្យបងប្អូនថតសំឡេងតាម script (voiceover)
3. **បន្ថែម media** (រូប/clip license-free + voiceover)
4. ចុច media → បន្ថែម **timeline** → drag រៀបចំ
5. **Slideshow** ឬ **Voiceover** ឬ **Merge** → export
6. **Auto Subtitle** → បន្ថែម subtitle
7. Upload ទៅ Facebook/YouTube

---

## ❓ បញ្ហាញឹកញាប់

**Q: Preview មិនលេងវីដេអូ?**
A: ត្រូវការ codec។ លើ Windows ភាគច្រើនដំណើរការ។ បើអត់ → បង្ហាញ thumbnail ជំនួស។

**Q: Auto Subtitle error?**
A: ត្រូវ install Whisper៖ `pip install faster-whisper`

**Q: Font ខ្មែរលេចធ្លាយ?**
A: Install "Khmer OS Siemreap" font (Windows ភាគច្រើនមានស្រាប់)។
