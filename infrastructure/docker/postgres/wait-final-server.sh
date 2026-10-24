#!/bin/sh
# Waits for this container's final PostgreSQL server: run in the postgres container by
# bootstrap.sh before the first deployment checks the database (scripts/verify_database_setup.py
# runs it against the image as it initialises a volume).
#
#   wait-final-server.sh [seconds]    exit 0: the final server is up; 1: not within the time
#
# On an empty volume the official image runs its init scripts on a temporary server that
# listens on its socket only (listen_addresses is empty), then stops it and starts the final
# server, which listens on TCP and reads production.conf. A socket that answers is not enough:
# only an answer over TCP, then a session that shows listen_addresses set, is the final server.
# Tries once a second; on a timeout it says what it saw last. It never touches the data.
set -eu

limit="${1:-180}"
case "$limit" in '' | *[!0-9]*) echo "the time limit is a number of seconds" >&2; exit 2 ;; esac
user="${POSTGRES_USER:-postgres}"
waited=0
seen="no server answers"
while :; do
  if pg_isready -q -h 127.0.0.1 -p 5432 -U "$user" -d postgres; then
    listen="$(psql -U "$user" -d postgres -qtAX -c "SHOW listen_addresses" 2> /dev/null || true)"
    if [ -n "$listen" ]; then
      echo "the final PostgreSQL server is up (listen_addresses $listen)"
      exit 0
    fi
    seen="a server answers over TCP, but no session on it could be read"
  else
    socket=0
    pg_isready -q -U "$user" -d postgres || socket=$?
    case "$socket" in
      0) seen="only the image's init server answers (on its socket, not over TCP)" ;;
      1) seen="the server is starting or shutting down (it refuses connections)" ;;
      *) seen="no server answers" ;;
    esac
  fi
  if [ "$waited" -ge "$limit" ]; then
    echo "the final PostgreSQL server was not up within $limit s (last seen: $seen)" >&2
    exit 1
  fi
  sleep 1
  waited=$((waited + 1))
done
