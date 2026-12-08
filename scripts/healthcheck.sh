#!/bin/sh
# Docker HEALTHCHECK script for hdradio2icecast
# Reads the JSON health blob written by supervisor.py
set -e

HEALTH_FILE="/tmp/radio_health"

# 1. File must exist
if [ ! -f "$HEALTH_FILE" ]; then
    echo "no health file"
    exit 1
fi

# 2. File must have been updated within the last 60 seconds
if [ -z "$(find "$HEALTH_FILE" -mmin -1 2>/dev/null)" ]; then
    echo "health file stale"
    exit 1
fi

# 3. File must report healthy
if grep -q '"healthy": true' "$HEALTH_FILE"; then
    exit 0
fi

echo "unhealthy"
exit 1
