# うどんど Chatbot

惑星のウドンドの案内役ウドンドが、店の使い方を答えるチャットである。Gemini API の無料枠と Vercel で動く。音声とアバターを持つ版は、別のリポジトリ `udondo-avatar-bot` の設計で GCP に作る。

## 構成

| 部分 | 中身 |
|---|---|
| `frontend/` | Next.js。漫画のコマの見た目の客の画面と、店の人が使う管理画面 `/admin` |
| `backend/` | FastAPI。`/api/v1/t/{tenant_id}/sessions`、`/chat`、`/feedback` を持つ。形は本番の API 仕様と同じ |
| `backend/tenants/udondo/` | 店の設定。ペルソナ、緊急時の定型文、画面の文言、テーマ |
| `backend/tenants/udondo/knowledge.csv` | 店の知識。答えはここと、管理画面で書いた答えを根拠にする |
| `backend/eval/` | 評価用の質問と採点のスクリプト |
| `supabase/migrations/` | Supabase に流す SQL |

鍵がないときは偽の LLM で動くので、画面の確認だけなら鍵は要らない。

## 管理画面で答えを育てる

`/admin` を開き、合言葉を入れる。合言葉は次のどちらかになる。合言葉を変えると、前のログインはすべて切れる。

- 環境変数 `ADMIN_PASSWORD` があれば、その値を使う。12文字より短いと管理画面は開かない
- なければ、`tenant.yaml` の `admin.password_hash` と照らし合わせる。`backend` で `.venv/bin/python scripts/new_admin_password.py` を実行すると、ランダムな合言葉を作り、ハッシュを `tenant.yaml` に、合言葉を `.env.local` に書く。リポジトリは公開なので、自分で考えた短い合言葉のハッシュは置かない

- 「届いた質問」には、ウドンドが答えられなかった質問と、客が「まだ困っている」を押した質問が並ぶ。同じ質問は1つにまとまる。答えを書くか、見送る
- 「返事を試す」を押すと、保存する前にウドンドの返事を確かめられる
- 返事に「漫画」や「LINE」と出ると、それを開くボタンが付く。語とリンク先は `tenant.yaml` の `link_knowledge` で決める
- 「ウドンドの知識」では、足した答えと元からある知識を探して直せる。元からある知識は、いつでも直す前の文に戻せる

書いた答えは Supabase の `knowledge_base` に、`metadata.source` が `admin` の行として入る。ボットは1分ごとに読み直し、`knowledge.csv` に重ねて使う。ほかの行は前の版の残りで、読まない。Supabase が止まると、サーバーが入れ替わったあとは `knowledge.csv` だけで答える。

ボットはこの表の中身を信じて答えるので、外から書き込めないよう `supabase/migrations/003_protect_knowledge_base.sql` を流しておく。

## 元の知識を直す

`knowledge.csv` を直して push する。`is_active` を `false` にした行は使わない。直したあとは評価を流す。

```bash
cd backend
.venv/bin/python eval/run_eval.py --rpm 12
```

評価は本物の Gemini を呼び、無料枠の回数を使う。終わるまで5分ほどかかる。

## モデルの選び方

`tenant.yaml` の `llm.models` に書いた順に呼ぶ。先頭が決めた秒数のうちに話し始めなければ次も走らせ、早いほうの答えを使う。上限に達したモデルは、枠が戻るまで飛ばす。2026-12-31 に無料枠の鍵で測った結果は次のとおり。

| モデル | 最初の文字まで | 無料枠 |
|---|---|---|
| `gemini-3.5-flash-lite` | 0.6秒から6秒 | 1分15回ほど。1日の上限は AI Studio で確かめる |
| `gemini-3.1-flash-lite` | 0.8秒から1.2秒 | 1日の上限は AI Studio で確かめる |
| `gemini-3-flash-preview` | 1.3秒から2.9秒 | 1日の上限は AI Studio で確かめる |
| `gemini-4-helium` | 1秒から41秒 | 1日20回 |
| `gemini-4-hydrogen` | 60秒待っても返らない | 計測できず |
| `gemini-3.8-flash` | 4秒。混雑の 503 が多い | 計測できず |

全部のモデルが使えないときは、`knowledge.csv` から一番近い答えをそのまま出す。近い答えがなければ、公式 LINE を案内する。

## 無料枠の注意

Gemini API の無料枠では、送った内容が Google の製品改善に使われ、人が読むこともある。客の画面には、このことを書いていない。これを避けたいときは、請求を有効にした鍵に替え、`tenant.yaml` の `llm.billing` を `paid` にする。`paid` では `limits.daily_cost_jpy` が1日の費用の上限として働く。

## 手元で動かす

```bash
cp .env.example .env.local
cd backend
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/uvicorn src.main:app --port 8000
```

別の端末で画面を起動する。

```bash
cd frontend
npm install
npx next dev
```

http://localhost:3000 を開く。画面の `/api/v1` への通信は手元の FastAPI に転送される。バックエンドの番号を変えたときは `BACKEND_URL` で指定する。

## Supabase の準備

Supabase は会話と未回答の質問の記録と、管理画面で書いた答えに使う。つながらないときはメモリに切り替えて会話を続け、その間の記録は残らない。無料のプロジェクトは7日ほど使われないと止まる。`frontend/vercel.json` の `crons` が毎日4時台に `/api/v1/t/udondo/health` を呼び、DB を読んで止まりにくくしている。止まったかどうかは、同じ URL の `store` が `db` かどうかで確かめる。

1. Supabase の SQL エディタで `supabase/migrations/001_bot_tables.sql`、`003_protect_knowledge_base.sql`、`004_security_hardening.sql` を流す
2. `.env.local` と Vercel の環境変数に `NEXT_PUBLIC_SUPABASE_URL` とサービスロールの鍵 `SUPABASE_SERVICE_ROLE_KEY` を入れる

サービスロールの鍵はサーバーだけが使う。画面のコードには渡さない。

## テスト

```bash
cd backend
.venv/bin/python -m pytest
```

外部の API は呼ばない。
