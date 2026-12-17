import os
import asyncio
import edge_tts
from googletrans import Translator
from deep_translator import MyMemoryTranslator

class AutoDubbingTool:
    def __init__(self):
        self.translator = Translator()
        
        for folder in ["inputs", "outputs"]:
            os.makedirs(folder, exist_ok=True)
            
        print("[+] Initialize AutoDubbingTool")

    def translate_text(self, text, src="zh-cn", dest="km"):
        """មុខងារបកប្រែអត្ថបទចិនទៅខ្មែរ"""
        try:
            return self.translator.translate(text, src=src, dest=dest).text
        except Exception:
            try:
                return MyMemoryTranslator(source="zh-CN", target="km").translate(text)
            except Exception as e:
                print(f"[-] Translation Error: {e}")
                return text

    async def generate_tts(self, text, output_path, gender="male"):
        """មុខងារបង្កើតសំឡេងខ្មែរដើមដោយប្រើ Edge-TTS"""
        voice = "km-KH-SreymomNeural" if gender.lower() == "female" else "km-KH-PisethNeural"
        communicate = edge_tts.Communicate(text, voice)
        await communicate.save(output_path)
        return output_path

    async def process_full_dubbing(self, chinese_text, final_output_name, gender="male"):
        """ដំណើរការ Pipeline ទាំងមូលពីដើមដល់ចប់"""
        print("\n[1] កំពុងបកប្រែអត្ថបទ...")
        khmer_text = self.translate_text(chinese_text)
        print(f"    -> {khmer_text}")
        
        print("\n[2] កំពុងបង្កើតសំឡេងខ្មែរ (TTS)...")
        final_path = f"outputs/{final_output_name}.mp3"
        await self.generate_tts(khmer_text, final_path, gender)
        
        print(f"\n[+] ជោគជ័យ! សំឡេងបានរក្សាទុកនៅ: {final_path}")
        return final_path