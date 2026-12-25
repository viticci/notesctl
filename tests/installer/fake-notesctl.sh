#!/bin/sh
# A stand-in for ~/.local/bin/notesctl that fake-payload.sh installs into a
# temporary HOME. It answers the commands the setup window runs from state
# files in ~/.fake-notesctl, which you can edit while the window is open:
#
#   fda, automation, speech   authorized | denied | notDetermined
#   fda-on-restart            becomes fda at the next restart-host
#   mcp-<client>              present when that app is connected
#   mcp-fail-<client>         makes connecting that app fail
state="$HOME/.fake-notesctl"
mkdir -p "$state"

value() { cat "$state/$1" 2>/dev/null || printf '%s' "$2"; }
flag() { if [ -e "$state/$1" ]; then printf true; else printf false; fi; }

permissions() {
  printf '{"status":"ok"%s,"fullDiskAccess":"%s","automation":"%s","speechRecognition":"%s","automationTarget":"com.apple.Notes"}\n' \
    "$1" "$(value fda denied)" "$(value automation notDetermined)" "$(value speech notDetermined)"
}

client() {
  printf '{"client":"%s","name":"%s","detected":true,"configured":%s,"stale":false}' "$1" "$2" "$(flag "mcp-$1")"
}

mcp_change() {
  action=$1
  shift
  printf '{"status":"ok","action":"%s","clients":[' "$action"
  separator=""
  for id in "$@"; do
    case "$id" in -*) continue ;; esac
    sleep 0.5
    if [ -e "$state/mcp-fail-$id" ]; then
      printf '%s{"client":"%s","ok":false,"error":"%s"}' "$separator" "$id" "$(cat "$state/mcp-fail-$id")"
    elif [ "$action" = install ]; then
      touch "$state/mcp-$id"
      extra=""
      if [ "$id" = codex-plugin ] && [ -e "$state/mcp-codex" ]; then
        rm -f "$state/mcp-codex"
        extra=',"removedCodexServer":true'
      fi
      printf '%s{"client":"%s","ok":true%s}' "$separator" "$id" "$extra"
    else
      rm -f "$state/mcp-$id"
      printf '%s{"client":"%s","ok":true,"changed":true}' "$separator" "$id"
    fi
    separator=","
  done
  printf ']}\n'
}

case "${1:-} ${2:-}" in
  "permissions status")
    permissions ""
    ;;
  "permissions restart-host")
    sleep 1
    if [ -e "$state/fda-on-restart" ]; then mv "$state/fda-on-restart" "$state/fda"; fi
    permissions ',"restarted":true'
    ;;
  "permissions automation")
    sleep 2
    printf 'authorized' > "$state/automation"
    permissions ""
    ;;
  "permissions speech-recognition")
    sleep 1
    printf 'authorized' > "$state/speech"
    permissions ""
    ;;
  "mcp status")
    printf '{"status":"ok","server":"notesctl","launcher":"%s","clients":[%s,%s,%s,%s,%s],' "$0" \
      "$(client claude-code 'Claude Code')" "$(client claude-desktop 'Claude Desktop and Cowork')" \
      "$(client codex Codex)" "$(client grok-build 'Grok Build')" \
      "$(client antigravity Antigravity)"
    printf '"codexPlugin":{"client":"codex-plugin","name":"NotesCTL in ChatGPT","available":true,"configured":%s},' "$(flag mcp-codex-plugin)"
    printf '"tailscale":{"installed":false,"configured":false}}\n'
    ;;
  "mcp install")
    shift 2
    mcp_change install "$@"
    ;;
  "mcp uninstall")
    shift 2
    mcp_change uninstall "$@"
    ;;
  *)
    case "${1:-}" in
      --version) echo "notesctl 1.0.0" ;;
      *)
        echo '{"status":"error","code":"unsupported","message":"The fake notesctl does not know this command."}'
        exit 2
        ;;
    esac
    ;;
esac
