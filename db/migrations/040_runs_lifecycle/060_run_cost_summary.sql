-- Экономика запусков: стоимость по статусам и «цена принятого результата».
--
-- `accepted` здесь — только `completed`: `degraded` означает усечённый ответ,
-- `failed`/`cancelled`/`interrupted` — незавершённый результат. `cost_per_accepted`
-- делит весь расход (включая неудачные попытки) на число completed: это реальная
-- цена одного принятого результата, а не стоимость только успешного запуска.
-- `runs_without_price` показывает, у скольких запусков не было тарифа.
--
-- DROP перед CREATE: `CREATE OR REPLACE VIEW` не меняет тип существующей
-- колонки, поэтому повторное применение файла после правки типов падает.

DROP VIEW IF EXISTS app.run_cost_per_accepted;
DROP VIEW IF EXISTS app.run_cost_by_status;

CREATE OR REPLACE VIEW app.run_cost_by_status AS
SELECT agent_id,
       provider,
       model,
       status,
       count(*)::bigint AS runs,
       COALESCE(sum(total_tokens), 0)::bigint AS total_tokens,
       COALESCE(sum(cost_usd), 0)::numeric(14, 6) AS total_cost_usd,
       COALESCE(round(avg(wall_clock_ms)), 0)::bigint AS avg_wall_clock_ms,
       count(*) FILTER (WHERE cost_usd IS NULL)::bigint AS runs_without_price
  FROM app.run_metrics
 GROUP BY agent_id, provider, model, status;

COMMENT ON VIEW app.run_cost_by_status IS
    'Стоимость, токены и wall clock по agent/provider/model/status.';

CREATE OR REPLACE VIEW app.run_cost_per_accepted AS
SELECT agent_id,
       provider,
       model,
       count(*)::bigint AS runs,
       count(*) FILTER (WHERE status = 'completed')::bigint AS accepted_runs,
       count(*) FILTER (WHERE status = 'degraded')::bigint AS degraded_runs,
       count(*) FILTER (WHERE status IN ('failed', 'cancelled', 'interrupted'))::bigint AS unsuccessful_runs,
       COALESCE(sum(cost_usd), 0)::numeric(14, 6) AS total_cost_usd,
       COALESCE(sum(cost_usd) FILTER (WHERE status = 'completed'), 0)::numeric(14, 6) AS accepted_cost_usd,
       (
           COALESCE(sum(cost_usd), 0)
           / NULLIF(count(*) FILTER (WHERE status = 'completed'), 0)
       )::numeric(14, 6) AS cost_per_accepted,
       count(*) FILTER (WHERE cost_usd IS NULL)::bigint AS runs_without_price
  FROM app.run_metrics
 GROUP BY agent_id, provider, model;

COMMENT ON VIEW app.run_cost_per_accepted IS
    'Цена принятого результата: весь cost / число completed; degraded не считается accepted.';
