#!/usr/bin/with-contenv bashio
# shellcheck shell=bash

# Ingress requests come from the Supervisor at this address; nothing else may
# reach the UI. HA_URL and HA_TOKEN are left unset under the Supervisor, so
# the app talks to http://supervisor/core with SUPERVISOR_TOKEN.
# Running the image by hand for development? Pass ALLOWED_CLIENTS= (empty)
# to open the UI to the published port.
export ALLOWED_CLIENTS="${ALLOWED_CLIENTS-172.30.32.2}"

bashio::log.info "Starting Health Inbox"
cd /opt/health_inbox || exit 1
exec python3 -m app
