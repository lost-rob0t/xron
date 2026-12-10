# Shared helper for xron harness runners (runners/<name>).

# Initialized here so shellcheck (-x) sees the contract; runners set
# XR_NAME before sourcing, xr_need_bin/xr_model assign these.
# shellcheck disable=SC2034
XR_NAME=
xr_bin=
xr_model=

# Each runner sets XR_NAME, sources this file, parses its leading
# --model with xr_model, resolves its binary with xr_need_bin, then
# execs the harness with the prompt. The harness's exit status becomes
# the runner's exit status, so xron's retry/backoff/dead-letter
# semantics apply to harness failures automatically.

xr_die() { echo "xron-runner($XR_NAME): $*" >&2; exit "${2:-64}"; }

# xr_need_bin VARNAME BINARY — resolve via VARNAME override or PATH,
# failing closed with exit 69 (so the job retries, then dead-letters)
# instead of exec-failing with a bare 127.
xr_need_bin() { # VARNAME BINARY
    eval "xr_bin=\${$1:-}"
    if [ -z "$xr_bin" ]; then
        command -v "$2" >/dev/null 2>&1 \
            || xr_die "harness '$2' not found in PATH (set $1 to the binary)" 69
        xr_bin=$2
    fi
    [ -x "$xr_bin" ] || xr_die "$1=$xr_bin is not executable" 69
}

# xr_model consumes a leading --model VALUE from the given arguments
# (call as `xr_model "$@"`), storing the value in $xr_model and the
# consumed count in $xr_shift for the caller to `shift`. Direct call —
# command substitution would run it in a subshell and lose the globals.
# Runners whose --model means something else (zara: STT model) re-append
# it verbatim instead of interpreting it.
xr_model() {
    xr_model=
    xr_shift=0
    while [ $# -gt 0 ]; do
        case $1 in
            --model)
                [ $# -ge 2 ] || xr_die "--model needs a value"
                # shellcheck disable=SC2034  # consumed by runners
                xr_model=$2
                shift 2
                xr_shift=$(( xr_shift + 2 )) ;;
            *) break ;;
        esac
    done
}
