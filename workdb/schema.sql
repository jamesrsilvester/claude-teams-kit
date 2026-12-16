-- WAL mode and busy_timeout are per connection settings: wq.py sets them on
-- every connect (PRAGMA journal_mode=WAL; PRAGMA busy_timeout=5000).

-- items: queue rows and asks in one table (kind = 'row' or 'ask').
CREATE TABLE IF NOT EXISTS items (
    id            INTEGER PRIMARY KEY,
    kind          TEXT    NOT NULL DEFAULT 'row' CHECK (kind IN ('row', 'ask')),
    team          TEXT    NOT NULL,               -- the queue it belongs to
    row_no        INTEGER,                        -- the row number when it is a whole number
    row_label     TEXT,                           -- the number cell as written ('12', 'A1', '7a')
    row_seq       INTEGER NOT NULL DEFAULT 1,     -- 2 for the second row with the same label, and so on
    owner         TEXT    NOT NULL,               -- who must act; the team for rows
    title         TEXT    NOT NULL DEFAULT '',    -- plain title
    item_text     TEXT    NOT NULL DEFAULT '',    -- the item text
    approved_by   TEXT,
    brief         TEXT,
    status_text   TEXT,                           -- the Status text as written
    status_state  TEXT,                           -- the state status_text was read as (NULL: unread)
    row_raw       TEXT,                           -- the row line, only when its cells don't rebuild it
    in_file       INTEGER NOT NULL DEFAULT 0 CHECK (in_file IN (0, 1)),  -- 1 while the queue file has it
    source_file   TEXT,                           -- asks: the file the ask came from
    sender        TEXT,
    written       INTEGER,                        -- asks: when it was written (the file's time); created is when it entered the database
    status_moved  INTEGER NOT NULL DEFAULT 0 CHECK (status_moved IN (0, 1)),  -- 1 once wq moved the row since its Status was read
    machine       INTEGER NOT NULL DEFAULT 0 CHECK (machine IN (0, 1)),
    state         TEXT    NOT NULL DEFAULT 'ready'
                  CHECK (state IN ('ready', 'in_progress', 'blocked', 'parked',
                                   'done', 'failed', 'dropped')),
    due           INTEGER,
    wait_until    INTEGER,                        -- for your own use; no command sets it
    held_by       TEXT,
    lease_until   INTEGER,
    attempts      INTEGER NOT NULL DEFAULT 0,
    max_attempts  INTEGER NOT NULL DEFAULT 3,     -- retries after the first try (10, 20, 40 min)
    next_try      INTEGER,
    last_error    TEXT,
    close_how     TEXT    CHECK (close_how IS NULL OR
                                 close_how IN ('acted', 'superseded', 'dropped')),
    close_ref     TEXT,
    created       INTEGER NOT NULL,
    updated       INTEGER NOT NULL,
    closed        INTEGER,
    -- What holds a blocked item, and which kind of clock when that is a clock. An import fills it only where the gate reads plainly,
    -- so the database takes NULLs. Cleared when the item leaves blocked. Never in status_text.
    hold_kind     TEXT    CHECK (hold_kind IS NULL OR
                                 hold_kind IN ('work', 'boss', 'clock', 'order', 'machine', 'sleep')),
    hold_clock    TEXT    CHECK (hold_clock IS NULL OR
                                 hold_clock IN ('window', 'proof', 'rhythm', 'boss_date', 'outside')),
    hold_reason   TEXT,
    -- an item in progress always has a holder; no lease (NULL) means a standing
    -- row read from a queue file: listed as standing, never as lapsed
    CHECK (state <> 'in_progress' OR held_by IS NOT NULL),
    -- only asks have a closing state, and it always names a reference or reason
    CHECK (close_how IS NULL OR (kind = 'ask' AND close_ref IS NOT NULL AND length(trim(close_ref)) > 0)),
    -- a closed ask always has its closing state
    CHECK (kind <> 'ask' OR state NOT IN ('done', 'dropped') OR close_how IS NOT NULL),
    -- an ask always has a due time, or it could never show as overdue
    CHECK (kind <> 'ask' OR due IS NOT NULL),
    -- a clock kind only on a clock hold
    CHECK (hold_clock IS NULL OR coalesce(hold_kind, '') = 'clock'),
    -- asks have no row number; rows always have a label
    CHECK ((kind = 'ask' AND row_no IS NULL AND row_label IS NULL) OR
           (kind = 'row' AND row_label IS NOT NULL AND length(trim(row_label)) > 0))
);

CREATE UNIQUE INDEX IF NOT EXISTS items_team_row ON items (team, row_no, row_seq) WHERE row_no IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS items_team_label ON items (team, row_label, row_seq) WHERE row_label IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS items_ask_source_owner ON items (source_file, owner) WHERE kind = 'ask' AND source_file IS NOT NULL;
CREATE INDEX IF NOT EXISTS items_state ON items (state);
CREATE INDEX IF NOT EXISTS items_owner ON items (owner, state);

-- gates: what a blocked item waits for. An item opens only when every
-- gate it holds now (released IS NULL) is met. Gates from an earlier block
-- keep their row, with released set, and never count again.
CREATE TABLE IF NOT EXISTS gates (
    id        INTEGER PRIMARY KEY,
    item_id   INTEGER NOT NULL REFERENCES items (id),
    pos       INTEGER NOT NULL DEFAULT 1,       -- order as written
    kind      TEXT    NOT NULL CHECK (kind IN ('time', 'file', 'merge', 'row', 'boss', 'launch', 'prose')),
    arg       TEXT,
    text      TEXT,                             -- the gate as written (the tag part, or the prose)
    due       INTEGER NOT NULL,                 -- when the wait is overdue
    after     INTEGER,                          -- file gates: the file must change after this
    met_at    INTEGER,                          -- set when the gate pass opens the item
    proof     TEXT,                             -- JSON proof it was met
    created   INTEGER NOT NULL,
    released  INTEGER,                          -- the item left blocked; this gate no longer counts
    CHECK (kind IN ('boss', 'prose') OR arg IS NOT NULL)
);

CREATE INDEX IF NOT EXISTS gates_item ON gates (item_id, released);

-- A blocked item always holds at least one gate. The gate rows go in first,
-- in the same transaction, then the state.
CREATE TRIGGER IF NOT EXISTS items_blocked_needs_gate AFTER UPDATE OF state ON items
WHEN NEW.state = 'blocked' AND NOT EXISTS
     (SELECT 1 FROM gates WHERE item_id = NEW.id AND released IS NULL)
BEGIN
    SELECT RAISE(ABORT, 'a blocked item needs at least one gate');
END;

CREATE TRIGGER IF NOT EXISTS items_blocked_needs_gate_ins AFTER INSERT ON items
WHEN NEW.state = 'blocked'
BEGIN
    SELECT RAISE(ABORT, 'a blocked item needs at least one gate (insert it unblocked, add gates, then block)');
END;

-- inbox: asks that land in a team's Inbox before they become a row.
CREATE TABLE IF NOT EXISTS inbox (
    id          INTEGER PRIMARY KEY,
    to_team     TEXT    NOT NULL,
    from_team   TEXT    NOT NULL,
    created     INTEGER NOT NULL,
    text        TEXT    NOT NULL,
    state       TEXT    NOT NULL DEFAULT 'new' CHECK (state IN ('new', 'moved', 'closed')),
    moved_item  INTEGER REFERENCES items (id),
    close_how   TEXT    CHECK (close_how IS NULL OR
                               close_how IN ('acted', 'superseded', 'dropped', 'read')),
    close_ref   TEXT,
    updated     INTEGER NOT NULL,
    closed      INTEGER,
    line_raw    TEXT,                           -- the bullet line as written in the queue file
    line_state  TEXT,                           -- the state line_raw was read as
    bkey        TEXT,                           -- the bullet with strikes and 'moved to row' taken out
    bseq        INTEGER NOT NULL DEFAULT 1,     -- 2 for the second bullet with the same key
    in_file     INTEGER NOT NULL DEFAULT 0 CHECK (in_file IN (0, 1)),
    read_at     TEXT,                           -- a note read under rule 2: when, ISO with its offset (NULL: not read, or its time unreadable)
    CHECK (state <> 'moved' OR moved_item IS NOT NULL),
    CHECK (state <> 'closed' OR
           (close_how IS NOT NULL AND close_ref IS NOT NULL AND length(trim(close_ref)) > 0))
);

CREATE INDEX IF NOT EXISTS inbox_state ON inbox (state, to_team);
CREATE UNIQUE INDEX IF NOT EXISTS inbox_key ON inbox (to_team, bkey, bseq) WHERE bkey IS NOT NULL;

-- events: one row per change, never edited, never deleted.
CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          INTEGER NOT NULL,
    who         TEXT    NOT NULL CHECK (length(trim(who)) > 0),
    action      TEXT    NOT NULL,
    item_id     INTEGER REFERENCES items (id),
    inbox_id    INTEGER REFERENCES inbox (id),
    from_state  TEXT,
    to_state    TEXT,
    why         TEXT,
    proof       TEXT,                             -- JSON: gate proof, retry times, etc.
    CHECK (item_id IS NOT NULL OR inbox_id IS NOT NULL)
);

CREATE INDEX IF NOT EXISTS events_item ON events (item_id, id);
CREATE INDEX IF NOT EXISTS events_inbox ON events (inbox_id, id);

CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
BEGIN
    SELECT RAISE(ABORT, 'events are append-only: UPDATE refused');
END;

CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
BEGIN
    SELECT RAISE(ABORT, 'events are append-only: DELETE refused');
END;

-- INSERT OR REPLACE deletes without firing DELETE triggers (recursive triggers
-- are off), so refuse any insert that reuses an existing id.
CREATE TRIGGER IF NOT EXISTS events_no_replace BEFORE INSERT ON events
WHEN NEW.id IS NOT NULL AND EXISTS (SELECT 1 FROM events WHERE id = NEW.id)
BEGIN
    SELECT RAISE(ABORT, 'events are append-only: id reuse refused');
END;

-- runs: job heartbeats, for your own use; no wq command writes it.
CREATE TABLE IF NOT EXISTS runs (
    job               TEXT PRIMARY KEY,
    last_start        INTEGER,
    last_finish       INTEGER,
    expected_interval INTEGER                     -- seconds
);

-- The importer's layout of each queue file: every line in order. A row line
-- points at its item, an Inbox bullet at its inbox entry; every other line is
-- kept as written. Rewritten whole on each import of that file; no events.
CREATE TABLE IF NOT EXISTS doc_lines (
    team      TEXT    NOT NULL,
    pos       INTEGER NOT NULL,
    kind      TEXT    NOT NULL CHECK (kind IN ('text', 'row', 'inbox')),
    text      TEXT,
    item_id   INTEGER REFERENCES items (id),
    inbox_id  INTEGER REFERENCES inbox (id),
    PRIMARY KEY (team, pos),
    CHECK ((kind = 'text' AND text IS NOT NULL) OR (kind = 'row' AND item_id IS NOT NULL) OR
           (kind = 'inbox' AND inbox_id IS NOT NULL))
);

-- One row per imported queue file.
CREATE TABLE IF NOT EXISTS docs (
    team      TEXT PRIMARY KEY,
    path      TEXT    NOT NULL,
    sha256    TEXT    NOT NULL,
    bytes     INTEGER NOT NULL,
    imported  INTEGER NOT NULL
);

-- What the importer read but could not map: never guessed, never dropped.
-- A row here is not an item; its line stays in doc_lines as written.
CREATE TABLE IF NOT EXISTS unread (
    id          INTEGER PRIMARY KEY,
    source      TEXT    NOT NULL CHECK (source IN ('row', 'ask')),
    team        TEXT,
    ref         TEXT    NOT NULL,                 -- team:label~seq, or the file name
    text        TEXT,
    why         TEXT    NOT NULL,
    first_seen  INTEGER NOT NULL,
    last_seen   INTEGER NOT NULL,
    UNIQUE (source, ref)
);

-- Settings the importer records, such as the notes folder it read.
CREATE TABLE IF NOT EXISTS meta (
    key    TEXT PRIMARY KEY,
    value  TEXT
);

-- What waits on the boss (asks), their standing grants, and launches waiting on a read. Ids are text with a
-- prefix and a sequence number (a-1, g-1, l-1), numbered by wq in the write
-- transaction. Times are ISO text with their offset.

CREATE TABLE IF NOT EXISTS asks (
    id              TEXT PRIMARY KEY
                    CHECK (id GLOB 'a-[1-9]*' AND substr(id, 3) NOT GLOB '*[^0-9]*'),
    kind            TEXT NOT NULL
                    CHECK (kind IN ('decision', 'merge', 'gated', 'ack', 'launch_read')),
    owner_team      TEXT NOT NULL,                  -- the team that owns the ask
    title           TEXT NOT NULL DEFAULT '',       -- in plain words
    source          TEXT,                           -- a file, a change link or a record
    filed_at        TEXT,                           -- when the team filed it
    asked_at        TEXT,                           -- when the COS put it to them
    state           TEXT NOT NULL DEFAULT 'filed'
                    CHECK (state IN ('filed', 'open', 'asked', 'answered', 'skipped',
                                     'held', 'withdrawn')),
    until_at        TEXT,                           -- skipped or held: until when
    until_words     TEXT,                           -- held: the condition in words
    proposed_words  TEXT,                           -- the words put to them
    boss_words       TEXT,                           -- their words as typed, typos included
    how             TEXT CHECK (how IS NULL OR how IN ('typed', 'relayed')),
    record_file     TEXT,
    card_id         TEXT,                           -- when it came from a decision card
    team_ask_file   TEXT,                           -- the team's ask it answers
    answered_at     TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS asks_state ON asks (state, owner_team);

-- One ask can hold many rows. row_label is the row's number cell as written
-- ('12', 'A1', '7a'), as in items.row_label.
CREATE TABLE IF NOT EXISTS ask_holds (
    ask_id     TEXT NOT NULL REFERENCES asks (id),
    team       TEXT NOT NULL,
    row_label  TEXT NOT NULL CHECK (length(trim(row_label)) > 0),
    PRIMARY KEY (ask_id, team, row_label)
);

CREATE INDEX IF NOT EXISTS ask_holds_row ON ask_holds (team, row_label);

-- grants: their standing grants, one row each. review_at is typed_at + 30 days
-- unless given (wq fills it in); the 30-day review is a query on it.
CREATE TABLE IF NOT EXISTS grants (
    id               TEXT PRIMARY KEY
                     CHECK (id GLOB 'g-[1-9]*' AND substr(id, 3) NOT GLOB '*[^0-9]*'),
    class            TEXT NOT NULL,                 -- what the grant covers
    boss_words        TEXT NOT NULL,
    typed_at         TEXT NOT NULL,                 -- ISO with the offset of the zone it was typed in
    typed_zone       TEXT,                          -- that zone, as ET or PT
    record_file      TEXT,
    state            TEXT NOT NULL DEFAULT 'active'
                     CHECK (state IN ('active', 'narrowed', 'superseded', 'withdrawn', 'ended')),
    supersedes       TEXT REFERENCES grants (id),   -- the grant it narrowed or superseded
    review_at        TEXT NOT NULL,
    old_list_no      TEXT,                          -- its number in an older list
    old_findings_no  TEXT,
    granted_by_ask   TEXT REFERENCES asks (id),
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS grants_review ON grants (state, review_at);

-- launches: one row per change a person can see, waiting on Data's read.
CREATE TABLE IF NOT EXISTS launches (
    id              TEXT PRIMARY KEY
                    CHECK (id GLOB 'l-[1-9]*' AND substr(id, 3) NOT GLOB '*[^0-9]*'),
    change_ref      TEXT NOT NULL,
    link            TEXT,
    team            TEXT NOT NULL,
    merged_at       TEXT,
    measure_counts  TEXT,                           -- the measure: what counts
    works_if        TEXT,                           -- the measure: works if
    read_rule       TEXT,                           -- a rule such as 'merge+14d'
    read_at         TEXT,                           -- the read date
    test_side       TEXT,
    state           TEXT NOT NULL DEFAULT 'waiting'
                    CHECK (state IN ('waiting', 'read', 'too_few', 'flagged', 'none')),
    next_read_at    TEXT,                           -- too_few: the next read date
    read_file       TEXT,                           -- Data's read file
    read_ask_id     TEXT REFERENCES asks (id),      -- the ask its read becomes
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS launches_state ON launches (state, read_at);

-- Every change to the four tables above: never edited, never deleted. events can't hold these: its targets are integer
-- item and inbox ids. tbl and ref_id name the row ('table' is a reserved word).
CREATE TABLE IF NOT EXISTS boss_events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    tbl          TEXT NOT NULL CHECK (tbl IN ('asks', 'ask_holds', 'grants', 'launches')),
    ref_id       TEXT NOT NULL,                     -- a-<n>, g-<n> or l-<n>
    at           TEXT NOT NULL,
    who          TEXT NOT NULL CHECK (length(trim(who)) > 0),
    what         TEXT NOT NULL,
    before_json  TEXT,                              -- the row before (NULL on insert)
    after_json   TEXT                               -- the row after (NULL on delete)
);

CREATE INDEX IF NOT EXISTS boss_events_ref ON boss_events (tbl, ref_id, id);

CREATE TRIGGER IF NOT EXISTS boss_events_no_update BEFORE UPDATE ON boss_events
BEGIN
    SELECT RAISE(ABORT, 'boss_events are append-only: UPDATE refused');
END;

CREATE TRIGGER IF NOT EXISTS boss_events_no_delete BEFORE DELETE ON boss_events
BEGIN
    SELECT RAISE(ABORT, 'boss_events are append-only: DELETE refused');
END;

CREATE TRIGGER IF NOT EXISTS boss_events_no_replace BEFORE INSERT ON boss_events
WHEN NEW.id IS NOT NULL AND EXISTS (SELECT 1 FROM boss_events WHERE id = NEW.id)
BEGIN
    SELECT RAISE(ABORT, 'boss_events are append-only: id reuse refused');
END;
