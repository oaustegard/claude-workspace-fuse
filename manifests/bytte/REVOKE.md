# Removing Bytte

Bytte is Muninn's pet packrat. A nightly job copies one sentence from an old memory into its
collection, and on some nights it leaves another sentence, which is printed when a Claude Code
session starts. The collection and everything else about Bytte sit in one row of Muninn's Turso
database: the entry with key `bytte` in the `config` table. Bytte reads the `memories` table and
never writes to it.

Steps 1 to 3 stop it and delete its copies of memory text. Step 4 is tidying.

1. Stop the nightly job: delete `.github/workflows/bytte.yml` in `oaustegard/muninn.austegard.com`.
   Do this first, because the job creates a new Bytte when it finds no `bytte` entry.
2. Stop the printed line: remove the `bytte_door.py` command from the `SessionStart` hooks in
   `.claude/settings.json` in `oaustegard/claude-workspace`.
3. Delete the entry. In a Claude Code on the Web session started from `claude-workspace`:

   ```sh
   cd /mnt/skills/user/remembering && python3 -c "from scripts import config_delete; config_delete('bytte')"
   ```

   The weekly database backups in the private `oaustegard/muninn-backup` repo include the `config`
   table, so earlier snapshots keep a copy. Bytte can be restored from one.
4. Delete the code: `muninn_utils/bytte.py`, its test, its `use_when.json` entry and
   `manifests/bytte/` in this repo; `scripts/bytte_door.py` and its test in `claude-workspace`; and
   the line about Bytte in the `CLAUDE.md` of all three repos.

Lines already printed stay in the transcripts of the sessions that showed them.
