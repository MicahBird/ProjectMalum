#!/usr/bin/env bash
# Run one Orange Pi 5 board test from the Mac that holds the serial adapter.
#
#   scripts/opi5_test.sh <test-name> <seconds>
#
# Copies build/work to the TFTP server, opens the serial console, stops U-Boot and types the commands in
# my_logs/<test-name>/commands.txt (one per line, # starts a comment). The last command, normally booti, is left
# running for <seconds>. The console log is my_logs/<test-name>/screenlog.0.
#
# Environment: SERIAL_DEV (/dev/cu.usbmodem*), BAUD (115200), TFTP_DEST (homelab:/srv/tftp),
# TFTP_ATTEMPTS (10), PROMPT_TIMEOUT (seconds to wait for U-Boot's prompt, 600).
#
# Must run with the bash 3.2 and screen 4.00 that macOS ships.
set -euo pipefail
export LC_ALL=C # the console carries bytes that are not UTF-8

die() {
    echo "opi5_test: $*" >&2
    exit 1
}

[ $# -eq 2 ] || die "usage: opi5_test.sh <test-name> <seconds>"
name=$1 run_seconds=$2
case $name in "" | */* | .*) die "test name must be a plain folder name: '$name'" ;; esac
case $run_seconds in "" | *[!0-9]*) die "seconds must be a whole number: '$run_seconds'" ;; esac

baud=${BAUD:-115200}
dest=${TFTP_DEST:-homelab:/srv/tftp}
attempts=${TFTP_ATTEMPTS:-10}
prompt_timeout=${PROMPT_TIMEOUT:-600}

cd "$(dirname "$0")/.."
dir=my_logs/$name
commands=$dir/commands.txt
[ -f "$commands" ] || die "no $commands"
command -v screen >/dev/null || die "screen not found"
command -v rsync >/dev/null || die "rsync not found"

device=${SERIAL_DEV:-}
if [ -z "$device" ]; then
    set -- /dev/cu.usbmodem*
    [ -e "$1" ] || die "no /dev/cu.usbmodem*; plug in the adapter or set SERIAL_DEV"
    [ $# -eq 1 ] || die "several serial devices ($*); set SERIAL_DEV"
    device=$1
fi

rsync -avhP build/work/* "$dest"

cd "$dir"
log=screenlog.0
# screen appends, so an earlier run's log is moved aside first.
if [ -e "$log" ]; then
    mv -n "$log" "screenlog-$(date +%Y%m%d-%H%M%S).txt"
    [ ! -e "$log" ] || die "could not move the old $dir/$log aside"
fi

session=opi5-$$
alive() {
    local list
    list=$(screen -ls 2>/dev/null || true)
    case $list in *".$session"[[:space:]]*) return 0 ;; *) return 1 ;; esac
}
stop_session() {
    if alive; then screen -S "$session" -X quit >/dev/null || true; fi
}
typed=$(mktemp)
trap 'stop_session; rm -f "$typed"' EXIT
trap 'exit 130' INT TERM

screen -dmS "$session" -L "$device" "$baud"
sleep 1
alive || die "screen could not open $device (is another screen session using it?)"
screen -S "$session" -X logfile flush 0 # the default writes the log only every 10 s
echo "opi5_test: $device at $baud; watch with: screen -x $session"

mark=0
set_mark() {
    mark=0
    if [ -e "$log" ]; then mark=$(($(wc -c <"$log"))); fi
}
# What the console printed since set_mark.
output() {
    [ -e "$log" ] || return 0
    tail -c +$((mark + 1)) "$log" | tr -d '\r\000'
}
at_prompt() {
    local text
    text=$(output)
    [ "${text##*$'\n'}" = "=> " ]
}

# Pasted from a file: screen's stuff command would expand ^x, $VAR and backslashes, and versions differ.
type_line() {
    alive || die "the screen session ended (adapter unplugged?)"
    printf '%s\r' "$1" >"$typed"
    screen -S "$session" -X readbuf "$typed"
    screen -S "$session" -p 0 -X paste .
}
interrupt() {
    alive || die "the screen session ended (adapter unplugged?)"
    screen -S "$session" -p 0 -X stuff $'\003'
}

wait_prompt() {
    local end=$((SECONDS + $1))
    until at_prompt; do
        [ $SECONDS -lt $end ] || return 1
        sleep 0.5
    done
}

echo "opi5_test: power on or reset the board now"
set_mark
end=$((SECONDS + prompt_timeout))
until text=$(output) && [[ $'\n'$text == *$'\n=> '* ]]; do
    [ $SECONDS -lt $end ] || die "no U-Boot prompt within $prompt_timeout s"
    interrupt
    sleep 0.3
done
sleep 1 # let the Ctrl-Cs already sent produce their prompts

# A transfer that prints no new '#' for a minute is stuck in retries.
tftp() {
    local try end progress seen last
    for ((try = 1; try <= attempts; try++)); do
        echo "opi5_test: $1 (attempt $try of $attempts)"
        set_mark
        type_line "$1"
        seen=0
        last=$SECONDS
        end=$((SECONDS + 1800))
        while ! at_prompt; do
            progress=$(output | tr -cd '#' | wc -c)
            if [ $((progress)) -gt $seen ]; then
                seen=$((progress))
                last=$SECONDS
            fi
            if [ $((SECONDS - last)) -ge 60 ] || [ $SECONDS -ge $end ]; then
                interrupt
                wait_prompt 30 || die "U-Boot did not return after Ctrl-C"
                break
            fi
            sleep 1
        done
        if [[ $(output) =~ Bytes\ transferred\ =\ [1-9] ]]; then return 0; fi
        sleep 2
    done
    die "no data after $attempts attempts: $1"
}

lines=()
while IFS= read -r line || [ -n "$line" ]; do
    line=${line%$'\r'}
    case $line in "" | "#"*) continue ;; esac
    lines+=("$line")
done <commands.txt
[ ${#lines[@]} -gt 0 ] || die "$commands has no commands"

last_index=$((${#lines[@]} - 1))
for ((i = 0; i <= last_index; i++)); do
    line=${lines[$i]}
    if [ $i -eq $last_index ]; then break; fi
    case $line in
    booti\ *) die "booti must be the last command in $commands" ;;
    tftp\ * | tftpboot\ *) tftp "$line" ;;
    *)
        echo "opi5_test: $line"
        set_mark
        type_line "$line"
        wait_prompt 120 || die "no prompt after: $line"
        ;;
    esac
done

echo "opi5_test: $line, then $run_seconds s"
set_mark
type_line "$line"
end=$((SECONDS + run_seconds))
while [ $SECONDS -lt $end ]; do
    alive || die "the screen session ended during the run"
    sleep 1
done
echo "opi5_test: done; log in $dir/$log"
