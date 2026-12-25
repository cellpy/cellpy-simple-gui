"""Pydantic domain models shared by the core, the API and (as JSON) the UI."""

from __future__ import annotations

import math
from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator

CapacityMode = Literal["gravimetric", "areal", "absolute"]
Direction = Literal["charge", "discharge"]
CycleMethod = Literal["forth-and-forth", "back-and-forth", "forth"]
# cellpy collected cycles layouts (legacy fig_pr_cell / fig_pr_cycle).
#
# "film" reads as a third layout in the UI, and cellpy models it as a *kind* (a
# histogram2d rather than lines) — but since 2.1.3 it accepts ``layout="film"``
# as an alias, so these values now pass straight through. On 2.1.2 and earlier
# they could not: an unknown layout silently drew lines, and the app carried a
# translation shim (see CELLPY_PAINPOINTS §29 / cellpy#874).
CyclesLayout = Literal["per_cell", "per_cycle", "film"]
# What the Cycles pane draws: voltage curves, or the differentials (#95).
CurveKind = Literal["voltage", "dqdv", "dvdq"]
# ICA plotter only accepts charge|discharge (not "both") — see CELLPY_PAINPOINTS §16.
IcaDirection = Literal["charge", "discharge", "both"]
# Resolved figure chrome (UI maps "match app" → light|dark before POST).
FigureTheme = Literal["light", "dark"]
# Curated plot colorways; "cellpy" keeps upstream/Plotly defaults. The second
# row is gradients: series are spaced along a continuous scale (#176).
ColorScheme = Literal[
    "cellpy", "safe", "muted",
    "viridis", "plasma", "cividis", "blues",
]
CycleMode = Literal["anode", "cathode", "full_cell"]

# Human-friendly axis labels per capacity mode.
CAPACITY_UNITS: dict[CapacityMode, str] = {
    "gravimetric": "mAh/g",
    "areal": "mAh/cm²",
    "absolute": "mAh",
}


def _clean_axis_range(
    value: list[float | None] | None,
) -> list[float | None] | None:
    """Accept ``[lo, hi]`` with either end optional (blank → data extent).

    Both ends finite requires ``lo < hi``. A single finite end is kept as
    ``[lo, None]`` or ``[None, hi]``.
    """
    if not value or len(value) != 2:
        return None

    def _one(raw: object) -> float | None:
        if raw is None or raw == "":
            return None
        try:
            num = float(raw)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return None
        return num if math.isfinite(num) else None

    lo, hi = _one(value[0]), _one(value[1])
    if lo is None and hi is None:
        return None
    if lo is not None and hi is not None and lo >= hi:
        return None
    return [lo, hi]


class CellMeta(BaseModel):
    """Everything the UI needs to know about one loaded cell.

    The heavy ``CellpyCell`` object lives in the in-memory library; this is the
    lightweight, serialisable projection of it.
    """

    id: str
    name: str
    source: str = "example"
    mass: float | None = None  # mg
    area: float | None = None  # cm^2
    nominal_capacity: float | None = None
    nom_cap_specifics: CapacityMode | None = None
    cycle_mode: CycleMode | None = None
    n_cycles: int = 0
    group: int = 1
    #: Display name of the cell's group — the user's name, else ``group <n>``.
    group_label: str = ""
    label: str = ""
    selected: bool = True
    color: str | None = None


class GroupLabelUpdate(BaseModel):
    """Rename one group (#187); an empty label restores ``group <n>``."""

    label: str = ""


class SummaryPlotSpec(BaseModel):
    """Drives a cellpy ``collect_summaries`` collection + its plot/export."""

    plot_type: str = "capacity_ce"
    basis: CapacityMode = "gravimetric"
    group_average: bool = False  # average per group (affects data/export)
    spread: bool = False  # mean ± std band (when grouped)
    # Legend click mutes whole journal group (cellpy default) vs one cell.
    # Meaningless when group_average=True (cellpy forces group_cells=False).
    group_legend_muting: bool = True
    max_cycle: Optional[int] = None
    # Step-table C-rate filter (cellpy SummaryOptions.rate). None keeps every
    # cycle. ``rate_on`` defaults to charge inside cellpy when omitted.
    # ``rate_std`` is an absolute tolerance; None means 10% of ``rate``.
    rate: Optional[float] = Field(default=None, ge=0)
    rate_on: Optional[tuple[Literal["charge", "discharge"], ...]] = None
    rate_std: Optional[float] = Field(default=None, ge=0)
    # Independent y-scales by default so CE outliers don't crush capacity panels.
    # Maps to cellpy ``match_axes`` on the collected summary path.
    share_y: bool = False
    # Per-facet-row limits: summary column id → [lo, hi]. Either end may be
    # null (filled from that panel's data extent). Omitted keys autorange.
    # Non-empty values force independent axes (cellpy #804 / app #54).
    y_ranges: Optional[dict[str, list[Optional[float]]]] = None
    figure_theme: FigureTheme = "light"
    color_scheme: ColorScheme = "cellpy"
    # Lightness fan for cells that share a group. Off paints every member
    # the group colour. ``shade_spread`` is 0–1 times the automatic fan.
    group_shade: bool = True
    shade_spread: float = Field(default=1.0, ge=0.0, le=1.0)
    title: str = "Cycle summary"

    @field_validator("y_ranges")
    @classmethod
    def _clean_y_ranges(cls, value: dict[str, list[float | None]] | None):
        if not value:
            return None
        cleaned: dict[str, list[float | None]] = {}
        for key, pair in value.items():
            cleaned_pair = _clean_axis_range(pair)
            if cleaned_pair is not None:
                cleaned[str(key)] = cleaned_pair
        return cleaned or None

    @field_validator("rate_on", mode="before")
    @classmethod
    def _clean_rate_on(cls, value):
        if value is None or value == "":
            return None
        if isinstance(value, str):
            value = (value,)
        cleaned: list[str] = []
        for item in value:
            if item not in cleaned:
                cleaned.append(item)
        return tuple(cleaned) or None


class CyclesPlotSpec(BaseModel):
    """Drives a cellpy ``collect_cycles`` collection.

    With ``cell_id`` set: one library cell (Cell explorer).
    With ``cell_id`` omitted: selected library cells (Cycles collector tab).
    """

    cell_id: Optional[str] = None
    cycles: list[int] = Field(default_factory=list)
    mode: CapacityMode = "gravimetric"
    method: CycleMethod = "forth-and-forth"
    layout: CyclesLayout = "per_cycle"
    # dQ/dV and dV/dQ over the same cells and cycles (#95). They come from
    # collect_ica / collect_dva rather than collect_cycles, so `mode` / `method`
    # do not apply to them and `direction` / `voltage_resolution` do.
    curve_kind: CurveKind = "voltage"
    direction: IcaDirection = "charge"
    voltage_resolution: float = 0.005
    # Legend click mutes whole journal group vs one cell (Plotly).
    # Meaningless for layout=per_cell (cellpy forces group_cells=False).
    group_legend_muting: bool = True
    # Axis limits ``[lo, hi]``; either end may be null (filled from data).
    x_range: Optional[list[Optional[float]]] = None
    y_range: Optional[list[Optional[float]]] = None
    figure_theme: FigureTheme = "light"
    color_scheme: ColorScheme = "cellpy"
    # Same within-group fan as :class:`SummaryPlotSpec`. Only the per-cycle
    # layout has one series per cell; other layouts ignore it.
    group_shade: bool = True
    shade_spread: float = Field(default=1.0, ge=0.0, le=1.0)
    title: str = ""

    @field_validator("x_range", "y_range")
    @classmethod
    def _clean_xy_range(cls, value: list[float | None] | None):
        return _clean_axis_range(value)


#: Compare mode draws the picked curves on one axis pair, or facets them per
#: cell (cellpy's own ``per_cell`` layout) for a side-by-side view (#169).
CompareLayout = Literal["overlay", "per_cell"]

#: Payload guards for compare mode — mirror the explorer's "max curves" cap.
COMPARE_MAX_PICKS = 8
COMPARE_MAX_CYCLES_PER_PICK = 40
COMPARE_MAX_CURVES = 80


class ComparePick(BaseModel):
    """One cell and the cycles to draw from it."""

    cell_id: str
    cycles: list[int] = Field(default_factory=list, max_length=COMPARE_MAX_CYCLES_PER_PICK)

    @field_validator("cycles")
    @classmethod
    def _unique_sorted(cls, value: list[int]) -> list[int]:
        return sorted(set(value))


class ComparePlotSpec(BaseModel):
    """Several cells, each with its own cycles, in one figure (#169).

    cellpy collects one ``cycles`` list for a whole batch and facets by cell or
    by cycle, so "cycle 3 of A next to cycle 7 of B" is assembled app-side: the
    union of cycles is collected, the frame is restricted to the picked
    ``(cell, cycle)`` pairs, and ``overlay`` folds cellpy's per-cell facets onto
    one axis pair. Curve-kind controls are the union of :class:`CyclesPlotSpec`
    and :class:`IcaPlotSpec`; which ones apply follows ``curve_kind``.
    """

    picks: list[ComparePick] = Field(min_length=1, max_length=COMPARE_MAX_PICKS)
    curve_kind: CurveKind = "voltage"
    mode: CapacityMode = "gravimetric"
    method: CycleMethod = "forth-and-forth"
    direction: IcaDirection = "charge"
    voltage_resolution: float = 0.005
    layout: CompareLayout = "overlay"
    # Axis limits ``[lo, hi]``; either end may be null (filled from data).
    x_range: Optional[list[Optional[float]]] = None
    y_range: Optional[list[Optional[float]]] = None
    figure_theme: FigureTheme = "light"
    color_scheme: ColorScheme = "cellpy"
    title: str = ""

    @field_validator("x_range", "y_range")
    @classmethod
    def _clean_xy_range(cls, value: list[float | None] | None):
        return _clean_axis_range(value)

    @field_validator("picks")
    @classmethod
    def _bounded_curves(cls, value: list[ComparePick]) -> list[ComparePick]:
        # Same cell picked twice merges rather than drawing the curve twice.
        merged: dict[str, ComparePick] = {}
        for pick in value:
            if pick.cell_id in merged:
                merged[pick.cell_id].cycles = sorted(
                    set(merged[pick.cell_id].cycles) | set(pick.cycles)
                )
            else:
                merged[pick.cell_id] = pick.model_copy()
        total = sum(len(p.cycles) for p in merged.values())
        if total > COMPARE_MAX_CURVES:
            raise ValueError(
                f"too many curves ({total}); compare mode draws at most "
                f"{COMPARE_MAX_CURVES} across all cells"
            )
        return list(merged.values())

    def pairs(self) -> set[tuple[str, int]]:
        """Every ``(cell_id, cycle)`` the spec asks for."""
        return {(p.cell_id, c) for p in self.picks for c in p.cycles}


class IcaPlotSpec(BaseModel):
    """Drives a cellpy ``collect_ica`` collection for one cell (Cell explorer)."""

    cell_id: str
    cycles: list[int] = Field(default_factory=list)
    voltage_resolution: float = 0.005
    direction: IcaDirection = "charge"
    # Axis limits ``[lo, hi]``; either end may be null (filled from data).
    x_range: Optional[list[Optional[float]]] = None
    y_range: Optional[list[Optional[float]]] = None
    figure_theme: FigureTheme = "light"
    color_scheme: ColorScheme = "cellpy"
    title: str = ""

    @field_validator("x_range", "y_range")
    @classmethod
    def _clean_xy_range(cls, value: list[float | None] | None):
        return _clean_axis_range(value)


class DvaPlotSpec(IcaPlotSpec):
    """Differential voltage (dV/dQ vs capacity) for one cell — developer mode.

    Same controls as ICA: cellpy derives both from ``IcaOptions``, and the two
    views sit side by side in the Cell explorer.
    """


RawPlotType = Literal["voltage-current", "raw", "capacity", "capacity-current", "full"]

#: Points per trace kept when shipping a raw figure to the browser. cellpy plots
#: the whole raw frame (cellpy #867) — 18 MiB of JSON for one demo cell — so the
#: app thins it for transport.
DEFAULT_RAW_MAX_POINTS = 4000


class RawPlotSpec(BaseModel):
    """Raw time-series traces for one cell — developer mode."""

    cell_id: str
    plot_type: RawPlotType = "voltage-current"
    max_points: int = Field(default=DEFAULT_RAW_MAX_POINTS, ge=100, le=100_000)
    x_range: Optional[list[Optional[float]]] = None
    y_range: Optional[list[Optional[float]]] = None
    figure_theme: FigureTheme = "light"
    color_scheme: ColorScheme = "cellpy"
    title: str = ""

    @field_validator("x_range", "y_range")
    @classmethod
    def _clean_xy_range(cls, value: list[float | None] | None):
        return _clean_axis_range(value)


class CycleInfoPlotSpec(BaseModel):
    """Raw traces annotated with step/cycle information — developer mode.

    Cycle-scoped, so unlike :class:`RawPlotSpec` the payload is bounded by the
    selection: one trace per cycle, and no point cap is needed.
    """

    cell_id: str
    cycles: list[int] = Field(default_factory=list)
    figure_theme: FigureTheme = "light"
    color_scheme: ColorScheme = "cellpy"
    title: str = ""


class ExportSpec(BaseModel):
    """A plot spec plus the desired file format."""

    fmt: str = "csv"  # csv | xlsx | parquet | json
    summary: Optional[SummaryPlotSpec] = None
    cycles: Optional[CyclesPlotSpec] = None
    ica: Optional[IcaPlotSpec] = None
    dva: Optional[DvaPlotSpec] = None


class CellsExportSpec(BaseModel):
    """Optional explicit cell ids for library-cell export (default = selected)."""

    cell_ids: Optional[list[str]] = None


class JournalRowUpdate(BaseModel):
    """A single editable-grid change."""

    id: str
    group: Optional[int] = None
    label: Optional[str] = None
    selected: Optional[bool] = None
    mass: Optional[float] = None
    area: Optional[float] = None
    nominal_capacity: Optional[float] = None
    nom_cap_specifics: Optional[CapacityMode] = None
    cycle_mode: Optional[CycleMode] = None


NumericOp = Literal["set", "mul", "div", "add", "sub"]


class NumericEdit(BaseModel):
    """One arithmetic step on a physical number (mass, area, nominal capacity)."""

    op: NumericOp
    value: float


class BulkCellUpdate(BaseModel):
    """Apply one field to several cells. Floats take an operation; the rest are sets."""

    cell_ids: list[str] = Field(min_length=1)
    group: Optional[int] = None
    nom_cap_specifics: Optional[CapacityMode] = None
    cycle_mode: Optional[CycleMode] = None
    mass: Optional[NumericEdit] = None
    area: Optional[NumericEdit] = None
    nominal_capacity: Optional[NumericEdit] = None


class LoadExampleRequest(BaseModel):
    kinds: list[str] = Field(default_factory=lambda: ["cellpy", "old_cellpy", "rate"])


class LoadFilesRequest(BaseModel):
    paths: list[str]
    max_files: int = 10


class PreviewRequest(BaseModel):
    """Expand typed paths / globs without loading anything (#136 staged list)."""

    patterns: list[str]
    max_files: int = 10


class RemoteFindRequest(BaseModel):
    """List files under a remote ``sftp://`` folder via cellpy's filefinder (#162)."""

    directory: str
    extensions: list[str] = Field(default_factory=list)  # e.g. [".res"]; empty = all
    filter: Optional[str] = None  # bare text = contains; globs pass through
    max_files: int = 10


class IngestRequest(BaseModel):
    """Import one or more raw instrument files with shared metadata."""

    paths: list[str]
    max_files: int = 10
    instrument: str
    model: Optional[str] = None
    mass: Optional[float] = None  # mg
    area: Optional[float] = None  # cm^2
    nominal_capacity: Optional[float] = None
    nom_cap_specifics: Optional[CapacityMode] = None
    cycle_mode: Optional[CycleMode] = None


class IngestExampleRequest(BaseModel):
    kind: str = "neware"  # one of cellpy_adapter.EXAMPLE_RAW
    mass: Optional[float] = None
