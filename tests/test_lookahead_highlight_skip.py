"""A move no longer redraws term highlighting that is already there (Nov 2026).

Every move between segments highlighted the glossary terms in the 20 rows
below it, although 19 of them had been done one move earlier. Each row cost
a search of the whole term index (for the non-translatables), so on a real
242-segment project this was 172 to 367 ms of every move: about 70% of it.
The look-ahead now leaves a row alone when it already shows the same
highlighting, and draws it again when anything it depends on has changed.
"""

from __future__ import annotations

import json
import os
import sys
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PyQt6.QtGui import QFont, QTextCursor
from PyQt6.QtWidgets import QApplication, QWidget

from modules.grid_editors import ReadOnlyGridTextEditor
from modules.main_window.grid_view import GridViewMixin
from modules.main_window.termbases import TermbasesMixin

VALVE = json.dumps({"7": {"source": "valve", "target": "klep", "ranking": 2}})
PUMP = json.dumps({"9": {"source": "pump", "target": "pomp", "ranking": 2}})


@pytest.fixture(scope="module")
def app():
    a = QApplication.instance() or QApplication([])
    yield a


class Table:
    """A grid of source cells; counts how often a row's number is read."""

    def __init__(self, ids, cells):
        self.ids, self.cells, self.item_reads = ids, cells, 0

    def rowCount(self):
        return len(self.ids)

    def item(self, row, column):
        self.item_reads += 1
        return SimpleNamespace(text=lambda: str(self.ids[row]))

    def cellWidget(self, row, column):
        return self.cells.get(row)


class Window(GridViewMixin, TermbasesMixin):
    def __init__(self, parent, sources):
        self.lines = []
        self.log = self.lines.append
        self.termbase_index_generation = 1
        self.termbase_highlight_style = "semibold"
        self.termbase_dotted_color = "#808080"
        self.termbase_hide_shorter_matches = False
        self.nt_searches = 0
        self.nt_fails = False
        segments = [SimpleNamespace(id=i + 1, source=s) for i, s in enumerate(sources)]
        self.current_project = SimpleNamespace(segments=segments)
        cells = {i: ReadOnlyGridTextEditor(s, parent=parent, row=i) for i, s in enumerate(sources)}
        self.table = Table([s.id for s in segments], cells)

    def find_nt_matches_in_source(self, source_text):
        """The costly step: a search of the whole term index."""
        self.nt_searches += 1
        if self.nt_fails:
            raise RuntimeError("the index is being rebuilt")
        return []


@pytest.fixture
def win(app):
    parent = QWidget()
    yield Window(parent, ["open the valve", "close the valve", "start the pump"])
    parent.close()


def is_highlighted(cell, word):
    cursor = QTextCursor(cell.document())
    cursor.setPosition(cell.toPlainText().index(word) + 1)
    return cursor.charFormat().fontWeight() == QFont.Weight.DemiBold


def test_a_row_is_drawn_once_and_then_left_alone(win):
    for _ in range(5):
        win._apply_proactive_highlighting(2, VALVE, 1)
    assert win.nt_searches == 1
    assert is_highlighted(win.table.cells[1], "valve")


def test_twenty_rows_over_many_moves_are_each_drawn_once(app):
    parent = QWidget()
    w = Window(parent, [f"valve number {i}" for i in range(40)])
    for current in range(10):                       # ten moves down
        for idx in range(current + 1, current + 21):
            w._apply_proactive_highlighting(idx + 1, VALVE, idx)
    assert w.nt_searches == 29                      # rows 1 to 29, once each; it was 200
    parent.close()


def test_different_matches_are_drawn(win):
    win._apply_proactive_highlighting(3, VALVE, 2)
    win._apply_proactive_highlighting(3, PUMP, 2)
    assert win.nt_searches == 2
    assert is_highlighted(win.table.cells[2], "pump")


def test_a_changed_term_index_is_drawn_again(win):
    win._apply_proactive_highlighting(2, VALVE, 1)
    win.termbase_index_generation += 1              # a term was added or a termbase switched
    win._apply_proactive_highlighting(2, VALVE, 1)
    assert win.nt_searches == 2


@pytest.mark.parametrize("name, value", [
    ("termbase_highlight_style", "dotted"),
    ("termbase_dotted_color", "#ff0000"),
    ("termbase_hide_shorter_matches", True),
])
def test_a_changed_highlight_setting_is_drawn_again(win, name, value):
    win._apply_proactive_highlighting(2, VALVE, 1)
    setattr(win, name, value)
    win._apply_proactive_highlighting(2, VALVE, 1)
    assert win.nt_searches == 2


def test_a_changed_source_text_is_drawn_again(win):
    win._apply_proactive_highlighting(2, VALVE, 1)
    win.current_project.segments[1].source = "close the big valve"
    win._apply_proactive_highlighting(2, VALVE, 1)
    assert win.nt_searches == 2


@pytest.mark.parametrize("wipe", [
    lambda cell: cell.setPlainText("close the valve"),               # same text, highlighting gone
    lambda cell: cell.update_display_mode("close the valve", True),  # the Tags button
    lambda cell: cell.update_display_mode("close the valve", False),
    lambda cell: cell.highlight_termbase_matches({}),                # cleared by another part
])
def test_highlighting_wiped_by_something_else_is_drawn_again(win, wipe):
    cell = win.table.cells[1]
    win._apply_proactive_highlighting(2, VALVE, 1)
    wipe(cell)
    assert not is_highlighted(cell, "valve")
    win._apply_proactive_highlighting(2, VALVE, 1)
    assert is_highlighted(cell, "valve")
    assert win.nt_searches == 2


def test_a_rebuilt_grid_starts_clean(win):
    win._apply_proactive_highlighting(2, VALVE, 1)
    parent = win.table.cells[1].parent()
    win.table.cells[1] = ReadOnlyGridTextEditor("close the valve", parent=parent, row=1)
    win._apply_proactive_highlighting(2, VALVE, 1)
    assert is_highlighted(win.table.cells[1], "valve")


def test_a_failed_draw_is_tried_again(win):
    win.nt_fails = True
    win._apply_proactive_highlighting(2, VALVE, 1)
    assert win.table.cells[1]._proactive_highlight_key is None
    assert any("Error highlighting" in line for line in win.lines)
    win.nt_fails = False
    win._apply_proactive_highlighting(2, VALVE, 1)   # not skipped: the first one failed
    win._apply_proactive_highlighting(2, VALVE, 1)   # now it is
    assert win.nt_searches == 2                      # the failure and the retry
    assert is_highlighted(win.table.cells[1], "valve")


def test_highlight_source_with_termbase_says_whether_it_drew(win):
    matches = json.loads(VALVE)
    assert win.highlight_source_with_termbase(1, "close the valve", matches) is True
    assert win.highlight_source_with_termbase(-1, "close the valve", matches) is False
    win.table.cells.pop(1)                           # a row without a source cell
    assert win.highlight_source_with_termbase(1, "close the valve", matches) is False


@pytest.mark.parametrize("hint", [-1, 0, 2, 99])
def test_a_wrong_or_missing_row_hint_still_finds_the_row(win, hint):
    win._apply_proactive_highlighting(2, VALVE, hint)
    assert is_highlighted(win.table.cells[1], "valve")
    assert not is_highlighted(win.table.cells[0], "valve")


def test_nothing_to_draw_and_rows_that_are_not_there(win):
    win._apply_proactive_highlighting(2, "", 1)
    win._apply_proactive_highlighting(2, "{}", 1)
    win._apply_proactive_highlighting(77, VALVE, 1)   # no such segment
    win.table.ids[1] = 500                            # segment 2 is not on this page of the grid
    win._apply_proactive_highlighting(2, VALVE, 1)
    win.table.ids[1] = 2
    win.table.cells.pop(1)                            # a row without a source cell
    win._apply_proactive_highlighting(2, VALVE, 1)
    win._apply_proactive_highlighting(2, "not json", 1)
    assert win.nt_searches == 0 and win.lines == []


def test_a_right_hint_costs_the_same_in_a_project_of_any_size(app):
    """At 10,000 segments a scan per row was 200,000 reads a move."""
    w = Window.__new__(Window)
    w.termbase_index_generation = 1
    w.current_project = SimpleNamespace(
        segments=[SimpleNamespace(id=i + 1, source="x") for i in range(10_000)])
    w.table = Table([s.id for s in w.current_project.segments], {})
    assert w._row_and_segment_for_id(9_001, 9_000)[0] == 9_000
    assert w.table.item_reads == 1
    assert w._row_and_segment_for_id(9_001, -1)[0] == 9_000   # no hint: scans, still right
