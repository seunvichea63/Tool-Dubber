@echo off
REM build.bat — បង្កើត Video Studio Pro.exe សម្រាប់ Windows
REM ដំណើរការ file នេះនៅលើ Windows

echo ========================================
echo   Building Video Studio Pro.exe
echo ========================================

pip install -r requirements.txt
pip install pyinstaller

REM build ទៅ .exe តែមួយ file (រួមបញ្ចូល module ទាំងអស់)
pyinstaller --onefile --windowed ^
    --name "Video Studio Pro" ^
    --add-data "bin;bin" ^
    --hidden-import PyQt5.QtMultimedia ^
    --hidden-import PyQt5.QtMultimediaWidgets ^
    studio.py

echo ========================================
echo   រួចរាល់! .exe នៅក្នុង folder dist\
echo ========================================
pause
