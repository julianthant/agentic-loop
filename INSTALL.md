# Install fleet on a machine

Follow these steps in order on a new machine or a new account. Each step checks before it acts,
so running the whole file again changes nothing. The main host is the Mac that runs the tracking
service, the loop and the page. Every other host (WSL included) only needs steps 1 to 3 and step 7.

## 1. Clone the repository

Pick the folder once and use it in every step.

```sh
FLEET_HOME="$HOME/agentic-loop"
test -d "$FLEET_HOME/.git" || git clone https://github.com/julianthant/agentic-loop.git "$FLEET_HOME"
git -C "$FLEET_HOME" pull --ff-only
```

## 2. Put `fleet` on the PATH

```sh
profile="$HOME/.zshrc"   # use $HOME/.bashrc on a bash host
line="export PATH=\"$FLEET_HOME/bin:\$PATH\""
grep -qxF "$line" "$profile" 2>/dev/null || echo "$line" >> "$profile"
export PATH="$FLEET_HOME/bin:$PATH"
fleet status
```

`fleet status` prints `fleet` and the version in `VERSION`. Fleet needs Python 3.12 or later.

## 3. Create the machine configuration

The machine configuration holds the route tiers, accounts and limits. It never goes in a
repository.

```sh
config="${FLEET_CONFIG_DIR:-$HOME/.config/agentic-loop}"
mkdir -p "$config" && chmod 700 "$config"
test -f "$config/config.toml" || cp "$FLEET_HOME/docs/config/config.toml" "$config/config.toml"
```

Edit `config.toml`: replace the example `[accounts.*]` tables and `[limits]` with this host's
Orca logins, and set `local_host` under `[accounts]` to the name this host has under `[hosts]` in
each project's `fleet.toml`.
Keep `[tiers]` and `[roles]` out unless you change a default. See
[configuration](docs/config/README.md) for every key.

## 4. Prepare each project (main host)

Each project checkout needs a committed `fleet.toml` and `roadmap/` in its `.gitignore`.

```sh
project="$HOME/Projects/example-app"   # repeat for each project
test -f "$project/fleet.toml" || echo "add fleet.toml first: see docs/config/fleet.toml"
grep -qxF "roadmap/" "$project/.gitignore" 2>/dev/null || echo "roadmap/" >> "$project/.gitignore"
gh auth status
```

`gh auth status` must show a login that can read the repositories and their Project boards and
write card fields. The service takes `GH_TOKEN` from the environment, or from `gh auth token`.

## 5. Install the tracking service (main host)

launchd keeps one service alive: `fleet serve`. The loop is not a launchd job; it runs in the
Orca tab `fleet loop`, and the service reopens that tab when the loop stops checking.

```sh
fleet install "$project"            # name every project root; add --port or --bind if needed
```

`fleet install` writes `agentic-loop.fleet-serve.plist` to `Library/LaunchAgents` in your home
folder, or reports that it is up to date, and prints the command that loads it. Run that command.
It is safe to repeat:

```sh
launchctl bootout "gui/$(id -u)/agentic-loop.fleet-serve" 2>/dev/null; launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/agentic-loop.fleet-serve.plist"
```

To remove the service, run `fleet uninstall` and then the command it prints:

```sh
launchctl bootout "gui/$(id -u)/agentic-loop.fleet-serve" 2>/dev/null || true
```

The service log is `fleet-serve.log` in the machine configuration folder.

## 6. Confirm the service, the loop and the page (main host)

```sh
launchctl print "gui/$(id -u)/agentic-loop.fleet-serve" | grep -q "state = running"
curl -fsS http://127.0.0.1:8790/api/projects
```

Within ten seconds of the first start Orca shows a tab titled `fleet loop`. For the page:

```sh
cd "$FLEET_HOME/web" && { test -d node_modules || npm install; } && npm run dev
```

Open the address Vite prints; the loop panel shows the last check.

## 7. Other hosts

Do not run `fleet install` on another host: one service on the main host serves every project.
Point the host at it over a private network and check that it answers:

```sh
grep -qs '^export FLEET_API_URL=' "$profile" || echo 'export FLEET_API_URL="http://<main host address>:8790"' >> "$profile"
grep -qs '^export FLEET_API_TOKEN=' "$profile" || echo 'export FLEET_API_TOKEN="<the main host service token>"' >> "$profile"
```

Replace the two placeholders in the profile, open a new shell, then check:

```sh
curl -fsS -H "Authorization: Bearer $FLEET_API_TOKEN" "$FLEET_API_URL/api/projects" && fleet status
```
