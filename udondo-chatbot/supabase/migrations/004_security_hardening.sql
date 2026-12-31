-- bot_* テーブルと RPC 関数の権限を絞り込み、search_path を固定する。何度流してもよい。
-- サーバーはサービスロールの鍵を使うので、影響を受けない。

revoke all on table
  public.bot_sessions,
  public.bot_turns,
  public.bot_usage,
  public.bot_daily_costs,
  public.bot_unanswered,
  public.bot_rate_limits
from public, anon, authenticated;

create or replace function public.bot_add_daily_cost(
  p_tenant_id text, p_day date, p_jpy numeric, p_conversations integer, p_turns integer
) returns void language sql set search_path = public, pg_temp as $$
  insert into public.bot_daily_costs (tenant_id, day, cost_jpy, conversations, turns)
  values (p_tenant_id, p_day, p_jpy, p_conversations, p_turns)
  on conflict (tenant_id, day) do update set
    cost_jpy = public.bot_daily_costs.cost_jpy + excluded.cost_jpy,
    conversations = public.bot_daily_costs.conversations + excluded.conversations,
    turns = public.bot_daily_costs.turns + excluded.turns,
    updated_at = now();
$$;

create or replace function public.bot_hit(p_tenant_id text, p_key text)
returns integer language sql set search_path = public, pg_temp as $$
  insert into public.bot_rate_limits (tenant_id, key, count) values (p_tenant_id, p_key, 1)
  on conflict (tenant_id, key) do update set count = public.bot_rate_limits.count + 1
  returning count;
$$;

revoke all on function public.bot_add_daily_cost(text, date, numeric, integer, integer) from public, anon, authenticated;
revoke all on function public.bot_hit(text, text) from public, anon, authenticated;
grant execute on function public.bot_add_daily_cost(text, date, numeric, integer, integer) to service_role;
grant execute on function public.bot_hit(text, text) to service_role;

create index if not exists bot_rate_limits_created_at on public.bot_rate_limits (created_at);
