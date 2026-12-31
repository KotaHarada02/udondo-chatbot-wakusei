-- 管理画面で書いた答えは knowledge_base に入り、ボットはそれを信じて客に答える。
-- 公開用の鍵を持つ人が読み書きできないよう、RLS を有効にして、公開用の権限も外す。
-- サーバーはサービスロールの鍵を使うので、影響を受けない。何度流してもよい。

alter table knowledge_base enable row level security;
revoke all on knowledge_base from anon, authenticated;
