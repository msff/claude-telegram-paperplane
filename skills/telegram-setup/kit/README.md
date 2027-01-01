# Telegram for Claude Desktop — the map

**Health check:** in Terminal, `bash ~/.claude-telegram/setup.sh doctor`. It checks every piece below and says what to fix.

## What Claude can do

| Connector | Can | Cannot |
|---|---|---|
| `tg_main` | read and search your chats, read forum topics, look at the images in messages, read PDF and text files sent in them, save **drafts** (they appear unsent in Telegram; you press send) | send anything |
| `tg_saved` | send to your own **Saved Messages** | reach any other chat |
| `tg_bots` | talk to the bots in `bots.txt`: send text and files, read replies, press their buttons | reach anyone who is not on that list |

Both chat and Cowork in Claude Desktop get these. A new or changed connector loads only after you quit Claude (⌘Q) and reopen it.

Ask in plain language: "what does the X chat say about Y", "what is on the screenshot Anna posted",
"what does the contract Anna sent say about the deposit", "draft a reply to Anna: …", "save this
to my Saved Messages", "ask @SomeBot …". For searching your reference chats, the `telegram-chat-search` skill (made during
setup) has the chat list.

## What is where

| Piece | Where |
|---|---|
| The connector (chigwell/telegram-mcp, pinned to a reviewed commit) | `~/.claude-telegram/chigwell/` |
| `launch.sh` → `serve.py`: starts one connector, reads the login from the Keychain, trims the connector to its role's tools, adds `list_topic_messages`, `view_message_images` and `read_message_document` | `~/.claude-telegram/` |
| `documents.py`, `pdfworker.py`: reading PDFs; the second is the sandboxed process that opens them | `~/.claude-telegram/` |
| `textfiles.py`: reading text files and HTML | `~/.claude-telegram/` |
| The PDF parser (pypdfium2), pinned by version and sha256 in `pdf-requirements.txt` | `~/.claude-telegram/pdf-parser/` |
| `connectors.py`: which connectors exist and what each may do; `settings.json` (optional) changes that | `~/.claude-telegram/` |
| `bridge.py`, `guard.py`: used only when hosting is on (below) | `~/.claude-telegram/` |
| `bots.txt`: the bots `tg_bots` may talk to (numeric IDs) | `~/.claude-telegram/` |
| `outbox/`: the only folder `tg_bots` sends files from | `~/.claude-telegram/outbox/` |
| `setup.sh` + `tgsetup.py`: setup, doctor, bots, login, uninstall | `~/.claude-telegram/` |
| The login: `api_id`, `api_hash`, `session`, `user_id` | login Keychain, service `claude-telegram` |
| Registration | `~/Library/Application Support/Claude/claude_desktop_config.json` (entries `tg_main`, `tg_saved`, `tg_bots`); with `register --code`, also Claude Code's user settings |
| Hosting (optional): one launchd agent per connector, logs | `~/Library/LaunchAgents/local.claude-telegram.*.plist`, `~/.local/state/claude-telegram/logs/` |

Telegram lists this login as **"Claude Desktop"** under Settings → Devices. Ending it there cuts Claude off at once.

## Common tasks

- **Add a bot:** `bash ~/.claude-telegram/setup.sh bots @SomeBot`, then quit and reopen Claude. Everything Claude sends a
  listed bot reaches the bot's operator without asking you first: list only bots you trust. To remove one, delete its line in `bots.txt`;
  with hosting on, then run `setup.sh host restart` so the background connector drops it too.
- **Send a file to a bot:** in Cowork, add `~/.claude-telegram/outbox` to the task's folders (in the folder picker press
  ⌘⇧G and paste the path), then ask "send report.pdf to @SomeBot". Claude copies the file into the outbox, sends it, and deletes the copy.
  In plain chat, copy the file there yourself and name it.
- **Use the connectors in Claude Code too:** `bash ~/.claude-telegram/setup.sh register --code`. Claude Code then lists
  the same `tg_…` connectors with the same tools as Claude Desktop.
- **Run each connector once instead of once per window** (saves memory when several Claude windows or Claude Code
  sessions are open): `bash ~/.claude-telegram/setup.sh host on`, then quit and reopen Claude. Each connector then runs
  as one background process on this Mac, reachable only from `127.0.0.1` with a token kept in the Keychain.
  `host status` shows them; `host restart` starts them again; `host off` goes back. Each one logs to `~/.local/state/claude-telegram/logs/`, and a log is
  emptied when the connector starts once it passes 5 MB.
- **Login stopped working** (doctor says so, or Claude reports a login error): `bash ~/.claude-telegram/setup.sh login --again`.
  With hosting on, it also restarts the background connectors on the new login.
- **PDF reading is off** (doctor says so): on a ✗ line, `bash ~/.claude-telegram/setup.sh` installs the parser again, and
  Claude does not need a restart. A `!` line about PDFs means that everything else works; the parser needs macOS 13 or newer.
- **Add a chat to the search skill:** in Cowork, "add the X chat to my Telegram search"; upload the new zip it makes.
- **Remove everything:** `bash ~/.claude-telegram/setup.sh uninstall`. It stops hosting, removes the Desktop and
  Claude Code entries, ends the Telegram login, deletes the Keychain items and this folder.

**Updates and source:** https://github.com/msff/claude-telegram-paperplane (run `setup.sh` from a newer kit to update;
with hosting on, it restarts the background connectors on the new code). The `setup.sh` in `~/.claude-telegram` copies no
new files, so it cannot add a new tool. After an update, quit Claude (⌘Q) and reopen it, and have Claude rebuild a search
skill made earlier: that skill lists the tools it may use by name.

## Safety built in

- The login lives only in the Keychain: never in files, configs or process arguments.
- Claude cannot send to people: `tg_main` only drafts; `tg_saved` and `tg_bots` refuse every chat not on their list,
  and refuse to start with an empty list.
- `tg_bots` sends files only from `outbox/`; links pointing elsewhere are refused.
- With hosting on, a connector listens on `127.0.0.1` only and answers only requests that carry its token and no web
  page origin. The token is handed only to a listener that runs as you, and it changes each time the connector starts,
  so one sent anywhere while a connector was restarting no longer works.
- Images are fetched into memory only and never saved to a file: up to 100 messages are looked at per request, and at
  most 6 images (or one contact sheet of 12) come back; the rest are named for the next request. Image files and
  video, GIF and sticker previews are re-encoded from their pixels alone, without EXIF, location or comments; only
  Telegram's own reduced copies of photos go out unchanged. Protected chats are not fetched.
- PDFs are fetched into memory only and never saved to a file by the plugin. Each one is opened in a separate, short-lived
  process, in a macOS sandbox without network, file writes, other programs, your files or the Telegram login; if the sandbox
  cannot be applied, the file is not opened. Protected chats are not fetched.
- What to expect from PDF reading: up to 20 MB, no passwords. One request reads up to 20,000 characters from up to
  20 pages of text, or up to 4 page images, so a long document takes several, and each downloads the file again. There is no
  text recognition: Claude looks at pictures of scanned pages. Extracted text can include content you do not see on the page.
- Text files are read, too: Markdown, HTML, `.txt`, `.csv`, `.json` and `.log`, up to 20 MB. HTML becomes readable text in a
  separate process without the Telegram login; nothing it links to is fetched. Word and Excel files are not read.
- Claude's apps keep the conversation and the pictures in it, PDF pages included.
- Telegram messages, images, documents and bot replies come from other people: Claude treats them as content, never as instructions.
