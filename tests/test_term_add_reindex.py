"""Adding a term no longer builds the whole term index again (Nov 2026).

The index holds every term of every active termbase, each with its search
patterns compiled. After adding ONE term it was built again from nothing:
5.8 s frozen with 41,690 terms active, and as long again when the term went
into a second termbase. The quick-add shortcut did put the new term into the
index by hand, and then restarted the look-ahead worker, which built the
whole index anyway.

Now only the added term is read (_reindex_terms). Whatever it does must end
in exactly the index a full build would give, so most tests compare the two.
"""

from __future__ import annotations

import os
import sys
import threading
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from modules.database_manager import DatabaseManager
from modules.main_window.match_prefetch import MatchPrefetchMixin
from modules.main_window.termbases import TermbasesMixin
from modules.termbase_manager import TermbaseManager

PROJECT = 42
CODES = {"Dutch": "nl", "English": "en"}
SEGMENT = SimpleNamespace(id=1, source="De rotorkamer heeft een tweede doorstroomopening.")


class Window(TermbasesMixin, MatchPrefetchMixin):
    """Only what building and updating the index touch."""

    def __init__(self, db, mgr):
        self.db_manager, self.termbase_mgr = db, mgr
        self.current_project = SimpleNamespace(id=PROJECT, source_lang="Dutch", target_lang="English",
                                               segments=[SEGMENT])
        self.enable_termbase_matching = True
        self.termbase_index, self.termbase_index_lock = [], threading.Lock()
        self.termbase_index_generation = 0
        self._termbase_index_built = False
        self.termbase_cache, self.termbase_cache_lock = {}, threading.Lock()
        self.translation_matches_cache, self.translation_matches_cache_lock = {}, threading.Lock()
        self.termbase_batch_stop_event = threading.Event()
        self.termbase_batch_worker_thread = None
        self.logged, self.loads, self.status, self.termlens = [], [], [], []

    def log(self, message):
        self.logged.append(message)

    def _convert_language_to_code(self, name):
        return CODES.get(name, (name or "").lower())

    def _load_index_entries(self, term_ids=None):
        entries = super()._load_index_entries(term_ids)
        self.loads.append((None if term_ids is None else list(term_ids), len(entries)))
        return entries

    def full_builds(self):
        return sum(1 for line in self.logged if "Built termbase index" in line)

    # --- what the quick-add shortcut touches besides the index
    def _termbase_batch_worker_run(self, segments):
        pass

    def reverse_invisible_replacements(self, text):
        return text

    def statusBar(self):
        return SimpleNamespace(showMessage=lambda text, ms=0: self.status.append(text))

    def _detect_and_merge_synonyms(self, *args, **kwargs):
        return "keep_both", set()

    def _play_sound_effect(self, name):
        pass

    def _update_both_termlens(self, source, terms, nt, hint=None):
        self.termlens.append(sorted(t["source_term"] for t in terms))

    def highlight_source_with_termbase(self, row, source, terms):
        return True

    def find_nt_matches_in_source(self, source):
        return []

    def _get_termbase_status_hint(self):
        return None


@pytest.fixture
def db(tmp_path):
    d = DatabaseManager(db_path=str(tmp_path / "t.db"), log_callback=lambda *a, **k: None)
    d.connect()
    yield d
    d.close()


@pytest.fixture
def mgr(db):
    return TermbaseManager(db, log_callback=lambda *a, **k: None)


def termbase(mgr, name, source="nl", target="en", active=True, project=False):
    tb = mgr.create_termbase(name, source, target, project_id=None, is_global=True)
    if active:
        mgr.activate_termbase(tb, PROJECT)
    if project:
        mgr.set_termbase_priority(tb, PROJECT, 1)
    return tb


@pytest.fixture
def win(db, mgr):
    """A built index over two active termbases with a few terms."""
    w = Window(db, mgr)
    w.tb = termbase(mgr, "BRANTS", project=True)
    w.other = termbase(mgr, "PATENTS")
    mgr.add_term(w.tb, "rotorkamer", "rotor chamber", source_lang="nl", target_lang="en")
    mgr.add_term(w.tb, "additief", "additive", source_lang="nl", target_lang="en")
    mgr.add_term(w.other, "vloeibaar medium", "liquid medium", source_lang="nl", target_lang="en")
    w._build_termbase_index()
    w.logged.clear()
    w.loads.clear()
    return w


def comparable(index):
    """An index as plain data, so two of them can be compared."""
    def plain(value):
        if hasattr(value, "pattern"):
            return value.pattern
        if isinstance(value, (list, tuple)):
            return [plain(v) for v in value]
        return value
    return sorted(({k: plain(v) for k, v in e.items()} for e in index), key=lambda e: e["term_id"])


def assert_equals_a_full_build(win):
    incremental = comparable(win.termbase_index)
    lengths = [len(e["source_term_lower"]) for e in win.termbase_index]
    assert lengths == sorted(lengths, reverse=True)          # longest first, as a build leaves it
    fresh = Window(win.db_manager, win.termbase_mgr)
    fresh._build_termbase_index()
    assert incremental == comparable(fresh.termbase_index)


def sources(win):
    return sorted(e["source_term"] for e in win.termbase_index)


# --- one added term ---------------------------------------------------------

def test_an_added_term_is_the_only_one_read(win, mgr):
    new = mgr.add_term(win.tb, "tweede doorstroomopening", "second flow opening", source_lang="nl", target_lang="en")
    win._reindex_terms([new])
    assert win.loads == [([new], 1)]                          # one row, not all of them
    assert win.full_builds() == 0
    assert "tweede doorstroomopening" in sources(win)
    assert_equals_a_full_build(win)


def test_what_was_worked_out_from_the_old_terms_goes(win, mgr):
    win.termbase_cache[1] = {"old": True}
    generation = win.termbase_index_generation
    new = mgr.add_term(win.tb, "shearzone", "shear zone", source_lang="nl", target_lang="en")
    win._reindex_terms([new])
    assert win.termbase_cache == {}
    assert win.termbase_index_generation == generation + 1    # the look-ahead highlighting keys on this


def test_the_file_watcher_sees_nothing_left_to_do(win, mgr):
    """Else it would build the whole index two seconds after every add."""
    new = mgr.add_term(win.tb, "shearzone", "shear zone", source_lang="nl", target_lang="en")
    win._reindex_terms([new])
    assert win._termbase_db_last_snapshot == win._snapshot_termbase_db_state()


def test_a_term_with_synonyms_and_abbreviations(win, mgr):
    new = mgr.add_term(win.tb, "gaschromatografie", "gas chromatography", source_lang="nl", target_lang="en",
                       source_abbreviation="GC|G.C.", target_abbreviation="GC", definition="a method",
                       is_nontranslatable=True)
    mgr.add_synonym(new, "gaschromatografische analyse", language="source")
    mgr.add_synonym(new, "GC analysis", language="target")
    win._reindex_terms([new])
    entry = next(e for e in win.termbase_index if e["term_id"] == new)
    assert entry["source_synonyms"] == ["gaschromatografische analyse"]
    assert entry["target_synonyms"] == ["GC analysis"]
    assert [v[0] for v in entry["abbreviation_variants"]] == ["GC", "G.C."]
    assert entry["is_nontranslatable"] is True
    assert_equals_a_full_build(win)


def test_a_termbase_in_the_other_direction_is_turned_round(win, mgr):
    reverse = termbase(mgr, "EN-NL", source="en", target="nl")
    win._build_termbase_index()
    new = mgr.add_term(reverse, "mixing time", "mengtijd", source_lang="en", target_lang="nl")
    win._reindex_terms([new])
    entry = next(e for e in win.termbase_index if e["term_id"] == new)
    assert (entry["source_term"], entry["target_term"]) == ("mengtijd", "mixing time")
    assert_equals_a_full_build(win)


def test_one_term_into_two_termbases_is_one_update(win, mgr):
    a = mgr.add_term(win.tb, "mengtijd", "mixing time", source_lang="nl", target_lang="en")
    b = mgr.add_term(win.other, "mengtijd", "mixing time", source_lang="nl", target_lang="en")
    win._reindex_terms([a, b])
    assert win.loads == [([a, b], 2)] and win.full_builds() == 0
    assert_equals_a_full_build(win)


def test_a_term_in_a_termbase_that_is_not_active_stays_out(win, mgr):
    inactive = termbase(mgr, "OLD", active=False)
    win._build_termbase_index()
    new = mgr.add_term(inactive, "verouderd", "obsolete", source_lang="nl", target_lang="en")
    win._reindex_terms([new])
    assert "verouderd" not in sources(win)
    assert_equals_a_full_build(win)


def test_a_changed_term_replaces_its_old_entry(win, mgr, db):
    term = next(e["term_id"] for e in win.termbase_index if e["source_term"] == "additief")
    db.cursor.execute("UPDATE termbase_terms SET target_term = 'admixture' WHERE id = ?", (term,))
    db.connection.commit()
    win._reindex_terms([term])
    assert [e["target_term"] for e in win.termbase_index if e["term_id"] == term] == ["admixture"]
    assert win.full_builds() == 0
    assert_equals_a_full_build(win)


def test_nothing_to_do(win):
    before = list(win.termbase_index)
    for ids in ([], None, [0], [None]):
        win._reindex_terms(ids)
    assert win.termbase_index == before and win.loads == [] and win.logged == []


# --- when only a full build is safe ----------------------------------------

def test_no_index_yet_builds_it(db, mgr):
    w = Window(db, mgr)
    tb = termbase(mgr, "BRANTS")
    new = mgr.add_term(tb, "rotorkamer", "rotor chamber", source_lang="nl", target_lang="en")
    w._reindex_terms([new])
    assert w.full_builds() == 1 and sources(w) == ["rotorkamer"]


def test_a_term_added_by_another_program_is_taken_in_too(win, mgr):
    """Trados shares this database. On 28 Nov 2026 one term added there made
    the next add here read all 41,819 terms: 5.4 s frozen."""
    outside = mgr.add_term(win.other, "cilindrische paal", "cylindrical pile", source_lang="nl", target_lang="en")
    ours = mgr.add_term(win.tb, "shearzone", "shear zone", source_lang="nl", target_lang="en")
    win._reindex_terms([ours])
    assert win.full_builds() == 0
    assert win.loads == [([outside, ours], 2)]
    assert {"cilindrische paal", "shearzone"} <= set(sources(win))
    assert_equals_a_full_build(win)


def test_a_term_changed_by_another_program_is_taken_in_too(win, mgr, db):
    term = next(e["term_id"] for e in win.termbase_index if e["source_term"] == "additief")
    db.cursor.execute("UPDATE termbase_terms SET target_term = 'admixture', "
                      "modified_date = '2099-01-01 00:00:00' WHERE id = ?", (term,))
    db.connection.commit()
    ours = mgr.add_term(win.tb, "shearzone", "shear zone", source_lang="nl", target_lang="en")
    win._reindex_terms([ours])
    assert win.full_builds() == 0
    assert [e["target_term"] for e in win.termbase_index if e["term_id"] == term] == ["admixture"]
    assert_equals_a_full_build(win)


def test_a_deleted_term_goes_by_a_full_build(win, mgr):
    term = next(e["term_id"] for e in win.termbase_index if e["source_term"] == "additief")
    mgr.delete_term(term)
    win._reindex_terms([term])
    assert win.full_builds() == 1 and "additief" not in sources(win)


def test_a_term_deleted_elsewhere_is_not_hidden_by_one_added_elsewhere(win, mgr):
    """One gone and one new leave the count as it was; the deleted term
    must still leave the index."""
    term = next(e["term_id"] for e in win.termbase_index if e["source_term"] == "additief")
    mgr.delete_term(term)
    mgr.add_term(win.other, "van buiten", "from outside", source_lang="nl", target_lang="en")
    ours = mgr.add_term(win.tb, "shearzone", "shear zone", source_lang="nl", target_lang="en")
    win._reindex_terms([ours])
    assert win.full_builds() == 1
    assert "additief" not in sources(win) and {"van buiten", "shearzone"} <= set(sources(win))
    assert_equals_a_full_build(win)


def test_a_new_termbase_since_the_last_build(win, mgr):
    tb = termbase(mgr, "NEW")
    new = mgr.add_term(tb, "nieuw", "new", source_lang="nl", target_lang="en")
    win._reindex_terms([new])
    assert win.full_builds() == 1 and "nieuw" in sources(win)


def test_a_term_that_cannot_be_read_falls_back_to_a_full_build(win, mgr, monkeypatch):
    new = mgr.add_term(win.tb, "shearzone", "shear zone", source_lang="nl", target_lang="en")
    real = Window._load_index_entries

    def only_whole(self, term_ids=None):
        if term_ids is not None:
            raise RuntimeError("database is locked")
        return real(self, term_ids)

    monkeypatch.setattr(Window, "_load_index_entries", only_whole)
    win._reindex_terms([new])
    assert any("database is locked" in line for line in win.logged)
    assert win.full_builds() == 1 and "shearzone" in sources(win)


def test_a_database_that_cannot_be_read_at_all_leaves_the_index_as_it_was(win, mgr, monkeypatch):
    new = mgr.add_term(win.tb, "shearzone", "shear zone", source_lang="nl", target_lang="en")
    before, generation = list(win.termbase_index), win.termbase_index_generation
    win.termbase_cache[1] = {"kept": True}

    def broken(self, term_ids=None):
        raise RuntimeError("disk I/O error")

    monkeypatch.setattr(Window, "_load_index_entries", broken)
    win._reindex_terms([new])                                 # must not raise
    assert win.termbase_index == before and win.termbase_index_generation == generation
    assert win.termbase_cache == {1: {"kept": True}}
    assert any("Failed to build termbase index" in line for line in win.logged)


def test_too_many_terms_at_once_is_a_full_build(win, mgr):
    ids = [mgr.add_term(win.tb, f"term {i:03d}", f"term {i:03d}", source_lang="nl", target_lang="en")
           for i in range(201)]
    win._reindex_terms(ids)
    assert win.full_builds() == 1
    assert_equals_a_full_build(win)


def test_more_terms_from_another_program_than_is_worth_it(win, mgr, db):
    db.cursor.executemany(
        "INSERT INTO termbase_terms (termbase_id, source_term, target_term, source_lang, target_lang) "
        "VALUES (?, ?, ?, 'nl', 'en')",
        [(win.other, f"import {i:03d}", f"import {i:03d}") for i in range(200)])
    db.connection.commit()
    ours = mgr.add_term(win.tb, "shearzone", "shear zone", source_lang="nl", target_lang="en")
    win._reindex_terms([ours])                                # 201 changed
    assert win.full_builds() == 1
    assert len(win.termbase_index) == 3 + 201
    assert win.db_manager.cursor.fetchall() == []             # nothing left behind on the cursor


def test_when_what_changed_cannot_be_seen_everything_is_read(win, mgr, monkeypatch):
    ours = mgr.add_term(win.tb, "shearzone", "shear zone", source_lang="nl", target_lang="en")
    real = win.db_manager

    class Cursor:
        def execute(self, sql, params=()):
            if "modified_date > ?" in sql:
                raise RuntimeError("database is locked")
            return real.cursor.execute(sql, params)

        def __getattr__(self, name):
            return getattr(real.cursor, name)

    win.db_manager = SimpleNamespace(cursor=Cursor(), connection=real.connection)
    win._reindex_terms([ours])
    assert any("Could not see which terms changed" in line for line in win.logged)
    assert win.full_builds() == 1 and "shearzone" in sources(win)


def test_without_a_snapshot_nothing_is_assumed(win):
    snapshot = win._snapshot_termbase_db_state()
    assert win._term_ids_changed_since(None, snapshot) is None
    assert win._term_ids_changed_since(snapshot, None) is None
    assert win._term_ids_changed_since(snapshot, snapshot) == set()


# --- the size it is for -----------------------------------------------------

def test_one_term_among_five_thousand(db, mgr):
    w = Window(db, mgr)
    tb = termbase(mgr, "BIG")
    db.cursor.executemany(
        "INSERT INTO termbase_terms (termbase_id, source_term, target_term, source_lang, target_lang) "
        "VALUES (?, ?, ?, 'nl', 'en')",
        [(tb, f"bronterm {i:05d}", f"target term {i:05d}") for i in range(5_000)])
    db.connection.commit()
    w._build_termbase_index()
    w.loads.clear()
    new = mgr.add_term(tb, "shearzone", "shear zone", source_lang="nl", target_lang="en")
    w._reindex_terms([new])
    assert w.loads == [([new], 1)]                            # 1 row read, not 5,001
    assert len(w.termbase_index) == 5_001 and w.full_builds() == 1   # the one build above
    assert_equals_a_full_build(w)


# --- the callers ------------------------------------------------------------

def test_the_look_ahead_worker_can_leave_the_index_alone(win):
    win._start_termbase_batch_worker(build_index=False)
    win.termbase_batch_worker_thread.join(2)
    assert win.full_builds() == 0
    win._start_termbase_batch_worker()
    win.termbase_batch_worker_thread.join(2)
    assert win.full_builds() == 1                             # as before, for everyone else


def test_the_quick_add_shortcut_builds_nothing(win):
    def cell(selected):
        return SimpleNamespace(textCursor=lambda: SimpleNamespace(selectedText=lambda: selected))

    cells = {2: cell("doorstroomopening"), 3: cell("flow opening")}
    win.table = SimpleNamespace(currentRow=lambda: 0, cellWidget=lambda row, col: cells.get(col),
                                item=lambda row, col: SimpleNamespace(text=lambda: "1"))
    win.termlens_widget = object()                            # there is a TermLens to update
    win._quick_add_term_with_priority("project")
    win.termbase_batch_worker_thread.join(2)

    assert win.full_builds() == 0, win.logged
    assert [ids for ids, _ in win.loads if ids is not None] != []     # it read the one term
    assert "doorstroomopening" in sources(win)
    assert win.termlens[-1] == ["doorstroomopening", "rotorkamer"]    # shown at once, with the others
    assert_equals_a_full_build(win)


# --- terms changed in another program reach Workbench by themselves ---------
#
# Supervertaler for Trados shares the database. Workbench watched the .db
# file for changes, but in WAL mode a commit goes to the -wal file, so on
# 28 Nov 2026 a term added in Trados was not noticed at all until the next
# add in Workbench. It now asks SQLite (PRAGMA data_version) every 2 s.

import sqlite3


class Trados:
    """Another program with the same database open."""

    def __init__(self, win):
        self.con = sqlite3.connect(win.db_manager.db_path, timeout=5)

    def add(self, termbase_id, source, target):
        cur = self.con.execute(
            "INSERT INTO termbase_terms (termbase_id, source_term, target_term, source_lang, target_lang) "
            "VALUES (?, ?, ?, 'nl', 'en')", (termbase_id, source, target))
        self.con.commit()
        return cur.lastrowid

    def run(self, sql, params=()):
        self.con.execute(sql, params)
        self.con.commit()


@pytest.fixture
def watched(win):
    """The window as it is after a project has loaded, and Trados beside it."""
    win.redraws = 0

    def redraw():
        win.redraws += 1

    win.force_refresh_matches = redraw
    win._termbase_db_last_snapshot = win._snapshot_termbase_db_state()
    win._termbase_db_handled_version = win._termbase_db_data_version()
    win._termbase_db_pending_version = None
    win.trados = Trados(win)
    yield win
    win.trados.con.close()


def test_sqlite_tells_other_programs_writes_from_our_own(watched, mgr):
    before = watched._termbase_db_data_version()
    mgr.add_term(watched.tb, "eigen term", "own term", source_lang="nl", target_lang="en")
    assert watched._termbase_db_data_version() == before
    watched.trados.add(watched.tb, "van trados", "from trados")
    assert watched._termbase_db_data_version() != before


def test_a_term_added_in_trados_shows_after_two_checks(watched):
    watched.trados.add(watched.tb, "spuitkop", "spray head")
    watched._poll_termbase_db()
    assert "spuitkop" not in sources(watched) and watched.redraws == 0     # may still be writing
    watched._poll_termbase_db()
    assert "spuitkop" in sources(watched) and watched.redraws == 1
    assert watched.full_builds() == 0                                       # only that term was read
    assert_equals_a_full_build(watched)
    watched._poll_termbase_db()
    watched._poll_termbase_db()
    assert watched.redraws == 1                                             # once, not on every check


def test_a_burst_of_writes_is_dealt_with_once_at_its_end(watched):
    for i in range(5):
        watched.trados.add(watched.tb, f"import {i}", f"import {i}")
        watched._poll_termbase_db()
    assert watched.redraws == 0 and watched.loads == []
    watched._poll_termbase_db()
    assert watched.redraws == 1 and watched.full_builds() == 0
    assert len([s for s in sources(watched) if s.startswith("import ")]) == 5


def test_a_write_that_is_not_about_terms_changes_nothing(watched):
    watched.trados.run("CREATE TABLE IF NOT EXISTS something_else (x)")
    watched.trados.run("INSERT INTO something_else VALUES (1)")
    generation = watched.termbase_index_generation
    watched._poll_termbase_db()
    watched._poll_termbase_db()
    assert watched.redraws == 0 and watched.loads == [] and watched.logged == []
    assert watched.termbase_index_generation == generation


def test_our_own_add_is_not_mistaken_for_another_programs(watched, mgr):
    new = mgr.add_term(watched.tb, "shearzone", "shear zone", source_lang="nl", target_lang="en")
    watched._reindex_terms([new])
    watched.loads.clear()
    watched._poll_termbase_db()
    watched._poll_termbase_db()
    assert watched.redraws == 0 and watched.loads == []


def test_a_term_deleted_in_trados_leaves_the_index(watched):
    term = next(e["term_id"] for e in watched.termbase_index if e["source_term"] == "additief")
    watched.trados.run("DELETE FROM termbase_terms WHERE id = ?", (term,))
    watched._poll_termbase_db()
    watched._poll_termbase_db()
    assert "additief" not in sources(watched)
    assert watched.full_builds() == 1 and watched.redraws == 1              # a delete needs everything read


def test_a_failed_refresh_is_logged_and_not_tried_every_two_seconds(watched):
    def broken():
        raise RuntimeError("the grid is gone")

    watched.force_refresh_matches = broken
    watched.trados.add(watched.tb, "spuitkop", "spray head")
    watched._poll_termbase_db()
    watched._poll_termbase_db()                                             # must not raise
    assert any("auto-refresh failed" in line and "the grid is gone" in line for line in watched.logged)
    calls = []
    watched.force_refresh_matches = lambda: calls.append(1)
    for _ in range(3):
        watched._poll_termbase_db()
    assert calls == []                                                      # same change: no second attempt
    watched.trados.add(watched.tb, "geleiding", "guide")
    watched._poll_termbase_db()
    watched._poll_termbase_db()
    assert calls == [1] and {"spuitkop", "geleiding"} <= set(sources(watched))


def test_a_database_that_cannot_be_asked_is_left_alone(watched):
    real = watched.db_manager
    watched.db_manager = SimpleNamespace(connection=SimpleNamespace(cursor=lambda: 1 / 0), cursor=real.cursor)
    assert watched._termbase_db_data_version() is None
    watched._poll_termbase_db()                                             # must not raise
    assert watched.redraws == 0 and watched.logged == []
    watched.db_manager = real


def test_no_project_open_does_nothing(watched):
    watched.trados.add(watched.tb, "spuitkop", "spray head")
    watched.current_project = None
    watched._poll_termbase_db()
    watched._poll_termbase_db()
    assert watched.redraws == 0 and watched.loads == []


def test_starting_the_check_twice_leaves_one_timer(db, mgr):
    from PyQt6.QtCore import QObject
    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])

    class QtWindow(Window, QObject):                 # a timer needs a QObject to belong to
        def __init__(self, db, mgr):
            Window.__init__(self, db, mgr)
            QObject.__init__(self)

    w = QtWindow(db, mgr)
    w._setup_termbase_db_watcher()
    first = w._termbase_db_poll_timer
    w._setup_termbase_db_watcher()
    assert first is not w._termbase_db_poll_timer and not first.isActive()
    assert w._termbase_db_poll_timer.isActive() and w._termbase_db_poll_timer.interval() == 2000
    assert w._termbase_db_handled_version == w._termbase_db_data_version()
    w._termbase_db_poll_timer.stop()

    w.db_manager = SimpleNamespace(connection=SimpleNamespace(cursor=lambda: 1 / 0), cursor=db.cursor)
    w._setup_termbase_db_watcher()                                          # cannot be asked: says so, no timer
    assert w._termbase_db_poll_timer is None
    assert any("will not show by themselves" in line for line in w.logged)
    assert app is not None
