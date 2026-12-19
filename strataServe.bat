@echo off
chcp 65001 > nul
setlocal
cd /d "%~dp0"

rem --- Strata official (0.2.34) launcher: Qwen4-35B-A3B UD-Q4_K_XL (existing local GGUF) ---
rem Verified with "strata launch --plan" using exactly the flags below:
rem   own_files=true, model download 0 GB ("your model files are used where they are"),
rem   no warnings for either kv int8 or kv q4_0 at 96K. Only the Strata engine is
rem   fetched on the first run (size shown at startup).
rem KV q4_0 halves-ish the KV cache vs int8 at 96K (0.57 GB vs 1.04 GB, 1 slot);
rem this matches the old llamaServeQwen4.bat (-ctk q4_0 -ctv q4_0).
rem Speed tuning (2026-12-19, from the engine log of the first run: decode ~11 tok/s,
rem expert-cache hit ~68% because misses are read from the SSD file):
rem   --set vram_reserve_mib=256 leaves 256 MiB headroom so --expert-cache auto grows.
rem   --set prefill=auto avoids the fixed 4096 chunk lending cache slots whose experts
rem   then re-read from SSD on long prompts. --tune quick already ran (2026-12-19:
rem   base measured 19.6 tok/s bench decode, "already fastest", nothing changed), so
rem   it is no longer passed here.
rem   --set expert-cache=3584 fixes the cache 512 MiB above the auto result
rem   (1541 slots / 3.01 GiB) to spend the ~1 GiB VRAM seen free at idle. NOTE: free
rem   VRAM during a request is much less (338 MiB in the log; prompt buffers use the
rem   rest), so if startup fails or decode gets slower (WDDM paging), remove this
rem   --set to return to --expert-cache auto.
rem --model-path must name the 00001 shard file together with --family/--model;
rem the model folder alone is rejected by --plan.
rem PolyStrata IQ3_XXS fallback is kept as strataServe3bit.bat.
rem llama.cpp fallback is llamaServeQwen4.bat (commented out in startAll.bat).
rem Thinking cap 10000 comes from %APPDATA%\Strata\run-defaults.json (reasoning_budget_tokens).

if not defined LLAMA_PORT       set "LLAMA_PORT=8080"
if not defined STRATA_DATA_DIR  set "STRATA_DATA_DIR=C:\models\hf"
if not defined STRATA_MODEL_PATH set "STRATA_MODEL_PATH=C:\models\hf\Qwen4-35B-A3B\UD-Q4_K_XL\Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf"
if not defined STRATA_CONTEXT   set "STRATA_CONTEXT=96k"
if not defined STRATA_KV        set "STRATA_KV=q4_0"

set "EXPECTED_SHARD2=%STRATA_MODEL_PATH:-00001-of-00002.gguf=-00002-of-00002.gguf%"

echo Engine      : Strata official (strata launch)
echo Model       : Qwen4-35B-A3B UD-Q4_K_XL (existing local GGUF, used in place)
echo Model file  : %STRATA_MODEL_PATH%
echo URL         : http://127.0.0.1:%LLAMA_PORT%/v1
echo Context     : %STRATA_CONTEXT%
echo KV          : %STRATA_KV%
echo Vision      : off
echo Parallel    : 1
echo Tuning      : expert-cache 3584 MiB fixed, vram reserve 256 MiB, prefill auto
echo.

where strata > nul 2>&1
if errorlevel 1 (
    echo ERROR: strata command not found on PATH.
    echo        Strata 0.2.34 was installed to %%LOCALAPPDATA%%\Strata\terminal\current\bin;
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

call strata launch --family qwen4-35b-a3b --model ud-q4_k_xl --model-path "%STRATA_MODEL_PATH%" --context %STRATA_CONTEXT% --kv %STRATA_KV% --vision off --parallel 1 --port %LLAMA_PORT% --data-dir "%STRATA_DATA_DIR%" --set expert-cache=3584 --set vram_reserve_mib=256 --set prefill=auto --yes --no-tui
exit /b %errorlevel%

endlocal
