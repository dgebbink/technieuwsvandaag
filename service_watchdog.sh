#!/usr/bin/env bash
# service_watchdog.sh — controleert supervisor-services en logt-bestandsrechten
# Draait elke 5 minuten via cron.
set -euo pipefail

PROJECT_DIR="/home/dgebbink/projects/technieuwsvandaag"
LOGS_DIR="${PROJECT_DIR}/logs"
LOG_OWNER="dgebbink"
SERVICES=("tnv-approval-server")

fixed=()
alerts=()

# Fix log file ownership
while IFS= read -r f; do
    owner=$(stat -c '%U' "$f")
    if [[ "$owner" != "$LOG_OWNER" ]]; then
        sudo chown "${LOG_OWNER}:${LOG_OWNER}" "$f"
        fixed+=("Rechten hersteld: $(basename "$f") (was: $owner)")
    fi
done < <(find "$LOGS_DIR" -type f)

# Check en herstart gestopte services
for svc in "${SERVICES[@]}"; do
    status=$(sudo supervisorctl status "$svc" 2>/dev/null | awk '{print $2}')
    if [[ "$status" != "RUNNING" ]]; then
        sudo supervisorctl restart "$svc" > /dev/null 2>&1
        sleep 3
        new_status=$(sudo supervisorctl status "$svc" 2>/dev/null | awk '{print $2}')
        if [[ "$new_status" == "RUNNING" ]]; then
            fixed+=("Service herstart: $svc (was: $status)")
        else
            alerts+=("FOUT: $svc staat op $new_status en kon niet worden herstart.")
        fi
    fi
done

# Herstart de approval-server als zijn code nieuwer is dan het proces.
# Python leest een module één keer in; de server importeert o.a.
# image_generator pas bij een dashboard-job, dus na een wijziging aan config.py
# mengde hij oude en nieuwe code (2026-12-21: "cannot import name
# 'IMAGE_PAID_RESERVE' from 'config'"). Geen herstart zolang er een job loopt
# (/busy), en pas als de laatste wijziging een minuut oud is — niet midden in
# het opslaan van meerdere bestanden.
APPROVAL_SVC="tnv-approval-server"
APPROVAL_PORT=$(grep -oP '^APPROVAL_PORT=\K[0-9]+' "${PROJECT_DIR}/.env" 2>/dev/null || true)
APPROVAL_PORT="${APPROVAL_PORT:-5055}"
pid=$(sudo supervisorctl pid "$APPROVAL_SVC" 2>/dev/null || true)
if [[ "$pid" =~ ^[1-9][0-9]*$ ]]; then
    now=$(date +%s)
    started=$(( now - $(ps -o etimes= -p "$pid" | tr -d ' ') ))
    newest=$(find "$PROJECT_DIR" -maxdepth 2 -name '*.py' -not -path '*/venv/*' \
                 -printf '%T@\n' -o -path "${PROJECT_DIR}/.env" -printf '%T@\n' \
             | sort -n | tail -1 | cut -d. -f1)
    newest="${newest:-0}"
    if (( newest > started && now - newest >= 60 )); then
        n_busy=$(curl -s -m 5 "http://127.0.0.1:${APPROVAL_PORT}/busy" \
                 | grep -oP '"busy":\s*\K[0-9]+' || true)
        if [[ "$n_busy" == "0" ]]; then
            sudo supervisorctl restart "$APPROVAL_SVC" > /dev/null 2>&1
            sleep 3
            if [[ "$(sudo supervisorctl status "$APPROVAL_SVC" 2>/dev/null | awk '{print $2}')" == "RUNNING" ]]; then
                fixed+=("Service herstart: $APPROVAL_SVC (code gewijzigd na start)")
            else
                alerts+=("FOUT: $APPROVAL_SVC draait niet meer na herstart wegens codewijziging.")
            fi
        elif [[ -z "$n_busy" ]]; then
            # Oude server zonder /busy, of hij reageert niet: alleen melden.
            alerts+=("$APPROVAL_SVC: code gewijzigd na start, maar /busy gaf geen antwoord — niet herstart.")
        fi
        # n_busy > 0: job loopt, volgende ronde opnieuw proberen.
    fi
fi

# Meld wat er gerepareerd of mis is in de log (cron schrijft stdout naar
# logs/service_watchdog.log). Telegram is op 2026-11-17 verwijderd: niet gebruikt.
if (( ${#fixed[@]} > 0 || ${#alerts[@]} > 0 )); then
    ts=$(date '+%Y-%m-%d %H:%M:%S')
    for msg in "${fixed[@]}"; do echo "[$ts] $msg"; done
    for msg in "${alerts[@]}"; do echo "[$ts] $msg"; done
fi
