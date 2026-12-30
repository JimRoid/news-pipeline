-- Supabase（PostgreSQL）資料表，之後要改用 Supabase 時在 SQL Editor 執行。
-- 本地原型在沒有設定 SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY 時，
-- 會改寫入 var/articles.sqlite，欄位與這裡相同。

create table if not exists public.articles (
  slug text primary key,
  title text not null,
  description text,
  pub_date timestamptz,
  lang text default 'zh-TW',
  tags jsonb default '[]'::jsonb,
  sources jsonb default '[]'::jsonb,
  source_url text,
  source_urls jsonb default '[]'::jsonb,
  cover text,
  generated_by text,
  mock boolean default false,
  body text,
  published_at timestamptz default now(),
  commit_sha text
);

-- 發布腳本使用 service role key 從伺服器端寫入，因此不開放匿名寫入。
alter table public.articles enable row level security;

-- 若網站需要公開讀取，可加上唯讀政策：
-- create policy "public read articles" on public.articles for select using (true);
