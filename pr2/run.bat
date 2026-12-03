@echo off
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
	".venv\Scripts\python.exe" -m uvicorn app.main:app --reload
) else (
	python -m uvicorn app.main:app --reload
)
if errorlevel 1 (
	echo.
	echo Could not start the app. Install dependencies with:
	echo python -m pip install -r requirements.txt
	pause
)
