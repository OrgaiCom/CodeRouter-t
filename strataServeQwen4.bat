@echo off
chcp 65001 > nul
setlocal
cd /d "%~dp0"

rem --- Strata official (0.2.41) launcher: Qwen4-35B-A3B UD-Q4_K_XL (existing local GGUF) ---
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
rem   --set expert-cache=3328 (was 3072; 3584 tried 2026-12-19): with MTP on, the
rem   draft layer itself takes 911 MiB VRAM + a 170 MiB draft head, and 3584
rem   filled the card to the engine's "0 MiB free - LOW" warning. Stepwise
rem   raise (2026-12-26): strata monitor showed VRAM 7.4/8.0 GiB both idle and
rem   during generation, expert-cache hit 93-99%, so 3072->3328 (+256 MiB) as a
rem   staged trial. Roll back to 3072 if LOW appears, usage reaches ~7.9 GiB,
rem   decode drops, or startup allocation fails. Remove the --set entirely to
rem   return to --expert-cache auto.
rem Decode boost (2026-12-19, borrowed from llamaServe.bat where it applies):
rem   MTP draft: the existing llama.cpp MTP file below is packed by Strata itself
rem   (tools/qwen4_mtp_rt.py --gguf --experts native, verified locally: dense.bin +
rem   experts.bin 856 MB) into prepared\mtp-rt-sidecar on first start, and this bat
rem   passes it via STRATA_QWEN4_MTP_SIDECAR + --mtp on. No download involved.
rem   RAM copy: STRATA_RESIDENT_HEADROOM_GIB=3 (lowered 3->2->1 on 2026-12-24;
rem   returned 1->3 on 2026-12-26 after User reported the Windows browser
rem   felt heavy under ~1 GiB free RAM / ~1.6 GiB commit margin. The 2->1 step
rem   had no measured effect (WDDM cap, see below), so 3 is restored to test
rem   whether the commit clamp reduces the RAM copy and eases host pressure.
rem   Verify on next restart: RAM copy, free RAM/commit left, decode, and
rem   browser responsiveness. Caution: Windows commit (RAM+pagefile) is the
rem   tighter bound (engine warned 3.5 GiB left at startup, ~1.6 GiB while
rem   running); if the engine exits 0xC0000409 or paging worsens, raise the
rem   pagefile first.
rem   WDDM shared segment: at headroom=1 (2026-12-25) the commit clamp gave
rem   13.99 GiB but the WDDM shared-segment cut capped the RAM copy at
rem   12.48 GiB (13.98 left - 1.50 reserve), so headroom had no effect and
rem   decode stayed 25-30 tok/s. Tried STRATA_WDDM_SHARED_RESERVE_MIB=1024
rem   on 2026-12-25: RAM copy grew to 12.98 GiB but startup died allocating
rem   the prefill host buffers (commit left 2.0 GiB of 48.7; exit code 1).
rem   Reverted same day. To retry, enlarge the pagefile first (fixed size
rem   >= RAM), then set the reserve to 1280 at most.
rem   llama.cpp's mmap page-cache placement and its CPU-MoE decode cannot be copied
rem   into Strata; prefill and decode must stay in one engine (shared KV state).
rem CPU pool (2026-12-20): default is 9 workers + host (10 of 20 logical processors,
rem ~50% CPU). --set pool_workers=16 --set pool_affinity=all spreads the expert pool
rem over all cores incl. E-cores for up to ~80% CPU under load. Remove the two --set
rem options to return to the bounded default (9 workers, P-cores).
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
echo Tuning      : expert-cache 3328 MiB fixed, vram reserve 256 MiB, prefill auto
echo MTP         : %STRATA_MTP_FLAG% (sidecar %STRATA_MTP_SIDECAR%)
echo RAM copy    : STRATA_RESIDENT_HEADROOM_GIB=3
echo CPU pool    : workers 16, affinity all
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

call strata launch --family qwen4-35b-a3b --model ud-q4_k_xl --model-path "%STRATA_MODEL_PATH%" --context %STRATA_CONTEXT% --kv %STRATA_KV% --vision off --parallel 1 --port %LLAMA_PORT% --data-dir "%STRATA_DATA_DIR%" %STRATA_MTP_FLAG% --set expert-cache=3328 --set vram_reserve_mib=256 --set prefill=auto --set STRATA_RESIDENT_HEADROOM_GIB=3 --set pool_workers=16 --set pool_affinity=all --yes --no-tui --access local
exit /b %errorlevel%

endlocal
