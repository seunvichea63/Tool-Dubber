AI Dubber Pro Studio - Hybrid Dubbing Update

Files:
- studio.py: full backend with Hybrid/RVC/VoxCPM/Edge mode routing, Test Voice RVC conversion, and Add Text bridge compatibility.
- voice_convert.py: full VoxCPM2 module (original optimization and low-VRAM retry logic).
- index.html: frontend with engine mode selector and working Add Text control.

Mode behavior:
- Hybrid (default): use RVC when a cast RVC model exists; use VoxCPM2 only when no RVC model exists and the selected voice has a VoxCPM reference.
- RVC only: Edge-TTS source -> RVC if a model exists; otherwise Edge-TTS fallback.
- VoxCPM only: use VoxCPM2 when the selected voice has voxcpm_ref; otherwise Edge-TTS fallback.
- Edge-TTS only: skip RVC and VoxCPM2.

Backup your existing files before replacing them. Keep models/, web/, API keys, and the rest of your project. This package does not include models or dependencies.
