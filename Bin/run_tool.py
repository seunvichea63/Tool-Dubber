import asyncio
from dubbing_pipeline import AutoDubbingTool

async def main():
    # ហៅ Tool មកប្រើ
    dubber = AutoDubbingTool()
    
    # វាយបញ្ចូលអត្ថបទចិន និងបង្កើតសំឡេងដោយ Edge-TTS
    await dubber.process_full_dubbing(
        chinese_text="你好，今天的天气真好。我们一起去玩吧！",
        final_output_name="scene_1_dubbed",
        gender="male"
    )

if __name__ == "__main__":
    asyncio.run(main())