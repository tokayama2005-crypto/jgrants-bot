$ErrorActionPreference = "Stop"

if (-not (Test-Path ".venv")) {
    Write-Host "[1/3] 仮想環境 (.venv) を作成中..." -ForegroundColor Cyan
    python -m venv .venv
}

Write-Host "[2/3] 依存パッケージをインストール中..." -ForegroundColor Cyan
& .\.venv\Scripts\python.exe -m pip install -q -r requirements.txt

if (-not (Test-Path ".env")) {
    Copy-Item ".env.example" ".env"
    Write-Host ""
    Write-Host ".env を作成しました。GEMINI_API_KEY を記入してから再実行してください。" -ForegroundColor Yellow
    Write-Host "（APIキーなしで取得テストだけ行う場合: .\.venv\Scripts\python.exe src\build_jgrants.py --dry-run）"
    exit 0
}

Write-Host "[3/3] 補助金取得・Gemini要約・静的サイト生成を実行中..." -ForegroundColor Cyan
& .\.venv\Scripts\python.exe src\build_jgrants.py

if (Test-Path "public\index.html") {
    Write-Host "完了: public\index.html をブラウザで開きます。" -ForegroundColor Green
    Start-Process (Resolve-Path "public\index.html")
}
