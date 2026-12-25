"""Bridge the in-memory library into cellpy's own collect / plot / export stack.

Rather than re-implementing summaries, grouping and multi-cell plotting, we hand
our loaded cells to cellpy's :mod:`cellpy.collect` subsystem and let it do the
work — so grouping, spread, per-cell cycle isolation, the curated plot families
and multi-format export all come "for free" and stay consistent with cellpy.

Since cellpy 2.1.1 the glue is a one-liner: :func:`cellpy.collect.from_cells`
builds a real :class:`~cellpy.batch.Batch` from already-loaded cells (added in
response to issue #787), so we no longer maintain a hand-rolled batch shim.
"""

from __future__ import annotations

import colorsys
import io
import logging
import math
import re
from collections.abc import Iterator
from contextlib import contextmanager

import plotly.io as pio
from cellpy.collect import collect_cycles, collect_ica, collect_summaries, from_cells
from cellpy.collect.options import CurveOptions
from plotly.colors import sample_colorscale, sequential

from . import plot_cache
from .library import PALETTE, CellRecord

log = logging.getLogger(__name__)

# Curated plot colorways (UI swatches stay on library.PALETTE independently).
COLOR_SCHEMES: dict[str, list[str] | None] = {
    "cellpy": None,  # keep upstream / Plotly defaults
    "safe": list(PALETTE),
    "muted": [
        "#6B7C93", "#C48A5A", "#6A9A6E", "#B86B6B", "#6E9A96",
        "#C4B05A", "#9A7A9E", "#C48A92", "#8A7460", "#9A9690",
    ],
}

# Gradient schemes (#176): name → Plotly sequential scale, plus the part of the
# scale to use per figure theme. The clipped end is the one that would vanish
# against that theme's background (yellow on white, navy on near-black).
_GRADIENTS: dict[str, tuple[list[str], dict[str, tuple[float, float]]]] = {
    "viridis": (sequential.Viridis, {"light": (0.0, 0.85), "dark": (0.25, 1.0)}),
    "plasma": (sequential.Plasma, {"light": (0.0, 0.8), "dark": (0.25, 1.0)}),
    "cividis": (sequential.Cividis, {"light": (0.0, 0.8), "dark": (0.25, 1.0)}),
    "blues": (sequential.Blues, {"light": (0.4, 1.0), "dark": (0.0, 0.75)}),
}

_THEME_TOKENS: dict[str, dict[str, str]] = {
    "light": {
        "paper_bgcolor": "white",
        "plot_bgcolor": "white",
        "font_color": "#1c1f22",
        "gridcolor": "#e8eaec",
        "linecolor": "#d5d8dc",
        "tickcolor": "#d5d8dc",
        "legend_bg": "rgba(255,255,255,0.75)",
        "annotation": "#8b929a",
    },
    "dark": {
        "paper_bgcolor": "#16181b",
        "plot_bgcolor": "#16181b",
        "font_color": "#e7e6e4",
        "gridcolor": "#2c3136",
        "linecolor": "#3e444a",
        "tickcolor": "#3e444a",
        "legend_bg": "rgba(22,24,27,0.8)",
        "annotation": "#7c8186",
    },
}


# --------------------------------------------------------------------------- #
# Batch from the library
# --------------------------------------------------------------------------- #


def batch_keys(records: list[CellRecord]) -> list[str]:
    """The ``cell`` label each record gets in a collected frame, in order.

    This is the key :func:`_batch` hands to cellpy, so anything that filters a
    collection by cell (compare mode, #169) must derive labels here rather than
    re-implement the rule and drift.
    """
    keys: list[str] = []
    seen: dict[str, int] = {}
    for rec in records:
        key = rec.label or rec.name or rec.id
        if key in seen:
            seen[key] += 1
            key = f"{key} ({seen[key]})"
        else:
            seen[key] = 1
        keys.append(key)
    return keys


def _batch(records: list[CellRecord]):
    """Build a cellpy ``Batch`` from library records (labels/groups/selection)."""
    cells: dict[str, object] = {}
    groups: dict[str, int] = {}
    selected: dict[str, bool] = {}
    group_labels: dict[int, str] = {}
    for key, rec in zip(batch_keys(records), records, strict=True):
        cells[key] = rec.cell
        groups[key] = rec.group
        selected[key] = rec.selected
        # cellpy names group-averaged traces after this (#187).
        group_labels[rec.group] = rec.group_name()
    return from_cells(cells, groups=groups, selected=selected, group_labels=group_labels)


def group_titles(records: list[CellRecord]) -> dict[str, str]:
    """``legendgroup`` → user-given group name, for the groups that have one.

    Ungrouped cellpy plots keep one trace per cell but put the group *number*
    on ``legendgroup`` (that is what group legend muting toggles). Plotly can
    caption such a legend group, so a named group shows its name above its
    cells without re-plotting (#187). Unnamed groups get no caption — the
    number alone adds nothing the swatch does not already say.
    """
    return {str(rec.group): rec.group_label for rec in records if rec.group_label}


def cell_groups(records: list[CellRecord]) -> dict[str, int]:
    """Legend key → group number, for colouring traces by group (#181).

    Per-cell traces are named after the batch key; group-averaged traces are
    named after the group (``group_name``). Both resolve here so the colour
    pass can find a trace's group whatever ``legendgroup`` carries.
    """
    out: dict[str, int] = {}
    for key, rec in zip(batch_keys(records), records, strict=True):
        out[key] = rec.group
        out.setdefault(rec.group_name(), rec.group)
    return out


def _apply_group_titles(fig, titles: dict[str, str]) -> None:
    for tr in fig.data:
        group = getattr(tr, "legendgroup", None)
        text = titles.get(str(group)) if group is not None else None
        if text:
            tr.legendgrouptitle = {"text": _truncate_label(text)}


# --------------------------------------------------------------------------- #
# Column helpers
# --------------------------------------------------------------------------- #

_BASIS_SUFFIX = {"gravimetric": "_gravimetric", "areal": "_areal", "absolute": ""}

#: Curated summary plot types, drawn from cellpy's summary vocabulary. Each maps
#: to a set of ``cell.data.summary`` columns that render through the collected
#: summary path. ``basis`` = whether the capacity basis (grav/areal/abs) applies.
SUMMARY_PLOT_TYPES = [
    {"id": "capacity_ce", "label": "Capacity + coulombic efficiency", "basis": True},
    {"id": "capacity", "label": "Capacity (charge & discharge)", "basis": True},
    {"id": "charge_capacity", "label": "Charge capacity", "basis": True},
    {"id": "discharge_capacity", "label": "Discharge capacity", "basis": True},
    {"id": "coulombic_efficiency", "label": "Coulombic efficiency", "basis": False},
    {"id": "cumulated_ce", "label": "Cumulated coulombic efficiency", "basis": False},
    {"id": "capacity_loss", "label": "Capacity loss", "basis": True},
    {"id": "end_voltages", "label": "End-of-charge / discharge voltage", "basis": False},
    {"id": "internal_resistance", "label": "Internal resistance (IR)", "basis": False},
    {"id": "c_rate", "label": "C-rate", "basis": False},
]


#: Prefix marking a plot type that came from cellpy's registry rather than the
#: curated list, so ``summary_columns_for`` can tell the two apart.
FAMILY_PREFIX = "family:"


#: cellpy's public plot entry a summary family belongs to. Restricting the menu
#: to this one keeps ``raw`` / ``ica`` / ``dva`` / ``cycle_info`` out of it —
#: those are separate entry points with their own tabs in the app.
SUMMARY_ENTRY_POINT = "summary_plot"


def registry_plot_types(records: list[CellRecord] | None = None) -> list[dict]:
    """Every summary family cellpy registers, marked available or not (#97).

    Availability is judged on what a family *asks the summary for*, not on the
    columns it ends up drawing: ``family.summary_options()`` (cellpy 2.1.2,
    #868) reports the CV split and the transforms that manufacture the rest at
    collect time. Checking the drawn names instead made every CV-split and
    full-cell family look unplottable (#106).
    """
    try:
        from cellpy.plotting import registry
    except Exception:  # noqa: BLE001 - dev extra must never break the app
        log.warning("cellpy plot registry unavailable", exc_info=True)
        return []

    hdr, available = _summary_schema(records)
    # Without a loaded cell there is no summary header to resolve column names
    # against, so availability is unknown — say that rather than implying the
    # data lacks the columns.
    no_cells = hdr is None
    out: list[dict] = []
    for name, description in registry.families(entry_point=SUMMARY_ENTRY_POINT):
        entry: dict = {
            "id": f"{FAMILY_PREFIX}{name}",
            "label": description or name,
            "family": name,
            "basis": False,  # the family name already fixes the basis
            "source": "registry",
        }
        try:
            columns = list(registry.get(name).columns(hdr)) if hdr is not None else []
            required = list(_family_required_columns(name, hdr)) if hdr is not None else []
        except Exception as exc:  # noqa: BLE001 - a broken family is data, not a crash
            entry.update(columns=[], missing=[], unavailable_reason=str(exc))
            out.append(entry)
            continue
        missing = [c for c in required if available is not None and c not in available]
        entry["columns"] = columns
        entry["missing"] = missing
        if no_cells:
            entry["unavailable_reason"] = "load cells to see whether this family applies"
        elif not columns:
            entry["unavailable_reason"] = "this family declares no summary columns"
        elif missing:
            entry["unavailable_reason"] = "missing " + ", ".join(missing)
        out.append(entry)
    return out


def _family_required_columns(family: str, hdr) -> tuple[str, ...]:
    """Summary columns a family needs *before* collect-time derivation.

    ``family.columns(hdr)`` names what ends up on the chart, which includes
    columns collect manufactures: ``*_cv`` / ``*_non_cv`` from the CV split and
    ``mod_01_*`` from a transform. ``summary_options().columns`` is the honest
    input list, so that is what availability is judged on.
    """
    from cellpy.plotting import registry

    fam = registry.get(family)
    try:
        requested = tuple(fam.summary_options(hdr).columns)
    except Exception:  # noqa: BLE001 - fall back to the drawn names
        log.warning("family %r has no summary_options; using columns()", family, exc_info=True)
        requested = tuple(fam.columns(hdr))
    # cellpy ≥2.1.5 asks for the drawn names (``*_cv`` / ``*_non_cv``).
    # Collect manufactures those from the base summary column, so availability
    # is the base name (#1009).
    inputs: list[str] = []
    for name in requested:
        source = _pre_collect_column(name)
        if source not in inputs:
            inputs.append(source)
    return tuple(inputs)


def _pre_collect_column(name: str) -> str:
    """Summary column that must already exist before collect derives ``name``."""
    if name.endswith("_non_cv"):
        return name[: -len("_non_cv")]
    if name.endswith("_cv"):
        return name[: -len("_cv")]
    return name


def family_summary_options(family: str, records: list[CellRecord] | None = None):
    """Ready :class:`SummaryOptions` for a registry family, or ``None``.

    Carries the family's own ``partition_by_cv`` and transforms, so collecting
    with it produces the columns the family actually plots (#868).
    """
    from cellpy.plotting import registry

    hdr, _ = _summary_schema(records)
    if hdr is None:
        return None
    try:
        return registry.get(family).summary_options(hdr)
    except Exception:  # noqa: BLE001 - plain column collect still works
        log.warning("could not build summary options for %r", family, exc_info=True)
        return None


def _summary_schema(records: list[CellRecord] | None):
    """``(header, available_columns)`` across the loaded cells, or ``(None, None)``.

    Columns are unioned rather than taken from the first cell: a collected plot
    spans the whole selection, so one odd cell should not make a family look
    unplottable for the rest.
    """
    hdr = None
    available: set[str] | None = None
    for rec in records or []:
        try:
            hdr = hdr if hdr is not None else rec.cell.schema.summary
        except Exception:  # noqa: BLE001 - try the next cell
            continue
        try:
            cols = set(rec.cell.data.summary.columns)
        except Exception:  # noqa: BLE001 - schema known, summary not readable
            continue
        available = cols if available is None else (available | cols)
    return hdr, available


def missing_summary_columns(
    columns: tuple[str, ...] | list[str], records: list[CellRecord] | None
) -> list[str]:
    """Which of ``columns`` the loaded cells do not actually carry.

    A family's ``column_builder`` names columns whether or not the data has
    them, so this is what separates "will plot" from "will render blank".
    """
    _, available = _summary_schema(records)
    if available is None:
        return []
    return [c for c in columns if c not in available]


def family_columns(family: str, records: list[CellRecord] | None = None) -> tuple[str, ...]:
    """Columns for a registry family, resolved against the loaded cells."""
    from cellpy.plotting import registry

    hdr, _ = _summary_schema(records)
    if hdr is None:
        return ()
    return tuple(registry.get(family).columns(hdr))


def summary_options_for(plot_type: str, records: list[CellRecord] | None = None):
    """Collect options for a plot type, or ``None`` for the curated ones.

    Only a cellpy family carries its own options; the curated types are plain
    column selections.
    """
    if not plot_type.startswith(FAMILY_PREFIX):
        return None
    return family_summary_options(plot_type[len(FAMILY_PREFIX) :], records)


def summary_required_columns(
    plot_type: str, basis: str, records: list[CellRecord] | None = None
) -> tuple[str, ...]:
    """The summary columns the data must already carry for this plot type.

    Same as :func:`summary_columns_for` for the curated types, but for a cellpy
    family it is the pre-derivation input set — collect makes the ``*_cv`` and
    ``mod_01_*`` columns itself, so demanding them up front would reject
    families that plot perfectly well (#106).
    """
    if plot_type.startswith(FAMILY_PREFIX):
        family = plot_type[len(FAMILY_PREFIX) :]
        hdr, _ = _summary_schema(records)
        if hdr is None:
            return ()
        try:
            return _family_required_columns(family, hdr)
        except Exception:  # noqa: BLE001 - fall back rather than break the plot
            log.warning("unknown cellpy plot family %r", family, exc_info=True)
            return ()
    return summary_columns_for(plot_type, basis, records)


def summary_columns_for(
    plot_type: str, basis: str, records: list[CellRecord] | None = None
) -> tuple[str, ...]:
    # Developer mode can pick a cellpy family directly; its own builder decides
    # the columns (and the basis), so the curated table does not apply (#97).
    if plot_type.startswith(FAMILY_PREFIX):
        family = plot_type[len(FAMILY_PREFIX) :]
        try:
            columns = family_columns(family, records)
        except Exception:  # noqa: BLE001 - fall back rather than break the plot
            log.warning("unknown cellpy plot family %r", family, exc_info=True)
            columns = ()
        if columns:
            return columns
        return ()

    s = _BASIS_SUFFIX.get(basis, "_gravimetric")
    table: dict[str, tuple[str, ...]] = {
        # CE on top (#81); pair with category_orders so Group avg cannot reorder.
        "capacity_ce": ("coulombic_efficiency", f"charge_capacity{s}", f"discharge_capacity{s}"),
        "capacity": (f"charge_capacity{s}", f"discharge_capacity{s}"),
        "charge_capacity": (f"charge_capacity{s}",),
        "discharge_capacity": (f"discharge_capacity{s}",),
        "coulombic_efficiency": ("coulombic_efficiency",),
        "cumulated_ce": ("cumulated_coulombic_efficiency",),
        "capacity_loss": (f"charge_capacity_loss{s}", f"discharge_capacity_loss{s}"),
        "end_voltages": ("potential_end_charge", "potential_end_discharge"),
        "internal_resistance": ("ir_charge", "ir_discharge"),
        "c_rate": ("charge_c_rate", "discharge_c_rate"),
    }
    return table.get(plot_type, table["capacity_ce"])


_PANEL_LABELS = {
    "charge_capacity": "Charge",
    "discharge_capacity": "Discharge",
    "coulombic_efficiency": "CE",
    "cumulated_coulombic_efficiency": "Cum. CE",
    "charge_capacity_loss": "Charge loss",
    "discharge_capacity_loss": "Discharge loss",
    "potential_end_charge": "EOC V",
    "potential_end_discharge": "EOD V",
    "ir_charge": "IR charge",
    "ir_discharge": "IR discharge",
    "charge_c_rate": "Charge C-rate",
    "discharge_c_rate": "Discharge C-rate",
}


def _panel_label(column: str) -> str:
    """Short UI label for a summary facet column id."""
    base = column
    for suffix in ("_gravimetric", "_areal"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
            break
    return _PANEL_LABELS.get(base, base.replace("_", " "))


def _pretty_unit_text(label: str) -> str:
    """Normalize cellpy unit markup for plot titles (``cm**2`` → ``cm²``)."""
    return label.replace("**2", "²").replace("**3", "³")


def _capacity_mode_from_column(column: str) -> tuple[str, str | None]:
    """Strip basis suffix; return ``(base_id, mode|None)``."""
    for mode, suffix in (("gravimetric", "_gravimetric"), ("areal", "_areal")):
        if column.endswith(suffix):
            return column[: -len(suffix)], mode
    return column, None


#: Display names for summary columns fed to cellpy label builders (#38).
_SUMMARY_LABEL_SPECS: dict[str, tuple[str, str | None]] = {
    # base_id → (human name, physical_property or None for quantity_label-only)
    "charge_capacity": ("Charge capacity", "capacity"),
    "discharge_capacity": ("Discharge capacity", "capacity"),
    "charge_capacity_loss": ("Charge capacity loss", "capacity"),
    "discharge_capacity_loss": ("Discharge capacity loss", "capacity"),
    "coulombic_efficiency": ("Coulombic efficiency", None),
    "cumulated_coulombic_efficiency": ("Cumulated coulombic efficiency", None),
    "potential_end_charge": ("End-of-charge voltage", "voltage"),
    "potential_end_discharge": ("End-of-discharge voltage", "voltage"),
    "ir_charge": ("IR charge", "resistance"),
    "ir_discharge": ("IR discharge", "resistance"),
    "charge_c_rate": ("Charge C-rate", None),
    "discharge_c_rate": ("Discharge C-rate", None),
}


def _summary_column_axis_label(column: str) -> str:
    """One human axis title for a summary ``variable`` column id (#38)."""
    from cellpy.plotting import quantity_label, units_quantity_label

    base, mode = _capacity_mode_from_column(column)
    spec = _SUMMARY_LABEL_SPECS.get(base)
    if spec is None:
        try:
            from cellpy.plotting.collected import _pretty_variable_label

            return _pretty_unit_text(_pretty_variable_label(column))
        except Exception:  # noqa: BLE001 - cosmetics stay best-effort
            return base.replace("_", " ").title()

    name, physical = spec
    if physical == "capacity":
        # Absolute capacity columns have no suffix in this app.
        use_mode = mode or "absolute"
        return _pretty_unit_text(units_quantity_label(name, "capacity", mode=use_mode))
    if physical is not None:
        return _pretty_unit_text(units_quantity_label(name, physical, mode=mode))
    # CE / C-rate: no CellpyUnits physical_property yet (painpoint §18).
    unit = "%" if "efficiency" in base else "C"
    return quantity_label(name, unit)


def summary_y_label_mapper(columns: tuple[str, ...] | list[str]) -> dict[str, str]:
    """``variable →`` unit-bearing axis title via cellpy label builders (#38)."""
    return {col: _summary_column_axis_label(col) for col in columns}


def summary_panels_for(plot_type: str, basis: str) -> list[dict[str, str]]:
    """Panel descriptors (column id + short label) for summary y-range widgets."""
    return [
        {"id": col, "label": _panel_label(col)}
        for col in summary_columns_for(plot_type, basis)
    ]


def summary_columns(basis: str, charge: bool, discharge: bool, efficiency: bool) -> tuple[str, ...]:
    """Legacy charge/discharge/CE column selection (kept for tests)."""
    suffix = _BASIS_SUFFIX.get(basis, "_gravimetric")
    cols: list[str] = []
    if charge:
        cols.append(f"charge_capacity{suffix}")
    if discharge:
        cols.append(f"discharge_capacity{suffix}")
    if efficiency:
        cols.append("coulombic_efficiency")
    return tuple(cols) or (f"charge_capacity{suffix}",)


# --------------------------------------------------------------------------- #
# Collections
# --------------------------------------------------------------------------- #


def _rate_kwargs(
    rate: float | None,
    rate_on: tuple[str, ...] | None,
    rate_std: float | None,
) -> dict:
    """cellpy rate-filter overrides. Omitted keys keep SummaryOptions defaults."""
    kwargs: dict = {}
    if rate is not None:
        kwargs["rate"] = rate
    if rate_on:
        kwargs["rate_on"] = tuple(rate_on)
    if rate_std is not None:
        kwargs["rate_std"] = rate_std
    return kwargs


def collection_is_empty(collection) -> bool:
    """True when a collected frame has no rows."""
    data = getattr(collection, "data", None)
    if data is None:
        return True
    height = getattr(data, "height", None)
    if height is not None:
        return height == 0
    return len(data) == 0


def no_matching_cycles_message(rate: float) -> str:
    """Shared chart and export wording when a C-rate filter matches nothing."""
    return f"No cycles match C-rate {rate:g}."


def summary_collection(
    records: list[CellRecord],
    *,
    columns: tuple[str, ...],
    group_it: bool = False,
    max_cycle: int | None = None,
    options=None,
    rate: float | None = None,
    rate_on: tuple[str, ...] | None = None,
    rate_std: float | None = None,
    use_cache: bool = True,
):
    """Collect summaries, optionally under a family's own :class:`SummaryOptions`.

    ``options`` comes from :func:`family_summary_options` and already carries
    the family's ``columns``, CV split and transforms; the app only layers its
    own grouping, cycle cap, and C-rate filter on top (#868, #197). Without it
    this is the plain column collect the curated plot types use.
    """
    rate_kwargs = _rate_kwargs(rate, rate_on, rate_std)

    def build():
        if options is not None:
            return collect_summaries(
                _batch(records),
                options=options.replace(
                    only_selected=False,  # records handed in are already the selected set
                    group_it=group_it,
                    max_cycle=max_cycle,
                    **rate_kwargs,
                ),
            )
        return collect_summaries(
            _batch(records),
            columns=columns,
            only_selected=False,
            group_it=group_it,
            max_cycle=max_cycle,
            **rate_kwargs,
        )

    return plot_cache.cached_collect(
        "summary_collection",
        records,
        {
            "columns": columns,
            "group_it": group_it,
            "max_cycle": max_cycle,
            "options": options,
            "rate": rate,
            "rate_on": rate_on,
            "rate_std": rate_std,
        },
        build,
        use_cache=use_cache,
    )


def cycles_collection(
    records: list[CellRecord],
    *,
    cycles: tuple[int, ...],
    mode: str | None = None,
    method: str | None = None,
    use_cache: bool = True,
):
    def build():
        opts = CurveOptions(cycles=cycles)
        changes = {}
        if mode:
            changes["mode"] = mode
        if method:
            changes["method"] = method
        if changes:
            opts = opts.replace(**changes)
        return collect_cycles(_batch(records), options=opts)

    return plot_cache.cached_collect(
        "cycles_collection",
        records,
        {"cycles": cycles, "mode": mode, "method": method},
        build,
        use_cache=use_cache,
    )


def _ica_cycle_mode(mode: str | None) -> str | None:
    """Spelling cellpy's ICA/DVA labeler understands.

    The app and ``cellpy.get`` store ``full_cell``. ``cellpy.ica`` only lists
    ``full-cell`` and treats every other string as an anode, which swaps the
    charge and discharge labels (#185). Anode, cathode, empty, and an
    already-hyphenated ``full-cell`` are returned unchanged.
    """
    if not mode:
        return mode
    collapsed = "".join(ch for ch in str(mode).lower() if ch.isalnum())
    if collapsed == "fullcell":
        return "full-cell"
    return mode


@contextmanager
def _ica_cycle_modes(records: list[CellRecord]) -> Iterator[None]:
    """Show cellpy ``full-cell`` for the duration of one ICA/DVA collect.

    The library keeps ``full_cell``. The previous value is put back even when
    the collect raises, so a plot never leaves the cell in cellpy's spelling.
    """
    saved: list[tuple[object, str | None]] = []
    for record in records:
        cell = record.cell
        current = getattr(cell, "cycle_mode", None)
        translated = _ica_cycle_mode(current)
        if translated != current:
            saved.append((cell, current))
            cell.cycle_mode = translated
    try:
        yield
    finally:
        for cell, previous in saved:
            cell.cycle_mode = previous


def _ica_overrides(cycles: tuple[int, ...], voltage_resolution: float | None) -> dict:
    """Keyword overrides for ``collect_ica`` / ``collect_dva``.

    cellpy's collect-only ``cellpy.collect.IcaOptions`` is deprecated (removal
    in cellpy 2.5). Passing ``cycles`` and ``voltage_resolution`` as overrides
    gives the same recipe (cellpy's default with the resolution replaced) on
    every cellpy from this package's floor on, without the warning.
    """
    overrides: dict = {"cycles": cycles}
    if voltage_resolution is not None:
        overrides["voltage_resolution"] = voltage_resolution
    return overrides


def ica_collection(
    records: list[CellRecord],
    *,
    cycles: tuple[int, ...],
    voltage_resolution: float | None = 0.005,
    use_cache: bool = True,
):
    """Collect ICA (dQ/dV) curves, both half-cycles (``direction`` column kept).

    Direction selection is delegated to cellpy: the plot passes ``direction`` to
    ``ica_plotter`` (#821), and exports use :func:`select_ica_direction` to match
    the chart. No app-side half-cycle filter on the collect step.
    """
    def build():
        with _ica_cycle_modes(records):
            return collect_ica(_batch(records), **_ica_overrides(cycles, voltage_resolution))

    return plot_cache.cached_collect(
        "ica_collection",
        records,
        {"cycles": cycles, "voltage_resolution": voltage_resolution},
        build,
        use_cache=use_cache,
    )


def dva_collection(
    records: list[CellRecord],
    *,
    cycles: tuple[int, ...],
    voltage_resolution: float | None = None,
    use_cache: bool = True,
):
    """Collect DVA (dV/dQ) curves — the sibling of :func:`ica_collection`.

    cellpy 2.1.2a4 added ``collect_dva`` (#863); before that DVA was single-cell
    only and the app drove ``dva_plot`` directly. Going through a Collection
    means DVA gets the same grouping, multi-cell and polars export as ICA, and
    cellpy labels the ``both`` half-cycles itself (#862) — no app-side marking.
    """
    from cellpy.collect import collect_dva

    def build():
        with _ica_cycle_modes(records):
            return collect_dva(_batch(records), **_ica_overrides(cycles, voltage_resolution))

    return plot_cache.cached_collect(
        "dva_collection",
        records,
        {"cycles": cycles, "voltage_resolution": voltage_resolution},
        build,
        use_cache=use_cache,
    )


def select_ica_direction(collection, direction: str):
    """Filter a collected ICA frame to one half-cycle for **export**.

    Mirrors what cellpy's ``ica_plotter`` draws (#821) so the exported data
    matches the chart. ``both`` (or an unknown value) keeps all directions.
    """
    want = (direction or "charge").lower()
    if want not in ("charge", "discharge"):
        return collection  # "both" -> keep both half-cycles
    data = getattr(collection, "data", None)
    if data is None or getattr(data, "height", 0) == 0:
        return collection
    if "direction" not in data.columns:
        log.warning("no 'direction' column in ICA frame - export filter skipped")
        return collection
    try:
        import copy

        import polars as pl

        # The collect memo hands back the same collection. Filtering in place
        # would empty the next export that asks for the other half-cycle.
        filtered = data.filter(pl.col("direction").str.to_lowercase() == want)
        collection = copy.copy(collection)
        collection.data = filtered
    except Exception:  # noqa: BLE001 - export stays best-effort
        log.warning("could not filter ICA export by direction=%s", want, exc_info=True)
    return collection


#: The cycle column differs between the collected curve frames: cellpy's
#: cycles frame says ``cycle_num``, the ICA / DVA frames say ``cycle``.
_CYCLE_COLUMNS = ("cycle_num", "cycle")


def restrict_to_cycle_pairs(collection, pairs: set[tuple[str, int]]):
    """Keep only the ``(cell label, cycle)`` rows in ``pairs`` (#169).

    cellpy collects one ``cycles`` list for the whole batch, so "cycle 3 of A
    and cycle 7 of B" is collected as the union and narrowed here — the same
    in-place move as :func:`select_ica_direction`, so the plot and the export
    see identical rows. Labels are the ones :func:`batch_keys` produces.
    Best-effort: an unexpected frame is left alone with a warning.
    """
    data = getattr(collection, "data", None)
    if data is None or getattr(data, "height", 0) == 0:
        return collection
    cycle_col = next((c for c in _CYCLE_COLUMNS if c in data.columns), None)
    if cycle_col is None or "cell" not in data.columns:
        log.warning(
            "collected frame has no cell/cycle columns (%s) - compare filter skipped",
            list(data.columns),
        )
        return collection
    try:
        import polars as pl

        wanted = pl.DataFrame(
            {
                "cell": [cell for cell, _ in pairs],
                cycle_col: [int(cycle) for _, cycle in pairs],
            },
            schema={"cell": pl.Utf8, cycle_col: data.schema[cycle_col]},
        )
        collection.data = data.join(wanted, on=["cell", cycle_col], how="semi")
    except Exception:  # noqa: BLE001 - fall back to the full union
        log.warning("could not restrict collection to picked cycles", exc_info=True)
    return collection


def present_cycle_pairs(collection) -> set[tuple[str, int]] | None:
    """The ``(cell label, cycle)`` pairs that actually have rows (#175).

    The mirror of :func:`restrict_to_cycle_pairs`: after collecting, this says
    which requested cycles survived, so the ones that did not can be reported
    as unreadable rather than silently absent. ``None`` when the frame has no
    cell/cycle columns to judge by (then nothing can be called unreadable).
    """
    data = getattr(collection, "data", None)
    if data is None:
        return None
    if getattr(data, "height", 0) == 0:
        return set()
    cycle_col = next((c for c in _CYCLE_COLUMNS if c in data.columns), None)
    if cycle_col is None or "cell" not in data.columns:
        return None
    try:
        rows = data.select(["cell", cycle_col]).unique().rows()
    except Exception:  # noqa: BLE001
        log.warning("could not read collected cell/cycle pairs", exc_info=True)
        return None
    return {(str(cell), int(cycle)) for cell, cycle in rows if cycle is not None}


# --------------------------------------------------------------------------- #
# Figures (Collection.plot -> cellpy.plotting -> plotly) + app restyle
# --------------------------------------------------------------------------- #


def is_grouped(collection) -> bool:
    """True when the collection carries averaged (mean/std) series."""
    flag = getattr(collection, "is_grouped", None)
    if flag is not None:
        return bool(flag)
    try:  # pre-2.1.1 fallback
        return "mean" in collection.data.columns
    except Exception:  # noqa: BLE001
        return False


def _inject_app_chrome(figure_theme: str, plot_kwargs: dict) -> dict:
    """Fold theme tokens into cellpy #801 knobs before ``collection.plot``."""
    tokens = _THEME_TOKENS.get(figure_theme, _THEME_TOKENS["light"])
    opts = dict(plot_kwargs)
    layout_updates = {
        "paper_bgcolor": tokens["paper_bgcolor"],
        "plot_bgcolor": tokens["plot_bgcolor"],
        "font": {
            "family": "Inter, Segoe UI, system-ui, sans-serif",
            "size": 12,
            "color": tokens["font_color"],
        },
        "autosize": True,
    }
    caller = opts.pop("layout_updates", None) or {}
    opts["layout_updates"] = {**layout_updates, **caller}
    opts.setdefault("height_per_panel", 250)
    # Extra chrome for axis labels / bottom margin so the last facet isn't clipped (#63).
    opts.setdefault("figure_border_height", 120)
    return opts


def _trace_axis_extent(
    fig,
    which: str,
    *,
    axis_id: str | None = None,
) -> tuple[float, float] | None:
    """Min/max over finite numeric samples on trace ``x`` or ``y``.

    When ``axis_id`` is set (e.g. ``\"y2\"``), only traces attached to that
    Plotly axis are included — needed for one-sided summary facet ranges.
    """
    import math

    axis_attr = "xaxis" if which == "x" else "yaxis"
    vals: list[float] = []
    for tr in fig.data:
        if axis_id is not None:
            tr_axis = str(getattr(tr, axis_attr, None) or which)
            if tr_axis != axis_id:
                continue
        arr = getattr(tr, which, None)
        if arr is None:
            continue
        try:
            iterable = list(arr)
        except TypeError:
            continue
        for raw in iterable:
            try:
                num = float(raw)
            except (TypeError, ValueError):
                continue
            if math.isfinite(num):
                vals.append(num)
    if not vals:
        return None
    return min(vals), max(vals)


def _resolve_axis_range(
    fig,
    which: str,
    partial,
    *,
    axis_id: str | None = None,
) -> list[float] | None:
    """Turn ``[lo|None, hi|None]`` into a concrete ``[lo, hi]`` using data."""
    if not partial or len(partial) != 2:
        return None
    lo, hi = partial[0], partial[1]
    if lo is None and hi is None:
        return None
    if lo is None or hi is None:
        extent = _trace_axis_extent(fig, which, axis_id=axis_id)
        if extent is None:
            return None
        if lo is None:
            lo = extent[0]
        if hi is None:
            hi = extent[1]
    try:
        lo_f, hi_f = float(lo), float(hi)
    except (TypeError, ValueError):
        return None
    if lo_f < hi_f:
        return [lo_f, hi_f]
    return None


def _y_id_from_layout_key(layout_key: str) -> str:
    """``yaxis`` → ``y``, ``yaxis2`` → ``y2``."""
    if layout_key == "yaxis":
        return "y"
    if layout_key.startswith("yaxis"):
        return "y" + layout_key[len("yaxis") :]
    return "y"


def _apply_xy_ranges(fig, *, x_range=None, y_range=None) -> None:
    """Pin axes to ``[lo, hi]``; missing ends use the data extent."""
    resolved_x = _resolve_axis_range(fig, "x", x_range)
    if resolved_x:
        try:
            fig.update_xaxes(range=resolved_x, autorange=False)
        except Exception:  # noqa: BLE001
            log.warning("could not apply x_range=%r", x_range, exc_info=True)
    resolved_y = _resolve_axis_range(fig, "y", y_range)
    if resolved_y:
        try:
            fig.update_yaxes(range=resolved_y, autorange=False)
        except Exception:  # noqa: BLE001
            log.warning("could not apply y_range=%r", y_range, exc_info=True)


#: cellpy names the band edges of a spread plot; the mean line keeps the group.
_SPREAD_BOUND_PREFIXES = ("upper bound", "lower bound")


def _add_spread_hover(fig) -> None:
    """Give spread traces the hover the plain group-average plot already has (#40).

    ``spread_plot`` builds its traces with bare ``go.Scatter`` and never sets a
    hovertemplate, so turning Spread on drops hover entirely — group, variable,
    cycle and value all disappear. Everything needed is on the figure: the group
    is the mean trace's name, and the variable is the y-axis title the user is
    already reading. The band edge gives the spread itself, so the mean carries
    ``± std`` as customdata.

    Best-effort by design: hover is chrome, and a figure without it still draws.
    """
    try:
        import numpy as np

        for (_, yaxis), traces in _facet_traces(fig).items():
            variable = _axis_title(fig, yaxis)
            mean_tr = None
            for tr in traces:
                name = str(getattr(tr, "name", "") or "")
                if name.lower().startswith(_SPREAD_BOUND_PREFIXES):
                    # A band edge is not a data series; hovering it would report
                    # "mean+std" as though it were a measurement.
                    tr.hoverinfo = "skip"
                    if mean_tr is not None and name.lower().startswith("upper bound"):
                        _attach_spread(mean_tr, tr, variable, np)
                        mean_tr = None
                    continue
                mean_tr = tr
                tr.hovertemplate = _spread_hovertemplate(name, variable, spread=False)
    except Exception:  # noqa: BLE001 - hover is chrome, never break the chart
        log.warning("could not add hover to spread traces", exc_info=True)


def _spread_hovertemplate(group: str, variable: str, *, spread: bool) -> str:
    """Match the fields the non-averaged plot shows: series, variable, x, y."""
    value = "mean=%{y:.4g} ± %{customdata:.3g}" if spread else "mean=%{y:.4g}"
    return (
        f"group={group}<br>variable={variable}<br>cycle=%{{x}}<br>{value}<extra></extra>"
    )


def _attach_spread(mean_tr, upper_tr, variable: str, np) -> None:
    """Put the band half-width on the mean trace so hover can show ``± std``."""
    try:
        mean_y = np.asarray(mean_tr.y, dtype=float)
        upper_y = np.asarray(upper_tr.y, dtype=float)
        if mean_y.shape != upper_y.shape:
            return
        # A plain list, not the numpy array: plotly.io serialises arrays as a
        # base64 {dtype, bdata} blob that plotly.js does not decode for
        # customdata, so the tooltip would read "± NaN".
        mean_tr.customdata = [float(v) for v in np.abs(upper_y - mean_y)]
        mean_tr.hovertemplate = _spread_hovertemplate(
            str(mean_tr.name or ""), variable, spread=True
        )
    except Exception:  # noqa: BLE001 - keep the plain mean hover
        log.warning("could not attach spread to hover", exc_info=True)


def _facet_traces(fig) -> dict[tuple[str, str], list]:
    """Traces grouped by the subplot they live on, in figure order."""
    out: dict[tuple[str, str], list] = {}
    for tr in fig.data:
        key = (getattr(tr, "xaxis", None) or "x", getattr(tr, "yaxis", None) or "y")
        out.setdefault(key, []).append(tr)
    return out


def _axis_title(fig, yaxis: str) -> str:
    """The y-axis title for ``y``/``y2``/… — what names the facet on screen."""
    key = "yaxis" + yaxis[1:]
    axis = fig.layout[key] if key in fig.layout else None
    text = getattr(getattr(axis, "title", None), "text", None) or ""
    # Titles are pretty-printed and may wrap; hover wants one line.
    return text.replace("<br>", " ").strip()


def figure_json(
    collection,
    *,
    spread: bool = False,
    figure_theme: str = "light",
    color_scheme: str = "cellpy",
    overlay: bool = False,
    warnings: list[str] | None = None,
    group_titles: dict[str, str] | None = None,
    cell_groups: dict[str, int] | None = None,
    group_shade: bool = True,
    shade_spread: float = 1.0,
    use_cache: bool = True,
    **plot_kwargs,
) -> str:
    # Ranges stay out of ``collection.plot`` so they win over any share_y
    # matching cellpy already applied (#60/#54).
    incoming = dict(plot_kwargs)
    x_range = incoming.pop("x_range", None)
    y_range = incoming.pop("y_range", None)
    y_ranges = incoming.pop("y_ranges", None)
    # Spread only means something once the collection is actually grouped.
    draw_spread = bool(spread) and is_grouped(collection)

    def build_base():
        opts = _inject_app_chrome(figure_theme, incoming)
        # cellpy ≥2.1.2 honours share_y / match_axes on the collection itself,
        # incl. the group-avg + spread path (#816/#817), so no app re-link here.
        fig = collection.plot(spread=draw_spread, **opts)
        # Facet axes before the spread hover rewrites ``variable=<column id>``
        # into the pretty title (#186).
        var_to_axes = _variable_axis_map(fig) if y_ranges else None
        if draw_spread:
            _add_spread_hover(fig)
        if overlay:
            # Before _restyle so legend truncation and the colorway see the
            # final "<cell> · cycle n" names (#169).
            fig = _overlay_facets(
                fig, height=opts["height_per_panel"] + opts["figure_border_height"]
            )
        return fig, var_to_axes

    def finish(fig, var_to_axes):
        _restyle(
            fig,
            figure_theme=figure_theme,
            color_scheme=color_scheme,
            cell_groups=cell_groups,
            group_shade=group_shade,
            shade_spread=shade_spread,
        )
        if group_titles and not is_grouped(collection):
            _apply_group_titles(fig, group_titles)
        if y_ranges:
            _apply_y_ranges(fig, y_ranges, var_to_axes=var_to_axes)
        else:
            _apply_xy_ranges(fig, x_range=x_range, y_range=y_range)
        _stamp_warnings(fig, warnings)
        return pio.to_json(fig)

    try:
        return plot_cache.cached_figure(
            {
                "kind": "figure_json",
                "collection": id(collection),
                "spread": spread,
                "figure_theme": figure_theme,
                "overlay": overlay,
                "warnings": warnings,
                "group_titles": group_titles,
                "cell_groups": cell_groups,
                "x_range": x_range,
                "y_range": y_range,
                "y_ranges": y_ranges,
                **incoming,
            },
            build_base,
            finish,
            use_cache=use_cache,
        )
    except Exception as exc:  # noqa: BLE001 - never leave the user with a broken chart
        return _empty_figure_json(
            f"Could not render this plot ({exc}).",
            figure_theme=figure_theme,
            warnings=warnings,
        )


def _stamp_warnings(fig, warnings: list[str] | None) -> None:
    """Carry user-facing notes in ``layout.meta.warnings`` (#175).

    Plotly's ``meta`` is free-form and survives ``to_json`` / ``react``, so the
    figure endpoints keep returning a plain figure while the UI can still show
    "cell X: cycles 22–24 not in data" next to the chart.
    """
    if not warnings:
        return
    meta = dict(fig.layout.meta or {}) if isinstance(fig.layout.meta, dict) else {}
    meta["warnings"] = [str(w) for w in warnings]
    fig.update_layout(meta=meta)


def raw_figure_json(
    cell,
    *,
    plot_type: str = "voltage-current",
    max_points: int = 4000,
    figure_theme: str = "light",
    color_scheme: str = "cellpy",
    x_range=None,
    y_range=None,
    cache_token: tuple | None = None,
    use_cache: bool = True,
) -> str:
    """Raw time-series traces for one cell, via cellpy's ``raw_plot``.

    cellpy 2.1.2 bounds the payload itself (``max_points``, #867) — 7.3 MB down
    to 0.2 MB for a demo cell — so the app no longer strides the traces. It does
    still say when the plot is downsampled, which ``raw_plot`` does not.
    """
    from cellpy.utils.plotutils import raw_plot

    token = cache_token if cache_token is not None else id(cell)

    def build_base():
        fig = raw_plot(
            cell, plot_type=plot_type, backend="plotly", max_points=max_points
        )
        return fig, None

    def finish(fig, _extra):
        _restyle(fig, figure_theme=figure_theme, color_scheme=color_scheme)
        _apply_xy_ranges(fig, x_range=x_range, y_range=y_range)
        _note_downsampling(fig, cell)
        return pio.to_json(fig)

    try:
        return plot_cache.cached_figure(
            {
                "kind": "raw",
                "token": token,
                "plot_type": plot_type,
                "max_points": max_points,
                "figure_theme": figure_theme,
                "x_range": x_range,
                "y_range": y_range,
            },
            build_base,
            finish,
            use_cache=use_cache,
        )
    except Exception as exc:  # noqa: BLE001 - never leave the user with a broken chart
        return _empty_figure_json(
            f"Could not render raw data ({exc}).", figure_theme=figure_theme
        )


def cycle_info_figure_json(
    cell,
    *,
    cycles: tuple[int, ...],
    figure_theme: str = "light",
    color_scheme: str = "cellpy",
    cache_token: tuple | None = None,
    use_cache: bool = True,
) -> str:
    """Raw traces annotated with step/cycle info, via cellpy's ``cycle_info_plot``.

    Bounded by the cycle selection rather than a point cap: one trace per cycle,
    ~1.5k points each, so there is nothing to thin.
    """
    from cellpy.utils.plotutils import cycle_info_plot

    token = cache_token if cache_token is not None else id(cell)

    def build_base():
        # get_axes=True is what returns the *figure* on the plotly backend;
        # without it cycle_info_plot returns None.
        fig = cycle_info_plot(
            cell, cycle=list(cycles), backend="plotly", get_axes=True
        )
        if fig is None:
            raise RuntimeError("cellpy returned no cycle-info figure for this selection.")
        return fig, None

    def finish(fig, _extra):
        _restyle(fig, figure_theme=figure_theme, color_scheme=color_scheme)
        return pio.to_json(fig)

    try:
        return plot_cache.cached_figure(
            {
                "kind": "cycle_info",
                "token": token,
                "cycles": cycles,
                "figure_theme": figure_theme,
            },
            build_base,
            finish,
            use_cache=use_cache,
        )
    except RuntimeError as exc:
        return _empty_figure_json(str(exc), figure_theme=figure_theme)
    except Exception as exc:  # noqa: BLE001
        return _empty_figure_json(
            f"Could not render cycle info ({exc}).", figure_theme=figure_theme
        )


def _note_downsampling(fig, cell) -> None:
    """Say so when cellpy downsampled — a silently thinned plot is misleading.

    ``raw_plot`` honours ``max_points`` but draws no attention to it, so compare
    the longest trace with the raw frame and report the real numbers rather than
    assuming how cellpy picked the points.
    """
    try:
        shown = max(
            (0 if getattr(tr, "x", None) is None else len(tr.x) for tr in fig.data),
            default=0,
        )
        total = len(cell.data.raw)
        if not shown or shown >= total:
            return
        fig.add_annotation(
            text=f"showing {shown:,} of {total:,} points",
            xref="paper", yref="paper", x=1, y=1.04,
            xanchor="right", yanchor="bottom",
            showarrow=False, font=dict(size=10, color="#9aa5b1"),
        )
    except Exception:  # noqa: BLE001 - cosmetics stay best-effort
        log.warning("could not annotate downsampling", exc_info=True)


def _variable_axis_map(fig) -> dict[str, tuple[str, str]]:
    """Map facet ``variable`` → ``(xaxis_id, yaxis_id)`` from base traces.

    Prefer hover ``variable=…`` over y-axis title text: cellpy ≥2.1.1.post4
    pretty-prints axis titles (``Charge Capacity``) while hover keeps the
    column id (``charge_capacity_gravimetric``), which is what secondary
    figures still use for remapping.
    """
    out: dict[str, tuple[str, str]] = {}
    for tr in fig.data:
        var = _trace_variable(tr)
        if not var or var in out:
            continue
        x_id = getattr(tr, "xaxis", None) or "x"
        y_id = getattr(tr, "yaxis", None) or "y"
        out[var] = (str(x_id), str(y_id))
    return out


def _trace_variable(tr) -> str | None:
    """Pull ``variable=<name>`` from a PX hovertemplate, if present."""
    ht = getattr(tr, "hovertemplate", None) or ""
    for part in str(ht).split("<br>"):
        if part.startswith("variable="):
            return part.split("=", 1)[1].split("<", 1)[0].strip() or None
    return None


def _layout_key_for_y_id(y_id: str) -> str:
    """Plotly layout key for a trace ``yaxis`` id (``y`` → ``yaxis``, …)."""
    return "yaxis" if y_id == "y" else f"yaxis{y_id[1:]}"


def _apply_y_ranges(
    fig, y_ranges: dict, *, var_to_axes: dict[str, tuple[str, str]] | None = None
) -> None:
    """Set per-facet ``[lo, hi]`` on the merged summary figure (#60 / #54).

    Prefer hover ``variable=…`` → axis map (same source as secondary remapping).
    Fall back to cellpy's facet/title resolver so spread bands (no hover
    ``variable=``) still match pretty axis titles.

    ``var_to_axes`` is that map taken *before* the app rewrote any hover text;
    :func:`figure_json` passes it because the spread hover (#40) replaces the
    column id with the axis title, which otherwise left every range unmatched
    on the Group avg + Spread path (#186).

    Either end of ``[lo, hi]`` may be null; the missing end is filled from that
    facet's trace extent (same idea as cycles/ICA ``x_range`` / ``y_range``).
    """
    if not y_ranges:
        return
    try:
        from cellpy.plotting.collected import _yaxis_key_for_variable
    except Exception:  # noqa: BLE001
        _yaxis_key_for_variable = None  # type: ignore[assignment]

    try:
        fig.update_yaxes(matches=None)
    except Exception:  # noqa: BLE001
        pass

    if var_to_axes is None:
        var_to_axes = _variable_axis_map(fig)
    for variable, y_range in y_ranges.items():
        if y_range is None:
            continue
        layout_key = None
        y_id = None
        axes = var_to_axes.get(variable)
        if axes:
            y_id = str(axes[1])
            layout_key = _layout_key_for_y_id(y_id)
        elif _yaxis_key_for_variable is not None:
            try:
                layout_key = _yaxis_key_for_variable(fig, variable)
            except Exception:  # noqa: BLE001
                layout_key = None
            if layout_key:
                y_id = _y_id_from_layout_key(layout_key)
        if not layout_key or layout_key not in fig.layout:
            log.warning(
                "y_ranges key %r did not match a summary facet axis; ignoring",
                variable,
            )
            continue
        resolved = _resolve_axis_range(fig, "y", y_range, axis_id=y_id)
        if not resolved:
            log.warning("ignoring invalid y_ranges[%r]=%r", variable, y_range)
            continue
        try:
            fig.layout[layout_key].update(range=resolved, autorange=False)
        except Exception:  # noqa: BLE001
            log.warning("could not apply y_ranges[%r]", variable, exc_info=True)


def _empty_figure_json(
    message: str, *, figure_theme: str = "light", warnings: list[str] | None = None
) -> str:
    import plotly.graph_objects as go

    tokens = _THEME_TOKENS.get(figure_theme, _THEME_TOKENS["light"])
    fig = go.Figure()
    _restyle(fig, figure_theme=figure_theme, color_scheme="cellpy")
    fig.add_annotation(
        text=message, showarrow=False, xref="paper", yref="paper",
        x=0.5, y=0.5, font=dict(size=14, color=tokens["annotation"]),
    )
    fig.update_xaxes(visible=False)
    fig.update_yaxes(visible=False)
    _stamp_warnings(fig, warnings)
    return pio.to_json(fig)


_LEGEND_NAME_LIMIT = 24
_FACET_STRIP_RIGHT_PAD = 72  # px reserved for right-side PX facet strip labels


def _truncate_label(name: str, limit: int = _LEGEND_NAME_LIMIT) -> str:
    if len(name) <= limit:
        return name
    return name[: limit - 1] + "…"


def _preserve_full_name_on_hover(tr, full_name: str) -> None:
    """Keep the full identity discoverable when display ``name`` is truncated.

    Plotly Express facet traces ship a ``hovertemplate`` that already embeds the
    full cell label as a literal prefix — leave that alone. When there is no
    template, fall back to ``hovertext`` (ignored by Plotly if a template exists).
    """
    template = getattr(tr, "hovertemplate", None)
    if template:
        return
    try:
        tr.hovertext = full_name
    except Exception:  # noqa: BLE001
        pass


def _shorten_legend(fig) -> int:
    """Truncate long legend-facing labels; return longest *displayed* length.

    Journal cells (especially merged runs) can have very long names that
    otherwise blow the legend up and squash the plot. Shortening always runs
    even when cosmetic layout updates fail later in :func:`_restyle`.
    """
    longest = 0
    for tr in fig.data:
        name = getattr(tr, "name", None)
        if name:
            if len(name) > _LEGEND_NAME_LIMIT:
                _preserve_full_name_on_hover(tr, name)
                tr.name = _truncate_label(name)
            longest = max(longest, len(tr.name))

        # PX sometimes puts the series identity on legendgroup instead of (or
        # as well as) name — keep the two consistent when group looks like a label.
        group = getattr(tr, "legendgroup", None)
        if isinstance(group, str) and len(group) > _LEGEND_NAME_LIMIT:
            # Numeric / short group ids ("1") are left alone; long label-like
            # groups get the same truncation as name.
            if not group.isdigit():
                tr.legendgroup = _truncate_label(group)
                longest = max(longest, len(tr.legendgroup))
    return longest


def _has_right_facet_strips(fig) -> bool:
    """True when PX facet annotations sit on the right edge (collide with legend)."""
    annotations = getattr(fig.layout, "annotations", None) or ()
    for ann in annotations:
        try:
            if float(getattr(ann, "x", 0) or 0) >= 0.9 and getattr(ann, "textangle", 0) in (90, -90):
                return True
        except (TypeError, ValueError):
            continue
    return False


def _tidy_facet_annotations(fig) -> None:
    """Best-effort cleanup if a ``variable=…`` strip slipped past cellpy.

    cellpy ≥2.1.1.post4 pretty-prints facet labels by default (#801); keep this
    as a narrow fallback for older frames or edge paths.
    """
    annotations = getattr(fig.layout, "annotations", None) or ()
    for ann in annotations:
        text = getattr(ann, "text", None)
        if isinstance(text, str) and text.startswith("variable="):
            ann.text = text.split("=", 1)[1]


#: Default Plotly colorway, used when a figure's template carries none.
_FALLBACK_COLORWAY = (
    "#636efa", "#EF553B", "#00cc96", "#ab63fa", "#FFA15A",
    "#19d3f3", "#FF6692", "#B6E880", "#FF97FF", "#FECB52",
)


def _trace_cell_label(tr, facet_labels: dict[tuple[str, str], str]) -> str:
    """Which cell a per-cell facet trace belongs to.

    Plotly Express writes ``cell=<label>`` into every trace's hovertemplate,
    which is exact. The facet strip annotation is the fallback.
    """
    ht = str(getattr(tr, "hovertemplate", None) or "")
    for part in ht.split("<br>"):
        if part.startswith("cell="):
            label = part.split("=", 1)[1].split("<", 1)[0].strip()
            if label:
                return label
    key = (str(getattr(tr, "xaxis", None) or "x"), str(getattr(tr, "yaxis", None) or "y"))
    return facet_labels.get(key, "")


def _facet_labels_by_axes(fig) -> dict[tuple[str, str], str]:
    """Facet strip text per ``(xaxis, yaxis)`` pair, matched on axis domain.

    PX positions each strip annotation at the horizontal centre and top of its
    facet, so the pair whose domains contain that point owns the label.
    """
    out: dict[tuple[str, str], str] = {}
    axes = fig.to_dict().get("layout", {})
    annotations = getattr(fig.layout, "annotations", None) or ()
    for key in _facet_traces(fig):
        x_id, y_id = key
        x_dom = axes.get(_layout_key_for_x_id(x_id), {}).get("domain") or [0, 1]
        y_dom = axes.get(_layout_key_for_y_id(y_id), {}).get("domain") or [0, 1]
        for ann in annotations:
            try:
                ax, ay = float(ann.x), float(ann.y)
            except (TypeError, ValueError):
                continue
            if x_dom[0] - 1e-6 <= ax <= x_dom[1] + 1e-6 and abs(ay - y_dom[1]) < 0.02:
                out[key] = str(ann.text or "")
                break
    return out


def _layout_key_for_x_id(x_id: str) -> str:
    return "xaxis" if x_id == "x" else f"xaxis{x_id[1:]}"


def _overlay_label(cell: str, series: str, limit: int = _LEGEND_NAME_LIMIT) -> str:
    """``"<cell> · cycle <n>"`` that still fits the legend after truncation.

    :func:`_shorten_legend` cuts long names from the right, which would drop the
    cycle — the one part that differs between two curves of the same cell — so
    the cell label is what gets shortened.
    """
    # cellpy names "both"-direction traces "<n>, charge" / "<n>, discharge";
    # keep the half-cycle visible without it eating the whole legend width.
    series = series.replace(", discharge", " dchg").replace(", charge", " chg")
    suffix = f" · cycle {series}" if series else ""
    room = max(6, limit - len(suffix))
    return _truncate_label(cell, room) + suffix


def _overlay_facets(fig, *, height: int | None = None):
    """Fold a cellpy ``per_cell`` facet figure onto one axis pair (#169).

    cellpy's collected layouts both facet (``per_cell`` / ``per_cycle``); there
    is no overlay, and its colours follow the *cycle number*, so cycle 3 of two
    cells would draw in the same colour on one axis. This keeps cellpy's traces
    and data untouched and rewrites only the presentation: every trace moves to
    ``x``/``y`` and gets its own legend entry (``"<cell> · cycle <n>"``, full
    identity still in the PX hovertemplate), colours run sequentially through
    the colorway, and the facet strips and extra axes go. Returns a new figure.
    """
    import plotly.graph_objects as go

    facet_labels = _facet_labels_by_axes(fig)
    raw = fig.to_dict()
    layout = raw.get("layout", {})

    x_title = y_title = None
    for key, axis in layout.items():
        if not isinstance(axis, dict):
            continue
        text = (axis.get("title") or {}).get("text")
        if text and key.startswith("xaxis") and x_title is None:
            x_title = text
        if text and key.startswith("yaxis") and y_title is None:
            y_title = text

    colorway = (
        (layout.get("template") or {}).get("layout", {}).get("colorway")
        or layout.get("colorway")
        or _FALLBACK_COLORWAY
    )

    traces = []
    # The cycle colour bar goes: here every curve has its own colour and entry.
    curves = [tr for tr in fig.data if not _has_color_bar(tr)]
    for i, tr in enumerate(curves):
        d = tr.to_plotly_json()
        cell = _trace_cell_label(tr, facet_labels)
        series = str(d.get("name") or "")
        d["name"] = _overlay_label(cell, series)
        # Short and unique: a legend click mutes exactly this curve, and
        # _shorten_legend never truncates it into a neighbour's group.
        d["legendgroup"] = f"c{i}"
        d["showlegend"] = True
        d["xaxis"] = "x"
        d["yaxis"] = "y"
        color = colorway[i % len(colorway)]
        line = d.get("line")
        d["line"] = {**(line if isinstance(line, dict) else {}), "color": color}
        marker = d.get("marker")
        if isinstance(marker, dict):
            d["marker"] = {**marker, "color": color}
        traces.append(d)

    new_layout = {
        k: v
        for k, v in layout.items()
        if not k.startswith(("xaxis", "yaxis")) and k not in ("annotations", "grid", "width")
    }
    new_layout["xaxis"] = {"anchor": "y", "domain": [0, 1], "title": {"text": x_title or ""}}
    new_layout["yaxis"] = {"anchor": "x", "domain": [0, 1], "title": {"text": y_title or ""}}
    legend = dict(new_layout.get("legend") or {})
    legend["title"] = {"text": "Cell · cycle"}
    new_layout["legend"] = legend
    if height:
        new_layout["height"] = height
    return go.Figure(data=traces, layout=new_layout)


def _hex_to_rgba(color: str, alpha: float = 0.28) -> str:
    """Turn ``#RRGGBB`` into ``rgba(r,g,b,a)`` for translucent Plotly fills."""
    c = color.strip()
    if c.startswith("#") and len(c) == 7:
        r, g, b = (int(c[i : i + 2], 16) for i in (1, 3, 5))
        return f"rgba({r},{g},{b},{alpha})"
    if c.startswith("rgba("):
        return c
    if c.startswith("rgb("):
        return "rgba" + c[3:-1] + f",{alpha})"
    return color


def _parse_color(color) -> tuple[int, int, int] | None:
    """``#rrggbb`` / ``rgb(…)`` / ``rgba(…)`` → ``(r, g, b)``; None when unknown."""
    if not isinstance(color, str):
        return None
    c = color.strip()
    try:
        if c.startswith("#") and len(c) == 7:
            return tuple(int(c[i : i + 2], 16) for i in (1, 3, 5))  # type: ignore[return-value]
        if c.startswith("rgb"):
            parts = c[c.index("(") + 1 : c.rindex(")")].split(",")[:3]
            return tuple(int(float(p)) for p in parts)  # type: ignore[return-value]
    except (ValueError, IndexError):
        return None
    return None


# Legend series that stand for a cycle: "3", "3, charge", "3, discharge".
_CYCLE_SERIES = re.compile(r"(\d+)(?:, (?:dis)?charge)?$")


# HLS lightness the generated shades may use. The group's own colour is kept
# even when it already sits outside the window. Shades may move toward the
# window, but not further into black on a dark figure or white on a light one.
_SHADE_WINDOW: dict[str, tuple[float, float]] = {
    "light": (0.28, 0.68),
    "dark": (0.45, 0.88),
}


def _shade_series(
    base: str, n: int, *, spread: float = 1.0, theme: str = "light"
) -> list[str]:
    """``n`` shades of ``base`` — same hue, lightness spread around it (#181).

    One member keeps the base colour exactly, so a singleton group matches
    its sidebar swatch. Several members fan out from darker to lighter, the
    span growing with the count. ``spread`` is ``0``–``1`` times that span
    (``0`` paints every member the base colour). Each step is then held
    inside the figure theme's lightness window (``_SHADE_WINDOW``) so a
    dark shade stays visible on a dark plot and a light shade stays visible
    on a white one.
    """
    if n <= 1:
        return [base]
    if spread <= 0:
        return [base] * n
    rgb = _parse_color(base)
    if rgb is None:
        return [base] * n
    h, lum, sat = colorsys.rgb_to_hls(*(v / 255 for v in rgb))
    span = min(0.55, 0.22 * (n - 1)) * min(1.0, spread)
    lo, hi = _SHADE_WINDOW.get(theme, _SHADE_WINDOW["light"])
    out: list[str] = []
    for i in range(n):
        t = i / (n - 1)
        delta = (t - 0.5) * span
        if delta < 0:
            delta = max(delta, min(0.0, lo - lum))
        else:
            delta = min(delta, max(0.0, hi - lum))
        r, g, b = colorsys.hls_to_rgb(h, lum + delta, sat)
        out.append(f"#{round(r * 255):02x}{round(g * 255):02x}{round(b * 255):02x}")
    return out


def _gradient_colors(
    color_scheme: str, positions: list[float], *, theme: str = "light"
) -> list[str]:
    """Hex colours at ``positions`` (0–1) along a gradient's visible part."""
    scale, windows = _GRADIENTS[color_scheme]
    lo, hi = windows.get(theme, windows["light"])
    points = [lo + (hi - lo) * p for p in positions]
    rgbs = sample_colorscale(scale, points, colortype="tuple")
    return ["#" + "".join(f"{round(v * 255):02x}" for v in rgb) for rgb in rgbs]


def _even_positions(n: int) -> list[float]:
    """``n`` evenly spaced points on 0–1; a single one sits in the middle."""
    return [0.5] if n == 1 else [i / (n - 1) for i in range(n)]


def _has_color_bar(tr) -> bool:
    return bool(getattr(getattr(tr, "marker", None), "showscale", None))


def _split_series(loose: list[tuple[str, object]]) -> tuple[list, list, list]:
    """``(keys, traces, color bars)`` of ungrouped traces.

    A key says which traces share a colour. When every series is a cycle the
    keys are cycle numbers, so charge and discharge of one cycle share a
    colour, as in cellpy. Many cycles get a colour bar instead of a legend;
    the trace that carries it is no series.
    """
    bars = [tr for _, tr in loose if _has_color_bar(tr)]
    series = [(key, tr) for key, tr in loose if not _has_color_bar(tr)]
    keys: list = [key for key, _ in series]
    cycles = [_CYCLE_SERIES.match(key) for key in keys]
    if all(cycles):
        keys = [int(m.group(1)) for m in cycles]
    return keys, [tr for _, tr in series], bars


def _color_steps(keys: list) -> list:
    """The distinct keys: cycles by number, anything else by appearance."""
    distinct = list(dict.fromkeys(keys))
    return sorted(distinct) if all(isinstance(k, int) for k in keys) else distinct


#: Most cycle numbers written along a banded colour bar.
_BAR_TICKS = 10


def _band_color_bar(tr, color_of: dict[int, str]) -> None:
    """Turn a cycle colour bar into equal bands, one per cycle.

    Categorical colours do not blend, so a continuous bar cannot describe
    them. The bar runs over cycle *rank* and is labelled with cycle numbers.
    """
    cycles = sorted(color_of)
    n = len(cycles)
    ranks = range(0, n, math.ceil(n / _BAR_TICKS))
    tr.marker.update(
        cmin=-0.5,
        cmax=n - 0.5,
        colorscale=[
            [edge / n, color_of[cycle]]
            for i, cycle in enumerate(cycles)
            for edge in (i, i + 1)
        ],
    )
    tr.marker.colorbar.update(
        tickmode="array",
        tickvals=list(ranks),
        ticktext=[str(cycles[i]) for i in ranks],
    )


def _match_color_bar(tr, color_of: dict[int, str]) -> None:
    """Make a cycle colour bar show the colour each cycle was drawn in.

    Gradient series are spaced by rank while the bar is linear in cycle number, so every
    cycle becomes a stop on the bar at its own number.
    """
    first, last = min(color_of), max(color_of)
    tr.marker.update(
        cmin=first,
        cmax=last,
        colorscale=[
            [(cycle - first) / (last - first), color]
            for cycle, color in sorted(color_of.items())
        ],
    )


def _apply_gradient(
    fig,
    color_scheme: str,
    *,
    grouped: dict[int, dict[str, list]],
    loose: list[tuple[str, object]],
    shade_spread: float,
    figure_theme: str,
) -> None:
    """Colour series evenly along a gradient instead of by hue (#176).

    Cells that belong to a group are ordered by group, so members sit next to
    each other on the scale. ``shade_spread`` moves them between one colour per
    group (``0``) and an even step per cell (``1``). Everything else is spaced
    by cycle number when the series are cycles, else by order of appearance.
    Film heatmaps use the whole scale.
    """
    groups = sorted(grouped)
    group_positions = _even_positions(len(groups)) if groups else []
    cells = [
        (group_position, traces)
        for g, group_position in zip(groups, group_positions, strict=True)
        for traces in grouped[g].values()
    ]
    if cells:
        spread = min(1.0, max(0.0, shade_spread))
        positions = [
            (1 - spread) * group_position + spread * cell_position
            for (group_position, _), cell_position in zip(
                cells, _even_positions(len(cells)), strict=True
            )
        ]
        colors = _gradient_colors(color_scheme, positions, theme=figure_theme)
        for (_, traces), color in zip(cells, colors, strict=True):
            for tr in traces:
                _paint(tr, color)

    keys, traces, bars = _split_series(loose)
    if keys:
        steps = _color_steps(keys)
        colors = _gradient_colors(
            color_scheme, _even_positions(len(steps)), theme=figure_theme
        )
        color_of = dict(zip(steps, colors, strict=True))
        for key, tr in zip(keys, traces, strict=True):
            _paint(tr, color_of[key])
        if isinstance(steps[0], int) and len(steps) > 1:
            for bar in bars:
                _match_color_bar(bar, color_of)

    if any(getattr(tr, "coloraxis", None) for tr in fig.data):
        fig.update_layout(coloraxis_colorscale=_GRADIENTS[color_scheme][0])


def _trace_color(tr) -> str | None:
    line = getattr(tr, "line", None)
    color = getattr(line, "color", None) if line is not None else None
    if isinstance(color, str):
        return color
    marker = getattr(tr, "marker", None)
    color = getattr(marker, "color", None) if marker is not None else None
    return color if isinstance(color, str) else None


def _paint(tr, color: str) -> None:
    try:
        if getattr(tr, "line", None) is not None:
            tr.line.color = color
        if getattr(tr, "marker", None) is not None:
            tr.marker.color = color
        # Spread bands need alpha in fillcolor; tr.opacity is ignored for
        # fills or washes out the mean line when fill+line share a trace.
        fill = getattr(tr, "fill", None)
        if fill and fill != "none":
            tr.fillcolor = _hex_to_rgba(color, 0.28)
    except Exception:  # noqa: BLE001 - per-trace color is best-effort
        pass


def _apply_colorway(
    fig,
    color_scheme: str,
    *,
    cell_groups: dict[str, int] | None = None,
    group_shade: bool = True,
    shade_spread: float = 1.0,
    figure_theme: str = "light",
) -> None:
    """Colour legend series: by group when the groups are known, else per series.

    With ``cell_groups`` (#181) every trace that resolves to a group — by name
    or ``legendgroup`` — takes that group's colour, whichever way legend muting
    is set: the scheme colour at ``group - 1`` (so ``safe`` matches the sidebar
    swatches) or, for the ``cellpy`` scheme, the colour cellpy already gave the
    group. Members of a multi-cell group become shades of that colour so they
    stay distinguishable, unless ``group_shade`` is off or ``shade_spread``
    is ``0``. The fan is held inside the figure theme's lightness window.
    Traces outside any group cycle the scheme in order of appearance, as
    before; without a scheme they are left to cellpy.

    Gradient schemes (#176) use the same buckets but place them along a
    continuous scale, see :func:`_apply_gradient`.
    """
    colors = COLOR_SCHEMES.get(color_scheme)
    gradient = color_scheme in _GRADIENTS
    if not colors and not gradient and not cell_groups:
        return

    def series_of(tr) -> str:
        # A trace named after a cell is that cell's series even when legend
        # muting puts the whole group on one legendgroup.
        name = getattr(tr, "name", None)
        if cell_groups and name is not None and str(name) in cell_groups:
            return str(name)
        return str(getattr(tr, "legendgroup", None) or name or id(tr))

    def group_of(tr) -> int | None:
        if not cell_groups:
            return None
        for attr in ("name", "legendgroup"):
            value = getattr(tr, attr, None)
            if value is not None and str(value) in cell_groups:
                return cell_groups[str(value)]
        return None

    # group → series key → traces, all in order of appearance
    grouped: dict[int, dict[str, list]] = {}
    loose: list[tuple[str, object]] = []
    for tr in fig.data:
        g = group_of(tr)
        if g is None:
            loose.append((series_of(tr), tr))
        else:
            grouped.setdefault(g, {}).setdefault(series_of(tr), []).append(tr)

    spread = shade_spread if group_shade else 0.0
    if gradient:
        _apply_gradient(
            fig,
            color_scheme,
            grouped=grouped,
            loose=loose,
            shade_spread=spread,
            figure_theme=figure_theme,
        )
        return

    for g, members in grouped.items():
        if colors:
            base = colors[(g - 1) % len(colors)]
        else:
            base = next((c for traces in members.values() for tr in traces if (c := _trace_color(tr))), None)
            if base is None:
                continue
        shades = _shade_series(base, len(members), spread=spread, theme=figure_theme)
        for shade, traces in zip(shades, members.values(), strict=True):
            for tr in traces:
                _paint(tr, shade)

    if not colors:
        return
    keys, traces, bars = _split_series(loose)
    steps = _color_steps(keys)
    color_of = {key: colors[i % len(colors)] for i, key in enumerate(steps)}
    for key, tr in zip(keys, traces, strict=True):
        _paint(tr, color_of[key])
    if steps and isinstance(steps[0], int):
        for bar in bars:
            _band_color_bar(bar, color_of)


def _restyle(
    fig,
    *,
    figure_theme: str = "light",
    color_scheme: str = "cellpy",
    cell_groups: dict[str, int] | None = None,
    group_shade: bool = True,
    shade_spread: float = 1.0,
) -> None:
    """Post-plot polish: legend truncation, colorway, margins, soft axes.

    Paper/plot/font colors and panel height are preferably applied via cellpy
    ``layout_updates`` / ``height_per_panel`` (#801) in :func:`_inject_app_chrome`.
    This pass keeps app-owned legend/colorway behaviour and axis grid styling.
    """
    # Colour first, while trace names are still the full batch keys the
    # group lookup needs (#181); truncation must not share fate with the
    # best-effort cosmetics below.
    _apply_colorway(
        fig,
        color_scheme,
        cell_groups=cell_groups,
        group_shade=group_shade,
        shade_spread=shade_spread,
        figure_theme=figure_theme,
    )
    longest = _shorten_legend(fig)
    tokens = _THEME_TOKENS.get(figure_theme, _THEME_TOKENS["light"])
    try:
        strip_pad = _FACET_STRIP_RIGHT_PAD if _has_right_facet_strips(fig) else 0
        legend_w = 40 + min(longest, _LEGEND_NAME_LIMIT) * 7 if longest else 28
        right = strip_pad + legend_w
        _tidy_facet_annotations(fig)
        # Re-assert theme tokens (covers empty figures that never hit #801 knobs).
        fig.update_layout(
            paper_bgcolor=tokens["paper_bgcolor"],
            plot_bgcolor=tokens["plot_bgcolor"],
            font=dict(
                family="Inter, Segoe UI, system-ui, sans-serif",
                size=12,
                color=tokens["font_color"],
            ),
            margin=dict(l=64, r=right, t=44, b=48),
            autosize=True,
            legend=dict(
                orientation="v", x=1.005, xanchor="left", y=1, yanchor="top",
                font=dict(size=10), bgcolor=tokens["legend_bg"],
            ),
        )
        fig.update_xaxes(
            showgrid=True, gridcolor=tokens["gridcolor"], zeroline=False,
            linecolor=tokens["linecolor"], mirror=False, ticks="outside",
            tickcolor=tokens["tickcolor"],
        )
        fig.update_yaxes(
            showgrid=True, gridcolor=tokens["gridcolor"], zeroline=False,
            linecolor=tokens["linecolor"], mirror=False, ticks="outside",
            tickcolor=tokens["tickcolor"],
        )
    except Exception:  # noqa: BLE001 - cosmetics stay best-effort; names already shortened
        log.warning("figure restyle cosmetics failed", exc_info=True)


# --------------------------------------------------------------------------- #
# Export (from the collected tidy frame — csv / xlsx / parquet / json)
# --------------------------------------------------------------------------- #

EXPORT_FORMATS = ("csv", "xlsx", "parquet", "json")
FIGURE_EXPORT_FORMATS = ("png", "svg", "pdf")


def cfz_export_available() -> bool:
    """True when cellpy can write a ``.cfz`` and cellpy-figure can describe one."""
    try:
        from cellpy.plotting.bundle import save_bundle  # noqa: F401
    except ImportError:
        return False
    try:
        import cellpy_figure  # noqa: F401
    except ImportError:
        return False
    return True


def figure_export_formats() -> tuple[str, ...]:
    """Static image formats, plus ``cfz`` when the translator is installed."""
    if cfz_export_available():
        return FIGURE_EXPORT_FORMATS + ("cfz",)
    return FIGURE_EXPORT_FORMATS


_MEDIA = {
    "csv": "text/csv",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "parquet": "application/octet-stream",
    "json": "application/json",
    "png": "image/png",
    "svg": "image/svg+xml",
    "pdf": "application/pdf",
    "cfz": "application/zip",
}


def export_frame_bytes(data, fmt: str) -> tuple[bytes, str]:
    """Serialise a tidy polars frame in-memory. Returns (bytes, media_type)."""
    fmt = fmt.lower()
    buf = io.BytesIO()
    if fmt == "csv":
        buf.write(data.write_csv().encode("utf-8"))
    elif fmt == "parquet":
        data.write_parquet(buf)
    elif fmt == "json":
        buf.write(data.write_json().encode("utf-8"))
    elif fmt == "xlsx":
        data.to_pandas().to_excel(buf, index=False)
    else:
        raise ValueError(f"Unsupported export format: {fmt}")
    return buf.getvalue(), _MEDIA[fmt]


def export_bytes(collection, fmt: str) -> tuple[bytes, str]:
    """Serialise a collection's tidy frame in-memory. Returns (bytes, media_type)."""
    return export_frame_bytes(collection.data, fmt)
