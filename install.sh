#!/bin/sh
# Symlink agentflow's agents into ~/.claude/agents and the CLI into ~/.local/bin.
set -e
here="$(cd "$(dirname "$0")" && pwd)"
mkdir -p "$HOME/.claude/agents" "$HOME/.local/bin"
for f in "$here"/agents/af-*.md; do
  ln -sf "$f" "$HOME/.claude/agents/$(basename "$f")"
done
chmod +x "$here/agentflow.py"
ln -sf "$here/agentflow.py" "$HOME/.local/bin/agentflow"
echo "installed: $(ls "$here"/agents/af-*.md | wc -l | tr -d ' ') agents, agentflow -> ~/.local/bin"
