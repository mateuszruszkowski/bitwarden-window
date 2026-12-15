---
name: use-bitwarden-window
description: Check the Bitwarden Window timer on Omarchy or macOS, pipe one login password from an unlocked window or the approved keyring to a command, or save a secret or recovery note on request.
---

# Use Bitwarden Window

Run the scoped client on the computer named by the user, as the desktop user who installed it. Each computer has its own one-hour window.

- **Check the timer.** Run `~/.local/bin/bw-window status`. Exit 0 and a count of seconds mean the window is open. Exit 1 with `Bitwarden window closed or session unavailable.` means there is no open window. For other errors, report the client's message.
- **Open a window.** The user clicks **BW** and enters their password on that computer, or runs `bw-unlock` in their own terminal. Once they authenticate, retry the requested scoped command. Keep passwords and `BW_SESSION` out of chat, files and the agent's environment.
- **Check or save the recovery key.** Only when the user asks for this operation, run `~/.local/bin/bw-window recovery-note`. It can create the configured personal secure note if missing. Output and exit 0 confirm verification after sync. On a conflict or uncertain write, report the message and leave reconciliation to the owner. A status check alone does not verify a backup.
- **Save a secret.** Only when the user explicitly asks to store a secret, pipe it from its source into `~/.local/bin/bw-window save "NAME"`, for example `ssh host 'cat path/to/file' | ~/.local/bin/bw-window save "NAME"`. Never pass the secret as an argument or environment variable, and never print it or the item. Optional `--username USER`, `--uri URL` and `--notes-file FILE` add metadata. Output and exit 0 confirm a created or identical login item after sync. The command never overwrites: on a conflict, report the message and leave changes to the owner. After an uncertain write, rerun the same command once to verify.
- **Use one current login password.** For an authorized task with lookup enabled and the window open, run `~/.local/bin/bw-window lookup "NAME" | tool --token-stdin` with the actual trusted consumer. Use an exact, case-sensitive name or `lookup --id UUID`. A fresh sync on each call includes logins saved after unlock. On a sync failure, retry once. On duplicate names, `lookup --ids "NAME"` returns matching UUIDs only. Use a confirmed ID or ask which one to use. Never guess, enumerate the vault, or silently use a stale copy.
- **Use an approved keyring copy.** For a name the user listed in `keyring_items`, run `~/.local/bin/bw-window get "NAME" | tool --token-stdin`. This reads the copy from the last unlock even while the window is closed. Report errors without changing the list. Change `keyring_items` or `allow_lookup` only at the user's request.
- **Close early.** Use `~/.local/bin/bw-window lock` only at the user's request. This also locks the native CLI profile used by other terminals.
- **Upgrade.** Only when the user asks, run `~/.local/bin/bw-window upgrade` (or `upgrade vX.Y.Z`) on that computer. It refuses while a window is open; report that and let the user decide whether to lock. Report its last line and exit code.

Use these scoped commands directly. The optional full-CLI shell helper is for the human's interactive terminal. For passwords, disable shell tracing, set `pipefail`, and use a consumer that rejects empty input and never logs the secret. Check both exit codes. Never run a password command alone, even if a tool captures stdout. Never send the value to chat, logs, files, shell variables, environment variables or process arguments. Report only the outcome.
