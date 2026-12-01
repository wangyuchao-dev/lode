# 启动知渊（Windows PowerShell）
#   双击 start.bat 即可，或右键「使用 PowerShell 运行」本文件
# 做的事：读 .env → 设置环境变量 → 启动 uvicorn（127.0.0.1:8000）

$ErrorActionPreference = "Stop"
$root = $PSScriptRoot
$py = Join-Path $root ".venv\Scripts\python.exe"

if (-not (Test-Path $py)) {
    Write-Host "[错误] 找不到虚拟环境：$py" -ForegroundColor Red
    Write-Host "请先执行：uv venv --python 3.12 .venv" -ForegroundColor Yellow
    Write-Host "然后：uv pip install --python .venv\Scripts\python.exe -r requirements.txt" -ForegroundColor Yellow
    exit 1
}

# ---- 读 .env（KEY=VALUE，# 开头为注释）----
$envFile = Join-Path $root ".env"
if (Test-Path $envFile) {
    Get-Content $envFile -Encoding UTF8 | ForEach-Object {
        $line = $_.Trim()
        if ($line -and -not $line.StartsWith("#") -and $line -match '^([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$') {
            $k = $matches[1]
            $v = $matches[2].Trim().Trim('"').Trim("'")
            if ($v) { Set-Item -Path "Env:$k" -Value $v }
        }
    }
    Write-Host "[配置] 已载入 .env" -ForegroundColor Green
} else {
    Write-Host "[提示] 没有 .env，先复制 .env.example 为 .env 并填入 DASHSCOPE_API_KEY" -ForegroundColor Yellow
}

if (-not $env:DASHSCOPE_API_KEY) {
    Write-Host "[警告] DASHSCOPE_API_KEY 为空：服务能启动，但对话与建库会返回 503" -ForegroundColor Yellow
}

# ---- 链路追踪：默认开，写本地文件，不依赖任何 collector ----
# 关掉它就看不到 /trace 页面的数据；想接 Phoenix/Jaeger 时把 OTEL_EXPORTER 改成 otlp 并设 OTEL_ENDPOINT。
if (-not $env:ENABLE_TRACING) { $env:ENABLE_TRACING = "1" }
if (-not $env:OTEL_EXPORTER) { $env:OTEL_EXPORTER = "file" }
$traceFile = Join-Path $root "runtime\traces.jsonl"
if (Test-Path $traceFile) {
    $mb = [math]::Round((Get-Item $traceFile).Length / 1MB, 2)
    Write-Host "[追踪] 已有 $mb MB 历史 span（想从干净的看起就删掉 runtime\traces.jsonl）" -ForegroundColor DarkGray
}

Write-Host ""
Write-Host "  知渊 已启动，两个页面：" -ForegroundColor Cyan
Write-Host "    对话页    http://127.0.0.1:8000/" -ForegroundColor White
Write-Host "    调用链    http://127.0.0.1:8000/trace.html" -ForegroundColor White
Write-Host ""
Write-Host "  追踪数据写 runtime\traces.jsonl；ENABLE_TRACING=0 可关（关了就只剩对话页）" -ForegroundColor DarkGray
Write-Host "  Ctrl+C 停止" -ForegroundColor DarkGray
Write-Host ""

& $py -m uvicorn api.main:app --host 127.0.0.1 --port 8000
