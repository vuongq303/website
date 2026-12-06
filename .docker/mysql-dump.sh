#!/bin/sh
set -eu
export MYSQL_PWD="$MYSQL_PASSWORD"
exec mysqldump --user="$MYSQL_USER" --single-transaction --quick --no-tablespaces --set-gtid-purged=OFF "$MYSQL_DATABASE"
