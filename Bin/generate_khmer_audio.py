import asyncio
import edge_tts

TEXT_KM = "សួស្តី ថ្ងៃនេះអាកាសធាតុពិតជាល្អណាស់។"
VOICE = "km-KH-PisethNeural"  # ឬប្រើ "km-KH-SreymomNeural" សម្រាប់សំឡេងស្រី
OUTPUT_FILE = "inputs/khmer_base.wav"


async def main():
  communicate = edge_tts.Communicate(TEXT_KM, VOICE)
  await communicate.save(OUTPUT_FILE)
  print(f"Khmer audio saved to: {OUTPUT_FILE}")


if __name__ == "__main__":
  asyncio.run(main())