"""Synthetic geometry evaluation: upstream YomiToku 0.16.1 cell emission vs MCS table recovery.

Loads the evaluation-only extracted pure functions (CC BY-NC-SA 4.0,
noncommercial technical evaluation) and checks that the documented
partial-containment mechanism produces a genuinely overlapping grid
which `attachment_ocr._document_text` leaves out of the page text as one
unrecovered table (it used to fail the document as output_schema_table_overlap).
"""
import importlib.util
from pathlib import Path

import pytest

import attachment_ocr as ocr

_UPSTREAM_PATH = (Path(__file__).resolve().parents[2]
                  / "evaluation/yomitoku_table_v0161/upstream_cells.py")
_spec = importlib.util.spec_from_file_location(
    "yomitoku_table_v0161_upstream_cells", _UPSTREAM_PATH)
upstream = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(upstream)


def _grid_2x2():
    """Two rows and two columns of 100x100 cells over a 200x200 table."""
    row_boxes = [[0, 0, 200, 100], [0, 100, 200, 200]]
    col_boxes = [[0, 0, 100, 200], [100, 0, 200, 200]]
    return upstream.extract_cells(row_boxes, col_boxes)


def test_partial_span_containment_leaves_overlapping_survivor_cell():
    # span covers most of the table but only ~72% of cell (1,1).
    cells = upstream.filter_contained_cells_within_spancell(_grid_2x2(), [[15, 15, 200, 200]])
    by_pos = {(c["row"], c["col"], c["row_span"], c["col_span"]) for c in cells}
    # Cell (1,1) survives at 0.7225 containment; the other three merge into a 2x2 span cell.
    assert (1, 1, 1, 1) in by_pos
    assert (1, 1, 2, 2) in by_pos
    assert len(cells) == 2


def test_mcs_document_text_leaves_the_overlapping_grid_unrecovered():
    cells = upstream.filter_contained_cells_within_spancell(_grid_2x2(), [[15, 15, 200, 200]])
    for cell in cells:
        cell["contents"] = "合成"
    assert ocr._document_text({"paragraphs": [], "tables": [{"cells": cells}]}) == ("", 1)


def test_full_containment_merges_to_single_span_cell_and_text_renders():
    cells = upstream.filter_contained_cells_within_spancell(_grid_2x2(), [[0, 0, 200, 200]])
    assert [(c["row"], c["col"], c["row_span"], c["col_span"]) for c in cells] == [(1, 1, 2, 2)]
    cells[0]["contents"] = "合成見出し"
    assert ocr._document_text({"paragraphs": [], "tables": [{"cells": cells}]}) \
        == ("\n\t合成見出し\t\n\t\t", 0)


def test_grid_without_spans_renders_plain_table_and_blank_cells():
    cells = _grid_2x2()
    assert {(c["row"], c["col"]) for c in cells} == {(1, 1), (1, 2), (2, 1), (2, 2)}
    cells[0]["contents"], cells[3]["contents"] = "項目", "5 mg"
    assert ocr._document_text({"paragraphs": [], "tables": [{"cells": cells}]}) \
        == ("\n\t項目\t\n\t\t5 mg", 0)


@pytest.mark.parametrize("ratio_box,contained", [
    ([0, 0, 80, 100], False),   # 80x100/10000 = exactly 0.8 -> strict > rejects
    ([0, 0, 81, 100], True),    # 81x100/10000 = 0.81 -> absorbed
])
def test_containment_threshold_boundary_is_strict(ratio_box, contained):
    cell_box = [0, 0, 100, 100]
    assert upstream.is_contained(ratio_box, cell_box) is contained


def _doc(cells):
    return {"paragraphs": [], "tables": [{"cells": cells}]}


def _cell(row, col, text, row_span=1, col_span=1):
    return {"row": row, "col": col, "row_span": row_span, "col_span": col_span, "contents": text}


def test_empty_survivor_inside_span_cell_is_dropped_and_text_renders():
    cells = upstream.filter_contained_cells_within_spancell(_grid_2x2(), [[15, 15, 200, 200]])
    for cell in cells:
        cell["contents"] = "合成見出し" if cell["row_span"] == 2 else ""
    assert ocr._document_text(_doc(cells)) == ("\n\t合成見出し\t\n\t\t", 0)


def test_exact_duplicate_cell_with_same_text_is_collapsed():
    assert ocr._document_text(_doc([_cell(1, 1, "A"), _cell(1, 1, "A"), _cell(1, 2, "B")])) == ("\n\tA\tB", 0)


@pytest.mark.parametrize("cells", [
    [_cell(1, 1, "A"), _cell(1, 1, "")],
    [_cell(1, 1, ""), _cell(1, 1, "A")],
    [_cell(1, 1, "A"), _cell(1, 1, ""), _cell(1, 1, "")],
    [_cell(1, 1, ""), _cell(1, 1, "A"), _cell(1, 1, "")],
    [_cell(1, 1, ""), _cell(1, 1, ""), _cell(1, 1, "A")],
])
def test_same_box_valued_cell_wins_over_empty_emissions_in_any_order(cells):
    assert ocr._document_text(_doc(cells)) == ("\n\tA", 0)


@pytest.mark.parametrize("cells", [
    [_cell(1, 1, "A", 2, 2), _cell(1, 1, "B")],        # contained cell holds different text
    [_cell(1, 1, "A"), _cell(1, 1, "B")],              # conflicting duplicate
    [_cell(1, 1, "", 2, 2), _cell(1, 1, "B")],         # value would be lost under an empty span
    [_cell(1, 1, "A", 1, 2), _cell(1, 2, "B", 1, 2)],  # partial overlap, neither contains the other
])
def test_conflicting_overlaps_are_never_merged_and_leave_the_table_unrecovered(cells):
    # Differing text is never merged: no cell text of the table is emitted at all.
    assert ocr._document_text(_doc(cells)) == ("", 1)


def test_recovery_is_bounded_by_cell_count():
    cells = [_cell(1, 1, "A")] + [_cell(1, 1, "") for _ in range(ocr.MAX_RECOVERY_CELLS)]
    assert ocr._document_text(_doc(cells)) == ("", 1)
    assert ocr._document_text(_doc(cells[:ocr.MAX_RECOVERY_CELLS])) == ("\n\tA", 0)
