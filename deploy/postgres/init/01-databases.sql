-- Runs once on an empty dev volume; also reapplied by make db-reset.
CREATE DATABASE planner_dev;
CREATE DATABASE planner_test;
-- In development the superuser planner owns both databases.
\connect planner_dev
CREATE EXTENSION IF NOT EXISTS pgcrypto;
\connect planner_test
CREATE EXTENSION IF NOT EXISTS pgcrypto;
