-- LiteLLM の DB の控え(読み取りのみ)。書き出し・取り込みの前後で行数を照合するために使う。
-- 出力: info|<名前>|<値> と rows|<表名>|<行数>
SELECT 'info', 'server_version', current_setting('server_version');
SELECT 'info', 'last_migration',
       coalesce((SELECT migration_name FROM "_prisma_migrations"
                 ORDER BY finished_at DESC NULLS LAST LIMIT 1), '')
WHERE to_regclass('public."_prisma_migrations"') IS NOT NULL;
SELECT 'rows', table_name,
       (xpath('/row/c/text()',
              query_to_xml(format('SELECT count(*) AS c FROM %I.%I', table_schema, table_name), false, true, '')))[1]::text
FROM information_schema.tables
WHERE table_schema = 'public' AND table_type = 'BASE TABLE'
ORDER BY table_name;
-- チームと仮想キーの「使えるモデル」に書かれた論理名(取り込み先のゲートウェイの設定に同じ名前があるかを確かめるため)
SELECT 'model', m, count(*)::text
FROM (SELECT unnest(models) AS m FROM "LiteLLM_TeamTable"
      UNION ALL
      SELECT unnest(models) AS m FROM "LiteLLM_VerificationToken") t
WHERE to_regclass('public."LiteLLM_TeamTable"') IS NOT NULL
GROUP BY m
ORDER BY m;
