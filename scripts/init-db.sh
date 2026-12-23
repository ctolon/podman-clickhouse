#!/usr/bin/env bash
# Run once on ONE node while all three nodes are up. Safe to re-run.
. "$(dirname "$0")/lib.sh"
load .env secrets.env
# Replicated database: DDL propagates to all nodes and a rebuilt node recovers its schema from Keeper
# app: analytics. langfuse: tables are created by Langfuse's own migrations.
dbs=(app); [ "${LANGFUSE_ENABLED:-true}" != true ] || dbs+=(langfuse)
for db in "${dbs[@]}"; do
  ch admin "CREATE DATABASE IF NOT EXISTS $db ON CLUSTER ch_cluster ENGINE = Replicated('/clickhouse/databases/$db', '{shard}', '{replica}')"
  echo "Database $db is ready."
done
