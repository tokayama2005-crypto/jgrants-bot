# J-Grants 自動補助金速報サイト（構成A 最小プロトタイプ）

デジタル庁のJグランツ公開APIから募集中の補助金を自動取得し、Gemini APIで分かりやすく構造化・静的HTML化してCloudflare Pagesへ自動配信するパイプラインです。

## 1. ローカルで一発テスト（Windows PowerShell）

```powershell
# .env.example を .env にコピーして GEMINI_API_KEY を記入
Copy-Item .env.example .env
notepad .env

# 仮想環境作成 → 依存導入 → 実行 → ブラウザ表示まで一括実行
.\run_local.ps1
```

APIキーを設定する前にJグランツAPIの取得だけ確認したい場合:

```powershell
.\.venv\Scripts\python.exe src\build_jgrants.py --dry-run
```

## 2. GitHub Actions で完全自動化

1. このフォルダをGitHubリポジトリへプッシュ
2. リポジトリの `Settings > Secrets and variables > Actions` を開く
   - **Secrets** に `GEMINI_API_KEY` を登録（任意で `DISCORD_WEBHOOK_URL`, `AFF_URL_*`）
   - **Variables** に `JGRANTS_KEYWORDS`（例: `IT,DX`）、`JGRANTS_AREA`（例: `福岡県`）、`SITE_BASE_URL` を登録
3. `Actions` タブ → `J-Grants Auto Pipeline` → `Run workflow` で初回実行を確認

## 3. Cloudflare Pages で無料公開

1. Cloudflare ダッシュボード → `Workers & Pages` → `Create` → `Pages` → `Connect to Git`
2. リポジトリを選択し、以下のように設定してデプロイ
   - **Build command:** （空欄）
   - **Build output directory:** `public`

以後、毎日 JST 07:00 / 19:00 に自動更新され、新着があれば自動で再デプロイされます。
