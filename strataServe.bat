@echo off
chcp 65001 > nul
setlocal
cd /d "%~dp0"

if not defined LLAMA_PORT       set "LLAMA_PORT=8080"
if not defined STRATA_DATA_DIR  set "STRATA_DATA_DIR=C:\models\hf"
if not defined STRATA_MODEL_PATH set "STRATA_MODEL_PATH=C:\models\hf\Qwen4-35B-A3B\UD-Q4_K_XL\Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf"
if not defined STRATA_CONTEXT   set "STRATA_CONTEXT=96k"
if not defined STRATA_KV        set "STRATA_KV=q4_0"
if not defined STRATA_MTP_SIDECAR set "STRATA_MTP_SIDECAR=C:\models\hf\Qwen4-35B-A3B\MTP\mtp-Qwen4-35B-A3B-Q8_0.gguf"

set "STRATA_MTP_FLAG="
if exist "%STRATA_MTP_SIDECAR%" (
    set "STRATA_QWEN4_MTP_SIDECAR=%STRATA_MTP_SIDECAR%"
    set "STRATA_MTP_FLAG=--mtp on"
)

set "EXPECTED_SHARD2=%STRATA_MODEL_PATH:-00001-of-00002.gguf=-00002-of-00002.gguf%"

echo Engine      : Strata official (strata launch)
echo Model       : Qwen4-35B-A3B UD-Q4_K_XL (existing local GGUF, used in place)
echo Model file  : %STRATA_MODEL_PATH%
echo URL         : http://127.0.0.1:%LLAMA_PORT%/v1
echo Context     : %STRATA_CONTEXT%
echo KV          : %STRATA_KV%
echo Vision      : off
echo Parallel    : 1
echo Tuning      : expert-cache 4096 MiB fixed, vram reserve 0 MiB, prefill 8192
echo MTP         : %STRATA_MTP_FLAG% (sidecar %STRATA_MTP_SIDECAR%)
echo RAM copy    : STRATA_RESIDENT_HEADROOM_GIB=3
echo CPU pool    : workers 14, affinity all
echo.

where strata > nul 2>&1
if errorlevel 1 (
    echo ERROR: strata command not found on PATH.
    echo        Strata 0.2.41 was installed to %%LOCALAPPDATA%%\Strata\terminal\current\bin;
    echo        reopen the terminal so PATH picks it up, or reinstall with install.ps1.
    pause
    exit /b 1
)

if not exist "%STRATA_MODEL_PATH%" (
    echo ERROR: Model file not found: %STRATA_MODEL_PATH%
    pause
    exit /b 1
)

if not "%EXPECTED_SHARD2%"=="%STRATA_MODEL_PATH%" if not exist "%EXPECTED_SHARD2%" (
    echo ERROR: Model shard 2 not found: %EXPECTED_SHARD2%
    pause
    exit /b 1
)

call strata launch --family qwen4-35b-a3b --model ud-q4_k_xl --model-path "%STRATA_MODEL_PATH%" --context %STRATA_CONTEXT% --kv %STRATA_KV% --vision off --parallel 1 --port %LLAMA_PORT% --data-dir "%STRATA_DATA_DIR%" %STRATA_MTP_FLAG% --set expert-cache=4096 --set vram_reserve_mib=0 --set prefill=8192 --set STRATA_RESIDENT_HEADROOM_GIB=3 --set pool_workers=14 --set pool_affinity=all --yes --access local --tune skip
exit /b %errorlevel%

endlocal
