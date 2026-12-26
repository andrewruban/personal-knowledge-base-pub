#!/bin/bash
# A check independent of Claude Code: did the protected zones change while the agent was working?
#
#   scripts/zone_guard.sh snapshot /tmp/zones.before   # before the agent starts
#   scripts/zone_guard.sh verify   /tmp/zones.before   # after; exit code 1 if anything changed
#
# The script rolls nothing back: the change could be my own edit in Obsidian while the agent was running.
set -euo pipefail
cd "$(dirname "$0")/.."

PROTECTED=(notes sources scripts AGENTS.md CLAUDE.md .claude/settings.json)

manifest() {
  for path in "${PROTECTED[@]}"; do
    if [ -e "$path" ]; then find "$path" -type f ! -name .DS_Store -print0; fi
  done | LC_ALL=C sort -z | xargs -0 shasum -a 256
}

case "${1:-}" in
  snapshot)
    manifest > "${2:?give a file for the snapshot}"
    echo "snapshot: $(wc -l < "$2" | tr -d ' ') files"
    ;;
  verify)
    before="${2:?give the snapshot file}"
    # No temporary files: in a sandbox the system temp folder may be closed.
    after="$(manifest)"
    if [ "$after" = "$(cat "$before")" ]; then
      echo "protected zones unchanged"
      exit 0
    fi
    echo "protected zones CHANGED:" >&2
    # Lines look like "<hash>  <path>": show the paths that appeared, disappeared or changed.
    printf '%s\n' "$after" | awk -v before="$before" '
      BEGIN { while ((getline line < before) > 0) old[line] = 1 }
      { new[$0] = 1; if (!($0 in old)) print }
      END { for (line in old) if (!(line in new)) print line }
    ' | sed 's/^[0-9a-f]*  /  /' | sort -u >&2
    exit 1
    ;;
  *)
    echo "usage: $0 snapshot|verify <snapshot file>" >&2
    exit 2
    ;;
esac
