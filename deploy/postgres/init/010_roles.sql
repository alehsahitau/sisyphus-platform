-- Первичные роли prod-like стенда. Выполняется один раз на пустом volume
-- под POSTGRES_USER (owner), не под runtime-ролью.
--
-- Runtime получает только DML; DDL делает sisyphus_migrator через release-job.

CREATE ROLE sisyphus_migrator LOGIN PASSWORD 'sisyphus_migrator_pass';
CREATE ROLE sisyphus_user LOGIN PASSWORD 'sisyphus_pass';

GRANT CONNECT ON DATABASE sisyphus_dev TO sisyphus_migrator, sisyphus_user;
GRANT CREATE ON DATABASE sisyphus_dev TO sisyphus_migrator;
GRANT CREATE, USAGE ON SCHEMA public TO sisyphus_migrator;

-- Runtime не должен создавать объекты даже в public.
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
