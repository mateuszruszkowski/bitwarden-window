---
name: use-bitwarden-window
description: Use Bitwarden Window on macOS or Omarchy to check status, supply a login password or API key by lookup or an approved keyring alias, or save a secret or recovery note on request.
---

# Use Bitwarden Window

Run the scoped client and the trusted consumer together on the requested host as its desktop user. Check `hostname -s` first. Each host has its own one-hour window and keyring. Use only the item and destination authorized for this task.

## Check the window

In Bash or Zsh enable `set -o pipefail`, then run `~/.local/bin/bw-window status | sed -n '1p'` on the target host. Exit 0 gives the remaining seconds. A second line can include private keyring names. Report only the timer and aggregate counts. Status alone does not verify a password or service.

Exit 1 with `Bitwarden window closed or session unavailable.` means the window is unavailable. An approved keyring copy can still work. For a status-only request, report the result and stop.

## Supply one password

Disable tracing with `set +x` and enable `set -o pipefail` in Bash or Zsh. Replace `tool --token-stdin` with the authorized consumer. It must reject empty input, accept the exact bytes without a trailing newline and keep them private. Run only the selected pipeline.

- For the current login password or API key with an open window and `allow_lookup` enabled, use `~/.local/bin/bw-window lookup "NAME" | tool --token-stdin`. Use the exact, case-sensitive name. Use `lookup --name "NAME"` if it starts with `--`. Each lookup syncs first, including entries saved after unlock. It needs no keyring entry or web login.
- For a confirmed UUID, use `~/.local/bin/bw-window lookup --id UUID | tool --token-stdin`. If names collide, `~/.local/bin/bw-window lookup --ids "NAME"` returns only matching IDs. Confirm the intended ID before proceeding. Never choose by position.
- For an existing alias approved in `keyring_items` when a stored copy is appropriate, use `~/.local/bin/bw-window get "NAME" | tool --token-stdin`. This reads the last synced copy even after lock or expiry. Never substitute it silently for a requested current value.

Check both exit codes and a non-sensitive result from the consumer. Never run a password read by itself, even in a tool that captures stdout. Never echo, inspect, compare, hash, measure or store the value. Keep it out of arguments, environment variables, shell variables, files, logs, history and chat. If the consumer lacks a safe input channel, stop and report that limitation.

## Diagnose without exposing values

- For an unlisted or missing `get` alias, use `lookup` if a current value is authorized and available. A failed `get` says nothing about whether the vault contains that login. Do not edit `keyring_items` or `allow_lookup` without a request.
- To check lookup support, run `~/.local/bin/bw-window lookup` **without a selector**. Its usage text and nonzero exit are expected. For a known exact name, `~/.local/bin/bw-window lookup --ids "NAME" | wc -l` counts matching logins without returning passwords. Trust the count only on exit 0. Keep IDs private. Do not list the vault.
- For a missing or restricted login, disabled lookup, wrong account, unavailable broker or unsupported command, report the specific issue. A new unlock alone does not fix those errors. For a transient sync failure, retry the metadata check once. Do not replay a downstream action that could have succeeded.
- Request a local unlock only when the operation needs a live window and it is closed, expired or confirmed locked. The user clicks **BW** or runs `bw-unlock` interactively on that host. Recheck status there. Never ask for a password or `BW_SESSION`, source the full-CLI shell helper, or open a web vault as a workaround.

## Explicit requests only

- Pipe a new secret from its source to `~/.local/bin/bw-window save "NAME"`. Optional `--username USER`, `--uri URL` and `--notes-file FILE` take non-secret metadata. Exit 0 confirms a created or identical personal login. It never overwrites. After an uncertain write, repeat the same save once to verify.
- `~/.local/bin/bw-window recovery-note` can create the configured personal age recovery note. The alias is `obsidian`. Report verification only on exit 0. Leave conflicts to the owner.
- `~/.local/bin/bw-window lock` also locks the CLI profile used by other terminals. Run it only on request. For a requested upgrade, use `~/.local/bin/bw-window upgrade [TAG]` while closed. Report the result and leave any active window open.
