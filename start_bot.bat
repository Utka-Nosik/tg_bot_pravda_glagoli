@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist ".env" (
    echo Файл .env не найден! Скопируйте .env.example в .env и заполните ключи.
    pause
    exit /b 1
)

echo Запуск @pravdu_glagolit_bot...
python bot.py
pause
