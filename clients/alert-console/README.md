# Alert Console

A single-file bash viewer that prints alerts from the Alert Manager feed in your terminal. It
picks up where it left off, then keeps polling until you press Ctrl+C.

```
alert-console: agent-reader @ https://alert.example.com | clients: acme-co | levels: critical,warning | from 2026-12-07 07:01:40
2026-12-07 08:01:40 CRITICAL acme-co/db-01: Disk almost full - /var is at 96%
```

## Install

Needs `bash`, `curl`, `jq` 1.6+, `flock` (util-linux) and coreutils, and an Alert Manager 3.7+ server.

```bash
sudo apt install curl jq
curl -fsSo alert-console https://alert.d-t.pw/docs/alert-console.sh     # or your own server; no login needed
sudo install -m 755 alert-console /usr/local/bin/alert-console
```

Run the same commands again to update. The script itself is
[`docs/alert-console.sh`](../../docs/alert-console.sh), which every gateway serves; the copy in this
directory is a symlink to it.

The account needs the `logs:read` permission for the clients you want to see.
[docs/ALERT_FEED.md](../../docs/ALERT_FEED.md#authentication) has the commands to create a
read-only account and token.

## One directory, one view

Settings are saved in the directory you run it from. To watch different things in different
terminals, use a different directory for each:

```bash
mkdir -p ~/views/home ~/views/critical
cd ~/views/home && alert-console        # terminal 1: first run asks for login and filters
cd ~/views/critical && alert-console    # terminal 2: its own login, filters and position
```

Setup checks your login, then lists the clients, levels and categories you can pick from. Run
`alert-console config` in a directory to change its view.

Each directory gets a `.alert-console/` folder:

| File | Contents |
|---|---|
| `config.json` | URL, login and filters. **Contains your token or password in plain text** (mode 600) |
| `*.cursor` | Position in the feed, one per combination of filters |
| `*.lock` | Stops two copies of the same view sharing a position |
| `.gitignore` | Keeps the folder out of git |

Delete the folder to remove the view. Parent directories and your home directory are never searched.

## Usage

```bash
alert-console                          # what's new since last time, then live
alert-console --once                   # what's new, then exit (cron: cd to the view first)
alert-console --since 6h               # look back 6 hours, then live; saved position unchanged
alert-console --levels critical        # change a filter for this run only
alert-console --levels all             # ignore a saved filter for this run
alert-console --once --json | jq .title
alert-console status                   # account, clients, 7-day counts, sources
alert-console docs                     # the server's feed documentation
```

`--clients`, `--levels` and `--categories` take comma-separated lists; `--source` takes one exact
name. `--clients -` means alerts with no client, which only `master_admin` can see.

## Good to know

- The first run for a set of filters starts one hour back. After that it resumes from the saved
  position, however long it was stopped.
- Alerts appear about 10 seconds after they are sent, plus up to 15 seconds of polling.
- Times are local, and are when the server received the alert.
- If it is killed while printing, it may repeat some alerts next time, but won't skip any.
- While live, it retries network and server errors, and stops on a rejected login or request.
- Messages are cut to 100 characters, ending in `...`. `--json` prints them in full.
- Control characters in alert text are removed, so an alert can't alter your terminal.
- Colour is off when output is piped or `NO_COLOR` is set.
