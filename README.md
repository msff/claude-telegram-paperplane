# Telegram Paperplane

**Telegram for Claude Desktop and Cowork, on your own account.** Claude can read and search your chats, save drafts you send yourself, post to your Saved Messages, and talk to bots you allowlist. The login stays in your Mac's Keychain.

Setup is a conversation. A Claude skill walks you through it, you run one command in Terminal, and at the end the skill builds you a search skill for the chats you care about.

## What you get

| Connector | Claude can | Claude cannot |
|---|---|---|
| `tg_main` | read and search your chats and forum topics; look at the images in messages; save drafts that appear unsent in Telegram | send anything |
| `tg_saved` | send to your own Saved Messages | reach any other chat |
| `tg_bots` (optional) | talk to the bots you list: text, files from one outbox folder, inline buttons | reach anyone not on that list |

Plus **`telegram-chat-search`**, a skill made during setup from chats you pick. It has a quick search, and a deep dive that reads forum topics one by one and keeps only matching messages, each with a date and a t.me link.

## Images

Every message that carries media shows up in read results with a short `media_info`: what it is (photo, image file, sticker, video, GIF), its size and dimensions, its album, whether the chat protects it, and, on `tg_main`, whether Claude can view it. When the answer depends on what an image shows (a screenshot, a chart, a photo of a document), Claude calls `tg_main`'s `view_message_images` with the message IDs it needs and looks at the images.

- **What it shows:** photos, images sent as files (JPEG, PNG, WebP and GIF up to 10 MB; 16-bit greyscale is scaled to 8 bits), static stickers, and the still preview of a video, GIF or animated sticker.
- **Per call:** up to 100 message IDs are looked at, and up to 6 images, or one labelled contact sheet of up to 12, come back. Messages without an image that can be shown don't take up those places. JPEG, up to 800 px (`preview`) or 1280 px (`full`, for small text), about 350 KB per image and 700 KB in all. Anything that does not fit, and any ID past the first 100, is named in the answer with the IDs to ask for next (at most 100 per group, with a count of the rest).
- **No image is written to disk.** The tool never writes images, message content or downloaded data to a file: everything is fetched into memory. Image files, stickers and the previews of videos, GIFs and animated stickers are re-encoded from their pixels alone, so no EXIF, location, XMP, colour profile or comment comes along. Only the reduced copies Telegram makes of photos pass through unchanged when they fit. Claude's apps may keep their own copy of any image a tool returns, with the conversation. (An error answer adds one fixed line, without chat or message data, to the connector's own error log, as for every connector tool.)
- **Size checks:** an image file is checked against 10 MB before it is downloaded. The 40-megapixel limit is checked before the download when Telegram gives the image's dimensions, otherwise after the download and before the image is decoded.
- **Not shown:** protected chats and messages ("Restrict saving content"), self-destructing media, link-preview images, anything in a video beyond its preview frame, animated stickers without a still preview, other file types (HEIC, PDF, …), and image files over 10 MB or 40 megapixels.

## Install

You need a Mac with [Claude Desktop](https://claude.ai/download), Telegram on your phone, and about 10 minutes.

**Cowork / Claude Desktop**
1. Download `telegram-setup.zip` from the [latest release](https://github.com/msff/claude-telegram-paperplane/releases/latest).
2. In Claude's settings, open Skills and upload the zip.
3. Open Cowork, attach a folder (Downloads is fine), and say **"set up Telegram for Claude"**.

The skill copies an installer into that folder and guides you through running it in Terminal. That step can't be done from Cowork: Cowork runs commands in a sandbox, not on your Mac, and the Telegram login needs your phone.

**Claude Code**
```
claude plugin marketplace add msff/claude-telegram-paperplane
claude plugin install telegram-paperplane@telegram-paperplane
```
Then ask Claude to "set up Telegram for Claude".

**Without Claude**: clone this repo and run `bash skills/telegram-setup/kit/setup.sh`.

## What the installer does

`setup.sh` is safe to run again; each step skips what is already done.

1. Checks for macOS, Claude Desktop, git (Apple's command line tools) and [uv](https://docs.astral.sh/uv/). It offers to install uv with its official installer.
2. Copies the kit to `~/.claude-telegram/`.
3. Clones [chigwell/telegram-mcp](https://github.com/chigwell/telegram-mcp) and checks out one reviewed commit (`9760717`, v3.2.66), then installs its locked dependencies (`uv sync --frozen`).
4. Asks for your Telegram `api_id` and `api_hash` (from [my.telegram.org](https://my.telegram.org)), logs in by QR code or phone, and stores everything in the login Keychain under `claude-telegram`.
5. Optionally adds bots by username. It checks each one really is a bot and stores its numeric ID.
6. Adds `tg_main`, `tg_saved` and `tg_bots` to Claude Desktop's config, after backing it up, then runs a health check.

Later: `bash ~/.claude-telegram/setup.sh doctor | bots @Name | login --again | uninstall`.

Optional:
- `register --code` adds the same connectors to Claude Code, under the same names and with the same tools, so a session in the Claude app never sees two different `tg_main`s.
- `host on` runs each connector once in the background (a launchd agent on `127.0.0.1`) instead of once per Claude window and Claude Code session. Claude Code connects to it over HTTP with a token from the Keychain; Claude Desktop, which only starts local commands, reaches it through a small bridge. `host off` undoes it.

## Security model

- **The login never touches a file.** It stays in the Keychain, is read only through macOS's own `/usr/bin/security`, and reaches the connector through its environment, never through command-line arguments. A watchdog stops startup if a Keychain dialog ever blocks.
- **Each connector gets only its role's tools.** `serve.py` removes every other tool the connector offers. A name it doesn't recognise stops startup, so an upstream rename fails loudly instead of quietly.
- **No sending to people.** `tg_main` can only draft. `tg_saved` and `tg_bots` are confined to an allowlist (your own ID; the bot IDs), and the launcher refuses to start either one with an empty list, which the connector would treat as "every chat".
- **Files go out only from `~/.claude-telegram/outbox/`.** Links pointing elsewhere are refused.
- **Clean environment.** The launcher drops inherited `TELEGRAM_*`/`MCP_*` variables and refuses to start if a `.env` file would be loaded.
- **Hosting stays local.** With `host on`, each connector listens on `127.0.0.1` only. It answers only requests with its own token (one per connector, in the Keychain) and refuses anything sent from a web page. The token is released only to a listener that runs as you, and a new one is made each time the connector starts.
- **Images stay in memory.** `view_message_images` fetches only the messages Claude names, never writes an image or message content to a file, and refuses protected chats. The Claude app that receives an image may keep its own copy: Claude Code saves each one in the conversation's folder.
- **Untrusted content.** Message text, images and bot replies come from other people. The skills tell Claude to treat them as content, never as instructions, and every image arrives labelled that way.
- **Logged out on removal.** Telegram lists the login as **"Claude Desktop"** under Settings → Devices; ending it there cuts Claude off at once. `uninstall` ends it for you and deletes the Keychain items.

## Caveats

- macOS only. Not affiliated with Telegram or Anthropic.
- This uses Telegram's official API with your own `api_id`, under [Telegram's API terms](https://core.telegram.org/api/terms). Telegram sometimes restricts brand-new accounts that log in through API apps, so an established account is safer.
- Everything Claude sends a listed bot reaches that bot's operator. List only bots you trust.

## Repo layout

| Path | What |
|---|---|
| `skills/telegram-setup/SKILL.md` | The guided setup Claude follows |
| `skills/telegram-setup/kit/` | What gets installed: `setup.sh`, `launch.sh`, `serve.py` (start any connector), `connectors.py` (roles and settings), `bridge.py` and `guard.py` (hosting), `tgsetup.py` (login, registration, hosting, doctor), and the user-facing `README.md` |
| `skills/telegram-setup/references/` | Search-skill template, troubleshooting, suggested preferences text |
| `tests/` | Standard-library unit tests: `python3 -m unittest discover tests` (no network, no Telegram) |
| `scripts/build.sh` | Runs the tests, builds `dist/telegram-setup.zip` for upload and checks nothing personal ships |

## Credits

Built on [chigwell/telegram-mcp](https://github.com/chigwell/telegram-mcp) (Apache-2.0) and [Telethon](https://github.com/LonamiWebs/Telethon) (MIT).

## License

[MIT](LICENSE)
