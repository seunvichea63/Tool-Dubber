from fastapi import FastAPI, UploadFile, File, HTTPException
import subprocess
import os
import shutil
import eel

@eel.expose
def py_separate_audio(filename):
    try:
        # ស្វែងរក File ក្នុងថត temp_media ທີ່ Eel ໄດ້ Copy ទុកស្រាប់
        input_path = os.path.join("web", "temp_media", filename)
        if not os.path.exists(input_path):
            input_path = filename # បើរកមិនឃើញ យក path ផ្ទាល់

        output_dir = os.path.join("web", "separated_output")
        os.makedirs(output_dir, exist_ok=True)
        
        cmd = f"demucs -n htdemucs --two-stems=vocals -o \"{output_dir}\" \"{input_path}\""
        
        process = subprocess.Popen(cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        stdout, stderr = process.communicate()
        
        if process.returncode != 0:
            return {"status": "error", "message": f"Demucs Error: {stderr.decode('utf-8')}"}
        
        base_name = os.path.splitext(filename)[0]
        # កំណត់ Path សម្រាប់ឱ្យ Frontend យកไปเล่นបន្ត
        bgm_path = f"separated_output/htdemucs/{base_name}/other.wav"
        vocals_path = f"separated_output/htdemucs/{base_name}/vocals.wav"
        
        return {
            "status": "success",
            "message": "បំបែកសំឡេង BGM និង Vocals បានដោយជោគជ័យ!",
            "bgm_file": bgm_path,
            "vocals_file": vocals_path
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}