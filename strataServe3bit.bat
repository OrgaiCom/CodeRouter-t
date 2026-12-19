@echo off
chcp 65001 > nul
setlocal
cd /d "%~dp0"

rem --- PolyStrata (Qwen4-35B-A3B GSQ-RCO IQ3_XXS) launcher ---
rem Setup (once, with downloads) is done separately; see plans/strata-setup.md.
rem This script only starts the already-installed model via the run script
rem that setup generates in PolyStrata-main\terminal\.
if not defined POLYSTRATA_DIR set "POLYSTRATA_DIR=C:\secretary\freebuff\projects\PolyStrata-main"
if not defined LLAMA_PORT      set "LLAMA_PORT=8080"

set "RUN_BAT=%POLYSTRATA_DIR%\terminal\run-qwen4-gsq-iq3_xxs.bat"

echo Engine      : PolyStrata (strata-poly)
echo Model       : Qwen4-35B-A3B GSQ-RCO IQ3_XXS
echo URL         : http://127.0.0.1:%LLAMA_PORT%/v1
echo Context     : 96K (98304)
echo KV          : basinkv sphere wht_int4 (set at setup time)
echo Run script  : %RUN_BAT%
echo.

if not exist "%POLYSTRATA_DIR%\START-HERE.bat" (
    echo ERROR: PolyStrata not found at %POLYSTRATA_DIR%
    pause
    exit /b 1
)

if not exist "%RUN_BAT%" (
    echo ERROR: PolyStrata setup is not complete yet.
    echo        Run script not found: %RUN_BAT%
    echo        Run the one-time setup first ^(see plans\strata-setup.md^):
    echo          cd /d "%POLYSTRATA_DIR%"
    echo          START-HERE.bat --yes --family qwen4-gsq --model IQ3_XXS --context 98304 --vision no --basinkv --basinkv-index sphere --basinkv-kv-quant wht_int4 --no-start --data-dir C:\models\hf --port %LLAMA_PORT%
    pause
    exit /b 1
)

call "%RUN_BAT%"
exit /b %errorlevel%

endlocal
