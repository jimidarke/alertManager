#!/usr/bin/env bash
#
# alert-console.sh - live console view of an Alert Manager feed
#
# Settings and the feed cursor live in ./.alert-console of the directory you
# run it from, so each directory is its own view. See README.md.
# Feed contract: docs/ALERT_FEED.md.
#
# Dependencies: bash, curl, jq 1.6+, flock (util-linux), coreutils.
#
# shellcheck disable=SC2015  # `a && b || die` is intended: die if either fails

set -uo pipefail
umask 077

CONSOLE_VERSION="1.2.0"
DEFAULT_URL="https://alert.d-t.pw"
FIRST_RUN_SECONDS=3600
MAX_MESSAGE=100          # characters of the message shown; --json is never cut
STATE_DIR="$PWD/.alert-console"
CONFIG="$STATE_DIR/config.json"

# Alert text is untrusted: anything that could move the cursor, change colours,
# reorder text or start a new line becomes a space. (Joining matches is several
# times faster than gsub on long multi-line messages.)
JQ_CLEAN='def clean: tostring | [match("[^\\p{Cc}\\p{Cf}\\p{Zl}\\p{Zp}\\s]+"; "g").string] | join(" ");'

# One alert as a line of text. Needs $color and $max.
# shellcheck disable=SC2016  # $color etc. are jq variables
JQ_LINE='def paint($code): if $color == 1 and $code then "\u001b[\($code)m\(.)\u001b[0m" else . end;
def client_name: if (.client // "") == "" then "-" else .client end;
def line:
    (.level | clean) as $level
    | (.message // "" | clean | if length > $max then .[:$max] + "..." else . end) as $message
    | "\(.received_at | localtime | strftime("%Y-%m-%d %H:%M:%S")) "
      + ($level | ascii_upcase | paint({critical: "1;31", warning: "33", notice: "36", info: "32", debug: "2"}[$level])) + " "
      + ("\(client_name | clean)/\(.source // "" | clean)" | paint("94"))
      + ": \(.title // "" | clean) - \($message)";'

# Whether an alert matches the client selection. Needs $clients.
# shellcheck disable=SC2016
JQ_WANTED='def wanted: client_name as $client | $clients == "" or any($clients | split(",")[]; . == $client);'

# How long ago an epoch second was: "just now", "10 minutes ago", "2.5 hours ago". Needs $now.
# shellcheck disable=SC2016
JQ_AGO='def ago:
    def unit($n; $name): "\($n) \($name)\(if $n == 1 then "" else "s" end) ago";
    def tenths: (. * 10 | round) / 10;
    ([$now - ., 0] | max) as $s
    | if $s < 60 then "just now"
      elif $s < 3600 then unit($s / 60 | floor; "minute")
      elif $s < 86400 then unit($s / 3600 | tenths; "hour")
      else unit($s / 86400 | tenths; "day") end;'

usage() {
    cat <<EOF
alert-console v${CONSOLE_VERSION} - live console view of an Alert Manager feed

Usage:
  alert-console.sh [options]        show what's new since last time, then keep polling
  alert-console.sh config           guided setup for this directory
  alert-console.sh status [--json]  what this account can see
  alert-console.sh docs             the server's feed documentation

Options (this run only):
  --once              print what's new and exit
  --since WHEN        start from 30m, 6h, 2d ago or a UTC epoch second;
                      ignores the saved position and leaves it unchanged
  --clients A,B       only these clients ("-" means alerts with no client)
  --levels A,B        only these levels
  --categories A,B    only these categories
  --source NAME       only this source (exact match)
  --json              one JSON object per line
  --stream            print alerts as a running log, even on a terminal
  -h, --help          show this help
  -V, --version       print version

"all" clears a saved filter, e.g. --levels all.
Settings are kept in ./.alert-console of the current directory, so each
directory is a separate view with its own login, filters and position.

Exit codes: 0 success or Ctrl+C, 1 network/HTTP/output error, 2 usage or local configuration error.
EOF
}

log() { printf 'alert-console: %s\n' "$*" >&2; }
die() { local code="$1"; shift; restore_terminal; log "error: $*"; exit "$code"; }

# Leave the inbox's full-screen view: show the cursor, restore the terminal's
# settings and go back to the normal screen. Safe to call more than once.
SCREEN_ON=0 TTY_SAVED=""
restore_terminal() {
    ((SCREEN_ON)) || return 0
    SCREEN_ON=0
    [[ -n "$TTY_SAVED" ]] && stty "$TTY_SAVED" </dev/tty 2>/dev/null
    printf '\e[?25h\e[?1049l'
}

# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------
BODY="" ERROR=""

# request <yes|no: send credentials> <path> [curl args...]
# Sets BODY, or ERROR on failure. Returns 0 ok, 1 worth retrying, 2 permanent.
request() {
    local with_auth="$1" path="$2" header="" out code basic detail
    shift 2
    if [[ "$with_auth" == yes ]]; then
        if [[ -n "$TOKEN" ]]; then
            header="Authorization: Bearer $TOKEN"
        else
            basic="$(printf '%s:%s' "$USERNAME" "$PASSWORD" | base64 -w0)"
            header="Authorization: Basic $basic"
        fi
    fi
    # -q ignores ~/.curlrc and there is no -L, so a redirect can't carry the
    # credentials elsewhere. -K keeps them out of the process list.
    if ! out="$(curl -q -sS -g -G --max-time 30 -w '\n%{http_code}' \
            -K <([[ -z "$header" ]] || printf 'header = "%s"\n' "$header") \
            "$@" "${URL}${path}" 9>&-)"; then
        ERROR="request to $path failed"
        return 1
    fi
    code="${out##*$'\n'}"
    BODY="${out%$'\n'*}"
    [[ "$code" == 2* ]] && return 0

    detail="$(jq -r "$JQ_CLEAN"' (.message // .error // "") | clean' <<<"$BODY" 2>/dev/null)" || detail=""
    ERROR="HTTP $code from $path${detail:+: $detail}"
    [[ "$code" == 401 ]] && ERROR+=" (check the login with 'config'; repeated failures lock the account)"
    [[ "$code" == 5* ]] && return 1
    return 2
}

STATUS=""
fetch_status() {
    request yes /api/alerts/status || return
    if ! jq -e '(.timestamp | type == "number") and (.account.username | type == "string")
            and (.clients | type == "array") and (.filters.levels | type == "array")
            and (.filters.categories | type == "array")' <<<"$BODY" >/dev/null 2>&1; then
        ERROR="unexpected reply from /api/alerts/status; is $URL an Alert Manager 3.7+ gateway?"
        return 1
    fi
    STATUS="$BODY"
}

from_status() { jq -r "$1" <<<"$STATUS"; }

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
URL="$DEFAULT_URL" TOKEN="" USERNAME="" PASSWORD=""
CLIENTS="" LEVELS="" CATEGORIES="" SOURCE=""     # comma-separated; empty = no filter

check_connection_settings() {
    [[ "$URL" =~ ^https?://[^[:space:]/]+[^[:space:]]*$ ]] || die 2 "URL must start with https:// or http://"
    if [[ -n "$TOKEN" ]]; then
        [[ "$TOKEN" =~ ^[A-Za-z0-9._~+/=-]+$ ]] || die 2 "the token contains characters that are not valid in a token"
    elif [[ -z "$USERNAME" || -z "$PASSWORD" ]]; then
        die 2 "a token, or a username and password, is required; run 'config'"
    fi
}

load_config() {
    jq -e 'type == "object"' "$CONFIG" >/dev/null 2>&1 || die 2 "cannot read $CONFIG; fix it, or delete it and run 'config'"
    setting() { jq -r "$1" "$CONFIG"; }
    URL="$(setting '.url // ""')"
    URL="${URL%/}"
    TOKEN="$(setting '.token // ""')"
    USERNAME="$(setting '.username // ""')"
    PASSWORD="$(setting '.password // ""')"
    CLIENTS="$(setting '.clients // [] | join(",")')"         || die 2 "bad clients in $CONFIG"
    LEVELS="$(setting '.levels // [] | join(",")')"           || die 2 "bad levels in $CONFIG"
    CATEGORIES="$(setting '.categories // [] | join(",")')"   || die 2 "bad categories in $CONFIG"
    SOURCE="$(setting '.source // ""')"
}

save_config() {
    mkdir -p "$STATE_DIR" && chmod 700 "$STATE_DIR" || die 2 "cannot create $STATE_DIR"
    # The config holds credentials: keep it out of any git repo this directory is in.
    printf '*\n' >"$STATE_DIR/.gitignore" || die 2 "cannot write to $STATE_DIR"
    # Through the environment, not arguments, so secrets stay out of the process list.
    C_URL="$URL" C_TOKEN="$TOKEN" C_USERNAME="$USERNAME" C_PASSWORD="$PASSWORD" \
    C_CLIENTS="$CLIENTS" C_LEVELS="$LEVELS" C_CATEGORIES="$CATEGORIES" C_SOURCE="$SOURCE" \
        jq -n 'def list: split(",") | map(select(. != ""));
            {url: $ENV.C_URL, token: $ENV.C_TOKEN, username: $ENV.C_USERNAME, password: $ENV.C_PASSWORD,
             clients: ($ENV.C_CLIENTS | list), levels: ($ENV.C_LEVELS | list),
             categories: ($ENV.C_CATEGORIES | list), source: $ENV.C_SOURCE}' >"$CONFIG.tmp" \
        && mv "$CONFIG.tmp" "$CONFIG" || die 2 "cannot write $CONFIG"
}

# ---------------------------------------------------------------------------
# Guided setup
# ---------------------------------------------------------------------------
REPLY_TEXT=""

# ask <prompt> [secret]
ask() {
    printf '%s: ' "$1" >&2
    if [[ "${2:-}" == secret ]]; then
        IFS= read -rs REPLY_TEXT || die 2 "setup cancelled, nothing saved"
        printf '\n' >&2
    else
        read -r REPLY_TEXT || die 2 "setup cancelled, nothing saved"
    fi
}

# pick <label> <current selection> <option>...   Sets PICKED (comma-separated, empty = all).
PICKED=""
pick() {
    local label="$1" current="$2" i number chosen
    shift 2
    local options=("$@") numbers
    printf '\n' >&2
    for i in "${!options[@]}"; do
        printf '  %2d) %s\n' "$((i + 1))" "$([[ "${options[i]}" == - ]] && echo '(no client)' || echo "${options[i]}")" >&2
    done
    while true; do
        ask "$label [${current:-all}] (numbers like 1,3, \"all\", or Enter to keep)"
        case "$REPLY_TEXT" in
            "")  PICKED="$current"; return ;;
            all) PICKED=""; return ;;
        esac
        chosen=""
        read -ra numbers <<<"${REPLY_TEXT//,/ }"
        for number in "${numbers[@]}"; do
            if [[ ! "$number" =~ ^[0-9]{1,6}$ ]] || ((10#$number < 1 || 10#$number > ${#options[@]})); then
                log "'$number' is not on the list"
                continue 2
            fi
            chosen+="${chosen:+,}${options[10#$number - 1]}"
        done
        [[ -n "$chosen" ]] && { PICKED="$chosen"; return; }
    done
}

run_setup() {
    local old_url method options
    if [[ -e "$STATE_DIR" ]]; then
        [[ -d "$STATE_DIR" && -w "$STATE_DIR" ]] || die 2 "cannot write to $STATE_DIR"
    else
        [[ -w "$PWD" ]] || die 2 "cannot write to $PWD; run this from a directory you own"
    fi
    [[ -f "$CONFIG" ]] && load_config
    printf 'Setting up a view for this directory. It will be saved to:\n  %s\n\n' "$CONFIG" >&2

    old_url="$URL"
    ask "Server URL [$URL]"
    URL="${REPLY_TEXT:-$URL}"
    URL="${URL%/}"
    if [[ "$URL" != "$old_url" ]]; then
        TOKEN="" USERNAME="" PASSWORD=""        # never send one server's login to another
    fi
    [[ "$URL" == http://* ]] && log "warning: http:// sends your login unencrypted"

    method=1
    [[ -z "$TOKEN" && -n "$USERNAME" ]] && method=2
    ask "Log in with 1) token or 2) username and password [$method]"
    case "${REPLY_TEXT:-$method}" in
        1)
            ask "Token (hidden)${TOKEN:+, Enter to keep the saved one}" secret
            TOKEN="${REPLY_TEXT:-$TOKEN}"
            USERNAME="" PASSWORD=""
            ;;
        2)
            TOKEN=""
            ask "Username${USERNAME:+ [$USERNAME]}"
            if [[ -n "$REPLY_TEXT" && "$REPLY_TEXT" != "$USERNAME" ]]; then
                USERNAME="$REPLY_TEXT" PASSWORD=""
            fi
            ask "Password (hidden)${PASSWORD:+, Enter to keep the saved one}" secret
            PASSWORD="${REPLY_TEXT:-$PASSWORD}"
            ;;
        *) die 2 "choose 1 or 2; nothing saved" ;;
    esac
    check_connection_settings

    # One attempt only: repeated failures lock the account.
    fetch_status || die 1 "$ERROR; nothing saved"
    log "logged in as $(from_status "$JQ_CLEAN .account.username | clean")"

    mapfile -t options < <(client_names)
    pick Clients "$CLIENTS" "${options[@]}"
    CLIENTS="$PICKED"
    mapfile -t options < <(from_status "$JQ_CLEAN .filters.levels[] | clean")
    pick Levels "$LEVELS" "${options[@]}"
    LEVELS="$PICKED"
    mapfile -t options < <(from_status "$JQ_CLEAN .filters.categories[] | clean")
    pick Categories "$CATEGORIES" "${options[@]}"
    CATEGORIES="$PICKED"
    printf '\n' >&2
    ask "Source, exact name [${SOURCE:-all}] (\"all\", or Enter to keep)"
    SOURCE="${REPLY_TEXT:-$SOURCE}"
    [[ "$SOURCE" == all ]] && SOURCE=""

    save_config
    log "saved $CONFIG"
}

# Use this directory's view, setting it up first if there isn't one.
require_config() {
    if [[ ! -f "$CONFIG" ]]; then
        [[ -t 0 ]] || die 2 "no view is set up in $PWD; run 'alert-console.sh config' there first"
        run_setup
    fi
    load_config
    check_connection_settings
}

# ---------------------------------------------------------------------------
# Filters
# ---------------------------------------------------------------------------

# Names the server lists, one per line; "-" stands for alerts with no client.
client_names() {
    from_status '.clients[].client // "" | if . == "" then "-" else . end | select(test("[\\p{Cc}\\p{Cf},]") | not)'
}

# Trimmed, sorted and de-duplicated, so the same filter always maps to the same cursor.
normalize() {
    tr ',' '\n' <<<"$1" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//; /^$/d' | LC_ALL=C sort -u | paste -sd, -
}

# unknown_names <comma-separated> <valid names, one per line>
unknown_names() {
    [[ -n "$1" ]] || return 0
    tr ',' '\n' <<<"$1" | grep -vxF -f <(printf '%s\n' "$2") | paste -sd, -
}

check_filters() {
    local unknown valid
    CLIENTS="$(normalize "$CLIENTS")"
    LEVELS="$(normalize "${LEVELS,,}")"
    CATEGORIES="$(normalize "${CATEGORIES,,}")"

    valid="$(from_status '.filters.levels[]')"
    unknown="$(unknown_names "$LEVELS" "$valid")"
    [[ -z "$unknown" ]] || die 2 "unknown level: $unknown. Valid: ${valid//$'\n'/, }"
    valid="$(from_status '.filters.categories[]')"
    unknown="$(unknown_names "$CATEGORIES" "$valid")"
    [[ -z "$unknown" ]] || die 2 "unknown category: $unknown. Valid: ${valid//$'\n'/, }"

    valid="$(client_names)"
    if [[ "$(from_status '.account.scope | tostring')" == all ]]; then
        # Not fatal: a disabled client isn't listed but can still have alerts.
        unknown="$(unknown_names "$CLIENTS" "$valid"$'\n-')"
        [[ -z "$unknown" ]] || log "warning: the server does not list client: $unknown. Listed: ${valid//$'\n'/, }"
    else
        unknown="$(unknown_names "$CLIENTS" "$valid")"
        [[ -z "$unknown" ]] || die 2 "this account cannot read client: $unknown. Readable: ${valid//$'\n'/, }"
    fi
}

# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------
show_status() {
    require_config
    fetch_status || die 1 "$ERROR"
    if ((JSON)); then
        jq -a . <<<"$STATUS"
        return
    fi
    jq -r --arg url "$URL" "$JQ_CLEAN"'
        def when: if . == null then "never" else localtime | strftime("%Y-%m-%d %H:%M:%S") end;
        "\(.account.username | clean) @ \($url), server \(.version | clean), \(.timestamp | when)",
        "can read: \(.account.scope | if type == "array" then join(", ") else "\(.) clients" end | clean)",
        "",
        "Last \((.summary_window_seconds // 604800) / 86400 | floor) days:",
        (.clients[] |
            "  \(.client // "" | if . == "" then "(no client)" else clean end)  (last seen \(.last_seen | when))",
            "      \(.counts | to_entries | map("\(.key) \(.value)") | join(", ") | clean)",
            "      sources: \(.sources | if length == 0 then "none" else join(", ") end | clean)"),
        "",
        "levels: \(.filters.levels | join(", ") | clean)",
        "categories: \(.filters.categories | join(", ") | clean)"' <<<"$STATUS"
}

show_docs() {
    local path=/docs/ALERT_FEED.md advertised pager=(cat)
    if [[ -f "$CONFIG" ]]; then
        load_config
        check_connection_settings
        if fetch_status; then
            advertised="$(from_status '.usage.docs // ""')"
            [[ "$advertised" =~ ^/[A-Za-z0-9._/-]+$ ]] && path="$advertised"
        else
            log "warning: $ERROR"
        fi
    fi
    request no "$path" || die 1 "$ERROR"
    if [[ -t 1 ]]; then
        read -ra pager <<<"${PAGER:-less}"
        command -v "${pager[0]:-}" >/dev/null 2>&1 || pager=(cat)
    fi
    tr -d '\000-\010\013-\037\177' <<<"$BODY" | "${pager[@]}"
    return "${PIPESTATUS[1]}"       # quitting the pager early is not an error
}

# Print the alerts in BODY that match the client selection.
print_page() {
    local flags=(-r)
    ((JSON)) && flags=(-a -c)
    # shellcheck disable=SC2016  # $names etc. are jq variables
    jq "${flags[@]}" --arg clients "$CLIENTS" --argjson json "$JSON" --argjson color "$COLOR" \
        --argjson max "$MAX_MESSAGE" "$JQ_CLEAN$JQ_LINE$JQ_WANTED"'
        .alerts[] | select(wanted)
        | if $json == 1 then . else line + "\n" end     # plus a blank line between alerts
        ' <<<"$BODY"
}

# ---------------------------------------------------------------------------
# Inbox: on a terminal the screen lists the unread alerts, oldest first, and is
# redrawn on every poll so each "[[10 minutes ago]]" stays true. Any key marks
# what is on screen as read; if more are waiting, the next page comes up.
# ---------------------------------------------------------------------------
UNREAD="[]" SHOWN=0 CLEARED=0 SKEW=0 NOTE="" HEAD="" CURSOR_FILE="" FETCHED=0

server_now() { local t; printf -v t '%(%s)T' -1; echo $((t + SKEW)); }

# Add the alerts in BODY that match the client selection to UNREAD.
add_unread() {
    local merged
    # Through stdin, not arguments: a long backlog would pass the argument size limit.
    merged="$(printf '%s\n%s\n' "$UNREAD" "$BODY" | jq -c -s --arg clients "$CLIENTS" "$JQ_LINE$JQ_WANTED"'
        (.[0] + [.[1].alerts[] | select(wanted)]) | unique_by(.id) | sort_by(.received_at, .id)')" || return
    UNREAD="$merged"
}

# Save the feed position. In the inbox that is the oldest unread alert, so
# alerts left unread when it stops are shown again next time.
save_position() {
    local position="$FETCHED"
    [[ -n "$CURSOR_FILE" ]] || return 0
    if ((INBOX)); then
        position="$(jq -r --argjson fetched "$FETCHED" 'map(.received_at) | min // $fetched | floor' <<<"$UNREAD")" \
            || die 2 "cannot work out the feed position"
    fi
    printf '%s\n' "$position" >"$CURSOR_FILE.tmp" && mv "$CURSOR_FILE.tmp" "$CURSOR_FILE" || die 2 "cannot write $CURSOR_FILE"
}

render_inbox() {
    local rows=24 cols=80 size frame
    size="$(stty size </dev/tty 2>/dev/null)" || size=""
    [[ "$size" =~ ^([0-9]+)\ ([0-9]+)$ ]] && ((BASH_REMATCH[1] > 3 && BASH_REMATCH[2] > 10)) \
        && rows="${BASH_REMATCH[1]}" cols="${BASH_REMATCH[2]}"
    # shellcheck disable=SC2016
    frame="$(jq -r --argjson now "$(server_now)" --argjson rows "$rows" --argjson cols "$cols" \
        --arg head "$HEAD" --argjson cleared "$CLEARED" --arg note "$NOTE" \
        --argjson color "$COLOR" --argjson max "$MAX_MESSAGE" "$JQ_CLEAN$JQ_LINE$JQ_AGO"'
        def rows_used: gsub("\u001b\\[[0-9;]*m"; "") | length | if . == 0 then 1 else (. + $cols - 1) / $cols | floor end;
        def fit: if length > $cols then .[:$cols - 1] + "…" else . end;
        length as $total
        | ($rows - 2 - (if $note == "" then 0 else 1 end)) as $budget
        | (reduce .[] as $alert ({used: 0, lines: [], shown: 0, full: false};
            if .full then . else
                ($alert | [("[[\(.received_at | ago)]]" | paint("2")), line]) as $pair
                | ($pair | map(rows_used) | add) as $need
                | if .shown > 0 and .used + $need > $budget then .full = true
                  else .used += $need | .lines += $pair | .shown += 1 end
            end)) as $page
        | ($total - $page.shown) as $hidden
        | $page.shown,
          ("\($total) unread · cleared \($cleared | ago) · \($head)" | clean | fit | paint("1")),
          (if $total == 0 then "✓ all caught up" | paint("32") else empty end),
          $page.lines[],
          (if $hidden > 0 then "+ \($hidden) more unread · any key: mark this page read" | paint("2")
           elif $total > 0 then "any key: mark read" | paint("2") else empty end),
          (if $note != "" then "! \($note)" | clean | fit | paint("33") else empty end)
        ' <<<"$UNREAD")" || die 1 "could not draw the screen"
    SHOWN="${frame%%$'\n'*}"
    frame="${frame#*$'\n'}"
    # Overwrite in place, clearing each line's old tail, so the pane doesn't flicker.
    printf '\e[H%s\e[K\e[J' "${frame//$'\n'/$'\e[K\n'}" || die 1 "could not write output"
}

mark_read() {
    UNREAD="$(jq -c --argjson n "$SHOWN" '.[$n:]' <<<"$UNREAD")" || die 1 "could not update the inbox"
    CLEARED="$(server_now)"
    save_position
}

# wait_key <seconds>: redraw, then wait. Each key marks the page on screen read.
# Redrawn at least every 5 seconds, which also picks up a resized terminal.
wait_key() {
    local deadline left rc key
    deadline=$(($(server_now) + $1))
    while true; do
        render_inbox
        left=$((deadline - $(server_now)))
        ((left > 0)) || return 0
        rc=0 key=""
        IFS= read -rsn1 -t "$((left < 5 ? left : 5))" key </dev/tty || rc=$?
        if ((rc == 0)); then
            while [[ "$key" != $'\003' ]] && IFS= read -rsn1 -t 0.05 key </dev/tty; do :; done   # the rest of an arrow key etc.
            [[ "$key" == $'\003' ]] && exit 0                         # Ctrl+C
            mark_read
        elif ((rc <= 128)); then
            exit 0                                                     # the terminal went away
        fi
    done
}

# fetch_page <since>
fetch_page() {
    local args=(--data-urlencode "since=$1" --data-urlencode "limit=$LIMIT")
    [[ -n "$LEVELS" ]] && args+=(--data-urlencode "levels=$LEVELS")
    [[ -n "$CATEGORIES" ]] && args+=(--data-urlencode "categories=$CATEGORIES")
    [[ -n "$SOURCE" ]] && args+=(--data-urlencode "source=$SOURCE")
    # The API takes one client. Several (or "no client") are filtered in
    # print_page instead, so the whole selection shares one cursor.
    [[ -n "$CLIENTS" && "$CLIENTS" != - && "$CLIENTS" != *,* ]] && args+=(--data-urlencode "client=$CLIENTS")
    request yes /api/alerts "${args[@]}" || return
    if ! jq -e '(.alerts | type == "array") and (.next_cursor | type == "number")
            and (.has_more | type == "boolean")' <<<"$BODY" >/dev/null 2>&1; then
        ERROR="unexpected reply from /api/alerts"
        return 1
    fi
}

# After a failed request: wait and return if it's worth retrying, otherwise exit.
retry_or_die() {
    { ((ONCE)) || [[ "$1" != 1 ]]; } && die 1 "$ERROR"
    if ((INBOX)); then
        NOTE="$ERROR; retrying"
        wait_key "$POLL"
    else
        log "warning: $ERROR; retrying in ${POLL}s"
        sleep "$POLL" 9>&-
    fi
}

run_feed() {
    local rc now local_now cursor="" id has_more
    POLL=5 LIMIT=500 COLOR=0        # POLL and LIMIT until the server's status gives its own
    [[ -t 1 && -z "${NO_COLOR:-}" ]] && COLOR=1
    require_config
    trap 'exit 0' INT

    [[ -n "${OPT[clients]:-}" ]] && CLIENTS="${OPT[clients]}"
    [[ -n "${OPT[levels]:-}" ]] && LEVELS="${OPT[levels]}"
    [[ -n "${OPT[categories]:-}" ]] && CATEGORIES="${OPT[categories]}"
    [[ -n "${OPT[source]:-}" ]] && SOURCE="${OPT[source]}"
    [[ "$CLIENTS" == all ]] && CLIENTS=""
    [[ "${LEVELS,,}" == all ]] && LEVELS=""
    [[ "${CATEGORIES,,}" == all ]] && CATEGORIES=""
    [[ "$SOURCE" == all ]] && SOURCE=""

    while true; do
        rc=0
        fetch_status || rc=$?
        ((rc == 0)) && break
        retry_or_die "$rc"
    done
    check_filters
    POLL="$(from_status '.usage.poll_seconds | if type == "number" and . >= 1 then floor else 15 end')"
    LIMIT="$(from_status '.filters.limit.max | if type == "number" and . >= 1 then floor else 500 end')"
    now="$(from_status '.timestamp | floor')"       # the server's clock, not ours

    if [[ "$SINCE" =~ ^([0-9]+)([smhd])$ ]]; then
        local -A unit=([s]=1 [m]=60 [h]=3600 [d]=86400)
        cursor=$((now - 10#${BASH_REMATCH[1]} * ${unit[${BASH_REMATCH[2]}]}))
        ((cursor < 0)) && cursor=0
    elif [[ -n "$SINCE" ]]; then
        cursor=$((10#$SINCE))
    else
        # One cursor per server, account and filter set: a one-off --levels
        # must not move the normal view past alerts it hasn't shown.
        id="$(printf '%s\n' "$URL" "$(from_status .account.username)" "$CLIENTS" "$LEVELS" "$CATEGORIES" "$SOURCE" | sha256sum)"
        CURSOR_FILE="$STATE_DIR/${id:0:16}.cursor"
        # Children close fd 9, so the lock ends with this process.
        exec 9>"${CURSOR_FILE%.cursor}.lock" || die 2 "cannot write to $STATE_DIR"
        flock -n 9 || die 2 "this view is already running in $PWD; use another directory, or --since for a separate look"
        if [[ -e "$CURSOR_FILE" ]]; then
            cursor="$(<"$CURSOR_FILE")"
            [[ "$cursor" =~ ^[0-9]{1,12}$ ]] || die 2 "$CURSOR_FILE is corrupt; delete it to start from the last hour"
            cursor=$((10#$cursor))
        else
            cursor=$((now - FIRST_RUN_SECONDS))
        fi
    fi

    local view
    view="$(from_status "$JQ_CLEAN .account.username | clean") @ $URL | clients: ${CLIENTS:-all} | levels: ${LEVELS:-all}${CATEGORIES:+ | categories: $CATEGORIES}${SOURCE:+ | source: $SOURCE}"

    if [[ -t 0 && -t 1 ]] && ((!ONCE && !JSON && !STREAM)); then
        INBOX=1
        printf -v local_now '%(%s)T' -1
        SKEW=$((now - local_now))
        CLEARED="$now"
        HEAD="alert-console · ${view// | / · }"
        TTY_SAVED="$(stty -g </dev/tty 2>/dev/null)" || TTY_SAVED=""
        # Ctrl+C arrives as a key instead of a signal (bash can fail to run a
        # signal trap that lands inside a $(...), which would hang the console),
        # and keys typed during a fetch are not echoed onto the screen.
        stty -isig -echo </dev/tty 2>/dev/null
        trap 'exit 0' TERM HUP
        trap restore_terminal EXIT
        SCREEN_ON=1
        printf '\e[?1049h\e[?25l'
    else
        log "$view | from $(date -d "@$cursor" '+%Y-%m-%d %H:%M:%S')"
    fi

    while true; do
        rc=0
        fetch_page "$cursor" || rc=$?
        if ((rc != 0)); then
            retry_or_die "$rc"
            continue
        fi
        NOTE=""
        # Save only after printing: a crash repeats alerts rather than losing them.
        if ((INBOX)); then
            add_unread || die 1 "could not read the alerts"
        else
            print_page || die 1 "could not write output"
        fi
        cursor="$(jq -r '.next_cursor | floor' <<<"$BODY")"
        has_more="$(jq -r .has_more <<<"$BODY")"
        FETCHED="$cursor"
        save_position
        [[ "$has_more" == true ]] && continue
        ((ONCE)) && return 0
        if ((INBOX)); then
            wait_key "$POLL"
        else
            sleep "$POLL" 9>&-
        fi
    done
}

# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------
COMMAND="" ONCE=0 JSON=0 STREAM=0 INBOX=0 SINCE="" FEED_OPTIONS=0
declare -A OPT=()

while (($#)); do
    case "$1" in
        config|status|docs)
            [[ -z "$COMMAND" ]] || die 2 "only one command at a time"
            COMMAND="$1"
            ;;
        --once) ONCE=1 FEED_OPTIONS=1 ;;
        --json) JSON=1 ;;
        --stream) STREAM=1 FEED_OPTIONS=1 ;;
        --since|--clients|--levels|--categories|--source)
            [[ -n "${2:-}" && "${2//[[:space:],]/}" != "" ]] || die 2 "$1 needs a value"
            FEED_OPTIONS=1
            if [[ "$1" == --since ]]; then
                [[ "$2" =~ ^([0-9]{1,6}[smhd]|[0-9]{1,12})$ ]] || die 2 "--since takes 30m, 6h, 2d or a UTC epoch second"
                SINCE="$2"
            else
                OPT[${1#--}]="$2"
            fi
            shift
            ;;
        -h|--help) usage; exit 0 ;;
        -V|--version) echo "$CONSOLE_VERSION"; exit 0 ;;
        *) die 2 "unknown argument: $1 (see --help)" ;;
    esac
    shift
done

if [[ -n "$COMMAND" ]] && { ((FEED_OPTIONS)) || { ((JSON)) && [[ "$COMMAND" != status ]]; }; }; then
    die 2 "'$COMMAND' does not take those options (see --help)"
fi
for tool in curl jq flock base64 sha256sum; do
    command -v "$tool" >/dev/null 2>&1 || die 2 "$tool is required (e.g. apt install curl jq util-linux coreutils)"
done

case "$COMMAND" in
    config) run_setup ;;
    status) show_status ;;
    docs)   show_docs ;;
    *)      run_feed ;;
esac
