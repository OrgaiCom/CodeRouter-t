
@echo off
chcp 65001 > nul
setlocal

cd /d "%~dp0"

rem Qwen4-35B-A3B UD-Q4_K_XL
if not defined LLAMA_MODEL set "LLAMA_MODEL=C:\models\hf\Qwen4-35B-A3B\UD-Q4_K_XL\Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf"
rem if not defined LLAMA_MTP_MODEL set "LLAMA_MTP_MODEL=C:\models\hf\Qwen4-35B-A3B\MTP\mtp-Qwen4-35B-A3B-Q8_0.gguf"
if not defined LLAMA_PORT set "LLAMA_PORT=8080"
if not defined LLAMA_CTX_SIZE set "LLAMA_CTX_SIZE=98304"
if not defined LLAMA_N_GPU_LAYERS set "LLAMA_N_GPU_LAYERS=99"
if not defined LLAMA_LLAMA_SERVER set "LLAMA_LLAMA_SERVER=llama"

echo Model       : %LLAMA_MODEL%
echo URL         : http://127.0.0.1:%LLAMA_PORT%/v1
echo Context     : %LLAMA_CTX_SIZE%
echo Parallel    : 1
echo GPU layers  : %LLAMA_N_GPU_LAYERS%
echo MoE CPU share: 0.95
echo MoE cache   : 256 MB
echo Microbatch  : 4096
echo.

if not exist "%LLAMA_MODEL%" (
    echo ERROR: Model file not found.
    pause
    exit /b 1
)

"%LLAMA_LLAMA_SERVER%" serve ^
    -m "%LLAMA_MODEL%" ^
    --host 127.0.0.1 ^
    --port %LLAMA_PORT% ^
    --no-mmproj ^
    -ngl %LLAMA_N_GPU_LAYERS% ^
    --spec-type draft-mtp ^
    --spec-draft-n-max 2 ^
    --n-cpu-moe 38 ^
    --moe-cache-cpu-share 0.95 ^
    --moe-cache-mib 256 ^
    --load-mode none ^
    -ot per_layer_token_embd=CPU ^
    -ub 4096 ^
    -c %LLAMA_CTX_SIZE% ^
    -ctk q4_0 ^
    -ctv q4_0 ^
    --parallel 1 ^
    --flash-attn on ^
    --jinja ^
    --temp 1.0 ^
    --top-p 0.95 ^
    --top-k 20 ^
    --min-p 0.0 ^
    --repeat-penalty 1.0 ^
    --presence-penalty 0.0 ^
    --sleep-idle-seconds -1 ^
    --alias local-model

endlocal
