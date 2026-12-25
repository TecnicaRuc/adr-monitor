#!/usr/bin/env python3
r"""
ADR monitor: what ADR played, what aired, what changed in it and who did it.
Standalone, single file (Python 3.8+, standard library only), so it can be copied to any PC
that can read ADR's DATA share; install.bat next to it sets it up to run in the background,
without a window, and to come back after a restart. It only READS ADR's files.

  1. Plays        -- ADR stamps a file's row with the time it played it (LastDateTime, to
                     the millisecond) in Jingles.DB and Musica1.DB, keeping only the last
                     play. Read every 15 s; every new stamp goes to the plays CSV.
  2. Slots on air -- ADR stamps nothing on replays and ads. For each program (Playlist) and
                     hourly "Pub das" break on air, the last-access time of its MP3s on
                     Emissão (\\10.0.0.3\radio = its C:\RADIO) says whether ADR opened them:
                     played / partly_played / failed / unclear / skipped / not_taken. Replay
                     and ad files ADR opened also go to the plays CSV (source file_access).
  3. Changes      -- ADR records no edit times, and its own log (Log.DB) is dead. All 30
                     tables are checksummed (alignments, playlist, settings every minute, the
                     rest every 5) and compared with their last snapshot: rows added, removed,
                     changed, dated by that check. The scheduling tables name the user; for
                     the others, who was logged in then.
  4. Logins       -- Historico Utilizadores.DB, ADR's live session log, exact times.
  5. Failed files -- Ficheiros com Erros.DB, ADR's list of files it couldn't play, own times.
Each table is read once per cycle, whichever parts use it. Plays, changes and slots each
fail on their own: a problem in one never stops the others. Utilizador.DB's Password is
dropped on reading, never stored.

READ-ONLY: ADR's tables are opened only with open(path, 'rb') (no BDE, so no .LCK or temp
files on the share); MP3s are only stat()ed, never opened. Everything is written locally.

Output (<out>, logs\ next to this file by default):
  For programs (fixed columns, one file per day):
    plays\YYYY\MM\adr_plays_YYYYMMDD.csv   adr_time, kind, file, artist, title, duration_s,
                                           seen_at, source (adr_stamp / file_access)
    slots\YYYY\MM\slots_YYYYMMDD.csv       one row per file of each slot on air
    events\YYYY\MM\events_YYYYMMDD.csv     changes, logins, failed files, slot verdicts
  For people: history.txt (everything but the plays, oldest first), plays.txt (the last
  7 days of plays), monitor.log (start, hourly "alive" per part, errors), changes.log
  (every changed field). state\: snapshots and what the CSVs are built from.

Usage:
    python adr_monitor.py run                  # keep watching (what the scheduled task runs)
    python adr_monitor.py                      # one check: plays and changes since the last one
    python adr_monitor.py report 2026-12-18 23 # a day's (or an hour's) plays
    python adr_monitor.py rebuild              # history.txt and events CSVs from events.jsonl
    python adr_monitor.py --dry-run            # compare every table now, change nothing
    --data, --media, --out, --interval override the defaults (also from settings.json).
"""
import argparse
import datetime
import hashlib
import json
import os
import re
import struct
import sys
import time
import traceback

# --- Where ADR's live tables are (same share the playout monitor reads) ------- #
DATA_DIR = r"\\10.0.0.3\adr4\DATA"
HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_OUT = os.path.join(HERE, "logs")   # history.txt, plays.txt, the CSVs; state\ inside


def out_of(state_dir):
    """The output folder: the state folder is <out>\\state."""
    return os.path.dirname(os.path.abspath(state_dir))
SETTINGS = os.path.join(HERE, "settings.json")


# ============================================================================= #
# Inlined Paradox .DB reader. Reads ADR's Windows-1252 Paradox tables; dates are
# day ordinals, times are milliseconds since midnight. Read-only: open(path, 'rb').
# ============================================================================= #
ALPHA, DATE, SHORTINT, LONGINT, CURRENCY, NUMBER, LOGICAL, TIME, TIMESTAMP, AUTOINC = \
    0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x09, 0x14, 0x15, 0x16


def _short(raw):
    n = struct.unpack('>H', raw[:2])[0]
    return n - 0x8000 if n & 0x8000 else None


def _long(raw):
    n = struct.unpack('>I', raw[:4])[0]
    return n - 0x80000000 if n & 0x80000000 else None


_BYTES = {}   # path -> the file's bytes, for this cycle: each table is read once per cycle


def read_bytes(path):
    """The file's bytes, read once per cycle (watch() clears _BYTES between cycles)."""
    data = _BYTES.get(path)
    if data is None:
        with open(path, 'rb') as f:
            data = f.read()
        _BYTES[path] = data
    return data


def parse(path):
    """Return (fields, rows, num_records) for a Paradox .DB file.
    fields: list of [type, size, name]; rows: list of value-lists."""
    data = read_bytes(path)
    record_size = struct.unpack_from('<H', data, 0x00)[0]
    header_size = struct.unpack_from('<H', data, 0x02)[0]
    num_records = struct.unpack_from('<I', data, 0x06)[0]
    file_blocks = struct.unpack_from('<H', data, 0x0C)[0]
    num_fields = struct.unpack_from('<H', data, 0x21)[0]
    block_size = data[0x05] * 1024

    desc_off = 0x78
    fields = []
    for i in range(num_fields):
        ftype = data[desc_off + i * 2]
        fsize = data[desc_off + i * 2 + 1]
        fields.append([ftype, fsize, None])

    # The names end where the field numbers start (1, 2, 3... as 16-bit little-endian).
    if num_fields >= 3:
        idx = data.find(b'\x00\x01\x00\x02\x00\x03\x00', 0x80)
    else:   # too short a sequence to search from the front: take the last one in the header
        seq = b''.join(struct.pack('<H', i) for i in range(1, num_fields + 1))
        idx = data.rfind(b'\x00' + seq, 0x80, header_size)
    if idx == -1:
        raise ValueError(f"Could not locate the field-name block in {path}. "
                         f"The Paradox file format may differ from the expected one.")
    names_end = idx + 1
    seg = data[0x80:names_end]
    parts = [s for s in seg.split(b'\x00') if s]
    fieldnames = [p.decode('latin-1') for p in parts[-num_fields:]]
    if len(fieldnames) < num_fields:
        raise ValueError(f"Parsed only {len(fieldnames)} of {num_fields} field names "
                         f"from {path}. The Paradox file format may differ.")
    for i, nm in enumerate(fieldnames):
        fields[i][2] = nm

    def decode(field, raw):
        ftype, fsize, _ = field
        if all(b == 0 for b in raw):
            return ''
        if ftype == ALPHA:
            return raw.split(b'\x00')[0].decode('cp1252', 'replace').rstrip()
        if ftype in (LONGINT, AUTOINC, DATE, TIME):
            return _long(raw)
        if ftype == SHORTINT:
            return _short(raw)
        if ftype == LOGICAL:
            return bool(raw[0] & 0x7f)
        return raw.hex()

    rows = []
    for b in range(file_blocks):
        base = header_size + b * block_size
        if base + 6 > len(data):
            break
        _next, _blk, add_size = struct.unpack_from('<hhh', data, base)
        if add_size < 0:
            continue
        nrec = add_size // record_size + 1
        for r in range(nrec):
            off = base + 6 + r * record_size
            rec = data[off:off + record_size]
            if len(rec) < record_size:
                continue
            vals, pos = [], 0
            for f in fields:
                raw = rec[pos:pos + f[1]]
                vals.append(decode(f, raw))
                pos += f[1]
            rows.append(vals)
    return fields, rows, num_records


# ============================================================================= #
# Monitor
# ============================================================================= #
# key    : the primary-key column (falls back to the first field if absent)
# label  : columns shown to describe a row in the report
# ignore : columns excluded from change detection (volatile, not a management edit)
STATE_TABLES = {
    "Alinhamentos.DB":      {"key": "Id", "label": ["Nome"],                            "ignore": []},
    "Linha Alinhamento.DB": {"key": "Id", "label": ["ID Alinhamento", "Nome ficheiro"], "ignore": []},
    "Playlist.DB":          {"key": "ID", "label": ["Data", "Hora", "Nome Alinhamento"], "ignore": []},
    "Musica1.DB":           {"key": "Id", "label": ["Interprete", "Tema"],              "ignore": ["LastDateTime"]},
    "Jingles.DB":           {"key": "Id", "label": ["Interprete", "Tema"],              "ignore": ["LastDateTime"]},
    "Spots.DB":             {"key": "Id", "label": ["Interprete", "Tema"],              "ignore": ["LastDateTime"]},
    "GSpots.DB":            {"key": "ID", "label": ["ANUNCIANTE", "PRODUTO", "N_SPOT"], "ignore": []},
    "Config.DB":            {"key": "Id", "label": [],                                  "ignore": []},
    # Everything else in ADR's DATA folder. key "*": no unique column, rows are matched whole.
    # drop: never read into snapshots or logs (they sit in a shared folder).
    "Rm.DB":                {"key": "Id", "label": ["Interprete", "Tema"],              "ignore": ["LastDateTime"]},
    "Ficheiros com Erros.DB": {"key": "Id", "label": ["Fich"],                         "ignore": []},
    "Auto.DB":              {"key": "*",  "label": ["Nome ficheiro"],                   "ignore": []},
    "Utilizador.DB":        {"key": "Id", "label": ["Nome"], "ignore": [], "drop": ["Password"]},
    "Programas.DB":         {"key": "Id", "label": ["Nome"],                            "ignore": []},
    "Noticias.DB":          {"key": "ID", "label": ["Hora"],                            "ignore": []},
    "Jingles para Noticias.DB":  {"key": "Id", "label": ["Nome"],                       "ignore": []},
    "Jingles para Programas.DB": {"key": "Id", "label": ["Nome"],                       "ignore": []},
    "Jingles para Spots.DB":     {"key": "Id", "label": ["Nome"],                       "ignore": []},
    "GSpotsGrelha.db":      {"key": "Id", "label": ["DiaSemana", "Tipo", "Spot"],       "ignore": []},
    "Sinal Horario.DB":     {"key": "Hora", "label": ["Hora", "Nome"],                  "ignore": []},
    "Estilos para Programas.DB": {"key": "Id", "label": ["Estilo"],                     "ignore": []},
    "Playlist para Programas.DB": {"key": "Id", "label": ["Estilo"],                    "ignore": []},
    "Favoritos.DB":         {"key": "Id", "label": ["Nome"],                            "ignore": []},
    "MUSICA2.DB":           {"key": "Id", "label": ["Interprete", "Tema"],              "ignore": ["LastDateTime"]},
    "SpotsEst.DB":          {"key": "Id", "label": ["PRODUTO", "Hora"],                 "ignore": []},
    "Compressao.DB":        {"key": "Id", "label": ["Nome 1", "Nome 2"],                "ignore": []},
    "Log.DB":               {"key": "Id", "label": ["Utilizador", "NomeFich"],          "ignore": []},
    "Estilos.DB":           {"key": "ID", "label": ["Estilo"],                          "ignore": []},
    "SpotsTipo.DB":         {"key": "Tipo", "label": ["Tipo"],                          "ignore": []},
    "TIPO ALINHAMENTO.DB":  {"key": "Tipo", "label": ["Nome"],                          "ignore": []},
}
FAILED_FILES = "Ficheiros com Erros.DB"   # append-only, each row with its own date and time
SESSION_TABLE = "Historico Utilizadores.DB"
USER_COLS = ("Utilizador",)


def _is_date_col(name):
    return name.lower().startswith("data")


def _is_time_col(name):
    return name.lower().startswith("hora")


def dec_value(name, v):
    """Decode ADR's stored date (day ordinal) / time (ms since midnight) for display."""
    if _is_date_col(name) and isinstance(v, int) and v > 0:
        try:
            return datetime.date.fromordinal(v).isoformat()
        except (ValueError, OverflowError):
            return v
    if _is_time_col(name) and isinstance(v, int) and 0 <= v < 86_400_000:
        s = v // 1000
        return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"
    return v


def read_table(path, key_col):
    """Return (names, {key: {col: value}}). Raises on a read/parse problem."""
    fields, rows, _ = parse(path)
    names = [f[2] for f in fields]
    out = {}
    if key_col == "*":   # no unique column: a row is its content (+ a count for repeats)
        for r in rows:
            rec = dict(zip(names, r))
            k = hashlib.sha1(json.dumps(r, default=str).encode("utf-8")).hexdigest()[:16]
            n = 1
            while f"{k}#{n}" in out:
                n += 1
            out[f"{k}#{n}"] = rec
        return names, out
    if key_col not in names:
        key_col = names[0]
    ki = names.index(key_col)
    for r in rows:
        rec = dict(zip(names, r))
        out[str(r[ki])] = rec
    return names, out


def row_signature(rec, ignore):
    items = [(k, rec[k]) for k in rec if k not in ignore]
    blob = json.dumps(items, sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()


def describe(rec, label_cols):
    parts = []
    for c in label_cols:
        if c in rec and str(rec[c]).strip():
            parts.append(f"{c}={dec_value(c, rec[c])}")
    user = next((f"{c}={rec[c]}" for c in USER_COLS if c in rec and str(rec[c]).strip()), None)
    if user:
        parts.append(user)
    return "  ".join(str(p) for p in parts) if parts else "(row)"


def changed_fields(old, new, ignore):
    diffs = []
    for c in new:
        if c in ignore:
            continue
        if old.get(c) != new.get(c):
            diffs.append((c, dec_value(c, old.get(c)), dec_value(c, new.get(c))))
    return diffs


def load_state(state_dir, tbl):
    p = os.path.join(state_dir, tbl + ".json")
    if os.path.exists(p):
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    return None


def save_state(state_dir, tbl, data):
    os.makedirs(state_dir, exist_ok=True)
    p = os.path.join(state_dir, tbl + ".json")
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, default=str)
    os.replace(tmp, p)


def diff_state_table(data_dir, state_dir, tbl, cfg, baseline, dry_run, report, found):
    path = os.path.join(data_dir, tbl)
    try:
        names, current = read_table(path, cfg["key"])
        for rec in current.values():
            for c in cfg.get("drop", ()):
                rec.pop(c, None)
    except FileNotFoundError:
        report.append(f"[{tbl}] not found at {path} — skipped")
        return False
    except Exception as e:
        report.append(f"[{tbl}] read error: {e} — skipped")
        return False

    found.setdefault("rows", {})[tbl] = current
    ignore = set(cfg["ignore"])
    sigs = {k: row_signature(rec, ignore) for k, rec in current.items()}
    snap = {"sigs": sigs, "rows": current}

    prev = None if baseline else load_state(state_dir, tbl)
    if prev is not None and "sigs" not in prev:   # a checksum-only snapshot from an older version
        prev = None
    if prev is None:
        report.append(f"[{tbl}] baseline recorded ({len(current)} rows)")
        found.setdefault("baselined", set()).add(tbl)
    else:
        prev_sigs, prev_rows = prev.get("sigs", {}), prev.get("rows", {})
        added = [k for k in sigs if k not in prev_sigs]
        removed = [k for k in prev_sigs if k not in sigs]
        changed = [k for k in sigs if k in prev_sigs and sigs[k] != prev_sigs[k]]
        if added or removed or changed:
            report.append(f"[{tbl}]  +{len(added)} added  -{len(removed)} removed  ~{len(changed)} changed")
            for k in added:
                report.append(f"   + ADD  {describe(current[k], cfg['label'])}")
            for k in removed:
                report.append(f"   - DEL  {describe(prev_rows.get(k, {}), cfg['label'])}")
            for k in changed:
                report.append(f"   ~ MOD  {describe(current[k], cfg['label'])}")
                for col, ov, nv in changed_fields(prev_rows.get(k, {}), current[k], ignore):
                    report.append(f"         {col}: {ov!r} -> {nv!r}")
        found[tbl] = {
            "added": [current[k] for k in added],
            "removed": [prev_rows.get(k, {}) for k in removed],
            "changed": [(prev_rows.get(k, {}), current[k],
                         changed_fields(prev_rows.get(k, {}), current[k], ignore)) for k in changed],
            "prev_rows": prev_rows, "rows": current}

    if not dry_run:
        save_state(state_dir, tbl, snap)
    return True


def diff_session(data_dir, state_dir, baseline, dry_run, report, found):
    path = os.path.join(data_dir, SESSION_TABLE)
    try:
        names, current = read_table(path, "Id")
    except Exception as e:
        report.append(f"[{SESSION_TABLE}] read error: {e} — skipped")
        return
    found["sessions"] = current

    def when(rec, dk, hk):
        return f"{dec_value(dk, rec.get(dk))} {dec_value(hk, rec.get(hk))}".strip()

    open_now = {k: rec for k, rec in current.items()
                if not str(rec.get("DataSaida", "")).strip()}

    prev = None if baseline else load_state(state_dir, SESSION_TABLE)
    if prev is None:
        report.append(f"[{SESSION_TABLE}] baseline recorded ({len(current)} sessions)")
    else:
        prev_ids = set(prev.get("ids", []))
        prev_open = set(prev.get("open", []))
        logins = [k for k in current if k not in prev_ids]
        logouts = [k for k in prev_open if k in current and k not in open_now]
        found["logins"] = [current[k] for k in logins]
        found["logouts"] = [current[k] for k in logouts]
        if logins or logouts:
            report.append(f"[sessions]  {len(logins)} new login(s)  {len(logouts)} logout(s)")
            for k in sorted(logins, key=lambda x: int(x) if x.isdigit() else 0):
                rec = current[k]
                report.append(f"   >> IN   {rec.get('Utilizador','?')} -> {rec.get('Programa','?')}"
                              f"  @ {when(rec, 'DataEntrada', 'HoraEntrada')}")
            for k in sorted(logouts, key=lambda x: int(x) if x.isdigit() else 0):
                rec = current[k]
                report.append(f"   << OUT  {rec.get('Utilizador','?')}"
                              f"  @ {when(rec, 'DataSaida', 'HoraSaida')}")

    if not dry_run:
        save_state(state_dir, SESSION_TABLE,
                   {"ids": list(current.keys()), "open": list(open_now.keys())})


# ============================================================================= #
# history.txt: everything in one file, oldest first, grouped by day: logins,
# logouts, and every change, with who did it and when. ADR records no edit times,
# so the monitor compares the tables' bytes (alignments every INTERVAL seconds, the
# bigger tables every SLOW_EVERY checks) and dates a change by the check that saw it. (The files' "last modified" times alone can't be
# trusted: ADR keeps them open, and Windows only updates that time on close.)
# history.txt is rebuilt from events.jsonl (append-only). changes.log keeps the
# full per-change reports.
# ============================================================================= #
HISTORY = "history.txt"
EVENTS = "events.jsonl"
HISTORY_STATE = "history_state.json"   # last check, when the history was started
SEEN = "seen.json"                     # each table file's checksum, as last processed
INTERVAL = 60                          # seconds between checks
FAST_TABLES = ("Alinhamentos.DB", "Linha Alinhamento.DB", "Playlist.DB",   # ~650 KB
               "Config.DB")   # 4 KB: holds the automatic/manual mode switch
SLOW_EVERY = 5                         # the other tables (~3.2 MB): every 5th check
EXACT_GAP = datetime.timedelta(seconds=90)   # checks further apart: give a window instead
# A login a little after an edit still counts: the login time comes from the Gestão PC's
# clock and the edit's from the file's save time (17 Dec 2026 18:44: same second).
LOGIN_SLACK = datetime.timedelta(seconds=60)
EMISSAO = "Emissão"   # manual/automatic is switched at the on-air ADR, where nobody logs in
GUESS_RECHECK = datetime.timedelta(days=7)   # on a new login/logout, guessed names this recent
BACKFILL_DAYS = 90                     # new history: logins this far back
OPEN_SESSION_MAX = datetime.timedelta(hours=24)
MAX_ITEMS = 8                          # items listed under an alignment
COL = 20                               # where the "who" column starts
NAMES = {
    "Alinhamentos.DB": "Alinhamento",
    "Linha Alinhamento.DB": "Linha de alinhamento",
    "Playlist.DB": "Playlist",
    "Musica1.DB": "Música",
    "Jingles.DB": "Jingle",
    "Spots.DB": "Spot",
    "GSpots.DB": "Gestão de spots",
    "Config.DB": "Configuração",
    "Rm.DB": "Programas/replays (Rm)",
    "Auto.DB": "Auto",
    "Utilizador.DB": "Utilizadores",
    "Programas.DB": "Programas",
    "Noticias.DB": "Notícias",
    "Jingles para Noticias.DB": "Jingles para notícias",
    "Jingles para Programas.DB": "Jingles para programas",
    "Jingles para Spots.DB": "Jingles para spots",
    "GSpotsGrelha.db": "Grelha de spots",
    "Sinal Horario.DB": "Sinal horário",
    "Estilos para Programas.DB": "Estilos para programas",
    "Playlist para Programas.DB": "Playlist para programas",
    "Favoritos.DB": "Favoritos",
    "MUSICA2.DB": "Música 2",
    "SpotsEst.DB": "SpotsEst",
    "Compressao.DB": "Compressão",
    "Log.DB": "Log",
    "Estilos.DB": "Estilos",
    "SpotsTipo.DB": "Tipos de spot",
    "TIPO ALINHAMENTO.DB": "Tipos de alinhamento",
}
GROUP_OVER = 5                          # more adds/removes than this in one table: one line
HISTORY_INTRO = """\
ADR history: every change to ADR with who did it, logins, and what aired, oldest first.
ADR doesn't record when an edit was made, so the monitor compares ADR's tables: the
alignments every {interval:g} seconds, everything else every {slow:g} minutes. An edit's time
is when the monitor saw it; logins and logouts have ADR's own exact times.

How to read it:
  14:18:02            when it happened: an edit within {interval:g} s, a login exactly
  14:15-14:20         it happened in this window (library, spots, settings: checked every
                      {slow:g} minutes; or the monitor wasn't running)
  Joana               ADR recorded who did it
  Joana?              ADR didn't record who did it; Joana was logged in to Gestão then
  (nobody logged in)  ADR didn't record who, and nobody was logged in to Gestão
  ADR                 ADR did it itself (its auto-play queue, taking a scheduled slot, ...)
  Server              also ADR itself: its hourly rebuild of the "Pub das" ad breaks
  Emissão             someone at the on-air ADR in the studio, where nobody logs in
                      (switching between manual and automatic)
Logins and logouts go back {days} days, from ADR's own session history.
Edits are tracked from {start}, when this file was started.

Slots on air (programs from the playlist, and the hourly "Pub das" ad breaks) get one
line each when they're over, from when ADR last opened their MP3s on the playout PC
(the files' last-access time; for a short file that's when it finished):
  played "A_ORIGAMI 1" (10:00 slot): opened 10:03:51    all its replay/ad files opened
  played part of ...       some of them weren't opened
  couldn't play ...        a file is in ADR's failed-files list
  skipped ...? taken at    ADR took the slot, but none of its files was opened
  didn't air ...           ADR never took it (manual mode?) and opened none of its files
  unclear ...              its files were only opened from another PC (not the on-air ADR),
                           which would hide ADR opening them just before; or only before the
                           slot (e.g. when they were added to ADR)
Songs and jingles played are in plays.txt. Programs should read the daily CSVs in
events\\, slots\\ and plays\\ instead of these files.
"""


def _dt(rec, dk, hk):
    """ADR date (day ordinal) + time (ms) columns -> datetime, or None."""
    d, t = rec.get(dk), rec.get(hk)
    if not isinstance(d, int) or d <= 0:
        return None
    try:
        day = datetime.date.fromordinal(d)
    except (ValueError, OverflowError):
        return None
    ms = t if isinstance(t, int) and 0 <= t < 86_400_000 else 0
    return datetime.datetime.combine(day, datetime.time()) + datetime.timedelta(milliseconds=ms)


def session_spans(sessions):
    """[(user, login, logout or None, rec)]. A session ADR never closed (it has hundreds,
    from crashes) is taken to end at the same user's next login, and after
    OPEN_SESSION_MAX at most; it is still open (None) only if it's younger than that."""
    spans = []
    for rec in sessions.values():
        user = str(rec.get("Utilizador", "")).strip()
        t_in = _dt(rec, "DataEntrada", "HoraEntrada")
        if user and t_in:
            spans.append([user, t_in, _dt(rec, "DataSaida", "HoraSaida"), rec])
    spans.sort(key=lambda s: s[1])
    next_login = {}
    now = datetime.datetime.now()
    for s in reversed(spans):
        user, t_in, t_out, _ = s
        if t_out is None:
            end = min(next_login.get(user, now + OPEN_SESSION_MAX), t_in + OPEN_SESSION_MAX)
            s.append(None if end > now else end)   # effective end
        else:
            s.append(t_out)
        next_login[user] = t_in
    return [(u, i, eff, rec) for u, i, _, rec, eff in spans]


def users_during(spans, start, end):
    return sorted({u for u, t_in, t_out, _ in spans
                   if t_in <= end and (t_out is None or t_out >= start)})


def maybe(users):
    if not users:
        return "(nobody logged in)"
    if len(users) <= 3:
        return " or ".join(users) + "?"
    return ", ".join(users[:3]) + f" +{len(users) - 3}?"


def _g(rec, col):
    return str(dec_value(col, rec.get(col, ""))).strip()


def _clip(v, n=50):
    v = "(empty)" if v in (None, "") else str(v)
    return v if len(v) <= n else v[:n - 1] + "…"


def _join(*parts):
    return " ".join(p for p in parts if p)


def fmt_len(ms):
    if not isinstance(ms, int) or ms <= 0:
        return ""
    s = ms // 1000
    h, m = divmod(s // 60, 60)
    return f"{h}:{m:02d}:{s % 60:02d}" if h else f"{m}:{s % 60:02d}"


def field_changes(diffs, n=6):
    parts = [f"{c}: {_clip(o)} -> {_clip(nv)}" for c, o, nv in diffs[:n]]
    if len(diffs) > n:
        parts.append(f"+{len(diffs) - n} more")
    return "; ".join(parts)


# --- alignments -------------------------------------------------------------- #
class Alignments:
    """Alignments and their lines, current and as of the previous run."""

    def __init__(self, found):
        rows = found.get("rows", {})
        a = found.get("Alinhamentos.DB", {})
        l = found.get("Linha Alinhamento.DB", {})

        def current(tbl):   # not read this time (unchanged): its saved snapshot
            if tbl in rows:
                return rows[tbl]
            snap = load_state(found["state_dir"], tbl) if found.get("state_dir") else None
            return (snap or {}).get("rows", {})
        self.now = current("Alinhamentos.DB")
        self.prev = a.get("prev_rows", {})
        self.lines = self._by_alignment(current("Linha Alinhamento.DB"))
        self.prev_lines = self._by_alignment(l.get("prev_rows", {}))
        # When each alignment airs next: its Playlist row. (Its own Data is when it was first
        # made for: programs are reused for years without changing it.)
        self.next = {}
        now = datetime.datetime.now()
        gone = (found.get("Playlist.DB") or {}).get("removed", [])
        for recs in (current("Playlist.DB").values(), gone):   # gone: removed in this same check
            due = {}
            for r in recs:
                t = playlist_due(r)
                if t and t >= now:
                    due.setdefault(_g(r, "ID Alinhamento"), []).append(t)
            for aid, ts in due.items():
                self.next.setdefault(aid, min(ts))

    @staticmethod
    def _by_alignment(lines):
        out = {}
        for k, rec in sorted(lines.items(), key=lambda kv: int(kv[0]) if kv[0].isdigit() else 0):
            out.setdefault(_g(rec, "ID Alinhamento"), []).append(rec)
        return out

    def get(self, aid):
        return self.now.get(aid) or self.prev.get(aid)

    def lines_of(self, aid):
        return self.lines.get(aid) or self.prev_lines.get(aid) or []

    def title(self, aid, rec=None):
        """'"A_ORIGAMI 1" for Sun 2026-12-13 10:00 (58:56)', without the date if it isn't
        in the playlist, or '#123' if unknown."""
        rec = rec or self.get(aid)
        if not rec:
            return f"alignment #{aid}"
        own = _dt(rec, "Data", "Hora")   # right for a new alignment, before its Playlist row
        when = self.next.get(aid) or (own if own and own >= datetime.datetime.now() else None)
        length = fmt_len(rec.get("TempoMS")) or fmt_len(rec.get("Tempo"))
        return _join(f'"{_g(rec, "Nome")}"', f"for {when:%a %Y-%m-%d %H:%M}" if when else "",
                     f"({length})" if length else "")

    def programmer(self, aid, rec=None):
        rec = rec or self.get(aid) or {}
        users = []
        for line in self.lines_of(aid):
            u = str(line.get("Utilizador", "")).strip()
            if u and u not in users:
                users.append(u)
        u = str(rec.get("Utilizador", "")).strip()
        if u and u not in users:
            users.append(u)
        return " + ".join(users)


def item_lines(lines, n=MAX_ITEMS):
    out = [f"{fmt_len(r.get('Tempo Ms')):>8}  {_g(r, 'Nome ficheiro') or _g(r, 'Tema')}"
           for r in lines[:n]]
    if len(lines) > n:
        out.append(f"{'':>8}  +{len(lines) - n} more")
    return out


def item_text(tbl, rec):
    """A row as a person would name it, e.g. "Artist - Song"."""
    if tbl in ("Musica1.DB", "Jingles.DB", "Spots.DB"):
        name = " - ".join(p for p in (_g(rec, "Interprete"), _g(rec, "Tema")) if p)
        return f'"{name or _g(rec, "Nome ficheiro")}"'
    if tbl == "Playlist.DB":
        when = _join(_g(rec, "Data"), _g(rec, "Hora"))
        return _join(f'"{_g(rec, "Nome Alinhamento")}"', f"({when})" if when else "")
    if tbl == "Linha Alinhamento.DB":
        return f'"{_g(rec, "Nome ficheiro") or _g(rec, "Tema")}"'
    if tbl == "GSpots.DB":
        who = " - ".join(p for p in (_g(rec, "ANUNCIANTE"), _g(rec, "PRODUTO")) if p)
        return _join(f'"{who}"', f"spot {_g(rec, 'N_SPOT')}" if _g(rec, "N_SPOT") else "",
                     f"({_g(rec, 'NOME_FICH')})" if _g(rec, "NOME_FICH") else "")
    if tbl == "Config.DB":
        return "ADR settings"
    if tbl in ("Rm.DB", "MUSICA2.DB"):
        name = " - ".join(p for p in (_g(rec, "Interprete"), _g(rec, "Tema")) if p)
        return f'"{name or _g(rec, "Nome ficheiro")}"'
    if tbl == "Utilizador.DB":
        return f'user "{_g(rec, "Nome") or _g(rec, "Utilizador")}"'
    label = " - ".join(v for v in (_g(rec, c) for c in STATE_TABLES.get(tbl, {}).get("label", []))
                       if v)
    return f'"{label}"' if label else f"row {_g(rec, next(iter(rec), ''))}".strip()


def playlist_due(rec):
    """A Playlist row's date and time (Data dd/mm/yyyy, Hora HH:MM:SS), or None."""
    try:
        return datetime.datetime.strptime(f"{_g(rec, 'Data')} {_g(rec, 'Hora')}",
                                          "%d/%m/%Y %H:%M:%S")
    except ValueError:
        return None


def is_guess(who):
    """A name the monitor guessed from who was logged in (ADR didn't record it)."""
    return who == "(nobody logged in)" or who.endswith("?")


_DUE = re.compile(r'^Playlist: removed .*\((\d\d/\d\d/\d{4} \d\d:\d\d:\d\d)\)$')


def guess_who(e, spans):
    """The name for a stored event whose name was guessed, by today's rules and sessions."""
    t = datetime.datetime.fromisoformat(e["t"])
    if e["text"].startswith("switched ADR to"):
        return EMISSAO
    m = _DUE.match(e["text"])
    if m and datetime.datetime.strptime(m.group(1), "%d/%m/%Y %H:%M:%S") <= t + LOGIN_SLACK:
        return "ADR"
    start = event_window(e) or t
    return maybe(users_during(spans, start - EXACT_GAP, t + LOGIN_SLACK))


def recheck_guesses(state_dir, spans, since=None):
    """Guess the guessed names again (since `since`): a logout ADR records later, after
    the event was written, can change who was logged in then. Returns how many changed."""
    events = load_events(state_dir)
    days, changed = set(), 0
    for e in events:
        if not is_guess(e["who"]) or event_kind(e) not in ("edit", "mode_switch"):
            continue
        if since and e["t"] < since.isoformat():
            continue
        who = guess_who(e, spans)
        if who != e["who"]:
            e["who"] = who
            days.add(e["t"][:10])
            changed += 1
    if not days:
        return 0
    path = os.path.join(state_dir, EVENTS)
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        for e in events:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")
    os.replace(path + ".tmp", path)
    write_event_csvs(state_dir, [e for e in events if e["t"][:10] in days], rewrite=True)
    return changed


def edit_events(found, candidates):
    """[(table, who, text, more lines)] for the table changes of one run."""
    al = Alignments(found)
    out = []
    src = ["Alinhamentos.DB"]

    def add(ev, at=None):   # at: the event's own time, when the row has one
        out.append((src[0],) + ev + (at,))
    a = found.get("Alinhamentos.DB", {"added": [], "removed": [], "changed": []})
    added_ids = {_g(r, "Id") for r in a["added"]}
    removed_ids = {_g(r, "Id") for r in a["removed"]}

    l = found.get("Linha Alinhamento.DB") or {"added": [], "removed": [], "changed": []}
    items_changed = {_g(r, "ID Alinhamento") for r in l["added"] + l["removed"]} | \
                    {_g(n, "ID Alinhamento") for _, n, _ in l["changed"]}

    # Alignments: one event each, with what's in them.
    for rec in a["added"]:
        aid = _g(rec, "Id")
        add((al.programmer(aid, rec) or candidates, f"programmed {al.title(aid, rec)}",
                    item_lines(al.lines_of(aid))))
    now = datetime.datetime.now()
    for rec in a["removed"]:   # by a person: ADR keeps aired alignments (hundreds, for years)
        add((candidates, f"removed alignment {al.title(_g(rec, 'Id'), rec)}", []))
    for old, new, d in a["changed"]:
        aid = _g(new, "Id")
        if aid in items_changed and {c for c, _, _ in d} <= {"Tempo", "TempoMS"}:
            continue   # just the new length, shown with the items below
        add((str(new.get("Utilizador", "")).strip() or candidates,
                    f"changed alignment {al.title(aid, new)}: {field_changes(d)}", []))

    src[0] = "Linha Alinhamento.DB"
    # Items added to / removed from / changed in an alignment that is not itself new or gone.
    l = found.get("Linha Alinhamento.DB")
    if l:
        skip = added_ids | removed_ids
        by_aid = {}
        for action, recs in (("added", l["added"]), ("removed", l["removed"])):
            for rec in recs:
                aid = _g(rec, "ID Alinhamento")
                if aid not in skip:
                    by_aid.setdefault(aid, {"added": [], "removed": []})[action].append(rec)
        for aid, g in by_aid.items():
            adders = sorted({str(r.get("Utilizador", "")).strip() for r in g["added"]} - {""})
            who = " + ".join(adders) or candidates
            n_add, n_rem = len(g["added"]), len(g["removed"])
            plural = lambda n: "1 item" if n == 1 else f"{n} items"
            if n_add and n_rem:   # e.g. ADR's Server rebuilding an ad break
                more = (["+ " + x for x in item_lines(g["added"])] +
                        ["- " + x for x in item_lines(g["removed"])])
                add((who, f"changed items in {al.title(aid)}: "
                                 f"{plural(n_add)} in, {plural(n_rem)} out", more))
            elif n_add:
                add((who, f"added {plural(n_add)} to {al.title(aid)}", item_lines(g["added"])))
            else:
                add((candidates, f"removed {plural(n_rem)} from {al.title(aid)}",
                            item_lines(g["removed"])))
        groups = {}
        for old, new, d in l["changed"]:
            aid = _g(new, "ID Alinhamento")
            w = str(new.get("Utilizador", "")).strip() or candidates
            groups.setdefault((aid, w), []).append(f"{_g(new, 'Nome ficheiro')}: {field_changes(d)}")
        for (aid, w), more in groups.items():
            what = "1 item" if len(more) == 1 else f"{len(more)} items"
            add((w, f"changed {what} in {al.title(aid)}", more[:MAX_ITEMS]))

    src[0] = "Playlist.DB"
    # Playlist rows mirror alignments: only report those not already covered above.
    p = found.get("Playlist.DB")
    if p:
        covered = added_ids | removed_ids
        for action, recs in (("added", p["added"]), ("removed", p["removed"])):
            for rec in recs:
                if _g(rec, "ID Alinhamento") not in covered:
                    due = playlist_due(rec)
                    if action == "removed" and due and due <= now + LOGIN_SLACK:
                        w = "ADR"   # ADR took the slot and dropped its row
                    elif action == "removed":
                        w = candidates
                    else:
                        w = str(rec.get("Utilizador", "")).strip() or candidates
                    add((w, f"Playlist: {action} {item_text('Playlist.DB', rec)}", []))
        for old, new, d in p["changed"]:
            if (_g(new, "ID Alinhamento") in items_changed
                    and {c for c, _, _ in d} <= {"Hora", "Data"}):
                continue   # start time recalculated after its items changed
            add((str(new.get("Utilizador", "")).strip() or candidates,
                        f"Playlist: changed {item_text('Playlist.DB', new)}: {field_changes(d)}", []))

    # ADR's failed-files list: new entries are in update_history (failed_events).
    f = found.get(FAILED_FILES)
    if f:
        src[0] = FAILED_FILES
        if f["removed"]:
            add((candidates, f"cleared {len(f['removed'])} entries from the failed-files list", []))

    # Everything else: the library, jingles, spots, settings, users, ...
    for tbl in STATE_TABLES:
        f = found.get(tbl)
        if not f or tbl in ("Alinhamentos.DB", "Linha Alinhamento.DB", "Playlist.DB", FAILED_FILES):
            continue
        name = NAMES.get(tbl, tbl)
        # Auto.DB is ADR's own auto-play queue: it drops each song as it plays it and
        # refills the queue (about 9 at a time, mostly at the top of the hour). Checked
        # 12-18 Dec 2026: 434 of 454 single removals were songs it had just played.
        who = "ADR" if tbl == "Auto.DB" else candidates
        src[0] = tbl
        for action, recs in (("added", f["added"]), ("removed", f["removed"])):
            if len(recs) > GROUP_OVER:
                more = [item_text(tbl, r) for r in recs[:MAX_ITEMS]]
                if len(recs) > MAX_ITEMS:
                    more.append(f"+{len(recs) - MAX_ITEMS} more")
                add((who, f"{name}: {action} {len(recs)} entries", more))
            else:
                for rec in recs:
                    add((who, f"{name}: {action} {item_text(tbl, rec)}", []))
        for old, new, d in f["changed"]:
            if tbl == "Config.DB" and any(c == "Automatico" for c, _, _ in d):
                auto = new.get("Automatico")
                add((EMISSAO, f"switched ADR to {'AUTOMATIC' if auto else 'MANUAL'} mode", []))
                d = [x for x in d if x[0] != "Automatico"]
                if not d:
                    continue
            add((who, f"{name}: changed {item_text(tbl, new)}: {field_changes(d)}", []))
    return out


def event(t, clock, who, text, more=(), kind="", table="", start=None):
    e = {"t": t.isoformat(), "clock": clock, "who": who or "", "text": text, "more": list(more)}
    if kind:
        e["kind"] = kind
    if table:
        e["table"] = table
    if start is not None:
        e["from"] = start.isoformat()
    return e


EVENTS_DIR = "events"
EVENT_COLUMNS = ("time", "window_start", "kind", "table", "who", "who_is_guess", "text", "details")


def event_kind(e):
    """An event's kind; derived from its text for events stored before kinds were."""
    if e.get("kind"):
        return e["kind"]
    t = e["text"]
    if t.startswith("logged in"):
        return "login"
    if t.startswith("logged out"):
        return "logout"
    if t.startswith("switched ADR to"):
        return "mode_switch"
    if e["who"] == "ADR" and (t.startswith("couldn't play C:") or t.startswith("couldn't play ")
                              and " times (" in t):
        return "failed_file"
    if e["who"] == "ADR" and t.split(" ")[0] in ("played", "unclear", "skipped", "didn't",
                                                  "couldn't"):
        return "slot"
    return "edit"


def event_window(e):
    """When the event's window started (None if its time is exact)."""
    if e.get("from"):
        return datetime.datetime.fromisoformat(e["from"])
    c, t = e["clock"], datetime.datetime.fromisoformat(e["t"])
    if "-" not in c[-11:]:
        return None
    a = c.split("-")[-2][-5:]   # "HH:MM-HH:MM" or "MM-DD HH:MM-HH:MM"
    try:
        h, m = (int(x) for x in a.split(":"))
    except ValueError:
        return None
    start = t.replace(hour=h, minute=m, second=0, microsecond=0)
    return start - datetime.timedelta(days=1) if start > t else start


def event_csv_rows(events):
    """{day: [row]} for the daily events CSVs."""
    out = {}
    for e in sorted(events, key=lambda e: e["t"]):
        t = datetime.datetime.fromisoformat(e["t"])
        w = event_window(e)
        who = e["who"]
        out.setdefault(t.date(), []).append(
            [t.strftime("%Y-%m-%d %H:%M:%S"), w.strftime("%Y-%m-%d %H:%M:%S") if w else "",
             event_kind(e), e.get("table", ""), who.rstrip("?"), "yes" if who.endswith("?") else "no",
             e["text"], " | ".join(x.strip() for x in e["more"])])
    return out


def write_event_csvs(state_dir, events, rewrite=False):
    import csv
    for day, rows in event_csv_rows(events).items():
        folder = os.path.join(out_of(state_dir), EVENTS_DIR, f"{day:%Y}", f"{day:%m}")
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, f"events_{day:%Y%m%d}.csv")
        new = rewrite or not os.path.exists(path)
        with open(path, "w" if rewrite else "a", encoding="utf-8-sig" if new else "utf-8",
                  newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(EVENT_COLUMNS)
            w.writerows(rows)


def store_events(state_dir, events):
    """Keep new events: events.jsonl (history.txt's source) and the daily events CSVs."""
    if not events:
        return
    os.makedirs(state_dir, exist_ok=True)
    with open(os.path.join(state_dir, EVENTS), "a", encoding="utf-8") as f:
        for e in sorted(events, key=lambda e: e["t"]):
            f.write(json.dumps(e, ensure_ascii=False) + "\n")
    write_event_csvs(state_dir, events)


def load_events(state_dir):
    events = []
    with open(os.path.join(state_dir, EVENTS), "r", encoding="utf-8") as f:
        for ln in f:
            if ln.strip():
                events.append(json.loads(ln))
    return events


def rebuild_outputs(state_dir):
    """history.txt and every events CSV again from events.jsonl (after editing it)."""
    events = load_events(state_dir)
    days = {}
    for e in events:
        days.setdefault(e["t"][:10], []).append(e)
    for d, evs in days.items():
        write_event_csvs(state_dir, evs, rewrite=True)
    write_history(state_dir)
    return len(events), len(days)


def _clock(start, end):
    if start is None or start.strftime("%Y%m%d%H%M") >= end.strftime("%Y%m%d%H%M"):
        return end.strftime("%H:%M")
    prefix = "" if start.date() == end.date() else start.strftime("%m-%d ")
    return f"{prefix}{start:%H:%M}-{end:%H:%M}"


def load_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def previous_run_time(state_dir):
    """When the last run was: history_state.json, else the snapshots' age, else None."""
    st = load_json(os.path.join(state_dir, HISTORY_STATE)) or {}
    for key in ("last_poll", "last_run"):
        if st.get(key):
            try:
                return datetime.datetime.fromisoformat(st[key])
            except ValueError:
                pass
    p = os.path.join(state_dir, SESSION_TABLE + ".json")
    if os.path.exists(p):
        return datetime.datetime.fromtimestamp(os.path.getmtime(p)).replace(microsecond=0)
    return None


def session_events(recs, logins):
    out = []
    for rec in recs:
        user = str(rec.get("Utilizador", "")).strip() or "?"
        prog = str(rec.get("Programa", "")).strip()
        t_in = _dt(rec, "DataEntrada", "HoraEntrada")
        t_out = _dt(rec, "DataSaida", "HoraSaida")
        if t_in and any(rec is r for r in logins):
            out.append(event(t_in, f"{t_in:%H:%M:%S}", user, f"logged in{' to ' + prog if prog else ''}",
                             kind="login", table=SESSION_TABLE))
        if t_out and (t_in is None or t_out >= t_in):
            mins = int((t_out - t_in).total_seconds() // 60) if t_in else None
            took = f" (after {mins // 60}h{mins % 60:02d})" if mins is not None else ""
            out.append(event(t_out, f"{t_out:%H:%M:%S}", user, f"logged out{took}",
                             kind="logout", table=SESSION_TABLE))
    return out


def render(events, intro, tail):
    lines = [intro]
    day = ""
    for e in sorted(events, key=lambda e: e["t"]):
        d = e["t"][:10]
        if d != day:
            day = d
            lines.append(f"\n---- {datetime.date.fromisoformat(d):%A} {d} " + "-" * 50)
        lines.append(e["clock"].ljust(COL) + f"{e['who']:<24} {e['text']}")
        lines += [" " * COL + m for m in e["more"]]
    return "\n".join(lines + tail) + "\n"


BURST_GAP = datetime.timedelta(minutes=2)   # failures closer than this: one burst
BURST_MIN = 4                                # bursts of this many or more: one line


def failed_events(recs):
    """Events for failed-files entries. A burst (ADR failing file after file, e.g. when it
    can't reach its music folder) becomes one line with the files that failed most."""
    rows = sorted(((_dt(r, "Date", "Time"), _g(r, "Fich")) for r in recs), key=lambda x: x[0] or 0)
    rows = [x for x in rows if x[0]]
    groups, cur = [], []
    for t, fich in rows:
        if cur and t - cur[-1][0] > BURST_GAP:
            groups.append(cur)
            cur = []
        cur.append((t, fich))
    if cur:
        groups.append(cur)
    out = []
    for g in groups:
        if len(g) < BURST_MIN:
            out += [event(t, f"{t:%H:%M:%S}", "ADR", f"couldn't play {fich}",
                          kind="failed_file", table=FAILED_FILES) for t, fich in g]
            continue
        first, last = g[0][0], g[-1][0]
        counts = {}
        for _, fich in g:
            counts[fich] = counts.get(fich, 0) + 1
        top = sorted(counts.items(), key=lambda kv: -kv[1])
        more = [f"{n:>6}x  {fich}" for fich, n in top[:MAX_ITEMS]]
        if len(top) > MAX_ITEMS:
            more.append(f"{'':>7}  +{len(top) - MAX_ITEMS} other files")
        out.append(event(first, f"{first:%H:%M}-{last:%H:%M}", "ADR",
                         f"couldn't play {len(g)} times ({len(counts)} different files), "
                         f"{first:%H:%M:%S} to "
                         + (f"{last:%H:%M:%S}" if last.date() == first.date() else f"{last:%Y-%m-%d %H:%M:%S}"),
                         more, kind="failed_file", table=FAILED_FILES, start=first))
    return out


def mtime_dt(mtimes, tbl):
    m = (mtimes or {}).get(tbl)
    return datetime.datetime.fromtimestamp(m).replace(microsecond=0) if m else None


def update_history(state_dir, found, now, prev_run, dry_run, mtimes=None, starts=None):
    st_path = os.path.join(state_dir, HISTORY_STATE)
    ev_path = os.path.join(state_dir, EVENTS)
    st = load_json(st_path) or {}
    starting = not os.path.exists(ev_path)
    spans = session_spans(found.get("sessions", {}))
    new = []

    # Logins and logouts: exact times. A new history starts with the last BACKFILL_DAYS.
    if starting:
        since = now - datetime.timedelta(days=BACKFILL_DAYS)
        recs = [rec for u, t_in, _, rec in spans if t_in >= since]
        new += session_events(recs, recs)
        st["started"] = now.isoformat()
    else:
        new += session_events(found.get("logins", []) + found.get("logouts", []),
                              found.get("logins", []))

    # Edits: dated by the save time of the table they're in. If the checks were too far
    # apart (the monitor wasn't running), more saves may hide behind that one: a window.
    # `starts`: when each table was checked before (None: its time is exact).
    # ADR's failed-files list: each entry has its own time. First read: its last BACKFILL_DAYS.
    if FAILED_FILES in found.get("baselined", ()):
        since = now - datetime.timedelta(days=BACKFILL_DAYS)
        new += failed_events([r for r in found.get("rows", {}).get(FAILED_FILES, {}).values()
                              if (_dt(r, "Date", "Time") or since) > since])
    elif found.get(FAILED_FILES):
        new += failed_events(found[FAILED_FILES]["added"])
    for tbl, w, text, more, at in edit_events(found, None):
        kind = "mode_switch" if text.startswith("switched ADR to") else "edit"
        if at:   # the row says when
            new.append(event(at, f"{at:%H:%M:%S}", w, text, more, kind=kind, table=tbl))
            continue
        saved = mtime_dt(mtimes, tbl) or now
        start = (starts or {}).get(tbl, prev_run)
        if start is not None and (start >= saved or saved - start <= EXACT_GAP):
            start = None
        who_then = maybe(users_during(spans, (start or saved) - EXACT_GAP, saved + LOGIN_SLACK))
        new.append(event(saved, saved.strftime("%H:%M:%S") if not start else _clock(start, saved),
                         who_then if w is None else w, text, more, kind=kind, table=tbl, start=start))

    if dry_run:
        if new:
            print("\nhistory.txt would get:\n" + render(new, "", []))
        return

    os.makedirs(state_dir, exist_ok=True)
    store_events(state_dir, new)
    rechecked = 0
    if found.get("logins") or found.get("logouts"):   # may change who was logged in earlier
        rechecked = recheck_guesses(state_dir, spans, now - GUESS_RECHECK)
    st["last_run"] = now.isoformat()
    st.pop("aired_through", None)
    write_json(st_path, st)
    if new or rechecked or starting or not os.path.exists(os.path.join(out_of(state_dir), HISTORY)):
        write_history(state_dir, st)


def write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def write_history(state_dir, st=None):
    st = st or load_json(os.path.join(state_dir, HISTORY_STATE)) or {}
    events = load_events(state_dir)
    started = st.get("started", datetime.datetime.now().isoformat())[:16].replace("T", " ")
    text = render(events, HISTORY_INTRO.format(days=BACKFILL_DAYS, start=started, interval=st.get("interval", INTERVAL),
                                      slow=st.get("interval", INTERVAL) * SLOW_EVERY / 60), [])
    path = os.path.join(out_of(state_dir), HISTORY)
    tmp = path + ".tmp"
    # utf-8-sig: Notepad on older Windows then shows the accents right.
    with open(tmp, "w", encoding="utf-8-sig") as f:
        f.write(text)
    try:
        os.replace(tmp, path)
    except OSError:
        pass   # open in a program that locks it (Excel): written again after the next change


# ============================================================================= #
# Slots on air: did ADR open the slot's files?
# ADR stamps a play time only on music and jingles (LastDateTime); a replay or an ad
# leaves no trace in its tables. Its MP3s' last-access time does: Windows sets it when
# ADR opens the file. So, for the slots on air now (Playlist rows, and the hourly
# "Pub das HH" breaks), the monitor reads those files' last-access times on the
# playout PC's \\10.0.0.3\radio share (one small request per file, never the audio)
# and gives each slot a verdict: played / couldn't play / skipped / not taken.
# A file open over the network when its access time changed (NetFileEnum) was opened from
# another PC (every PC connects as RUC; NetSessionEnum names the PCs): the on-air ADR opens
# its files locally, so such a slot is "unclear". Results: history.txt for people,
# slots/YYYY/MM/slots_YYYYMMDD.csv (fixed columns) for programs.
# ============================================================================= #
MEDIA_DIR = r"\\10.0.0.3\radio"            # = C:\RADIO on the playout PC
PC_NAMES = {"10.0.0.3": "Emissão", "10.0.0.6": "Gestão", "10.0.0.162": "work PC"}
SLOTS_STATE = "slots.json"                  # the slots being watched, last-access times seen
SLOT_LEAD = datetime.timedelta(minutes=15)  # start watching a slot this long before it
SLOT_EARLY = datetime.timedelta(minutes=10)  # opens are recorded from this long before it
SLOT_PUB_EARLY = datetime.timedelta(minutes=2)  # an ad break may start this early (the earliest
                                             # of 203 breaks, 17-25 Dec 2026: 43 s)
SLOT_GRACE = datetime.timedelta(minutes=20)  # after its expected end: then the verdict
SLOT_MAX_LEN = datetime.timedelta(hours=3)
MAIN_FOLDERS = ("auto_e_replays", "spots", "rms")   # the files a verdict is about
INDEX_EVERY = 3600                           # re-list the media folders (seconds)


def _media_rel(path, media_dir):
    return os.path.relpath(path, media_dir).replace("/", "\\")


def media_index(media_dir):
    """{lower-case file name: [paths]} of every file on the media share (~5000, ~1 s)."""
    out = {}
    for root, _, files in os.walk(media_dir):
        for fn in files:
            out.setdefault(fn.lower(), []).append(os.path.join(root, fn))
    return out


def network_opens(server):
    """{lower-case file name: user} for files opened over the network on `server`, or None
    if that can't be asked (not Windows, no rights)."""
    if os.name != "nt":
        return None
    import ctypes
    import ctypes.wintypes as w

    class FILE_INFO_3(ctypes.Structure):
        _fields_ = [("id", w.DWORD), ("perms", w.DWORD), ("locks", w.DWORD),
                    ("path", w.LPWSTR), ("user", w.LPWSTR)]
    net = ctypes.WinDLL("netapi32")
    buf, read, total, resume = ctypes.c_void_p(), w.DWORD(), w.DWORD(), ctypes.c_size_t(0)
    rc = net.NetFileEnum(ctypes.c_wchar_p(server), None, None, 3, ctypes.byref(buf),
                         w.DWORD(0xFFFFFFFF), ctypes.byref(read), ctypes.byref(total),
                         ctypes.byref(resume))
    if rc not in (0, 234) or not buf.value:   # 234: more data (the first part is enough)
        return None if rc not in (0, 234) else {}
    try:
        arr = ctypes.cast(buf, ctypes.POINTER(FILE_INFO_3 * read.value)).contents
        return {os.path.basename(f.path or "").lower(): f.user or "?" for f in arr}
    finally:
        net.NetApiBufferFree(buf)


def network_clients(server):
    """The other PCs (name or address) that used `server`'s shares in the last 2 minutes,
    e.g. ["10.0.0.6"]; [] if that can't be asked."""
    if os.name != "nt":
        return []
    import ctypes
    import ctypes.wintypes as w

    class SESSION_INFO_10(ctypes.Structure):
        _fields_ = [("cname", w.LPWSTR), ("user", w.LPWSTR), ("time", w.DWORD), ("idle", w.DWORD)]
    net = ctypes.WinDLL("netapi32")
    buf, read, total, resume = ctypes.c_void_p(), w.DWORD(), w.DWORD(), w.DWORD(0)
    rc = net.NetSessionEnum(ctypes.c_wchar_p(server), None, None, 10, ctypes.byref(buf),
                            w.DWORD(0xFFFFFFFF), ctypes.byref(read), ctypes.byref(total),
                            ctypes.byref(resume))
    if rc not in (0, 234) or not buf.value:
        return []
    try:
        me = os.environ.get("COMPUTERNAME", "").upper()
        arr = ctypes.cast(buf, ctypes.POINTER(SESSION_INFO_10 * read.value)).contents
        return sorted({(x.cname or "?").lstrip("\\") for x in arr
                       if x.idle <= 120 and (x.cname or "").lstrip("\\").upper() != me})
    finally:
        net.NetApiBufferFree(buf)


def _hms(v):
    """'14:59:24' or ms since midnight -> seconds since midnight, else None."""
    if isinstance(v, int) and 0 <= v < 86_400_000:
        return v // 1000
    try:
        h, m, s = (int(x) for x in str(v).strip().split(":"))
        return h * 3600 + m * 60 + s
    except ValueError:
        return None


def _nearest(day_secs, around):
    """The datetime at `day_secs` past midnight that is nearest to `around`."""
    base = datetime.datetime.combine(around.date(), datetime.time()) + \
        datetime.timedelta(seconds=day_secs)
    return min((base + datetime.timedelta(days=d) for d in (-1, 0, 1)),
               key=lambda t: abs(t - around))


class Slots:
    def __init__(self, state_dir, media_dir=MEDIA_DIR, data_dir=DATA_DIR):
        self.state_dir = state_dir
        self.media_dir = media_dir
        self.data_dir = data_dir
        self.server = "\\\\" + media_dir.lstrip("\\").split("\\")[0]
        self.path = os.path.join(state_dir, SLOTS_STATE)
        self.st = load_json(self.path) or {}
        self.st.setdefault("slots", {})
        self.st.setdefault("files", {})
        self.index, self.index_at, self.index_miss_at = None, 0.0, 0.0
        self.aired = []   # replay/ad files seen opened by the on-air ADR: rows for the plays CSV

    # --- what is on air ------------------------------------------------------ #
    def _schedule(self, now):
        """Slots that are on (or about to be on) now: {key: slot}. From the snapshots."""
        pl = (load_state(self.state_dir, "Playlist.DB") or {}).get("rows", {})
        al = (load_state(self.state_dir, "Alinhamentos.DB") or {}).get("rows", {})
        lines = Alignments._by_alignment(
            (load_state(self.state_dir, "Linha Alinhamento.DB") or {}).get("rows", {}))
        out = {}
        for rec in pl.values():
            aid = _g(rec, "ID Alinhamento")
            a = al.get(aid, {})
            name = _g(rec, "Nome Alinhamento") or _g(a, "Nome")
            files = list(dict.fromkeys(_g(r, "Nome ficheiro") for r in lines.get(aid, [])
                                       if _g(r, "Nome ficheiro")))
            meta = {_g(r, "Nome ficheiro"): [_g(r, "Interprete"), _g(r, "Tema"),
                                             r.get("Tempo Ms") if isinstance(r.get("Tempo Ms"), int) else None]
                    for r in lines.get(aid, []) if _g(r, "Nome ficheiro")}
            if not name or not files:
                continue
            length = a.get("TempoMS") if isinstance(a.get("TempoMS"), int) else 0
            if _g(rec, "Data"):   # a program on a date
                try:
                    d = datetime.datetime.strptime(_g(rec, "Data"), "%d/%m/%Y")
                except ValueError:
                    continue
                secs = _hms(rec.get("Hora"))
                if secs is None:
                    continue
                at, pub = d + datetime.timedelta(seconds=secs), False
            else:                 # an ad break every day; its Hora is when ADR last took it
                secs = _hms(a.get("Hora"))
                if secs is None or not length:
                    continue
                at, pub = _nearest(secs, now), True
            if not (at - SLOT_LEAD <= now <= at + SLOT_LEAD * 2):
                continue
            key = f"{aid}@{at:%Y-%m-%dT%H:%M}"
            out[key] = {"aid": aid, "row": _g(rec, "ID"), "name": name, "at": at.isoformat(),
                        "len": min(length, SLOT_MAX_LEN.total_seconds() * 1000), "pub": pub,
                        "files": files, "meta": meta, "hora": _g(rec, "Hora")}
        return out, {_g(r, "ID"): r for r in pl.values()}

    @staticmethod
    def _end(s):
        at = datetime.datetime.fromisoformat(s["at"])
        taken = datetime.datetime.fromisoformat(s["taken"]) if s.get("taken") else at
        return max(at, taken) + datetime.timedelta(milliseconds=s["len"]) + SLOT_GRACE

    # --- the files ----------------------------------------------------------- #
    def _paths(self, name):
        now = time.time()
        if self.index is None or now - self.index_at > INDEX_EVERY:
            self.index, self.index_at = media_index(self.media_dir), now
        hit = self.index.get(name.lower())
        if hit is None and now - self.index_miss_at > 600 and now - self.index_at > 60:
            self.index, self.index_at, self.index_miss_at = media_index(self.media_dir), now, now
            hit = self.index.get(name.lower())
        return hit or []

    def _atime(self, name):
        best = None
        for p in self._paths(name):
            try:
                a = os.stat(p).st_atime   # the live value (a folder listing lags behind)
            except OSError:
                continue
            best = a if best is None else max(best, a)
        return best

    def _is_main(self, name):
        return any(_media_rel(p, self.media_dir).split("\\")[0].lower() in MAIN_FOLDERS
                   for p in self._paths(name))

    # --- one check ----------------------------------------------------------- #
    def tick(self, now=None, failed_rows=None):
        """Watch the slots on air; return the events of slots that got their verdict."""
        now = now or datetime.datetime.now().replace(microsecond=0)
        slots, files = self.st["slots"], self.st["files"]
        sched, pl_rows = self._schedule(now)
        for key, s in sched.items():
            old = slots.get(key)
            if old is None:
                s["seen"] = now.isoformat()
                s["opens"], s["net"] = {}, {}
                slots[key] = s
            elif not old.get("taken") and not old.get("verdict"):
                old["files"] = s["files"]   # ad breaks get rebuilt before they air
                old["meta"] = s["meta"]
                old["len"] = s["len"]
        # Taken: a program's Playlist row goes; an ad break's Hora becomes the take time.
        for key, s in slots.items():
            if s.get("taken") or s.get("done"):
                continue
            at = datetime.datetime.fromisoformat(s["at"])
            row = pl_rows.get(s["row"])
            if not s["pub"]:
                if row is None or _g(row, "ID Alinhamento") != s["aid"]:
                    s["taken"], s["taken_approx"] = now.isoformat(), True
            elif row is not None:
                secs = _hms(row.get("Hora"))
                if secs is not None:
                    t = _nearest(secs, at)
                    # Unchanged since we started watching, yet "taken" after that: it's
                    # yesterday's take time.
                    stale = (_g(row, "Hora") == s["hora"]
                             and t > datetime.datetime.fromisoformat(s["seen"]))
                    if at - SLOT_LEAD <= t <= now and not stale:
                        s["taken"] = t.isoformat()
        # Last-access times of the files of slots on air.
        active = [s for s in slots.values() if not s.get("done")]
        names = {n for s in active for n in s["files"]}
        changed = {}
        for n in names:
            a = self._atime(n)
            if a is None:
                continue
            prev = files.get(n, {}).get("atime")
            files[n] = {"atime": a, "seen": now.isoformat()}
            if prev is None or a > prev + 0.5:
                changed[n] = datetime.datetime.fromtimestamp(a)
        net = network_opens(self.server) if changed else None
        for n, t in changed.items():
            mine = [s for s in active if n in s["files"]
                    and datetime.datetime.fromisoformat(s["at"]) - SLOT_EARLY <= t <= self._end(s)]
            if not mine:
                continue
            s = max(mine, key=lambda s: s["at"])
            via = None
            if net and n.lower() in net:   # someone on another PC: not the on-air ADR
                via = [t.isoformat(), net[n.lower()], network_clients(self.server)]
            self._all_opens(s).setdefault(n, []).append([t.isoformat(), now.isoformat(), via])
        # Verdicts.
        due = []
        for s in active:
            main = s.get("main") or [n for n in s["files"] if self._is_main(n)] or s["files"]
            self._pick_opens(s, main)
            over = now >= self._end(s)
            # A program's verdict also waits until ADR has taken it.
            ready = over or ((s["pub"] or s.get("taken"))
                             and all(n in s["opens"] and n not in s["early"] for n in main))
            complete = over or all(n in s["opens"] and n not in s["early"] for n in s["files"])
            if (ready and not s.get("verdict")) or (complete and s.get("verdict")):
                due.append((s, main, complete))
        if due and failed_rows is None:   # before any verdict: if it can't be read, try again
            failed_rows = self._failed_rows()
        events = []
        for s, main, complete in due:
            if not s.get("verdict"):
                ev, verdict, rows = self._verdict(s, main, failed_rows)
                ev["kind"] = "slot"
                events.append(ev)
                self.aired += self._aired(s, rows, now)
                s["verdict"], s["main"], s["decided"] = verdict, main, now.isoformat()
            # The verdict can come early (its replay/ad files opened), before the slot's other
            # files had their turn: its CSV rows wait until all have opened or it's over.
            if complete:
                rows = self._verdict(s, s["main"], failed_rows)[2]
                write_slot_rows(self.state_dir, rows, s["verdict"], s,
                                datetime.datetime.fromisoformat(s["decided"]))
                s["done"] = now.isoformat()
        # Forget slots a day after they're done; files nobody watches.
        cut = (now - datetime.timedelta(days=1)).isoformat()
        for key in [k for k, s in slots.items() if s.get("done") and s["done"] < cut]:
            del slots[key]
        watched = {n for s in slots.values() if not s.get("done") for n in s["files"]}
        for n in [n for n in files if n not in watched]:
            del files[n]
        write_json(self.path, self.st)
        return events

    @staticmethod
    def _all_opens(s):
        """{file: [[opened, seen at, None or [opened, user, PCs] if over the network], ...]}"""
        if "all" not in s:   # recorded by an earlier version: only the first open
            s["all"] = {n: [[t, (s.get("opens_seen") or {}).get(n, t), s["net"].get(n)]]
                        for n, t in s["opens"].items()}
        return s["all"]

    def _pick_opens(self, s, main):
        """Which open of each file counts: the first since the slot's time. A file can also be
        opened for other reasons shortly before (e.g. when files are added to ADR): with no
        later open, it's listed in s["early"], and doesn't count as played."""
        since = datetime.datetime.fromisoformat(s["at"]) - (
            SLOT_PUB_EARLY if s["pub"] else datetime.timedelta(0))
        every = self._all_opens(s)   # before clearing: it may be built from s["opens"]
        s["opens"], s["opens_seen"], s["net"], s["early"] = {}, {}, {}, []
        for n, seen in every.items():
            if n not in s["files"]:
                continue
            on_time = [o for o in seen if datetime.datetime.fromisoformat(o[0]) >= since]
            o = (on_time or seen)[0]
            s["opens"][n], s["opens_seen"][n] = o[0], o[1]
            if o[2]:
                s["net"][n] = o[2]
            if not on_time:
                s["early"].append(n)
        # ADR loads the next item while the one before it still plays: a program's first file
        # may open early, if the rest of the program follows.
        if main[0] in s["early"] and any(n in s["opens"] and n not in s["early"] for n in main):
            s["early"].remove(main[0])

    def _aired(self, s, rows, now):
        """Plays-CSV rows (kind rm/spot) for the slot's replay and ad files that the on-air
        ADR opened; ADR stamps no play time on those, so this is their only record."""
        out = []
        for r in rows:
            if r["status"] != "opened":
                continue
            top = {_media_rel(p, self.media_dir).split("\\")[0].lower() for p in self._paths(r["file"])}
            kind = "spot" if "spots" in top else "rm" if top & {"auto_e_replays", "rms"} else None
            if not kind:
                continue
            art, tit, ms = (s.get("meta") or {}).get(r["file"]) or ["", "", None]
            seen = (s.get("opens_seen") or {}).get(r["file"])
            out.append((r["opened_at"], kind, r["file"], art, tit, round(ms / 1000, 1) if ms else "",
                        datetime.datetime.fromisoformat(seen) if seen else now, "file_access"))
        return out

    def _failed_rows(self):
        """ADR's failed-files list as it is now (the snapshot can be 5 minutes old)."""
        return list(read_table(os.path.join(self.data_dir, FAILED_FILES), "*")[1].values())

    def _verdict(self, s, main, failed_rows):
        """(history event, verdict, CSV rows) for a slot that's over."""
        at = datetime.datetime.fromisoformat(s["at"])
        end = self._end(s)
        slot = f'"{s["name"]}"' + ("" if s["pub"] else f" ({at:%H:%M} slot)")
        opens = {n: datetime.datetime.fromisoformat(t) for n, t in s["opens"].items()}
        net, early = s["net"], s.get("early") or []
        failed = {}
        for r in failed_rows:
            t, fich = _dt(r, "Date", "Time"), os.path.basename(_g(r, "Fich"))
            if t and at - SLOT_EARLY <= t <= end:
                for n in s["files"]:
                    if n.lower() == fich.lower():
                        failed[n] = min(failed.get(n, t), t)
        # ADR opens a file it then fails to play, so its failed-files list decides.
        local = {n: t for n, t in opens.items() if n not in net and n not in early and n not in failed}
        listing = len(s["files"]) <= 3
        more, rows = [], []
        for n in s["files"]:
            via = net.get(n)
            pcs = ", ".join(via[2]) if via and len(via) > 2 and via[2] else ""
            named = ", ".join(f"{PC_NAMES[a]} ({a})" if a in PC_NAMES else a
                              for a in (via[2] if via and len(via) > 2 else []))
            if n in failed:
                status = "failed"
            elif n in early:
                status = "opened_early"
            elif n in local:
                status = "opened"
            elif n in opens:
                status = "opened_network"
            elif self._paths(n):
                status = "not_opened"
            else:
                status = "not_found"
            rows.append({"file": n, "main": n in main, "status": status,
                         "opened_at": opens.get(n), "network_user": via[1] if via else "",
                         "network_pcs": pcs, "failed_at": failed.get(n)})
            if n in opens and (listing or n in main):
                more.append(f"opened {opens[n]:%H:%M:%S}  {n}" + (
                    f"  (only over the network: {via[1]} from {named or 'another PC'}, not the on-air ADR)"
                    if via else "  (before the slot, and not again)" if n in early else ""))
            elif n in main and n not in opens:
                more.append(f"not opened        {n}" if status != "not_found" else
                            f"not found         {n}  (not on {self.media_dir})")
            if n in failed:
                more.append(f"failed {failed[n]:%H:%M:%S}  {n}  (ADR's failed-files list)")
        main_local = [local[n] for n in main if n in local]
        main_net = [opens[n] for n in main if n in net and n not in early and n not in failed]
        main_early = [opens[n] for n in main if n in early and n not in failed]
        taken = datetime.datetime.fromisoformat(s["taken"]) if s.get("taken") else None
        when = None
        if taken:
            when = f"about {taken:%H:%M}" if s.get("taken_approx") else f"{taken:%H:%M:%S}"
        if main_local and len(main_local) == len(main):
            t = min(main_local)
            ev = event(t, f"{t:%H:%M:%S}", "ADR", f"played {slot}: opened {t:%H:%M:%S}", more)
            return ev, "played", rows
        if main_local:
            t = min(main_local)
            return event(t, f"{t:%H:%M:%S}", "ADR", f"played part of {slot}: "
                         f"{len(main_local)} of {len(main)} files"
                         + (" opened and didn't fail" if any(n in failed for n in main) else " opened"),
                         more), "partly_played", rows
        if failed:
            t = min(failed.values())
            return event(t, f"{t:%H:%M:%S}", "ADR", f"couldn't play {slot}", more), "failed", rows
        if main_net:
            # The on-air ADR opens its files on the playout PC itself. Another PC opening the
            # file sets the same last-access time, and hides an open by ADR just before it.
            t = taken or min(main_net)
            clock = f"{t:%H:%M}" if taken and s.get("taken_approx") else f"{t:%H:%M:%S}"
            return event(t, clock, "ADR", f"unclear whether {slot} played: "
                         + (f"taken at {when}, but its" if taken else "its")
                         + " files were only seen opened from another PC, which would hide "
                           "ADR opening them", more), "unclear", rows
        if main_early:
            t = taken or at
            clock = f"{t:%H:%M}" if not taken or s.get("taken_approx") else f"{t:%H:%M:%S}"
            return event(t, clock, "ADR", f"unclear whether {slot} played: "
                         + (f"taken at {when}, but its" if taken else "never taken, and its")
                         + " files were only seen opened before the slot", more), "unclear", rows
        if taken:
            clock = f"{taken:%H:%M}" if s.get("taken_approx") else f"{taken:%H:%M:%S}"
            return event(taken, clock, "ADR", f"skipped {slot}? taken at {when}, "
                         "but none of its files was opened", more), "skipped", rows
        return event(at, f"{at:%H:%M}", "ADR", f"didn't air {slot}: never taken, no file opened",
                     more), "not_taken", rows


SLOTS_DIR = "slots"
SLOT_COLUMNS = ("slot_time", "slot", "alignment_id", "kind", "verdict", "taken_at", "taken_exact",
                "file", "main_file", "file_status", "opened_at", "network_user", "network_pcs",
                "failed_at", "decided_at")


def _ts(t):
    return t.strftime("%Y-%m-%d %H:%M:%S") if t else ""


def write_slot_rows(state_dir, rows, verdict, s, decided):
    """Append a slot's rows to slots/YYYY/MM/slots_YYYYMMDD.csv (by the slot's date): one row
    per file. Columns are fixed (SLOT_COLUMNS), for other programs to read."""
    import csv
    at = datetime.datetime.fromisoformat(s["at"])
    taken = datetime.datetime.fromisoformat(s["taken"]) if s.get("taken") else None
    folder = os.path.join(out_of(state_dir), SLOTS_DIR, f"{at:%Y}", f"{at:%m}")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"slots_{at:%Y%m%d}.csv")
    new = not os.path.exists(path)
    with open(path, "a", encoding="utf-8-sig" if new else "utf-8", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(SLOT_COLUMNS)
        for r in rows:
            w.writerow([_ts(at), s["name"], s["aid"], "ad_break" if s["pub"] else "program",
                        verdict, _ts(taken), "" if not taken else ("no" if s.get("taken_approx") else "yes"),
                        r["file"], "yes" if r["main"] else "no", r["status"], _ts(r["opened_at"]),
                        r["network_user"], r["network_pcs"], _ts(r["failed_at"]), _ts(decided)])

# ============================================================================= #
# Plays (was adr_play_monitor): every time ADR plays a jingle or a song it stamps that
# file's row with the time, to the millisecond (LastDateTime in Jingles.DB, Musica1.DB).
# Only the last play of each file is kept, so these tables are read every cycle (15 s)
# and every new stamp goes to a daily CSV. Rm.DB and Spots.DB have the column but ADR
# never stamps it; they're checked every 5 minutes in case that changes. Replays and ads
# come from the slots instead (their files' last-access times, source "file_access").
# Gaps: a file played twice within one cycle is logged once (its later play).
# ============================================================================= #
PLAY_TABLES = {"Jingles.DB": "jingle", "Musica1.DB": "music"}   # every cycle
PLAY_SLOW = {"Rm.DB": "rm", "Spots.DB": "spot"}                 # never stamped so far
PLAY_COLUMNS = ("adr_time", "kind", "file", "artist", "title", "duration_s", "seen_at", "source")
PLAYS_DIR = "plays"
PLAY_STATE = "play_state.json"   # last stamp seen per row: a restart neither repeats nor loses
PLAYS_TXT = "plays.txt"
PLAYS_TXT_DAYS = 7
FIRST_RUN_BACK = datetime.timedelta(hours=24)   # no play state yet: keep stamps this recent


def paradox_ts(hexval):
    """Paradox TIMESTAMP (8 bytes as hex) -> datetime, or None."""
    if not hexval or len(hexval) != 16:
        return None
    b = bytearray(bytes.fromhex(hexval))
    b[0] ^= 0x80
    ms = struct.unpack(">d", bytes(b))[0]
    try:
        return datetime.datetime(1, 1, 1) + datetime.timedelta(milliseconds=ms) - datetime.timedelta(days=1)
    except (OverflowError, ValueError):
        return None


def plays_file(out, day):
    return os.path.join(out, PLAYS_DIR, f"{day:%Y}", f"{day:%m}", f"adr_plays_{day:%Y%m%d}.csv")


def append_plays(out, plays):
    """plays: [(adr_time, kind, file, artist, title, duration_s, seen_at, source)] -> the
    daily CSVs (the day of adr_time). UTF-8 with BOM, so Excel shows the accents."""
    import csv
    by_day = {}
    for p in sorted(plays, key=lambda p: p[0]):
        by_day.setdefault(p[0].date(), []).append(p)
    for day, ps in by_day.items():
        path = plays_file(out, day)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        new = not os.path.exists(path)
        with open(path, "a", newline="", encoding="utf-8-sig" if new else "utf-8") as f:
            w = csv.writer(f)
            if new:
                w.writerow(PLAY_COLUMNS)
            for t, kind, fich, art, tit, dur, seen, source in ps:
                w.writerow([t.isoformat(sep=" ", timespec="milliseconds"), kind, fich, art, tit, dur,
                            seen.isoformat(sep=" ", timespec="seconds"), source])


def write_plays_txt(out, today=None):
    """plays.txt: the last PLAYS_TXT_DAYS days of plays, for people (from the CSVs)."""
    import csv
    today = today or datetime.date.today()
    lines = [f"ADR plays, the last {PLAYS_TXT_DAYS} days, oldest first. ADR's own clock (Emissão).",
             "Songs and jingles: ADR's own play stamp. Replays and ads [file opened]: when ADR",
             "opened the file on Emissão (it stamps no play time on those).",
             f"Everything, every day: {PLAYS_DIR}\\YYYY\\MM\\adr_plays_YYYYMMDD.csv"]
    for i in range(PLAYS_TXT_DAYS - 1, -1, -1):
        day = today - datetime.timedelta(days=i)
        path = plays_file(out, day)
        if not os.path.exists(path):
            continue
        with open(path, encoding="utf-8-sig", newline="") as f:
            rows = sorted(csv.DictReader(f), key=lambda r: r["adr_time"])
        lines.append(f"\n---- {day:%A} {day} ({len(rows)} plays) " + "-" * 40)
        for r in rows:
            dur = r.get("duration_s") or ""
            try:
                dur = f"{int(float(dur)) // 60}:{int(float(dur)) % 60:02d}" if dur else ""
            except ValueError:
                pass
            mark = "  [file opened]" if r.get("source") == "file_access" else ""
            lines.append(f"{r['adr_time'][11:19]}  {r['kind']:6} {dur:>6}  {r['file']}{mark}")
    path = os.path.join(out, PLAYS_TXT)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8-sig") as f:
        f.write("\n".join(lines) + "\n")
    try:
        os.replace(tmp, path)
    except OSError:
        pass   # open in a program that locks it: written again after the next play


class PlayLog:
    def __init__(self, state_dir, data_dir):
        self.state_dir, self.data_dir, self.out = state_dir, data_dir, out_of(state_dir)
        self.path = os.path.join(state_dir, PLAY_STATE)
        raw = load_json(self.path)
        self.state = {tbl: {int(k): datetime.datetime.fromisoformat(v) for k, v in d.items()}
                      for tbl, d in (raw or {}).items()}
        self.total = 0

    def _stamps(self, tbl):
        """{row id: (stamp, file, artist, title, duration_s)} for rows with a real stamp."""
        fields, rows, _ = parse(os.path.join(self.data_dir, tbl))
        names = [f[2] for f in fields]
        i_id, i_file, i_ts = names.index("Id"), names.index("Nome ficheiro"), names.index("LastDateTime")
        i_art, i_tit = names.index("Interprete"), names.index("Tema")
        i_ms = names.index("Tempo MS") if "Tempo MS" in names else None
        out = {}
        for r in rows:
            t = paradox_ts(r[i_ts])
            if t is None or t.year < 2000:
                continue
            ms = r[i_ms] if i_ms is not None and isinstance(r[i_ms], int) else None
            out[r[i_id]] = (t, r[i_file], r[i_art], r[i_tit], round(ms / 1000, 1) if ms else "")
        return out

    def tick(self, tables):
        """Read `tables` ({table: kind}), log new stamps. Each table on its own: one that
        can't be read this time is just tried again next cycle. Returns {table: error}."""
        now = datetime.datetime.now().replace(microsecond=0)
        plays, errors = [], {}
        for tbl, kind in tables.items():
            try:
                stamps = self._stamps(tbl)
            except Exception as ex:
                errors[tbl] = f"{type(ex).__name__}: {ex}"
                continue
            fresh = tbl not in self.state   # no stamps seen yet for this table
            old = self.state.setdefault(tbl, {})
            for rid, (t, fich, art, tit, dur) in stamps.items():
                prev = old.get(rid)
                if prev is not None and t <= prev:
                    continue
                old[rid] = t
                if fresh and t < now - FIRST_RUN_BACK:
                    continue   # an old last-play, not something we just saw happen
                plays.append((t, kind, fich, art, tit, dur, now, "adr_stamp"))
        if len(errors) < len(tables):
            self.add(plays)
            write_json(self.path, {tbl: {str(k): v.isoformat() for k, v in d.items()}
                                   for tbl, d in self.state.items()})
        return errors

    def add(self, plays):
        if plays:
            append_plays(self.out, plays)
            self.total += len(plays)
            write_plays_txt(self.out)


_UNSET = object()


def run(data_dir, state_dir, baseline, dry_run, only=None, mtimes=None, prev_run=_UNSET,
        quiet=False, starts=None):
    """Diff the tables in `only` (all when None) against their snapshots, report, and
    update history.txt. Returns (no read failed, the tables that were read)."""
    now_dt = datetime.datetime.now().replace(microsecond=0)
    now = now_dt.strftime("%Y-%m-%d %H:%M:%S")
    report = [f"===== ADR change report  {now} =====",
              f"data:  {data_dir}"]

    found = {"state_dir": state_dir}
    if prev_run is _UNSET:
        prev_run = None if baseline else previous_run_time(state_dir)
    read = set()
    wanted = [SESSION_TABLE] + [t for t in STATE_TABLES if only is None or t in only]
    if only is None or SESSION_TABLE in only:
        diff_session(data_dir, state_dir, baseline, dry_run, report, found)
        if "sessions" in found:
            read.add(SESSION_TABLE)
    else:
        wanted.remove(SESSION_TABLE)
    for tbl, cfg in STATE_TABLES.items():
        if only is None or tbl in only:
            if diff_state_table(data_dir, state_dir, tbl, cfg, baseline, dry_run, report, found):
                read.add(tbl)
    if not read and wanted:
        report.append("ERROR: none of ADR's tables could be read. Can this PC open the data folder?")
    edits = any(found.get(t, {}).get(k) for t in STATE_TABLES for k in ("added", "removed", "changed"))
    if edits and "sessions" not in found:   # to say who was logged in
        try:
            found["sessions"] = read_table(os.path.join(data_dir, SESSION_TABLE), "Id")[1]
        except Exception:
            pass

    body = [ln for ln in report[2:] if ln.strip()]
    only_baseline = all("baseline recorded" in ln for ln in body) if body else True
    if not baseline and not only_baseline:
        active = users_during(session_spans(found.get("sessions", {})),
                              (prev_run or now_dt) - EXACT_GAP, now_dt)
        if active:
            report.append(f"[context] users logged in during this window: {', '.join(active)}")
    if baseline:
        report.append("(baseline only — run again later to see changes)")
    elif only_baseline:
        report.append("No changes since the last run.")

    text = "\n".join(report)
    if not (quiet and only_baseline and not body):   # quiet: nothing to say, say nothing
        print(text)   # a no-op under pythonw.exe (no console)
        if not dry_run:
            append_log(state_dir, text)
    if read:
        update_history(state_dir, found, now_dt, prev_run, dry_run, mtimes, starts)
    return len(read) == len(wanted), read


# ============================================================================= #
# Watching: every INTERVAL seconds, checksum the tables' files; diff only those
# whose bytes changed since the last check.
# ============================================================================= #
ALL_TABLES = (SESSION_TABLE,) + tuple(STATE_TABLES)


def table_sums(data_dir, tables=ALL_TABLES):
    """{table: sha1 of its file} for the tables that could be read."""
    out = {}
    for tbl in tables:
        try:
            path = os.path.join(data_dir, tbl)
            if tbl == FAILED_FILES:
                # The failed-files list (4.5 MB) only grows: its header (row count) says
                # when; the whole file is read only then.
                with open(path, "rb") as f:
                    data = f.read(2048)
            else:
                data = read_bytes(path)
            out[tbl] = hashlib.sha1(data).hexdigest()
        except OSError:
            pass
    return out


def poll(data_dir, state_dir, prev_poll, dry_run=False, tables=ALL_TABLES):
    """One check of `tables`. Raises if they can't be read."""
    now = datetime.datetime.now().replace(microsecond=0)
    sums = table_sums(data_dir, tables)
    if not sums:
        raise OSError(f"can't open the tables in {data_dir}")
    seen_path = os.path.join(state_dir, SEEN)
    known = load_json(seen_path) or {}
    checked = known.get("_checked", {})
    changed = {t for t, h in sums.items() if known.get(t) != h}
    ok, read = True, set()
    if changed:
        # When: the file's save time if it falls since this table's last check (it often
        # doesn't: ADR keeps the files open, and Windows updates it on close); otherwise
        # sometime between that check and now.
        times, starts = {}, {}
        for tbl in changed:
            try:
                last = datetime.datetime.fromisoformat(checked[tbl])
            except (KeyError, ValueError):
                last = prev_poll
            try:
                m = os.path.getmtime(os.path.join(data_dir, tbl))
            except OSError:
                m = None
            if m is not None and last is not None and last.timestamp() < m <= now.timestamp() + 1:
                times[tbl], starts[tbl] = m, None
            else:
                times[tbl], starts[tbl] = now.timestamp(), last
        ok, read = run(data_dir, state_dir, False, dry_run, only=changed, mtimes=times,
                       prev_run=prev_poll, quiet=True, starts=starts)
    if not dry_run:
        for t in sums:
            if t not in changed or t in read:
                known[t] = sums[t]
                checked[t] = now.isoformat()
        known["_checked"] = checked
        os.makedirs(state_dir, exist_ok=True)
        write_json(seen_path, known)
    if not ok:
        raise OSError("some tables could not be read (see changes.log); trying again")


def mlog(state_dir, msg):
    line = f"{datetime.datetime.now():%Y-%m-%d %H:%M:%S}  {msg}"
    if sys.stdout:   # None under pythonw
        print(line, flush=True)
    os.makedirs(state_dir, exist_ok=True)
    with open(os.path.join(out_of(state_dir), "monitor.log"), "a", encoding="utf-8") as f:
        f.write(line + "\n")


def single_instance(state_dir):
    """Hold a lock on <state>\\monitor.lock for the life of the process. Returns the
    open file (keep it), or None if another copy already holds it."""
    os.makedirs(state_dir, exist_ok=True)
    f = open(os.path.join(state_dir, "monitor.lock"), "a+")
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


def add_events(state_dir, events):
    store_events(state_dir, events)
    write_history(state_dir)


CYCLE = 15           # seconds: the play stamps (Jingles, Musica1)
CHANGE_EVERY = 4     # cycles: alignments, playlist, settings, slots on air (60 s)
# SLOW_EVERY (5) change checks: everything else, and Rm/Spots stamps (5 min)


class Part:
    """One part of the monitor (plays, changes, slots): its failures are its own."""

    def __init__(self, state_dir, name):
        self.state_dir, self.name, self.errors, self.last_ok = state_dir, name, 0, None

    def ok(self):
        if self.errors:
            mlog(self.state_dir, f"{self.name}: working again after {self.errors} failed check(s)")
        self.errors, self.last_ok = 0, datetime.datetime.now().replace(microsecond=0)

    def failed(self, what):
        self.errors += 1
        if self.errors in (1, 10) or self.errors % 240 == 0:
            mlog(self.state_dir, f"{self.name}: check failed ({self.errors} in a row): {what}")

    def status(self):
        if self.errors:
            return f"{self.name} FAILING ({self.errors} in a row)"
        return f"{self.name} ok" + (f" {self.last_ok:%H:%M:%S}" if self.last_ok else "")


def watch(data_dir, state_dir, cycle, media_dir=MEDIA_DIR):
    os.makedirs(state_dir, exist_ok=True)
    lock = single_instance(state_dir)
    if lock is None:
        if sys.stdout:
            print(f"Already running for {state_dir}; nothing to do.")
        return
    with open(os.path.join(state_dir, "monitor.pid"), "w") as f:   # lets install.bat stop it
        f.write(str(os.getpid()))
    st_path = os.path.join(state_dir, HISTORY_STATE)
    prev = previous_run_time(state_dir)
    mlog(state_dir, f"started (pid {os.getpid()}): reading {data_dir}: play stamps every {cycle:g}s, "
                    f"alignments and slots every {cycle * CHANGE_EVERY:g}s, the rest every "
                    f"{cycle * CHANGE_EVERY * SLOW_EVERY:g}s"
                    + (f"; last change check {prev:%Y-%m-%d %H:%M:%S}" if prev else ""))
    if os.path.exists(os.path.join(state_dir, EVENTS)):
        try:   # so an update's new layout shows without waiting for a change
            write_history(state_dir)
        except (OSError, ValueError) as ex:
            mlog(state_dir, f"could not rebuild history.txt: {ex}")
    playlog = PlayLog(state_dir, data_dir)
    slots = Slots(state_dir, media_dir, data_dir)
    p_plays, p_changes, p_slots = (Part(state_dir, n) for n in ("plays", "changes", "slots"))
    try:
        write_plays_txt(out_of(state_dir))
    except (OSError, ValueError) as ex:
        mlog(state_dir, f"could not write plays.txt: {ex}")
    st = load_json(st_path) or {}
    if st.get("interval") != cycle * CHANGE_EVERY:   # shown in history.txt's intro
        st["interval"] = cycle * CHANGE_EVERY
        write_json(st_path, st)
    last_beat, n = time.monotonic(), 0
    while True:
        began = time.monotonic()
        _BYTES.clear()   # this cycle reads each table once, whichever parts use it
        now = datetime.datetime.now().replace(microsecond=0)
        changes_now = n % CHANGE_EVERY == 0
        slow_now = n % (CHANGE_EVERY * SLOW_EVERY) == 0
        # Plays first, on their own: nothing else can stop them.
        try:
            errs = playlog.tick(dict(PLAY_TABLES, **(PLAY_SLOW if slow_now else {})))
            if errs:
                p_plays.failed("; ".join(f"{t}: {e}" for t, e in errs.items()))
            else:
                p_plays.ok()
        except Exception as ex:
            p_plays.failed(f"{type(ex).__name__}: {ex}")
        if changes_now:
            try:
                poll(data_dir, state_dir, prev, tables=ALL_TABLES if slow_now else FAST_TABLES)
                prev = now
                st = load_json(st_path) or {}
                st["last_poll"] = now.isoformat()
                write_json(st_path, st)
                p_changes.ok()
            except Exception as ex:   # share hiccup, file mid-write: try again next check
                p_changes.failed(f"{type(ex).__name__}: {ex}")
            try:   # the slots on air: were their files opened?
                evs = slots.tick()
                if evs:
                    add_events(state_dir, evs)
                if slots.aired:
                    aired, slots.aired = slots.aired, []
                    playlog.add(aired)
                p_slots.ok()
            except Exception as ex:
                p_slots.failed(f"{type(ex).__name__}: {ex}")
        if time.monotonic() - last_beat >= 3600:
            mlog(state_dir, f"alive: {playlog.total} play(s) logged since start; "
                            + ", ".join(p.status() for p in (p_plays, p_changes, p_slots)))
            last_beat = time.monotonic()
        n += 1
        time.sleep(max(1.0, cycle - (time.monotonic() - began)))


def append_log(state_dir, text):
    os.makedirs(state_dir, exist_ok=True)
    with open(os.path.join(out_of(state_dir), "changes.log"), "a", encoding="utf-8") as f:
        f.write(text + "\n\n")


def load_settings():
    """settings.json next to this file (written by install.bat), or {}."""
    try:
        with open(SETTINGS, "r", encoding="utf-8") as f:
            s = json.load(f)
        return s if isinstance(s, dict) else {}
    except (OSError, ValueError):
        return {}


def cmd_report(out, day, hour=None):
    """One day (or hour) of plays at a glance."""
    import csv
    path = plays_file(out, day)
    if not os.path.exists(path):
        raise SystemExit(f"No plays logged for {day}: {path}")
    with open(path, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    hours = [hour] if hour is not None else sorted({int(r["adr_time"][11:13]) for r in rows})
    for h in hours:
        hr = [r for r in rows if int(r["adr_time"][11:13]) == h]
        music = [r for r in hr if r["kind"] == "music"]
        print(f"== {day} {h:02d}h: {len(hr)} plays, {len(music)} from the music library")
        for r in sorted(hr, key=lambda r: r["adr_time"]):
            print(f"   {r['adr_time'][11:23]}  {r['kind']:6} {r['file']}")
        # songs from the library after the hour's opening minutes = the playlist was on air
        late = [r for r in music if r["adr_time"][14:16] >= "05"]
        if len(late) >= 3:
            print(f"   -> {len(late)} library songs after :05: the auto-play playlist filled this hour")


def main():
    settings = load_settings()
    data_dir = settings.get("data") or DATA_DIR
    out_dir = settings.get("out") or DEFAULT_OUT
    media_dir = settings.get("media") or MEDIA_DIR
    ap = argparse.ArgumentParser(description="Read-only monitor for ADR: plays, slots on air, "
                                             "changes and logins.")
    ap.add_argument("command", nargs="?", choices=["run", "report", "rebuild"],
                    help="run: keep watching (what the scheduled task does); report DATE [HOUR]: "
                         "a day's plays; rebuild: history.txt and the events CSVs again from "
                         "events.jsonl; without a command: one check, then exit")
    ap.add_argument("args", nargs="*", help="for report: DATE (YYYY-MM-DD) [HOUR]")
    ap.add_argument("--data", default=data_dir, help=f"ADR DATA dir (default: {data_dir})")
    ap.add_argument("--media", default=media_dir,
                    help=f"ADR's MP3 folders, C:\\RADIO on Emissão (default: {media_dir})")
    ap.add_argument("--out", default=out_dir, help=f"output folder (default: {out_dir})")
    ap.add_argument("--interval", type=float, default=float(settings.get("interval") or CYCLE),
                    help=f"seconds between play-stamp reads with run (default: {CYCLE}; "
                         f"alignments every {CHANGE_EVERY}x, the rest every {CHANGE_EVERY * SLOW_EVERY}x)")
    ap.add_argument("--once", action="store_true", help="one check, then exit (the default)")
    ap.add_argument("--baseline", action="store_true", help="record a snapshot without diffing")
    ap.add_argument("--dry-run", action="store_true",
                    help="compare every table with its snapshot, report, change nothing")
    args = ap.parse_args()
    state_dir = os.path.join(args.out, "state")

    try:  # so Portuguese names (Gestão, Produção) render on a cp1252 console
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    if args.command == "report":
        if not args.args:
            raise SystemExit("report needs a date: report 2026-12-18 [HOUR]")
        cmd_report(args.out, datetime.date.fromisoformat(args.args[0]),
                   int(args.args[1]) if len(args.args) > 1 else None)
        return
    if args.command == "rebuild":
        try:
            spans = session_spans(read_table(os.path.join(args.data, SESSION_TABLE), "Id")[1])
            print(f"names guessed again: {recheck_guesses(state_dir, spans)} changed")
        except OSError as ex:
            print(f"could not read ADR's sessions ({ex}): names left as they were")
        n, days = rebuild_outputs(state_dir)
        write_plays_txt(args.out)
        print(f"history.txt, plays.txt and {days} days of events CSVs rebuilt from {n} events")
        return
    try:
        if args.command == "run" and not (args.once or args.baseline or args.dry_run):
            watch(args.data, state_dir, args.interval, args.media)
            return
        if args.baseline or args.dry_run:
            ok, _ = run(args.data, state_dir, args.baseline, args.dry_run)
            if args.baseline and ok:
                write_json(os.path.join(state_dir, SEEN), table_sums(args.data))
        else:
            ok = True
            os.makedirs(state_dir, exist_ok=True)
            errs = PlayLog(state_dir, args.data).tick(dict(PLAY_TABLES, **PLAY_SLOW))
            for t, e in errs.items():
                print(f"ERROR reading {t}: {e}")
                ok = False
            try:
                poll(args.data, state_dir, previous_run_time(state_dir))
            except OSError as ex:
                print(f"ERROR: {ex}")
                ok = False
    except Exception:
        # Under the scheduled task there's no console: leave the error in changes.log.
        now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        text = f"===== ADR monitor report  {now} =====\nCRASH:\n{traceback.format_exc()}"
        print(text)
        try:
            append_log(state_dir, text)
        except OSError:
            pass
        sys.exit(1)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
