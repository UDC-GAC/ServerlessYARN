#!/usr/bin/env bash
scriptDir=$(dirname -- "$(readlink -f -- "$BASH_SOURCE")")
port=$1
autoreload=${2:-false}

PROVISION_DIR=$(realpath $scriptDir/../..)

# Create/update the tables of Django's built-in apps (admin, auth, contenttypes, sessions) in db.sqlite3.
# It is idempotent: already applied migrations are skipped, so it is safe to run on every start.
# The UI does not rely on the database, so a failure here should not prevent the server from starting.
python3 $scriptDir/manage.py migrate --noinput || echo "WARNING: Django migrations could not be applied, starting the server anyway"

RUNSERVER_CMD=(python3 $scriptDir/manage.py runserver 0:$port)

if [ "${autoreload,,}" == "true" ]; then
    ## Development only: restart the server whenever the configuration loaded by settings.py changes
    # runserver already reloads itself on Python code changes, but it only watches Python modules
    # (Django 2.1 offers no way to add other files to its reloader)
    # The server is not restarted when it exits on its own (e.g., invalid configuration), it waits for the next change instead
    # Polling is forced because inotify does not receive changes made from the host on shared folders (e.g., vboxsf in virtual mode)
    # Keep these patterns in sync with the files read in serverless_containers_web/settings.py
    WATCHED_PATTERNS=(
        '**/config/config.yml'
        '**/vars/main.yml'
        '**/vars/bigdata.yml'
    )
    exec watchmedo auto-restart \
        -d $PROVISION_DIR/config \
        -d $PROVISION_DIR/vars \
        -p "$(IFS=';'; echo "${WATCHED_PATTERNS[*]}")" \
        --debug-force-polling \
        --signal SIGTERM \
        --debounce-interval 1 \
        --no-restart-on-command-exit \
        -- "${RUNSERVER_CMD[@]}"
else
    exec "${RUNSERVER_CMD[@]}"
fi
