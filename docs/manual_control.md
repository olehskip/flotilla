# Manual control: flotilla without the page

Use this when the page is broken and you still need your sessions. Everything here works from a terminal on the machine flotilla runs on (SSH is enough). To read this file there: `less ~/flotilla/docs/manual_control.md`.

## Start here

`flotilla` is only on the PATH of the sessions. In your own shell run:

```bash
export PATH="$HOME/flotilla/bin:$PATH"
cd ~/flotilla
flotilla questions
```

- If it prints questions or `no open questions`, serve works and only the page is broken. Go to "Talk to the agents".
- If it prints `flotilla serve is not running`, go to "Serve is down".
- If it hangs, or says `flotilla serve failed on this request`, go to "Restart serve".
- If a command says `only the user runs ...`, you are in a shell that belongs to a session. Open a new SSH login.

Each session runs in a detached process. Agents can keep working while the web board or server is down.

## Talk to the agents

```bash
flotilla send implementer "the page is blank, please fix it"
flotilla send implementer < message.txt
flotilla chat implementer --last 40
flotilla chat implementer --follow
flotilla questions
flotilla answer q30 2
flotilla answer q30 1,3
flotilla answer q30 "neither, wait for me"
```

`send` queues the message as if you typed it on the page. `chat` prints the conversation as plain text, and `--follow` keeps printing until Ctrl-C (that only ends the printing). `answer` takes an option number, several numbers where the question allows it, or text. Times in `chat` and `questions` are UTC.

## See the state

```bash
flotilla board
flotilla board | python3 -c 'import json,sys
for name, s in json.load(sys.stdin)["sessions"].items():
    print("running" if s["running"] else "STOPPED", s["status"], name, s["dir"], sep="  ")'
```

`flotilla board` is the whole board as JSON. The second command prints one line per session.

## Control sessions

| Task | Command |
|---|---|
| Start a session | `flotilla new NAME --dir DIR --prompt "first message"` |
| Start one on another agent | `flotilla new NAME --dir DIR --driver codex` (or `antigravity`) |
| Start one in a new worktree of a repo | `flotilla new NAME --repo PATH` |
| Start a stopped session again | `flotilla resume NAME` |
| Replace a runner, same conversation | `flotilla reload NAME --yes` (refused while busy) |
| Safe compact with a handoff | `flotilla clear NAME --yes --compact` |
| Fresh empty conversation | `flotilla clear NAME --yes --prompt "first message"` |
| The same while it is busy | add `--interrupt` to `flotilla clear` |
| List saved conversations | `flotilla snapshots NAME` |
| Read a handoff | `flotilla handoff NAME` or `flotilla handoff NAME v3` |
| Go back to a saved conversation | `flotilla restore NAME v3 --yes` |
| Rename | `flotilla rename OLD NEW` |
| Remove a stopped session from the board | `flotilla forget NAME --yes` |
| Resume an existing local conversation | `flotilla import PATH` |
| See who may message whom | `flotilla graph` |
| Let two sessions message each other | `flotilla graph add A B` (`rm` to undo) |

`reload`, `clear` and `restore` end the session's background tasks and subagents. `clear` and `restore` save the current conversation first.

Use the web board to stop a session, interrupt a turn, or change the model or effort.

## Check a runner while serve is down

Inspect the session’s log in `state/run/<id>.log` using its session ID. The runner can continue its current task, but messaging and board commands require the server. Once you restart it, use `flotilla chat NAME --follow` to follow the conversation.

## Serve is down

```bash
cd ~/flotilla
flotilla up                                         # loads local/flotilla.env if present, else binds 127.0.0.1:8005
curl -s -o /dev/null -w '%{http_code}\n' http://${FLOTILLA_BIND:-127.0.0.1}:${FLOTILLA_PORT:-8005}/
```

401 from curl is good: serve answers and wants the password. Without `FLOTILLA_BIND` the board listens on 127.0.0.1 only. Then reach it from your computer with `ssh -L 8005:127.0.0.1:8005 HOST`.

If serve does not start:

```bash
tail -n 60 ~/flotilla/state/serve.log
ss -ltnp 'sport = :8005'
ls ~/flotilla/frontend/dist/index.html
```

The log has the error, `ss` shows whether something else holds the port, and a missing `index.html` means the page has to be built (see below).

## Restart serve

Restart the board server from the checkout. Session runners stay active.

```bash
cd ~/flotilla
flotilla down
flotilla up
```

## The page is blank or broken

```bash
flotilla client-errors --limit 20
tail -n 40 ~/flotilla/state/serve.log
cd ~/flotilla/frontend && npm run build
```

`client-errors` has what the browser reported. `Failed to fetch dynamically imported module` means a tab that was open during a rebuild: reload the page. A build needs no restart, only a reload of the page. If the build fails, send its error to `implementer` with `flotilla send`.

## The last deploy broke it and no agent can fix it

Run the last known good commit until it is fixed. Do this only if `git status --short` prints nothing.

```bash
cd ~/flotilla
git status --short
git log --oneline -15
cp graph.json state/graph.json.bak
git switch --detach GOOD_COMMIT
uv sync
(cd frontend && npm run build)
```

Then restart serve as above. Go back only a few commits, because old code may not understand events that newer code logged. Never edit or delete `state/flotilla.db`.

To return, run `git switch main`, `uv sync`, build the page and restart serve.

## After a reboot of the machine

A reboot stops the server, session runners, and local background jobs. Conversations remain on disk.

```bash
cd ~/flotilla
flotilla up
flotilla board | python3 -c 'import json,sys
for name, s in json.load(sys.stdin)["sessions"].items():
    if not s["running"]: print("flotilla resume", name)'
```

The last command only prints a resume command per stopped session. Run the ones you want, then tell those sessions to restart the jobs they still need.

## The password is lost

```bash
flotilla passwd
```

It asks twice and needs no restart. The user name is `flotilla`.

## Telegram

If Telegram is linked, `/status`, `/s NAME`, `/questions`, `/alerts` and `/usage` work while serve runs, also with a broken page.

See the [CLI and API reference](api.md) for all commands and options.
