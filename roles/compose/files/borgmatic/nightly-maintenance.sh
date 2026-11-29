#!/usr/bin/env bash
# Run on the production host. All services except Borg are offline during backup.
set -uo pipefail

compose=(docker compose --ansi never -f /svc/volumes/docker-compose/docker-compose.yaml)

report_command() {
    local failure_message=$1
    shift
    local output
    if output=$("$@" 2>&1); then
        return 0
    fi
    printf '%s\n%s\n' "$failure_message" "$output" >&2
    return 1
}

image_id() {
    local output
    if output=$(docker image inspect --format '{{.Id}}' "$1" 2>&1); then
        printf '%s\n' "${output#sha256:}"
    elif [[ "$output" == *'No such image:'* || "$output" == *'No such object:'* ]]; then
        printf '%s\n' '(missing)'
    else
        printf 'Cannot inspect image %s\n%s\n' "$1" "$output" >&2
        return 1
    fi
}

restart_services() {
    report_command 'Docker service recovery failed.' \
        "${compose[@]}" start --wait --wait-timeout 180 "${services[@]}"
}

cleanup() {
    result=$?
    trap - EXIT INT TERM
    if [[ -n "$pull_pid" ]]; then
        kill "$pull_pid" 2>/dev/null || true
        wait "$pull_pid" || true
        echo 'Image pull interrupted before updates could be applied.' >&2
    fi
    if $restart_needed; then
        if restart_services; then
            echo 'Existing Docker services restarted - OK'
        else
            echo 'Restart failed; check docker compose ps and restore services manually.' >&2
            result=1
        fi
    fi
    exit "$result"
}

run_maintenance() {
    services=()
    applications=()
    databases=()
    restart_needed=false
    pull_pid=

    exec 9>/run/lock/compose-backup.lock
    echo 'Waiting for running service jobs or another maintenance run to finish...'
    flock -x 9

    trap cleanup EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM

    # Verify Borg's existing passphrase file before interrupting services.
    "${compose[@]}" exec -T borg-backup sh -ec 'test -r "$BORG_PASSPHRASE_FILE"'
    running=$("${compose[@]}" ps --status running --services)
    while IFS= read -r service; do
        [[ -n "$service" && "$service" != borg-backup ]] || continue
        services+=("$service")
        # Keep this classification in sync when adding a database service.
        case "$service" in
            mysql_*|mariadb_*|pgsql_*|redis_*) databases+=("$service") ;;
            *) applications+=("$service") ;;
        esac
    done <<< "$running"
    [[ ${#services[@]} -gt 0 ]] || { echo 'No running services to back up.' >&2; exit 1; }

    image_names=$("${compose[@]}" config --images | LC_ALL=C sort -u)
    [[ -n "$image_names" ]] || { echo 'No Compose images found.' >&2; exit 1; }
    images=()
    old_ids=()
    image_width=${#image_header}
    while IFS= read -r image; do
        images+=("$image")
        old_id=$(image_id "$image")
        old_ids+=("$old_id")
        if (( ${#image} > image_width )); then
            image_width=${#image}
        fi
    done <<< "$image_names"

    restart_needed=true
    if [[ ${#applications[@]} -gt 0 ]]; then
        report_command 'Docker application stop failed.' \
            "${compose[@]}" stop --timeout 120 "${applications[@]}"
    fi
    if [[ ${#databases[@]} -gt 0 ]]; then
        report_command 'Docker database stop failed.' \
            "${compose[@]}" stop --timeout 120 "${databases[@]}"
    fi

    # Do not archive a database that was killed after its shutdown timeout.
    containers=$("${compose[@]}" ps --all --quiet "${services[@]}")
    [[ -n "$containers" ]] || { echo 'Stopped containers not found.' >&2; exit 1; }
    while IFS= read -r container; do
        state=$(docker inspect --format '{{.State.Running}} {{.State.ExitCode}} {{.State.OOMKilled}} {{index .Config.Labels "com.docker.compose.service"}}' "$container")
        read -r active status oom service <<< "$state"
        if [[ "$active" != false || "$status" == 137 || "$oom" != false ]]; then
            echo "Container $container did not stop safely ($state); aborting backup." >&2
            exit 1
        fi
        case "$service" in
            mysql_*|mariadb_*|pgsql_*|redis_*)
                [[ "$status" == 0 ]] || { echo "$service exited with $status; aborting backup." >&2; exit 1; } ;;
        esac
    done <<< "$containers"
    echo 'Docker services stopped - OK'

    "${compose[@]}" pull --policy always > "$report_dir/pull.log" 2>&1 &
    pull_pid=$!

    echo 'Creating Borg archive...'
    "${compose[@]}" exec -T borg-backup sh -ec '
        BORG_PASSPHRASE=$(cat "$BORG_PASSPHRASE_FILE")
        export BORG_PASSPHRASE
        exec borgmatic create --verbosity 1 --stats
    '
    if wait "$pull_pid"; then
        pull_pid=
    else
        pull_pid=
        echo 'Image pull failed; starting existing containers without applying image updates.' >&2
        cat "$report_dir/pull.log" >&2
        exit 1
    fi

    printf '\n%-*s  %-12s  %s\n' "$image_width" "$image_header" 'Old image ID' 'New image ID'
    for index in "${!images[@]}"; do
        new_id=$(image_id "${images[index]}")
        old_id=${old_ids[index]}
        if [[ "$old_id" == "$new_id" ]]; then
            new_id=
        fi
        printf '%-*s  %-12s  %s\n' "$image_width" "${images[index]}" "${old_id:0:12}" "${new_id:0:12}"
    done

    report_command 'Docker service startup failed.' \
        "${compose[@]}" up --detach --wait --wait-timeout 180 --no-deps --pull never "${services[@]}" borg-backup
    restart_needed=false
    printf '\nDocker services started - OK\n'
}

image_header='Docker image'
report_dir=$(mktemp -d) || exit 1
report=$report_dir/report
trap 'rm -rf -- "$report_dir"' EXIT

# Keep errexit in the maintenance subprocess and collect both pipeline statuses.
(
    trap - EXIT
    set -e
    run_maintenance
) 2>&1 | tee "$report"
read -r maintenance_status report_status <<< "${PIPESTATUS[*]}"

subject='Nightly maintenance: SUCCESS'
if (( maintenance_status != 0 || report_status != 0 )); then
    subject='Nightly maintenance: FAILED'
fi

if ! "${compose[@]}" exec -T borg-backup sh -ec '
    {
        printf "From: %s\nTo: %s\nSubject: %s\n\n" "$MAIL_FROM" "$MAIL_TO" "$1"
        cat
    } | sendmail -t
' sh "$subject" < "$report"; then
    echo 'Could not send nightly maintenance report.' >&2
    report_status=1
fi

if (( maintenance_status != 0 )); then
    exit "$maintenance_status"
fi
exit "$report_status"
