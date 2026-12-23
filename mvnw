#!/bin/sh
set -eu
module="$(dirname "$0")/control-plane"
for option in "$@"; do
    case "$option" in
        -f|--file|--file=*) exec "$module/mvnw" "$@" ;;
    esac
done
exec "$module/mvnw" -f "$module/pom.xml" "$@"
