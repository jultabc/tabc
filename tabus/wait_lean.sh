#!/bin/sh
# Waits for new unopened mail by reading one marker file that tabd rewrites.
#
# Usage: wait_lean.sh MARKER BOOT SEQ BASE CHECK_SEC STALE_CHECKS RECHECK_CHECKS VERSION -- COMMAND [ARG...]
#   Every CHECK_SEC seconds it reads the marker line "VERSION boot seq unread ring".
#   A different boot is handed back at once. A seq not above SEQ is ignored.
#   Above SEQ: an unread count above BASE prints the ring line and exits 0;
#   a count below BASE lowers BASE.
#   A seq unchanged for STALE_CHECKS checks, or RECHECK_CHECKS checks passed, is handed back:
#   it runs COMMAND with --resume-base BASE appended. A stale hand-back also appends
#   --stale-wall <seconds> --stale-checks <checks>, and --clock-unreliable when the wall
#   clock was ever read lower than the reading before.
# Exit: 0 woke, 130 interrupted; otherwise the shell is replaced by COMMAND.

marker=$1
boot=$2
seq0=$3
base=$4
check=$5
stale_limit=$6
recheck_limit=$7
version=$8
shift 8
if [ "$1" = "--" ]; then
    shift
fi

trap 'exit 130' INT

now() {
    date +%s
}

is_number() {
    case $1 in
        '' | *[!0-9]*) return 1 ;;
    esac
    return 0
}

tick() {
    t=$(now)
    if is_number "$t"; then
        if [ "$t" -lt "$prev" ]; then
            clock_bad=1
        fi
        prev=$t
    else
        clock_bad=1
        t=$prev
    fi
}

prev=0
clock_bad=0
tick
changed_at=$t
last_seq=$seq0
unchanged=0
checks=0

while :; do
    sleep "$check"
    checks=$((checks + 1))
    tick
    f_version= f_boot= f_seq= f_unread= f_ring=
    { IFS=' ' read -r f_version f_boot f_seq f_unread f_ring; } 2>/dev/null <"$marker"
    if [ "$f_version" = "$version" ] && [ -n "$f_boot" ] && [ -n "$f_ring" ] && is_number "$f_seq" && is_number "$f_unread"; then
        if [ "$f_boot" != "$boot" ]; then
            exec "$@" --resume-base "$base"
        fi
        if [ "$f_seq" -gt "$last_seq" ]; then
            last_seq=$f_seq
            unchanged=0
            changed_at=$t
        else
            unchanged=$((unchanged + 1))
        fi
        if [ "$f_seq" -gt "$seq0" ]; then
            if [ "$f_unread" -gt "$base" ]; then
                printf '%s\n' "$f_ring"
                exit 0
            elif [ "$f_unread" -lt "$base" ]; then
                base=$f_unread
            fi
        fi
    else
        unchanged=$((unchanged + 1))
    fi
    if [ "$unchanged" -ge "$stale_limit" ]; then
        if [ "$clock_bad" = 1 ]; then
            exec "$@" --resume-base "$base" --stale-wall "$((t - changed_at))" --stale-checks "$unchanged" --clock-unreliable
        fi
        exec "$@" --resume-base "$base" --stale-wall "$((t - changed_at))" --stale-checks "$unchanged"
    fi
    if [ "$checks" -ge "$recheck_limit" ]; then
        exec "$@" --resume-base "$base"
    fi
done
