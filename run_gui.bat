@echo off
setlocal
set "PATH=C:\Users\zaxis\AppData\Local\Microsoft\WinGet\Packages\Gyan.FFmpeg_Microsoft.Winget.Source_8wekyb3d8bbwe\ffmpeg-9.0-full_build\bin;%PATH%"
"C:\Users\zaxis\AppData\Local\Programs\Python\Python311\python.exe" "%~dp0digest_gui.py"
if errorlevel 1 (
    echo.
    echo An error occurred. Please check the message above.
    pause
)
endlocal
