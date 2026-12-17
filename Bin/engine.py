"""
engine.py — ផ្នែកដំណើរការវីដេអូ (Video Processing Engine)
ប្រើ FFmpeg ដើម្បី merge សំឡេង, clips, subtitle, watermark, convert
រាល់ការប្រើ clip/សំឡេង ត្រូវជារបស់អ្នកផ្ទាល់ ឬមាន license ត្រឹមត្រូវ
"""

import subprocess
import os
import json
import shutil


def _ffmpeg_path():
    """រក path របស់ ffmpeg — ប្រើ bundled binary បើមាន, បើអត់ ប្រើ system"""
    bundled = os.path.join(os.path.dirname(__file__), "bin", "ffmpeg.exe")
    if os.path.exists(bundled):
        return bundled
    return shutil.which("ffmpeg") or "ffmpeg"


def _ffprobe_path():
    bundled = os.path.join(os.path.dirname(__file__), "bin", "ffprobe.exe")
    if os.path.exists(bundled):
        return bundled
    return shutil.which("ffprobe") or "ffprobe"


FFMPEG = _ffmpeg_path()
FFPROBE = _ffprobe_path()


def get_duration(media_path):
    """ទាញរយៈពេល (វិនាទី) របស់ media file"""
    try:
        result = subprocess.run(
            [FFPROBE, "-v", "quiet", "-print_format", "json",
             "-show_format", media_path],
            capture_output=True, text=True
        )
        info = json.loads(result.stdout)
        return float(info["format"]["duration"])
    except Exception:
        return 0.0


def convert_video(input_path, output_path, resolution=None, fmt=None,
                  progress_cb=None):
    """
    Convert video ទៅ format/resolution ផ្សេង
    resolution: ឧ. '1920x1080', '1280x720'
    fmt: codec preset — មិនបាច់ប្រើក៏បាន
    """
    cmd = [FFMPEG, "-y", "-i", input_path]
    if resolution:
        cmd += ["-vf", f"scale={resolution}"]
    cmd += ["-c:v", "libx264", "-preset", "medium", "-crf", "23",
            "-c:a", "aac", "-b:a", "192k", output_path]
    return _run(cmd, progress_cb)


def merge_audio_with_video(video_path, audio_path, output_path,
                           replace_audio=True, progress_cb=None):
    """
    Merge voiceover (សំឡេងបងប្អូនអ្នក) ចូលវីដេអូ
    replace_audio=True : ជំនួសសំឡេងដើមទាំងស្រុង
    replace_audio=False : លាយសំឡេងដើម + voiceover
    """
    if replace_audio:
        cmd = [FFMPEG, "-y", "-i", video_path, "-i", audio_path,
               "-c:v", "copy", "-map", "0:v:0", "-map", "1:a:0",
               "-shortest", output_path]
    else:
        cmd = [FFMPEG, "-y", "-i", video_path, "-i", audio_path,
               "-filter_complex",
               "[0:a][1:a]amix=inputs=2:duration=longest[aout]",
               "-map", "0:v:0", "-map", "[aout]",
               "-c:v", "copy", output_path]
    return _run(cmd, progress_cb)


def merge_clips(clip_paths, output_path, progress_cb=None):
    """
    បន្ត clips ច្រើនជាប់គ្នា (concatenate)
    clip_paths: list នៃ path វីដេអូ
    """
    # ធ្វើ list file សម្រាប់ concat demuxer
    list_file = output_path + ".txt"
    with open(list_file, "w", encoding="utf-8") as f:
        for p in clip_paths:
            safe = p.replace("'", "'\\''")
            f.write(f"file '{safe}'\n")

    # re-encode ដើម្បីឲ្យ clips ផ្សេង format អាចភ្ជាប់គ្នាបាន
    cmd = [FFMPEG, "-y", "-f", "concat", "-safe", "0", "-i", list_file,
           "-c:v", "libx264", "-preset", "medium", "-crf", "23",
           "-c:a", "aac", output_path]
    result = _run(cmd, progress_cb)
    try:
        os.remove(list_file)
    except OSError:
        pass
    return result


def trim_video(input_path, output_path, start, end, progress_cb=None):
    """កាត់ត video ពី start ទៅ end (វិនាទី)"""
    duration = end - start
    cmd = [FFMPEG, "-y", "-ss", str(start), "-i", input_path,
           "-t", str(duration), "-c:v", "libx264", "-preset", "medium",
           "-crf", "23", "-c:a", "aac", output_path]
    return _run(cmd, progress_cb)


def add_watermark(input_path, watermark_path, output_path,
                  position="bottom-right", progress_cb=None):
    """បន្ថែម watermark (logo/text image) ទៅ video"""
    positions = {
        "top-left": "10:10",
        "top-right": "main_w-overlay_w-10:10",
        "bottom-left": "10:main_h-overlay_h-10",
        "bottom-right": "main_w-overlay_w-10:main_h-overlay_h-10",
    }
    overlay = positions.get(position, positions["bottom-right"])
    cmd = [FFMPEG, "-y", "-i", input_path, "-i", watermark_path,
           "-filter_complex", f"overlay={overlay}",
           "-c:a", "copy", output_path]
    return _run(cmd, progress_cb)


def add_subtitle(input_path, srt_path, output_path, progress_cb=None):
    """Burn subtitle (.srt) ចូលក្នុង video"""
    srt_escaped = srt_path.replace("\\", "/").replace(":", "\\:")
    cmd = [FFMPEG, "-y", "-i", input_path,
           "-vf", f"subtitles='{srt_escaped}'",
           "-c:a", "copy", output_path]
    return _run(cmd, progress_cb)


def images_to_video(image_paths, audio_path, output_path,
                    seconds_per_image=3, progress_cb=None):
    """
    បង្កើត video ពីរូបភាព (slideshow) + voiceover
    ល្អសម្រាប់សម្រាយរឿងដោយប្រើរូប license-free
    """
    list_file = output_path + "_imgs.txt"
    with open(list_file, "w", encoding="utf-8") as f:
        for p in image_paths:
            safe = p.replace("'", "'\\''")
            f.write(f"file '{safe}'\n")
            f.write(f"duration {seconds_per_image}\n")
        if image_paths:
            safe = image_paths[-1].replace("'", "'\\''")
            f.write(f"file '{safe}'\n")

    cmd = [FFMPEG, "-y", "-f", "concat", "-safe", "0", "-i", list_file]
    if audio_path:
        cmd += ["-i", audio_path]
    cmd += ["-vf", "scale=1920:1080:force_original_aspect_ratio=decrease,"
            "pad=1920:1080:(ow-iw)/2:(oh-ih)/2,format=yuv420p",
            "-c:v", "libx264", "-preset", "medium", "-crf", "23"]
    if audio_path:
        cmd += ["-c:a", "aac", "-shortest"]
    cmd += [output_path]
    result = _run(cmd, progress_cb)
    try:
        os.remove(list_file)
    except OSError:
        pass
    return result


def extract_frame(video_path, output_image, at_second=1.0):
    """ដក frame មួយពីវីដេអូ (សម្រាប់ thumbnail/preview fallback)"""
    cmd = [FFMPEG, "-y", "-ss", str(at_second), "-i", video_path,
           "-vframes", "1", "-q:v", "2", output_image]
    return _run(cmd)


def _run(cmd, progress_cb=None):
    """ដំណើរការ ffmpeg command មួយ និងផ្ដល់ feedback"""
    try:
        process = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1
        )
        for line in process.stdout:
            if progress_cb:
                progress_cb(line.strip())
        process.wait()
        if process.returncode == 0:
            return {"ok": True, "message": "ជោគជ័យ"}
        return {"ok": False, "message": f"FFmpeg error (code {process.returncode})"}
    except FileNotFoundError:
        return {"ok": False, "message": "រក FFmpeg មិនឃើញ — សូម install ឬដាក់ក្នុង folder bin/"}
    except Exception as e:
        return {"ok": False, "message": str(e)}
