#!/usr/bin/env bash
# Local convenience wrapper for managing Bud Fox Capital MCP collaborators on `budfox`.
#
# Examples:
#   ./scripts/mcp-access.sh add alice "ssh-ed25519 AAAA..."
#   ./scripts/mcp-access.sh add alice "ssh-ed25519 AAAA..." --allow-portfolio
#   ./scripts/mcp-access.sh list
#   ./scripts/mcp-access.sh revoke alice
#   ./scripts/mcp-access.sh audit 20
set -euo pipefail

if [[ $# -lt 1 ]]; then
    echo "Usage: $0 <add|list|revoke|audit> [args...]" >&2
    exit 1
fi

CMD="$1"
shift

case "$CMD" in
    add)
        if [[ $# -lt 2 ]]; then
            echo "Usage: $0 add <handle> \"<ssh-pubkey>\" [--allow-portfolio] [--create-user]" >&2
            exit 1
        fi
        HANDLE="$1"
        PUBKEY="$2"
        shift 2
        FLAGS=()
        for flag in "$@"; do
            case "$flag" in
                --allow-portfolio|--create-user)
                    FLAGS+=("$flag")
                    ;;
                *)
                    echo "Unknown flag: $flag" >&2
                    exit 1
                    ;;
            esac
        done
        ssh budfox sudo /usr/local/bin/bfc-mcp-admin add "$(printf '%q' "$HANDLE")" "$(printf '%q' "$PUBKEY")" ${FLAGS[@]+"${FLAGS[@]}"}
        ;;
    list)
        ssh budfox sudo /usr/local/bin/bfc-mcp-admin list
        ;;
    revoke)
        if [[ $# -ne 1 ]]; then
            echo "Usage: $0 revoke <handle>" >&2
            exit 1
        fi
        ssh budfox sudo /usr/local/bin/bfc-mcp-admin revoke "$(printf '%q' "$1")"
        ;;
    audit)
        LIMIT="${1:-25}"
        ssh budfox sudo /usr/local/bin/bfc-mcp-admin audit "$(printf '%q' "$LIMIT")"
        ;;
    *)
        echo "Unknown command: $CMD (expected add|list|revoke|audit)" >&2
        exit 1
        ;;
esac
