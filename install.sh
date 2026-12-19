#!/bin/bash
# Install the plugins for this user (all projects), with auto-update on, and the `tick` and
# `review-gate` commands for terminals and for sessions started before the install. Needs no
# clone: `ssh host bash -s < install.sh` works. Safe to rerun. Also removes the pre-plugin
# setup (links into a clone, hook entries in settings.json, the auto-pull cron line).
set -euo pipefail
export PATH="$HOME/.local/bin:$PATH"  # ssh's non-interactive shell skips the profile
command -v claude >/dev/null || { echo "claude not found on PATH" >&2; exit 1; }
MARKET=toxifly-claude
if ! claude plugin marketplace list | grep -q "❯ $MARKET\$"; then
    claude plugin marketplace add "toxifly/$MARKET"
fi
claude plugin marketplace update "$MARKET" >/dev/null
for p in tick review-gate; do
    claude plugin install "$p@$MARKET" >/dev/null
    claude plugin update "$p@$MARKET" >/dev/null  # install skips one already installed
done

python3 - "$MARKET" <<'PY'
import json, os, shutil, sys
market = sys.argv[1]
path = os.path.expanduser("~/.claude/settings.json")
cfg = json.load(open(path)) if os.path.exists(path) else {}
before = json.dumps(cfg)
cfg.setdefault("extraKnownMarketplaces", {}).setdefault(market, {
    "source": {"source": "github", "repo": f"toxifly/{market}"}})["autoUpdate"] = True
for entries in cfg.get("hooks", {}).values():
    entries[:] = [e for e in entries if not any(
        "/.local/bin/review-gate hook" in h.get("command", "") for h in e.get("hooks", []))]
if json.dumps(cfg) != before:
    if os.path.exists(path):
        shutil.copy(path, path + ".bak")
    json.dump(cfg, open(path, "w"), indent=2)
PY

mkdir -p ~/.local/bin
for name in tick review-gate; do
    rm -f ~/.local/bin/"$name"
    cat > ~/.local/bin/"$name" <<EOF
#!/bin/sh
# Runs the installed $name@$MARKET plugin's command (Claude Code puts it on PATH only in
# sessions that loaded the plugin).
root=\$(python3 -c 'import json, os, sys
d = json.load(open(os.path.expanduser("~/.claude/plugins/installed_plugins.json")))
e = d["plugins"][sys.argv[1]]
print(next((x for x in e if x.get("scope") == "user"), e[0])["installPath"])' "$name@$MARKET") || exit 1
exec "\$root/bin/$name" "\$@"
EOF
    chmod +x ~/.local/bin/"$name"
done

for s in tick review-gate; do
    if [ -L ~/.claude/skills/"$s" ]; then rm ~/.claude/skills/"$s"; fi
done
if command -v crontab >/dev/null && crontab -l 2>/dev/null | grep -q '# claude-tick auto-update'; then
    { crontab -l | grep -v '# claude-tick auto-update' || true; } | crontab -
fi
if command -v codex >/dev/null; then
    echo "Codex found: \`review-gate install-codex\` adds the same review gate to Codex (not done here)"
fi
echo "installed tick@$MARKET and review-gate@$MARKET (auto-update on); new sessions load them, running ones after /reload-plugins"
