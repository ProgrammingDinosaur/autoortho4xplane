@echo off
setlocal
pushd "%~dp0..\.."
set "AOENV=%USERPROFILE%\miniconda3\envs\ao314"
if not exist "%AOENV%\python.exe" (
  echo Could not find the ao314 environment. See docs\developer\photogrammetry-simulator.md.
  pause
  popd
  exit /b 1
)
set "PATH=%AOENV%;%AOENV%\Library\bin;%AOENV%\Scripts;%PATH%"
set "PYTHONUTF8=1"
set "PYTHONPATH=%CD%"
if "%~1"=="" (
  "%AOENV%\python.exe" -m tools.photogrammetry.simulator.studio
) else (
  "%AOENV%\python.exe" -m tools.photogrammetry.simulator %*
)
set "RESULT=%ERRORLEVEL%"
if not "%RESULT%"=="0" if "%~1"=="" pause
popd
exit /b %RESULT%
