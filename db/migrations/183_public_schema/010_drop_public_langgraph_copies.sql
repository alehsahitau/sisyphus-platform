-- Удаление legacy-копий таблиц LangGraph из схемы `public`.
--
-- Bootstrap исторически создавал копии `checkpoints`/`store` в `public` «на
-- случай DSN без `search_path`». Целевая схема — только `langgraph`: копии
-- дублируют PII и расходятся с источником истины. Миграция удаляет пустые
-- копии; непустая останавливает применение, потому что данные нельзя терять:
-- их нужно перенести в `langgraph` и повторить release.
--
-- Миграция одноразовая (ledger), `maintenance/040_drop_public_langgraph_copies.sql`
-- повторяет ту же очистку после restore drill (maintenance применяется повторно).

DO $$
DECLARE
    v_table TEXT;
    v_rows BIGINT;
    v_data_tables TEXT[] := ARRAY[
        'public.checkpoints',
        'public.checkpoint_blobs',
        'public.checkpoint_writes',
        'public.store'
    ];
BEGIN
    FOREACH v_table IN ARRAY v_data_tables LOOP
        IF to_regclass(v_table) IS NULL THEN
            CONTINUE;
        END IF;
        EXECUTE format('SELECT count(*) FROM %s', v_table) INTO v_rows;
        IF v_rows > 0 THEN
            RAISE EXCEPTION
                'В % есть % строк: перенесите данные в langgraph и удалите public-копию вручную',
                v_table,
                v_rows;
        END IF;
    END LOOP;

    FOREACH v_table IN ARRAY v_data_tables LOOP
        EXECUTE format('DROP TABLE IF EXISTS %s', v_table);
    END LOOP;

    -- Таблицы версий содержат только маркеры; пользовательских данных в них нет.
    DROP TABLE IF EXISTS public.checkpoint_migrations;
    DROP TABLE IF EXISTS public.store_migrations;
END;
$$;
