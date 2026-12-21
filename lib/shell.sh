# Child processes inherit the CLI launcher on PATH, never the shell-local key.
case "${PATH-}:" in
  "$HOME/.local/lib/bw-window/bin:"*) ;;
  *) export PATH="$HOME/.local/lib/bw-window/bin${PATH:+:$PATH}" ;;
esac
bw-unlock() {
  case $- in *x*|*v*|*a*) printf '%s\n' 'Disable shell tracing and automatic export first.' >&2; return 2 ;; esac
  [ "$#" -eq 0 ] && [ -t 0 ] || { printf '%s\n' 'Usage: bw-unlock (in an interactive terminal)' >&2; return 2; }
  local bw_reply
  bw_reply=$("$HOME/.local/bin/bw-unlock" --shell) || return 1
  [ "$bw_reply" != open ] || return 0
  unset __bw_window_key __bw_window_stamp
  __bw_window_stamp=${bw_reply%% *}
  __bw_window_key=${bw_reply#* }
  unset bw_reply
  printf '%s\n' 'Bitwarden window open. Full CLI access is available in this shell.'
}
bw() {
  case $- in *x*|*v*|*a*) printf '%s\n' 'Disable shell tracing and automatic export first.' >&2; return 2 ;; esac
  if [ -z "${__bw_window_stamp-}" ]; then
    "$HOME/.local/bin/bw-window" cli "$@"
    return
  fi
  if [ "$#" -eq 1 ] && [ "$1" = lock ]; then
    "$HOME/.local/bin/bw-window" lock || return 1
    unset __bw_window_key __bw_window_stamp
    return
  fi
  if ! "$HOME/.local/bin/bw-window" _active "$__bw_window_stamp" 2>/dev/null; then
    unset __bw_window_key __bw_window_stamp
    printf '%s\n' 'The original Bitwarden window is no longer available.' >&2
    return 1
  fi
  BW_SESSION="$__bw_window_key" "$HOME/.local/lib/bw-window/native-bw" "$@"
}
