@echo off
chcp 65001 >nul
setlocal
title JobRadar v0.2

pushd "%~dp0"
if errorlevel 1 goto folder_error
if not exist "pyproject.toml" goto project_missing
if not exist "config\v0.2.json" goto config_missing

if exist ".venv\Scripts\python.exe" goto environment_ready

echo Создаём виртуальное окружение Python...
where py >nul 2>nul
if errorlevel 1 goto use_python
py -3 -m venv ".venv"
if errorlevel 1 goto setup_error
goto environment_ready

:use_python
python -m venv ".venv"
if errorlevel 1 goto setup_error

:environment_ready
set "jr_python=%CD%\.venv\Scripts\python.exe"
"%jr_python%" -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)"
if errorlevel 1 goto python_version_error

echo Обновляем установку проекта и зависимости...
"%jr_python%" -m pip install -e .
if errorlevel 1 goto setup_error

echo Проверяем наличие Chromium для Playwright...
"%jr_python%" -c "from pathlib import Path; from playwright.sync_api import sync_playwright; p = sync_playwright().start(); ready = Path(p.chromium.executable_path).is_file(); p.stop(); raise SystemExit(0 if ready else 1)"
if not errorlevel 1 goto launch
echo Устанавливаем Chromium. При первом запуске потребуется интернет...
"%jr_python%" -m playwright install chromium
if errorlevel 1 goto setup_error

:launch
echo.
echo Запускаем JobRadar с конфигурацией config/v0.2.json
echo Откройте в браузере: http://127.0.0.1:8765
echo Если вы меняли web.port в конфигурации, используйте свой порт.
echo Для остановки нажмите Ctrl+C. Не закрывайте окно, пока приложение нужно.
echo Если прежний сервер ещё работает, сначала остановите его через Ctrl+C.
echo.
"%jr_python%" -m jobradar serve --config "config\v0.2.json"
set "jr_exit=%errorlevel%"
echo.
echo Сервер завершил работу. Код завершения: %jr_exit%
echo Если запуск не удался, смотрите сообщение об ошибке выше.
pause
popd
exit /b %jr_exit%

:project_missing
echo Не найден pyproject.toml.
echo Переместите этот BAT-файл в корень папки jobradar-personal.
goto failed

:config_missing
echo Не найден config/v0.2.json. Проверьте полноту папки проекта.
goto failed

:python_version_error
echo Нужен Python 3.11 или новее в окружении .venv.
echo Если окружение создано старым Python, создайте новое после установки Python 3.11+.
goto failed

:setup_error
echo Подготовка не удалась. Смотрите ошибку выше.
echo Нужен установленный Python 3.11+ и доступ к интернету для загрузки зависимостей.
goto failed

:failed
pause
popd
exit /b 1

:folder_error
echo Не удалось открыть папку BAT-файла.
pause
exit /b 1
