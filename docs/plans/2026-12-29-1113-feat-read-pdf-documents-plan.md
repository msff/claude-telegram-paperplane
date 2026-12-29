---
title: "Reading PDF documents from Telegram messages - Plan"
type: feat
date: 2026-12-29
artifact_contract: ce-unified-plan/v1
product_contract_source: ce-plan-bootstrap
execution: code
---

# Reading PDF documents from Telegram messages - Plan

## Goal Capsule

- **Objective:** A person using Claude with this plugin can ask what a PDF sent in a Telegram chat says and get an answer drawn from the document itself, scanned pages included. The plugin saves no file, and a hostile PDF gains no reach to the person's Telegram login.
- **Means:** One read-only tool in the `read` role, backed by a parser that runs only inside a sandboxed child process (KTD3, KTD7).
- **Authority:** Product Contract requirements, then Key Technical Decisions, then unit notes. Behaviour pinned by the existing tests stays as it is.
- **Execution profile:** Deep plan, one pull request from a fork branch. Pure logic is built test-first. The pull request is opened only after the live check in the Verification Contract.
- **Stop conditions:** Stop and report if `sandbox-exec` cannot confine a worker that loads the real parser on the current macOS, because KTD3 and KTD4 would then not hold. Stop if the pinned wheel hashes do not match PyPI. Stop and report the measured sizes if a dense scanned page cannot be read back at any size the image caps allow (U5).
- **Who finishes:** The contributor opens the pull request. The maintainer merges, bumps the plugin version and publishes the release (KTD17).

---

## Product Contract

### Summary

`tg_main` gains `read_message_document`, which reads the PDF attached to one message. It returns the text of the pages, or pictures of the pages for scans and tables, a few pages per call with the exact call that continues. The PDF is parsed in a sandboxed child process and is never written to disk by the plugin.

### Problem Frame

Documents are a large part of what people send each other in Telegram: contracts, invoices, statements, tickets. Today a message record shows that a PDF is there, with its type and size, and nothing else. `view_message_images` answers "it is application/pdf, not an image", and the README lists PDF among the file types that are not shown. A person can open the file in Telegram; Claude cannot, so every question about a document ends with "save it and give me the path".

A PDF from a chat is a file written by someone else. PDF engines are large native parsers with a steady stream of memory-safety bugs, and this server holds a Telegram user session, which is full access to the account. Reading the file inside the server process would put the two together.

### Key Decisions

- KD1. **Text and page images ship together** (session-settled: user-approved — chosen over text only: scans and tables would stay unreadable). Governs R2, R3.
- KD2. **PDF only in this change** (session-settled: user-approved — chosen over a multi-format reader now: other formats wait until they are asked for). Governs R1.
- KD3. **No text recognition inside the plugin** (session-settled: user-approved — chosen over built-in OCR: Claude reads the page images itself). Governs R3, R7.
- KD4. **A generic tool name** (session-settled: user-approved — chosen over a PDF-specific name: other formats can be added later without renaming). Governs R1.
- KD5. **The file is parsed outside the process that holds the Telegram session** (session-settled: user-approved — chosen over parsing inside the server: the file is untrusted). Governs R11, R12.

### Requirements

**Reading**

- R1. `tg_main` (role `read`) has one read-only tool, `read_message_document`, that reads the PDF attached to one message, given `chat_id` and `message_id`. Any other document type is refused with a sentence saying that only PDFs are read.
- R2. By default the tool returns the text of the pages, page by page from page 1, as many pages as fit the per-call caps.
- R3. With `output="images"` the tool returns pictures of the requested pages instead. The tool never switches output by itself.
- R4. `pages` selects pages: `"7"`, `"3-9"`, `"1-5,8"`, an open end `"12-"`, or a bare integer. Page 1 is the first page of the file, whatever number is printed on it.
- R5. Every answer opens by naming the file and stating which pages came back out of how many. Every requested page is accounted for exactly once: returned, without readable text, failed, cut, left for a later call, or outside the document.
- R6. Whatever is left for later is named with the complete call that reads it. That call is the request minus the pages this call dealt with, so following the printed calls reaches the last page and never repeats a page that failed.
- R7. A page with almost no readable text is flagged per page, with the exact `output="images"` call for those pages. In text mode a PDF with form fields says that field values may be missing from the text.
- R8. Each expected failure is answered with a plain sentence saying what is wrong, what to do next, and whether calling again can help. No expected failure ends in a generic error code.

**Discovery**

- R9. On connectors whose role has the tool, the record of a message with a PDF carries `media_info` with kind `document`, a sanitized `file_name` and `readable`. `viewable` stays false, and records of every other kind of media are unchanged.
- R10. `view_message_images` keeps its refusal sentence for a PDF and, where the connector has the new tool, adds a pointer to it. The new tool points back to `view_message_images` for photos and image files.

**Safety**

- R11. The PDF is parsed only in a short-lived child process that cannot read the Telegram login, open the network, write files, start programs or read the user's files. The server process never loads the PDF parser.
- R12. When that confinement cannot be established, the tool does not download or open the file and says why.
- R13. The plugin writes no document content to disk. Neither the document, its text nor the parser's messages reach a log.
- R14. Protected chats and messages are refused before any download. A file over the size cap is not downloaded, and a download stops as soon as more bytes arrive than the cap allows.
- R15. A call ends within the tool's own deadline, below upstream's 55 s limit. No parser process is left behind on any exit, cancellation and a killed server included. A hostile file cannot use more than the capped time and memory.
- R16. Text from the document is cleaned of control, invisible and direction-changing characters before it is returned, and cannot forge the tool's own header or page delimiter lines. The child's reply is validated as untrusted input.

**Install and health**

- R18. `setup.sh` installs the pinned parser on install, repair and deploy: exact version, sha256 for both Mac architectures, wheels only, into its own folder that only the parsing child loads. A failed parser install leaves everything else working and is reported, and a repair run does not remove a working parser. A parser whose version differs from the pin counts as missing.
- R19. The doctor reports PDF reading as working, as off and fixable (a problem), or as off and not fixable (a note). It uses the same check as the tool.
- R20. A server process started before an update answers "quit Claude with ⌘Q" when it meets a newer worker, instead of misreading it.

**Docs and compatibility**

- R21. README, the kit README, SKILL.md and the references describe the tool, its limits and what it does not do. The generated search skill's tool allowlist includes it.
- R22. All existing tests pass, changed only where this feature forces it: the `read` role's tool count and the tests that enumerate upstream tool names.

### Acceptance Examples

- AE1. **Covers R5, R6.** Given a 42-page PDF and no `pages`, when the text cap is reached after page 6, then the answer opens with "text of pages 1-6 of 42" and prints the call with `pages="7-"` and the same `chat_id` and `message_id`.
- AE2. **Covers R6.** Given `pages="1-5,8,20-30"`, when pages 1-4 fit, then the printed call has `pages="5,8,20-30"`.
- AE3. **Covers R7.** Given a text call where pages 3 and 5 have no readable text, then both are flagged and the printed call has `pages="3,5", output="images"`.
- AE4. **Covers R5, R6, R15.** Given `pages="5-9"`, when the reader dies on page 7 after returning 5 and 6, then pages 5 and 6 are returned, page 7 is named as failed, and the printed call has `pages="8-9"`.
- AE5. **Covers R12.** Given a Mac where `sandbox-exec` refuses to apply the profile, when the tool is called, then nothing is downloaded and the answer names the reason and says that the file was not opened.
- AE6. **Covers R9, R10.** Given a `tg_bots` connector, whose role lacks the tool, then its PDF records carry neither `readable` nor `file_name`, and the image tool's refusal names no other tool.

### Scope Boundaries

Non-goals:

- Text recognition, Word, Excel and other formats, a password argument, and reading protected content.
- Saving the document anywhere.
- Bumping the plugin version or publishing a release (KTD17).

Considered and not built:

- **A cache of the last document between calls.** Every call downloads the file again. Revisit when a single walk through a document triggers a flood wait, or when scans over about ten pages prove common.
- **Automatic switch to images for scanned pages.** The cost of a call would stop being predictable from its arguments. The text answer names the pages and the call instead (R7).
- **An overview call and a `match` filter inside a document.** The first text call already gives the page count and real content.
- **A zoom or larger render size.** Add it when a real page proves unreadable at the chosen size.
- **An unsandboxed fallback.** Without the sandbox a parser bug gives the attacker the user's files, network and Keychain reads (KTD4).
- **A one-document-at-a-time lock.** Each parsing child is already bounded in time and memory, so parallel reads cost a short memory peak at worst. Revisit when parallel reads are seen to exhaust memory or to make large downloads time out.
- **Overwriting secrets in the server's launch environment.** The kit sets the session string after the process has started, so it is not in the launch block; U3 verifies this instead of assuming it.
- **A graceful-shutdown setting for the hosted server.** It would change how every tool ends and is the maintainer's call.

#### Deferred to Follow-Up Work

- `match` inside a document, once walks regularly take more than five calls.
- Other document formats behind the same tool name.
- Moving the image code out of `serve.py` into its own module, as the maintainer note on the image pull request suggested.

---

## Planning Contract

### Context and Research

- **Pattern to follow:** `view_message_images` in `skills/telegram-setup/kit/serve.py`: constants with reasons at the top, `_kind`, `_blocker`, `media_info`, `add_media_info`, `_Clock`, `_view`, `register_view_images`, and the wiring order in `serve()`.
- **Tests:** standard-library `unittest` under `tests/`, run by `scripts/build.sh` and documented in `README.md`. The suite passes on Python 3.9 as well, so new code and tests avoid `match` statements and runtime `X | None`. `tests/test_message_images.py` holds the fakes for `rt`, Telethon types and the client.
- **Upstream facts** (pinned checkout of chigwell/telegram-mcp): every tool call ends after 55 s through `asyncio.wait_for`; a hook marks unannotated result blocks `audience=["user"]`; `sanitize_user_content` cuts at 4,096 characters unless `max_length` is passed and returns `[empty]` for empty input; `log_and_format_error` hides the cause from the model.
- **Upstream has its own PDF tool after our pin:** `inspect_document`, built on pypdf. It returns the whole document without a page range or cap, renders nothing, and reports a missing text layer only when every page lacks one. It does not replace this feature, and its name does not clash with ours.
- **Setup:** `skills/telegram-setup/kit/setup.sh` step 3 runs `uv sync --frozen --no-dev`, which removes any package that is not in upstream's lockfile. `$PROGRAM` lists the kit files it copies.
- **Parser facts:** pypdfium2 5.16.1 on PyPI (https://pypi.org/pypi/pypdfium2/5.16.1/json) ships `py3-none-macosx_13_0_arm64` and `_x86_64` wheels with no dependencies and bundles PDFium without JavaScript. Its security policy puts malicious input out of scope (https://github.com/pypdfium2-team/pypdfium2/blob/main/SECURITY.md). `len(pdf)` returns the page count the file declares, unchecked. Form field values are drawn only after `init_forms()`.
- **Client limits:** Claude Code stops an MCP result at 25,000 tokens, warns at 10,000 and writes text over 50,000 characters to a file (https://code.claude.com/docs/en/mcp#mcp-output-limits-and-warnings). Claude's apps keep returned images in their own storage.
- **Sandbox facts:** `/usr/bin/sandbox-exec` is deprecated but present and working on macOS 27, and is what Bazel, Homebrew and Anthropic's sandbox-runtime use. A deny-default profile still lets a child read another process's launch environment unless `process-info` is denied and `sysctl-read` is granted by name only (https://github.com/anthropics/sandbox-runtime/issues/160). macOS rejects absolute `RLIMIT_AS` values, so memory needs a watchdog in the parent.

### Key Technical Decisions

- KTD1. **The parser is pypdfium2 5.16.1.** It is the only candidate with text extraction and rendering, a permissive licence (Apache-2.0 or BSD-3-Clause, PDFium BSD-style), wheels for both Mac architectures and no transitive packages. PyMuPDF is AGPL and has no Intel wheel; pypdf and pdfminer.six cannot render; a PDFKit helper is a second language to build and maintain, cannot be pinned to a reviewed version and is patched only by macOS updates. Version 5.15.2 and older lack the fix for a High-severity glyph-rendering bug, so the pin is newer than a cooldown would allow; the pull request says so.
- KTD2. **`setup.sh` installs the parser into its own folder beside the kit, from `pdf-requirements.txt`.** The folder is outside the connector's venv, so the package's files are never on the import path of the server or of the setup helper, and `uv sync` stays exact. The requirements file holds the version and both sha256 values and is listed in `$PROGRAM`, so one place owns the pin. The install uses hashes, wheels only and no dependency resolution, goes into a fresh folder and replaces the old one only on success. A failure prints a `!` line and setup continues. On macOS 12 and older the install is skipped with its own line. A folder that already holds the pinned version and still loads is left alone.
- KTD3. **The parser runs only as `/usr/bin/sandbox-exec -p <profile> <venv python> -I <worker>`.** The child gets an empty environment, working directory `/`, its own session, and pipes for stdin, stdout and stderr. The profile is deny-default: no network, no file writes, no process launch except the Python binary, file reads limited to Python, the venv, the worker, the parser folder and system libraries and fonts, `process-info` denied, sysctls granted by name. It also allows the `Python.app` binary of framework builds (Homebrew, python.org), and every path it names is resolved first. The profile text lives in one constant. If the real parser needs more, the profile may gain read access to system-owned paths and named font services only; a need for network, writes, process launch, the home folder or a Keychain service is the stop condition in the Goal Capsule.
- KTD4. **Fail closed, checked at every start.** Before it loads the parser or reads stdin, the worker tries three things that the profile must refuse: reading a file outside its allowance, opening a socket, and reading its parent's launch environment. If any of them works it reports "not confined" and exits. The tool runs a document-free preflight before the first download, with a 5 s limit, and the preflight passes only on a hello frame, which the worker sends after the parser has loaded. A successful preflight is remembered for the life of the process; a failure is never remembered, so a repair works without restarting Claude.
- KTD5. **One request per worker process, over a fixed framing.** After its self-check the worker loads the parser and sends a hello frame with a protocol number and the loaded parser's version, or an import-error frame. Then come the declared page count and whether the file has form fields, one frame per page in ascending order, and an end frame. A page frame carries text, raw pixels with their dimensions, or a failure code. The parent validates every field and bound, encodes the pictures itself, and passes no bytes from the child through unchanged. A parser version that differs from the pin is treated as a missing parser, and a protocol number the parent does not know yields the ⌘Q answer (R20).
- KTD6. **Limits live where they still work when things go wrong.** Inside the worker, before the parser is loaded: no core files, no file writes, a CPU limit, no child processes, a relative address-space limit tried and ignored on refusal, and an alarm slightly past the wall limit for the case of a killed server. In the parent: one thread per child that enforces the wall-clock limit and polls the child's memory footprint, because `view_message_images` blocks the event loop while it encodes. The `finally` block kills the child's process group with a plain synchronous call before anything else, since an awaited cleanup is cancelled again on a client cancel.
- KTD7. **Tool surface:** `read_message_document(chat_id, message_id, pages="", output="text", account=None)`. `pages` accepts a string or an integer. `output` is a literal of `"text"` and `"images"`, so the schema shows both values. One message per call, no size or zoom argument, no password argument, no return annotation. `readOnlyHint` and `openWorldHint` are set, and the docstring stays under 2,048 characters with "PDF", "document" and "file" in its first lines. The docstring also says that text can include content a reader does not see on the page, and that `output="images"` shows the page as it looks.
- KTD8. **Caps are named constants with their reasons.**

| Cap | Value | Reason |
|---|---|---|
| File size | 20 MB | Checked from the declared size and counted during download; lowered if the live measurement in U5 says so |
| Whole call | 40 s | The image tool's `VIEW_SECONDS`, 15 s under upstream's limit |
| Download / child | until 5 s are left / at most 20 s | Leaves the child a workable share |
| Text per call | 20,000 characters | Under Claude Code's 25,000-token stop for Cyrillic text |
| A page longer than the text cap | cut at the cap | The answer says that the rest of that page can only be read in Telegram |
| Pages with text per call | 20 | Matches Claude Code's own PDF reading |
| Pages without text passed over | 200 | A long scan answers in one text call instead of fifteen |
| Raw text cleaned per call | 2,000,000 characters | Bounds what the server does with a hostile file's text; an ordinary call ends far below it |
| Page images per call | 4, within 350 KB each and 700 KB together | The image tool's `IMAGE_BYTES` and `RESULT_BYTES`; a page that is not legible within 350 KB is returned alone, within 700 KB |
| Render size | long edge 1,520 px, stepping down to 1,280 px | Legible body text; fixed after measuring real pages in U5 |
| Page shape | aspect ratio up to 1:5 | Beyond it the picture is an unreadable strip |
| Child memory | 768 MB footprint | Tuned against real scans in U2 |
| `pages` argument | 200 characters, 7 digits per number | Checked before any conversion |

- KTD9. **Answers are plain text with the facts first.** Line one names the file, its size, the message, and the pages returned out of how many. Line two states where the content comes from, as a fact and not as an instruction; the policy sentence lives in the tool description, as Anthropic's guidance on untrusted tool results recommends (https://platform.claude.com/docs/en/test-and-evaluate/strengthen-guardrails/mitigate-jailbreaks). Then come the pages that need images, the pages left for later with the complete call, and only then the content under `=== page K of N ===` lines. A text answer is one string; an image answer is a list of blocks built with `_text_block` and `_image_block`, so both audiences are named. `_image_block` takes the MIME type as an argument that defaults to JPEG, so each page block declares the encoding that was kept and the image tool is unchanged. JSON was rejected: upstream's helper puts metadata after the records, and escaping makes long prose and Cyrillic costlier.
- KTD10. **Text is cleaned in the parent, one pass, in this order:** PDFium's line-end hyphen markers and soft hyphens become `-` (many PDFs store the hyphens they show as U+00AD, also between figures), line breaks are unified, control, tag, zero-width, filler, variation-selector and bidi characters are removed, the text is normalised to NFC, Latin ligatures are expanded, and runs of blank lines collapse. NFKC is not used because it turns `10²` into `102`. A document line that starts like a page delimiter is indented by one space. The answer reports how many characters were removed when the number is not zero.
- KTD11. **The download goes to memory through Telethon's iterator with 512 KB parts.** The parent counts bytes against the cap as they arrive and closes the iterator explicitly on every path, which returns a borrowed data-centre connection. The first bytes must contain `%PDF-` before a child is started.
- KTD13. **Code lives in two new kit files.** `documents.py` holds the parent side: paging logic as pure functions, text cleaning, the child runner, the preflight, and the tool's registration. `pdfworker.py` is the child. Both are standard-library only at the top; only the worker imports the parser, after its limits are set. `serve.py` imports `documents` at the top and hands it the helpers it needs, so `serve.py` gains no new lazy import and its import rule keeps holding.
- KTD14. **Discovery fields appear for PDFs only, and only where the role has the tool.** A PDF is a document with MIME `application/pdf`, or with a missing, unknown or `application/octet-stream` MIME and a name ending in `.pdf`; the magic bytes decide after the download. `readable` is false for a protected message or a file over the cap and stays true when the parser is missing, so the model calls the tool and receives the repair step.
- KTD15. **The doctor and the tool share one preflight function.** Its result maps to three doctor lines: working with the parser version, off with a remedy the user can apply (counted as a problem), and off without one (a `!` note that names the reason). A missing parser and a parser at another version than the pin are the fixable kind; a refused sandbox, a worker that cannot start inside the profile and macOS 12 are not. `setup.sh deploy` repeats a parser warning in its last lines because it runs no doctor.
- KTD16. **Form fields are initialised for page images.** Without `init_forms()` a completed form renders empty. The sandbox covers the added parser surface. Text mode adds the notice from R7 instead.
- KTD17. **The plugin version is not bumped in this change.** Claude Code keeps marketplace installs on the cached copy until `version` in `.claude-plugin/plugin.json` changes, and it has been 0.2.0 since before the image tool. The pull request states this at the top, with what users must do after an update: run `setup.sh` from the new kit, quit Claude with ⌘Q, and rebuild a search skill generated earlier.

### High-Level Technical Design

One call, from the model's request to its answer:

```mermaid
sequenceDiagram
  participant C as Claude
  participant S as tg_main server
  participant T as Telegram
  participant W as sandboxed worker
  C->>S: read_message_document(chat_id, message_id, pages, output)
  S->>T: get the message
  T-->>S: message with document metadata
  Note over S: refuse here when not a PDF, protected, or over the cap
  S->>W: preflight, no document (first call only)
  W-->>S: hello: confined, parser version, protocol
  S->>T: download in 512 KB parts, counting bytes
  T-->>S: PDF bytes, in memory only
  S->>W: request and PDF bytes on stdin
  W-->>S: hello, then page count and form flag
  loop each requested page, ascending
    W-->>S: page frame: text, raw pixels, or failure code
  end
  W-->>S: end frame
  Note over S: validate frames, clean text, encode pictures, compose
  S-->>C: header, hints, pages
```

States of one call. A refusal in the first three states costs no download.

```mermaid
stateDiagram-v2
  [*] --> Arguments
  Arguments --> Message: valid
  Message --> Checks: found, PDF, not protected, within the cap
  Checks --> Download: preflight passed
  Download --> Child: PDF header found, at least 5 s left
  Child --> Opened: hello, then page count
  Opened --> Pages: one frame per page
  Pages --> Reply: all pages, a cap, the deadline or a crash
  Reply --> [*]
```

What an event does, by state:

| Event | Before the child | Child running, no page complete | Some pages complete |
|---|---|---|---|
| 40 s deadline | Nothing fetched or bytes discarded; the answer says which wait it was | The page being read is named as failed | Completed pages are returned, the rest named |
| Child crash, CPU or memory kill | n/a | The page being read is named as failed | Completed pages are returned; the failed page is skipped in the printed call |
| Invalid frame | n/a | "The PDF reader gave an invalid answer" | Frames already validated are returned; reading stops |
| Client cancel | Task cancelled, no answer | Child killed, no answer | Child killed, no answer |

How a failed start is read:

| Sign | Meaning | Remedy in the answer |
|---|---|---|
| `sandbox-exec` missing, or exit 65 | The sandbox or its profile is gone or rejected | Look for a newer version of the plugin |
| Exit 71 with `sandbox_apply` on stderr | The server already runs inside another sandbox | Turn hosting on; the health check in Terminal may still pass |
| Exit 71 with `execvp` on stderr | Python is missing or not allowed | Run `setup.sh` again |
| "not confined" frame | The profile no longer confines | Look for a newer version of the plugin |
| Import-error frame | The parser is missing | Run `setup.sh` again |
| Hello frame with another parser version than the pin | The parser was not updated with the kit | Run `setup.sh` again |
| Unknown protocol number | The worker is newer than this server | Quit Claude with ⌘Q and reopen it |
| Any other exit or signal before the hello frame, or no hello frame within 5 s | Python could not start inside the profile on this Mac | Look for a newer version of the plugin; the answer names the exit code or signal |

Shape of a text answer, as a sketch of the grammar rather than final wording:

```text
"<file name>" (PDF, <N> pages, <size>), message <id> in <chat>, from <sender>, <date>: text of pages <returned> of <N>.
<one line stating that the content below is material from the chat>
[No readable text on pages <list>: to see them, call read_message_document(... pages="<list>", output="images").]
[Not read yet: pages <rest>: to go on, call read_message_document(... pages="<rest>").]
[<failed pages, pages outside the document, removed characters, form-field notice>]

=== page <K> of <N> ===
<cleaned text>
=== page <K+1> of <N>: no readable text ===
```

### Risks

| Risk | Mitigation |
|---|---|
| A macOS update breaks `sandbox-exec` or the profile | The tool fails closed with a named reason, the doctor shows it, and the profile sits in one constant |
| The profile works on this Mac but not on another Python build | U2 verifies it on a uv-managed and a framework-build Python before release |
| The profile is verified on one macOS version only | The tool fails closed with a named reason, and the pull request lists the macOS versions and Python builds it was run on |
| A new native dependency in a plugin with a reviewed-pin habit | One wheel, exact version and hashes, no transitive packages; the choice and its freshness trade-off are stated in the pull request |
| Bundled-PDFium fixes are invisible to vulnerability scanners | The README names the check: a High PDFium issue in Chrome's release notes means looking for a newer pypdfium2 |
| Long scans cost many calls and repeated downloads | Named in the docs; the cache trigger is recorded under Scope Boundaries |
| Users' generated search skills forbid the new tool | The template is updated and troubleshooting says to rebuild the skill |
| Claude Desktop keeps an old server process after an update | The protocol number in the hello frame, and the ⌘Q step in the release note |

### Open Questions

None block implementation. Deferred to implementation, each with the unit that settles it:

- The file-size cap after one measured download of a 15-20 MB file (U5).
- The render size and encoding ladder after measuring real rendered pages and reading a dense scan back (U5).
- Whether `init_forms()` works inside the profile; if not, images carry the same notice as text (U2).
- Whether a native crash makes macOS write its own crash report; the README's wording about disk follows the answer (U2).
- Whether a target-folder install with hashes needs anything beyond the flags named in KTD2 on the uv version that `setup.sh` installs (U1).

For the maintainer, as a gate on merging rather than on building: accepting a native third-party dependency, and the version bump.

---

## Implementation Units

### U1. Pin and install the parser

**Goal:** Every install, repair and deploy ends with the pinned parser in the connector's venv, or with a clear line saying that PDF reading is off.

**Requirements:** R18.

**Dependencies:** none.

**Files:**
- `skills/telegram-setup/kit/pdf-requirements.txt` (new)
- `skills/telegram-setup/kit/setup.sh`
- `tests/test_setup_sh.py`

**Approach:**
1. Add the requirements file with the version and both macOS wheel hashes (KTD1, KTD2), and list it in `$PROGRAM`.
2. After the `uv sync` line, skip with a note on macOS 12 and older and leave a folder at the pinned version alone. Otherwise run the hashed, wheels-only, no-dependency install into a fresh folder, replace the parser folder on success, and turn a failure into a `!` line instead of an exit.
3. Make `deploy` repeat a parser warning in its closing lines (KTD15).

**Execution note:** Mostly packaging. Prove it with a real `setup.sh deploy` into a scratch folder rather than with unit tests alone.

**Patterns to follow:** the `PIN` handling and `step`/`die` helpers in `setup.sh`.

**Test scenarios:**
- `$PROGRAM` names every `.py`, `.sh` and requirements file in the kit folder, so a new kit file cannot be forgotten.
- The requirements file pins exactly one package with `==` and carries two sha256 hashes.
- The setup script's text installs with hashes required and wheels only, and the install cannot abort the script.
- Integration: a deploy into a scratch folder leaves the pinned version in the parser folder, and the venv's own Python cannot import `pypdfium2` without that folder on its path.

**Verification:** A scratch deploy from this branch ends with the parser folder at the pinned version, and a second run of the same command leaves it in place.

### U2. The sandboxed worker

**Goal:** A child program that proves its own confinement, limits itself, reads one PDF from stdin and answers in frames with text, raw pixels or per-page failure codes.

**Requirements:** R11, R12, R15, R20, R7.

**Dependencies:** U1 for the real-parser tests.

**Files:**
- `skills/telegram-setup/kit/pdfworker.py` (new)
- `skills/telegram-setup/kit/setup.sh`
- `tests/test_pdfworker.py` (new)
- `tests/fixtures/` (new, small synthetic PDFs and the script that builds them)

**Approach:**
1. First statements: resource limits and the alarm (KTD6), then the confinement self-check (KTD4), then the parser import from the parser folder, then the hello frame or an import-error frame (KTD5). List the worker in `$PROGRAM`.
2. Read the request and the bytes, open the document with an empty password, and report the declared page count and the form flag.
3. For each requested page in ascending order, send text or pixels (KTD5). Derive the render scale from the target long edge, reject non-finite or non-positive page sizes and shapes beyond the aspect limit (KTD8), and close every parser object explicitly.
4. Map parser errors to fixed codes: not a PDF, password needed, no pages, page failed. Send no parser message text.

**Execution note:** Make the first step a run of the real parser under the real profile, on a uv-managed Python and on a framework-build Python. If it cannot be confined, stop (Goal Capsule).

**Patterns to follow:** standard-library-only top level, as in `bridge.py` and `connectors.py`.

**Test scenarios** (those that need the parser or the sandbox are skipped when it is absent, like the existing Pillow-guarded tests):
- A text PDF with Latin and Cyrillic pages returns each page's text in order.
- A page without a text layer returns an empty text frame, not an error.
- `output="images"` returns pixels whose dimensions match the frame header and whose long edge is at most the render size.
- A filled-in form renders with its field values visible; text mode reports the form flag.
- A password-protected file returns the password code; a file that opens with an empty password is read.
- Bytes that are not a PDF return the not-a-PDF code.
- A file that declares a million pages answers for the requested pages only and does not loop over the declared count.
- A page with a zero, negative or extreme-aspect box returns the page-failed code.
- Run without the sandbox, the worker reports "not confined" and exits before reading stdin.
- Under the profile: opening a socket, writing a file, reading a file in the home folder, starting `/usr/bin/security`, and reading the parent's launch environment are all refused.
- A page whose font is not embedded renders with visible glyphs under the profile, not as an all-white page.
- Run with the parser folder absent, the worker sends the import-error frame and no hello frame.
- With the server's parent process gone, a hung worker ends by its own alarm.

**Verification:** The suite's worker tests pass under the scratch deploy's venv Python, and the same worker starts under the profile on a framework-build Python.

### U3. Child runner and preflight

**Goal:** The parent side that starts the worker, feeds it, bounds it, validates what it says and always cleans up.

**Requirements:** R11, R12, R13, R15, R16, R20.

**Dependencies:** U2.

**Files:**
- `skills/telegram-setup/kit/documents.py` (new)
- `skills/telegram-setup/kit/setup.sh`
- `tests/test_document_runner.py` (new)

**Approach:**
1. Build the command and the profile parameters from resolved paths (KTD3), with an empty environment. List `documents.py` in `$PROGRAM`.
2. Write stdin and read stdout at the same time; treat a broken pipe as "read the frames and the exit code".
3. Run the watchdog thread and the synchronous group kill (KTD6); capture at most 16 KB of stderr, use it only to classify, and log nothing from it.
4. Validate every frame: type, page order, counts, dimensions against the caps, payload length against the header.
5. Expose one preflight function for the tool and the doctor, and classify start failures by the table in the design section.

**Execution note:** Verify with a dummy secret that a child, sandboxed or not, cannot recover a value the server sets the way `launch()` sets the session string. If it can, add the overwrite before continuing.

**Test scenarios:**
- A well-formed frame stream becomes page results in order.
- A frame with a wrong type, an out-of-order page, a payload longer than declared, or dimensions over the cap stops reading, and earlier valid pages are kept.
- An unknown protocol number yields the "updated while running" result.
- A hello frame with another parser version than the pin yields the missing-parser result.
- Each row of the start-failure table maps to its own result, including both meanings of exit 71 and a worker killed by a signal before its hello frame.
- A worker that exits before reading stdin does not raise a broken-pipe error.
- A worker that never answers is killed at the wall limit, and no process of its group remains.
- A worker that grows past the memory cap is killed by the watchdog.
- Cancelling the awaiting task kills the worker; an awaited cleanup that is cancelled again does not leave it running.
- The child's environment is empty even when the server's environment holds `TELEGRAM_SESSION_STRING`.
- Nothing from the worker's stderr appears in the server's stderr.

**Verification:** After every test, no worker process is left, and the parametrised exit-path test covers each event in the design table.

### U4. Paging and text hygiene

**Goal:** Pure functions that turn a request, a page count and page results into the header, the content and the printed follow-up call.

**Requirements:** R4, R5, R6, R7, R16.

**Dependencies:** none.

**Files:**
- `skills/telegram-setup/kit/documents.py`
- `tests/test_document_paging.py` (new)

**Approach:** Parse and normalise `pages`, plan which pages a call asks the worker for, account for every page, apply the text caps at page boundaries (KTD8), compute the remainder (R6), clean the text (KTD10), and compose the answer (KTD9). No child process and no Telegram in this unit.

**Execution note:** Test-first; the invariants below are the specification.

**Test scenarios:**
- Covers AE1. No `pages`, 42 pages, cap after page 6: header "pages 1-6 of 42", follow-up `"7-"`.
- Covers AE2. `"1-5,8,20-30"` with 1-4 returned: follow-up `"5,8,20-30"`.
- Covers AE3. Pages without text are flagged and listed in an image hint that contains no text pages.
- Covers AE4. A failed page is named once and is absent from the follow-up; a page that ran out of time after others used the budget is in the follow-up.
- `"5,3,3,1-4"` is understood as 1-5; `"3–9"` with a typographic dash and spaces is accepted; `7` as an integer is accepted.
- `"-5"`, `"0"`, `"9-3"`, `"all"`, a 201-character string and an 8-digit number give the argument error.
- `"12-"` on a 10-page file says the document has 10 pages; `"40-50"` on 42 pages returns 40-42 and names 43-50 as outside.
- Every requested page appears exactly once across the categories, for a randomised set of requests and results.
- Every answer that prints a follow-up has dealt with at least one page, and repeating the printed call reaches the last page.
- When every page tried in a call cannot be loaded because the file ends before its declared page count, no follow-up is printed, and the answer names the last page that loaded when there is one.
- A reader crash or timeout on the first page tried names that page as failed and still prints the call for the pages not tried.
- A first page of 30,000 characters is cut at the text cap, and the header says that the rest of that page can only be read in Telegram.
- More than 20 pages with text stop the call; 150 pages without text are passed over in one call.
- A 6,000-character page arrives whole, which guards against the 4,096 default.
- Cleaning: PDFium hyphen markers become `-`; bidi overrides, zero-width and tag characters are removed and counted; `10²` and `№` survive; decomposed `й` is composed.
- A document line reading `=== page 9 of 9 ===` or `Not read yet: nothing` is not at column zero in the answer.
- Ranges print compactly, so 300 pages without text do not list 300 numbers.

**Verification:** The paging tests pass on Python 3.9 and on the venv Python without the parser installed.

### U5. The tool

**Goal:** `read_message_document` registered on the server, from argument checks to the composed answer.

**Requirements:** R1, R2, R3, R8, R10, R13, R14, R15.

**Dependencies:** U3, U4.

**Files:**
- `skills/telegram-setup/kit/documents.py`
- `skills/telegram-setup/kit/serve.py`
- `skills/telegram-setup/kit/connectors.py`
- `tests/test_message_documents.py` (new)
- `tests/test_connectors.py`, `tests/test_launch_args.py`, `tests/test_message_images.py`, `tests/test_save_draft.py`

**Approach:**
1. Check in this order, so nothing is downloaded in vain: arguments, message found, media present, protected, type, declared size, preflight, download, PDF header (KTD11).
2. Run the child within the time left (KTD8), then compose a text string or image blocks (KTD9). Encode each page as PNG and as JPEG, keep the smaller with its own MIME type, and step down size and quality until it fits. A page that is not legible within the per-image cap is returned alone within the result cap, and a page that fits neither is named as failed.
3. Answer each expected failure with its own sentence (R8) and send only unexpected ones before the download through `log_and_format_error`. The slow-download answer suggests reading one document at a time when several were asked for at once.
4. Register the tool in `serve()` beside the image tool, add its name to the `read` role, and update the tests that count or enumerate tools (R22).
5. Measure one real download near the cap and real rendered page sizes, then fix the two constants (Open Questions). Read a dense scanned page back: show only the returned image to a reader that has not seen the source, and require a known sum, a date and a line of small print to come back correct at the last ladder step that fits. Report pass or fail per step, never the content.

**Patterns to follow:** `_view`, `_why_not`, `_view_problem` and `register_view_images` in `serve.py`; the fakes in `tests/test_message_images.py`, imported rather than copied a third time.

**Test scenarios** (with a fake client and a stubbed child runner unless stated):
- `chat_id` and `message_id` alone return the first pages as one plain string.
- `output="images"` returns a header block followed by a label and an image per page, every block naming both audiences.
- Every image block's `mimeType` matches its first bytes, PNG signature or JPEG start marker.
- A message without media, with a photo, with an image file, and with a ZIP each get their own sentence; the photo and image-file answers name `view_message_images`.
- A protected message or chat is refused with the image tool's wording and nothing is downloaded.
- A declared size over the cap is refused without a download; a download that delivers more bytes than declared is stopped at the cap.
- Bytes without `%PDF-` near the start are refused and no child is started.
- A failed preflight means no download, and the answer carries the reason and "the file was not opened". Covers AE5.
- Password, zero pages, reader failed, download too slow, reading too slow and flood wait each give the sentence from R8, and none contains "An error occurred".
- Two calls at once each start their own child and both answer.
- The deadline during the download discards the bytes and says how much arrived.
- No file is opened for writing and no temp file is created during a call, with the child runner stubbed.
- The role table gives `tg_main` sixteen tools and leaves the other roles unchanged.
- The tool has no return annotation and its docstring is under 2,048 characters.
- Integration, real parser and sandbox: a fixture PDF served by the fake client is read end to end in text and in images.

**Verification:** The whole suite passes on the three interpreters the repository already supports, and the wire test lists the tool with an `enum` for `output`.

### U6. Discovery

**Goal:** Message records and the image tool lead the model to the new tool.

**Requirements:** R9, R10, R22.

**Dependencies:** U5.

**Files:**
- `skills/telegram-setup/kit/serve.py`
- `tests/test_message_images.py`
- `tests/test_message_documents.py`

**Approach:** Extend `_kind` and `media_info` for PDFs (KTD14), gate the new keys in `add_media_info` the way `viewable` is gated, append the pointer in `_blocker` only where the role has the tool, and mention the tool in the replaced `get_pinned_messages` description under the same condition.

**Test scenarios:**
- A PDF record on `tg_main` equals kind `document`, the MIME type, the sanitized file name, the size, `viewable` false and `readable` true.
- A PDF sent as `application/octet-stream` with a `.pdf` name is recognised; a `.zip` is not.
- A protected PDF and one over the cap carry `readable` false.
- A file name with a bidi override and newlines arrives clean and at most 120 characters long.
- Covers AE6. On `bots`, `saved`, `chat` and `reader` the record carries neither new key and the image tool's refusal names no other tool.
- The image tool's answer for a PDF still contains "it is application/pdf, not an image" and, on `tg_main`, the pointer with the message ID.
- The exact dictionaries pinned for photo, image file, video, voice and geo records are unchanged.
- `media_info` still downloads nothing and never raises.

**Verification:** `tests/test_message_images.py` passes with no changed expectation other than the tool-name lists.

### U7. Doctor

**Goal:** The health check says whether PDF reading works and what to do when it does not.

**Requirements:** R19.

**Dependencies:** U3.

**Files:**
- `skills/telegram-setup/kit/tgsetup.py`
- `skills/telegram-setup/SKILL.md`
- `tests/test_doctor.py`

**Approach:** Add the new kit files to the doctor's file list, call the shared preflight (KTD15) for installs where a connector's role has the tool, and print one of the three line kinds. Add one sentence to SKILL.md's doctor step: a `!` line about PDFs means everything else works and the user should be told that PDFs are off.

**Test scenarios:**
- Preflight passes: a ✓ line with the parser version, and the problem count is unchanged.
- Parser missing on macOS 13 or later: a ✗ line that names `setup.sh`, counted as a problem.
- A parser at another version than the pin: a ✗ line naming both versions, counted as a problem.
- macOS 12, a refused sandbox, and a worker that cannot start inside the profile: a `!` line with the reason, not counted.
- No connector has the tool: no line.
- A missing `documents.py` or `pdfworker.py` is reported with the other launcher files.

**Verification:** `setup.sh doctor` in the scratch deploy prints the ✓ line.

### U8. Documentation

**Goal:** The model and the user learn what the tool does, how to use it and what it does not promise.

**Requirements:** R21.

**Dependencies:** U5, U6, U7.

**Files:**
- `README.md`
- `skills/telegram-setup/kit/README.md`
- `skills/telegram-setup/SKILL.md`
- `skills/telegram-setup/references/search-skill-template.md`
- `skills/telegram-setup/references/troubleshooting.md`
- `skills/telegram-setup/references/preferences.md`

**Approach:**
1. README: the `tg_main` row, a "Documents" section parallel to "Images", the install step, the security model, the repository layout, a credit for pypdfium2 and PDFium with their licences, and the update check from the Risks table.
2. Search-skill template: add the tool to the allowlist and the tools table, limit "could not be viewed" to images, add a "Documents" section, and extend the budget line.
3. Troubleshooting: a row for "Claude says it cannot read a PDF" that separates a missing tool from a missing parser from a search skill built earlier. Correct the image row's remedy in the same edit, since re-running the installed `setup.sh` copies no new files.
4. State the limits plainly everywhere: PDF only, no text recognition, no passwords, a few pages per call, that Claude's apps keep returned page images, and that extracted text can include content a reader does not see on the page.

**Test expectation:** none -- documentation only. `scripts/build.sh --check` still passes its personal-data scan over the new text and fixtures.

**Verification:** Every file that names `view_message_images` either names the new tool too or is a historical plan.

---

## Verification Contract

| Check | Command or method | Proves |
|---|---|---|
| Unit tests, no dependencies | `python3 -B -m unittest discover -s tests` | Paging, cleaning, frame validation, tool flow with stubs; R22 |
| Unit tests, Python 3.9 | the same under `/usr/bin/python3` | 3.9 compatibility |
| Unit tests with parser and sandbox | the same under the scratch deploy's venv Python | Worker, profile, end-to-end fixtures |
| Build check | `bash scripts/build.sh --check` | Syntax, tests, personal-data scan |
| Packaging | `bash skills/telegram-setup/kit/setup.sh deploy <scratch folder>`, twice | U1, and that a repair keeps the parser |
| Doctor | `bash <scratch folder>/setup.sh doctor` | U7 |
| Second Python build | the worker under the profile on a framework-build Python venv | The profile is not specific to one Mac |
| Live check | a fresh `launch.sh tg_main` from the scratch deploy, driven over stdio: list tools, read a real text PDF and a real scan in both outputs, walk one scan over several calls, read a dense scan back, cancel a running call | The feature against Telegram, legible page images, no flood wait in an ordinary walk, no worker left behind |
| Independent review | a reviewer that did not write the code, against this plan | Requirements trace and safety rules |

The live check uses the contributor's own files and reports only headers and counts, never document content.

## Definition of Done

- Every requirement in the Product Contract is met and traced to a passing test or a recorded live observation.
- The three unit-test runs and the build check pass.
- A scratch deploy from the branch reads a real PDF in text and in images, and its doctor shows the ✓ line.
- After the cancellation test and a test that kills the server during a call, no worker process remains.
- The two measured constants in KTD8 are fixed from measurements, and the docs state the final numbers.
- No abandoned experiment, probe script or unused fixture remains in the diff.
- The pull request text states what was verified live, what was not, the dependency and its pin, and the maintainer steps from KTD17.
