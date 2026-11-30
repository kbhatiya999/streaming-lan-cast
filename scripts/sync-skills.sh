#!/usr/bin/env bash
set -euo pipefail

# Determine script and project directory
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

cd "$PROJECT_ROOT"

echo "=== Syncing skills for Antigravity (project scope) ==="
echo "Project root: $PROJECT_ROOT"

if ! command -v npx >/dev/null 2>&1; then
  echo "Error: npx is required to run the skills CLI. Please install Node.js." >&2
  exit 1
fi

SKILLS_DIR="$PROJECT_ROOT/skills"
if [ ! -d "$SKILLS_DIR" ]; then
  echo "Skills directory ($SKILLS_DIR) not found. Creating it..."
  mkdir -p "$SKILLS_DIR"
fi

# Sync local skills in ./skills to Antigravity in project scope
echo "Installing/updating skills from ./skills into Antigravity..."
npx -y skills add ./skills -a antigravity -y "$@"

echo ""
echo "=== Current Antigravity project skills ==="
npx -y skills list -a antigravity

echo ""
echo "Sync complete!"
