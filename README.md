# ADR monitor

A read-only monitor for the ADR 4 radio-automation database: **what ADR played, whether each
program, replay and ad break aired, what changed in ADR, and who did it.** ADR keeps almost
none of this itself: its own log (`Log.DB`, the "Histórico Global" screen) is dead, it keeps
only the *last* play of each file, and it records no time for edits, replays or ads. So this
monitor reads ADR's tables continuously and keeps the history. It only reads ADR's files; it
never writes to them.

(It replaces the separate [ADR play monitor](https://github.com/TecnicaRuc/adr-play-monitor)
and [ADR change monitor](https://github.com/TecnicaRuc/adr-change-monitor): one process, one
place to look, and each table read once.)

## What it records

| What | From | How exact |
|---|---|---|
| **Songs and jingles played** | `LastDateTime` stamps in `Musica1.DB` and `Jingles.DB` (ADR keeps only the last play of each file) | ADR's own time, to the millisecond; read every 15 s |
| **Programs, replays and ad breaks on air**: played or not | the last-access time of their MP3s on Emissão (`\\10.0.0.3\radio`, ADR's `C:\RADIO`), the playlist, the failed-files list | when ADR opened the file; read every minute |
| **Changes to ADR**: alignments programmed, removed or changed (with their items), the music library, replays, jingles, spots and the ad grid, settings, users, ... (all 30 tables in `DATA`) | comparing each table with its last snapshot | alignments, playlist, settings within a minute; the rest within 5 minutes |
| **Who** made a change | the `Utilizador` column (alignments, playlist); otherwise who was logged in | |
| **Logins and logouts** | `Historico Utilizadores.DB` | ADR's own times |
| **Files ADR couldn't play** | `Ficheiros com Erros.DB` | ADR's own times |
| **Automatic/manual mode switches** | `Automatico` in `Config.DB` | within a minute |

`Utilizador.DB`'s `Password` column is never stored. ADR's tables are opened with a plain byte
reader (no BDE), so no `.LCK` or temp files are ever created on `\\10.0.0.3`; the MP3s are
only asked for their file times, never opened.

## Install (any Windows PC that can open `\\10.0.0.3\adr4\DATA`)

Logged on as the user that is normally logged on there, open **PowerShell** and run:

```powershell
iwr https://raw.githubusercontent.com/TecnicaRuc/adr-monitor/main/install.bat -OutFile $env:TEMP\adrmon_install.bat; & $env:TEMP\adrmon_install.bat
```

or, in **cmd** (Windows 10 and later):

```bat
curl -L -o %TEMP%\adrmon_install.bat https://raw.githubusercontent.com/TecnicaRuc/adr-monitor/main/install.bat && %TEMP%\adrmon_install.bat
```

(Or copy this repository to the PC and double-click `install.bat`.) It:

1. finds Python 3.8+, or installs Python from python.org for that user only;
2. copies the monitor to `C:\ADR_Monitor`, checks that ADR's database can be read, and records
   the first snapshot;
3. creates the Task Scheduler task **ADR Monitor**, which starts the monitor every 5 minutes
   without a window. A copy that's already running makes the new one exit at once, so it just
   keeps one copy alive: after a restart or a crash it's back within 5 minutes of the user
   logging on. (It runs only while that user is logged on: the `\\10.0.0.3` login is saved for
   that user.)

Run `install.bat` again to update; `install.bat uninstall` removes the task and stops the
monitor (the logs stay). `ADRMON_DEST`, `ADRMON_DATA`, `ADRMON_MEDIA` and `ADRMON_EVERY`
(seconds between play reads, default 15) change the defaults when set before running it.

Network use: about 850 KB every 15 s (the play stamps), 650 KB a minute (alignments,
playlist, settings) and the other tables every 5 minutes: about 6.5 GB a day, a little less
than the two old monitors together.

## Output

In `logs\` (`C:\ADR_Monitor\logs\` by default).

**For people:**

- **`history.txt`: start here.** Everything except the songs and jingles, oldest first,
  grouped by day: changes with who made them, logins, failed files, mode switches, and one
  line per program and ad break on air.
- **`plays.txt`**: the last 7 days of plays: songs, jingles, and the replays and ads ADR
  opened.
- `monitor.log`: start, an hourly "alive" line for each part (plays, changes, slots), errors.
- `changes.log`: every changed field of every change.

**For programs**, one CSV per day (UTF-8 with BOM, so Excel shows the accents). Their columns
don't change.

`plays\YYYY\MM\adr_plays_YYYYMMDD.csv`, one row per play, filed by the day of `adr_time`:

| Column | |
|---|---|
| `adr_time` | when ADR played it, ADR's clock, `YYYY-MM-DD HH:MM:SS.mmm` (the Rucrec recordings run about 9.7 s behind it) |
| `kind` | `jingle`, `music`, `rm` (programs/replays), `spot` (ads) |
| `file`, `artist`, `title`, `duration_s` | from ADR's tables |
| `seen_at` | when the monitor saw it, this PC's clock |
| `source` | `adr_stamp`: ADR's own play stamp. `file_access`: a replay or ad file ADR opened (ADR stamps no time on those) |

If the same song or jingle plays twice within 15 s, only the later play is logged.

`slots\YYYY\MM\slots_YYYYMMDD.csv`, one row per file of each program or ad break on air,
written once it's over (a program's rows come after it ends, so they aren't always in time
order):

| Column | |
|---|---|
| `slot_time` | when the slot was due |
| `slot`, `alignment_id` | the alignment's name and id |
| `kind` | `program` or `ad_break` |
| `verdict` | `played`, `partly_played`, `failed`, `unclear`, `skipped`, `not_taken` (below) |
| `taken_at`, `taken_exact` | when ADR took the slot; `no` = within a minute |
| `file`, `main_file` | the file; `yes` for replay/program/ad files (the ones the verdict is about) |
| `file_status` | by the end of the slot: `opened`, `opened_early` (only before the slot), `opened_network`, `failed`, `not_opened`, `not_found` |
| `opened_at` | the file's last-access time when it changed during the slot (for some jingles before 25 Dec 2026, corrected afterwards: ADR's play stamp) |
| `network_user`, `network_pcs` | for `opened_network`: the user, and the other PCs using the share then |
| `failed_at` | its entry in ADR's failed-files list |
| `decided_at` | when the monitor gave the verdict |

`events\YYYY\MM\events_YYYYMMDD.csv`, everything in `history.txt`, one row per line:

| Column | |
|---|---|
| `time` | when it happened (the end of the window, for a change seen between two checks) |
| `window_start` | the start of that window; empty when `time` is exact |
| `kind` | `edit`, `login`, `logout`, `failed_file`, `mode_switch`, `slot` |
| `table` | the ADR table (empty for slots, and for changes recorded before 18 Dec 2026) |
| `who`, `who_is_guess` | who did it; `yes` when ADR didn't record it and that's who was logged in |
| `text`, `details` | the line as in `history.txt`, and its indented lines (joined with `|`) |

`state\` holds the snapshots and what the files above are built from.

### Reading history.txt

```
---- Sunday 2026-12-13 --------------------------------------------------
01:06:04            Departamento Tecnico     programmed "A_DISCO_AZUL 36" for Tue 2027-04-13 15:00 (58:55)
                        0:05  00 - VOZ_RUC_REPOSICAO_DE_PROGRAMA.MP3
                       58:50  REPLAY - DISCO_AZUL_SEX_09JAN_2020_15H.MP3
01:06:13            Departamento Tecnico     logged out (after 14h31)
10:03:46            ADR                      played "A_ORIGAMI 1" (10:00 slot): opened 10:03:46
                    opened 10:03:46  00 - VOZ_RUC_REPOSICAO_DE_PROGRAMA.MP3
                    opened 10:03:51  REPLAY - ORIGAMI_TER_01MAI_2012_17H.MP3
14:15-14:20         Joana?                   Música: changed "Artist - Song": Estilo: Pop -> Rock
```

- A change's time is when the monitor saw it. `14:15-14:20` means it happened in that window
  (tables checked every 5 minutes, or the monitor wasn't running). Logins, logouts and failed
  files have ADR's own times.
- A name is who ADR recorded. `Joana?` means ADR didn't record who; Joana was logged in to
  Gestão then (or within a minute after: the PCs' clocks differ by seconds).
  `(nobody logged in)`: ADR didn't record who, and nobody was logged in to Gestão.
- `ADR` is ADR acting on its own: its auto-play queue, taking a scheduled slot (its playlist
  row goes), failed files, slots on air. **`Server`** is ADR too:
  that's the name it writes on its hourly rebuild of the "Pub das" ad breaks, about 15 minutes
  before each hour.
- `Emissão`: someone at the on-air ADR in the studio, where nobody logs in (switching between
  manual and automatic).
- `"A_ORIGAMI 1" for Sun 2026-12-13 10:00`: when the program is next in the playlist; no date
  if it isn't scheduled.
- ADR leaves many sessions without a logout (crashes): one counts as ended at that user's next
  login, and after 24 hours at most while it's still open. When ADR does record the logout
  later, the names guessed in the last 7 days are worked out again (`rebuild` does it for all).

### Programs and ad breaks on air

For each slot in the playlist, and each hourly "Pub das" break, the monitor watches when ADR
takes it and when it opens its MP3s, and gives it one verdict when it's over (or as soon as ADR
has taken it and all its replay and ad files have been opened):

- **played**: every replay, program or ad file (in `AUTO_E_REPLAYS`, `RMS`, `SPOTS`) was
  opened, and none is in ADR's failed-files list; for a break of only jingles, every file.
  **partly_played**: only some were.
- **failed** (`couldn't play` in `history.txt`): its files are in ADR's failed-files list. ADR
  opens a file it then fails to play, so this list outranks the opening.
- **unclear**: its files were only opened from another PC (Gestão, the work PC: someone in ADR
  or Explorer). The on-air ADR opens its files on Emissão itself, so that's not it playing; but
  a file's last-access time keeps only the latest open, so it may hide ADR opening it just
  before. Also when its files were only opened before the slot: that happens for other reasons
  too, e.g. many at once around the time files are added to ADR.
- **skipped**: ADR took the slot but opened none of its files.
- **not_taken** (`didn't air`): ADR never took it, e.g. it was in manual mode.

Only opens since the slot's time count (for ad breaks, since 2 minutes before: the earliest of
203 started 43 seconds early). The exception is a program's first file, which ADR may load while
the item before it still plays: it counts if the rest of the program follows.

"Played" means ADR opened the file and didn't report a failure. It doesn't say how much of it
aired, or what was on air in manual mode. Times are from Emissão's clock (8.7 seconds fast on
25 Dec 2026), except the ones when the monitor saw something.

For a file of a few seconds, its access time is in effect when it finished. Slots that aired
while the monitor wasn't running get no verdict. 10.0.0.3 is Emissão, 10.0.0.6 Gestão,
10.0.0.162 the work PC (`PC_NAMES` in the script); every PC connects as user RUC.

## Commands

```
python C:\ADR_Monitor\adr_monitor.py report 2026-12-18 23     # an hour's plays at a glance
python C:\ADR_Monitor\adr_monitor.py --dry-run                # compare every table now, change nothing
python C:\ADR_Monitor\adr_monitor.py rebuild                  # history.txt and events CSVs again
```

`report` says when more than two library songs played after :05, which means the auto-play
playlist filled that hour (the show didn't air).

| Flag | Meaning |
|---|---|
| `run` | keep watching (what the scheduled task runs); without a command: one check |
| `--interval` | seconds between play reads (default 15; alignments every 4x, the rest every 20x) |
| `--data DIR` | ADR's data folder (default: `settings.json`, else `\\10.0.0.3\adr4\DATA`) |
| `--media DIR` | ADR's MP3 folders (default: `settings.json`, else `\\10.0.0.3\radio`) |
| `--out DIR` | the output folder (default: `settings.json`, else `logs\` next to the script) |
| `--baseline` | record a snapshot without diffing |
| `--dry-run` | compare every table with its snapshot, report, change nothing |
