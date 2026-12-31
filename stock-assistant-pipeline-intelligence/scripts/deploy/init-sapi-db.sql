-- Mounted into postgres's /docker-entrypoint-initdb.d/, so it runs once, when the volume is
-- first initialised (after POSTGRES_DB has created SADI's `sadi`).
CREATE DATABASE sapi;
