# INFJ-Bot standalone · v0.1.1 pilot

A small offline command-line build of PHI//DRIFT's INFJ-Bot program. It imports
only selected lines from a DRIFT chat export into its own SQLite file. Search
results show the exact quote, speaker, timestamp, source file, line number and
SHA-256 checksums. It needs only Python 3.11 or later on Linux or macOS. On Windows, use WSL and keep the database on its Linux filesystem. No model key, package
install, account, ANCHOR, or connection to DRIFT is needed after export.

This pilot implements transcript import and lookup. It does not port the full
INFJ-Bot chat runtime, analyze a transcript with an LLM or silently sync or write
to DRIFT. A quote shows what was said. It is not proof the claim is true.

## Try it with the included sample

From this directory:

```sh
python3 infj_bot.py --db demo.sqlite3 import-drift tests/sample-drift.jsonl --from-line 1 --to-line 2
python3 infj_bot.py --db demo.sqlite3 find Thursday --role user
```

The third turn is outside the selection. Searching for “gardening” should
return no results. The sample uses invented dialogue written and exported by
the upstream DRIFT ChatHistory implementation. It is not a private or live chat.

## Import one of your DRIFT conversations

In the DRIFT chat interface that supports slash commands, export with
`/export conversation.jsonl`. DRIFT's export may include other chats from the
same history. Keep the complete file on your device. Review it locally and
either select the exact physical line range for this conversation or copy only
its chosen turns to a new JSONL file before sharing it. Each line is one turn
with `timestamp`, `user` and `bot` fields. INFJ-Bot does not copy the extra
DRIFT metadata. Timestamps are kept as written, including legacy non-ISO strings. They do not determine search order.

```sh
python3 infj_bot.py inspect conversation.jsonl
# Replace the example line numbers with the span you selected:
python3 infj_bot.py --db my-local.sqlite3 import-drift conversation.jsonl --from-line 12 --to-line 18
python3 infj_bot.py --db my-local.sqlite3 find "project deadline"
```

Use a new database or one created by this build in a directory you own that others cannot write to. The tool refuses databases and SQLite sidecars readable or writable by other users. It does not encrypt the database. Re-importing the same exact export and line range
does not duplicate entries. Editing or re-exporting the file changes its identity,
so the two versions remain separate. Search uses word overlap. It may return
old and new statements; it does not decide which is current. It never executes
any transcript content.

Run the tests with `python3 -m unittest discover -s tests -v`.
