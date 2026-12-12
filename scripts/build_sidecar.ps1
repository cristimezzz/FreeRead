<#
.SYNOPSIS
  用 PyInstaller 把 core 打包成 Tauri sidecar（不含重型 PDF 解析引擎）。

.DESCRIPTION
  1. 用 uv 在 build/sidecar/.venv 建独立的 Python 3.12 环境，安装 core 基础依赖和 PyInstaller
     （PyInstaller 只装在这个构建环境里，不写进 core/pyproject.toml）。
  2. --onedir 打包到 build/sidecar/dist/freeread-core/，再整个目录复制到
     apps/desktop/src-tauri/binaries/freeread-core/，由 tauri.conf.json 的 bundle.resources
     安装到 <resource_dir>/freeread-core/，壳从那里启动 freeread-core[.exe]（apps/desktop/src-tauri/src/lib.rs）。
     只在 Windows 上用；Linux / macOS 用 scripts/build_sidecar.sh（步骤和参数保持一致）。
     不用 externalBin：它只能带单个可执行文件，onedir 的 _internal/ 带不上。
     选 onedir 而不是 onefile 的原因见 docs/m0-tauri-sidecar.md（热启动快约 2 s，且不往 %TEMP% 解压）。
  3. 一起打进去的数据文件：Alembic 迁移脚本（按文件路径加载）、core/prompts/*.yaml、PyMuPDF 包元数据、
     sqlite-vec 扩展（vec0.dll / vec0.so）、重型引擎的包装脚本 scripts/engines/*.py（引擎本身由用户在设置里安装）。
     打完用 scripts/measure_sidecar.ps1 冒烟（启动、迁移、提示词、导入并解析一个 PDF、检索）。

.EXAMPLE
  pwsh scripts/build_sidecar.ps1
#>
param(
    [string]$PythonVersion = "3.12"
)

$ErrorActionPreference = "Stop"
$PSNativeCommandUseErrorActionPreference = $true

$Root = Resolve-Path (Join-Path $PSScriptRoot "..")
$Core = Join-Path $Root "core"
$Build = Join-Path $Root "build/sidecar"
$Venv = Join-Path $Build ".venv"
$Python = Join-Path $Venv ($IsWindows ? "Scripts/python.exe" : "bin/python")
$Exe = $IsWindows ? ".exe" : ""
$VecLib = $IsWindows ? "vec0.dll" : "vec0.so"
# --add-data 的「源;目标」分隔符：Windows 上是 ;，其他平台是 :
$Sep = [IO.Path]::PathSeparator
$Target = Join-Path $Root "apps/desktop/src-tauri/binaries/freeread-core"

New-Item -ItemType Directory -Force $Build | Out-Null

Write-Host "==> Python $PythonVersion 构建环境：$Venv"
if (-not (Test-Path $Python)) {
    # 只用 uv 自管的 Python，原因见 scripts/build_sidecar.sh（sqlite3 要支持加载扩展）
    uv venv $Venv --python $PythonVersion --managed-python
}
& $Python -c "import sqlite3; sqlite3.connect(':memory:').enable_load_extension(True)"
if ($LASTEXITCODE -ne 0) { throw "$Python 的 sqlite3 不支持加载扩展（sqlite-vec 需要）；删掉 $Venv 后重跑" }
uv pip install --python $Python $Core "pyinstaller>=6.10"

# PyInstaller 入口：直接用包内模块作脚本会丢失包上下文，这里生成一个最小入口。
$Entry = Join-Path $Build "freeread_core_entry.py"
Set-Content -Encoding utf8 $Entry @"
from freeread.main import run

if __name__ == "__main__":
    run()
"@

# uvicorn 按字符串动态加载 loop / protocol 实现，需要显式收集。
# Alembic 按文件路径加载迁移脚本（env.py、versions/*.py），要以源文件形式带上；
# 迁移脚本里 import 的 alembic.op / sqlalchemy 方言也要收集（静态分析看不到）。
# PyMuPDF 快速解析器用 importlib.metadata 取版本号，要带上包元数据。
# sqlite-vec 的 vec0.dll / vec0.so 在包目录里、由 sqlite_vec.loadable_path() 按路径加载，静态分析看不到；
# 用 --add-binary 显式带上：--collect-binaries 在 Linux 上只认 lib*.so，会漏掉 vec0.so。
# 提示词放在包外的 prompts/，运行时从 sys._MEIPASS/prompts 读（freeread/infra/llm/prompts.py）。
$Migrations = Join-Path $Core "freeread/infra/db/migrations"
$Prompts = Join-Path $Core "prompts"
# 重型引擎的包装脚本由引擎自己的 Python 运行（不是 sidecar），以源文件带上，运行时在 sys._MEIPASS/engines。
$EngineScripts = Join-Path $Root "scripts/engines"
$VecPath = Join-Path (& $Python -c "import os, sqlite_vec; print(os.path.dirname(sqlite_vec.__file__))") $VecLib
$Dist = Join-Path $Build "dist"

Write-Host "==> PyInstaller --onedir"
& $Python -m PyInstaller --onedir --noconfirm --clean --console `
    --name freeread-core `
    --hidden-import uvicorn.loops.auto --hidden-import uvicorn.loops.asyncio `
    --hidden-import uvicorn.protocols.http.httptools_impl --hidden-import uvicorn.lifespan.on `
    --hidden-import alembic.op --hidden-import alembic.context `
    --exclude-module alembic.testing --exclude-module sqlalchemy.testing `
    --exclude-module numpy --exclude-module onnxruntime --exclude-module tokenizers `
    --exclude-module uvicorn.protocols.websockets --exclude-module watchfiles `
    --exclude-module pytest --exclude-module tkinter --exclude-module pip `
    --hidden-import sqlalchemy.dialects.sqlite `
    --copy-metadata pymupdf `
    --add-binary "${VecPath}${Sep}sqlite_vec" `
    --add-data "${Migrations}${Sep}freeread/infra/db/migrations" `
    --add-data "${Prompts}${Sep}prompts" `
    --add-data "${EngineScripts}${Sep}engines" `
    --distpath $Dist `
    --workpath (Join-Path $Build "work") `
    --specpath $Build `
    $Entry

$OneDir = Join-Path $Dist "freeread-core"
foreach ($required in @(
        "freeread-core$Exe",
        "_internal/freeread/infra/db/migrations/env.py",
        "_internal/prompts/translate.yaml",
        "_internal/prompts/summarize_map.yaml",
        "_internal/prompts/templates/summary.yaml",
        "_internal/sqlite_vec/$VecLib",
        "_internal/engines/mineru_worker.py",
        "_internal/engines/embedding_worker.py",
        "_internal/engines/run_docling.py"
    )) {
    if (-not (Test-Path (Join-Path $OneDir $required))) {
        throw "onedir 产物缺少 $required"
    }
}

if (Test-Path $Target) {
    Remove-Item -Recurse -Force $Target
}
New-Item -ItemType Directory -Force (Split-Path $Target) | Out-Null
Copy-Item -Recurse $OneDir $Target
$Files = Get-ChildItem -Recurse -File $Target
Write-Host ("    {0}（{1} 个文件，{2:N1} MB）" -f $Target, $Files.Count, (($Files | Measure-Object Length -Sum).Sum / 1MB))
