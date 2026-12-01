"""Gold -> warehouse orchestration and atomic publication.

One job: plan the common Tuesday x grid coverage, build every year without loading the whole
history into memory, write CSV/Parquet atomically and record source/output checksums.
"""

from __future__ import annotations

import os
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path

from climate_platform.datamart import merge, readers, spec
from climate_platform.medallion.io import (
    atomic_replace,
    file_hash,
    outputs_complete,
    write_completion_marker,
    write_json_atomic,
)


@dataclass(frozen=True)
class MergePlan:
    weeks: tuple[date, ...]
    grid: tuple[str, ...]
    source_weeks: dict[str, tuple[date, ...]]
    dropped_weeks: tuple[date, ...]
    usdm: readers.UsdmSelection
    usgs: readers.UsgsSelection
    noaa_path: Path
    strict: bool

    def report(self, status="planned"):
        return {
            "status": status,
            "weeks": len(self.weeks),
            "grids": len(self.grid),
            "rows": len(self.weeks) * len(self.grid),
            "range": [self.weeks[0].isoformat(), self.weeks[-1].isoformat()],
            "dropped_weeks": len(self.dropped_weeks),
            "source_weeks": {
                source: len(weeks) for source, weeks in sorted(self.source_weeks.items())
            },
            "strict": self.strict,
        }


@dataclass
class BuildResult:
    plan: MergePlan
    rows: int
    outputs: dict = field(default_factory=dict)
    status: str = "complete"

    def report(self):
        payload = self.plan.report(status=self.status)
        payload["rows"] = self.rows
        payload["outputs"] = self.outputs
        return payload


def _in_range(day, start, end):
    return (start is None or day >= start) and (end is None or day <= end)


def _ensure_tuesday(weeks, source):
    bad = sorted(day for day in weeks if day.weekday() != 1)
    if bad:
        raise ValueError(
            f"{source} Gold weeks are not Tuesday: {[day.isoformat() for day in bad[:5]]}"
        )


def _missing_message(missing):
    return ", ".join(
        f"{source}={len(days)} (first {sorted(days)[0].isoformat()})"
        for source, days in sorted(missing.items())
        if days
    )


def plan_source_weeks(roots, *, start=None, end=None, strict=True, usgs_run=None):
    """Discover each source's weeks and enforce a common calendar per policy."""
    nldas_sets = readers.nldas_weeks(roots.nldas)
    products = list(nldas_sets)
    if len({tuple(sorted(values)) for values in nldas_sets.values()}) != 1:
        raise ValueError("NLDAS FORA and NOAH Gold cover different weeks")
    nldas_weeks = set(nldas_sets[products[0]])

    noaa = readers.read_noaa(roots.noaa)
    noaa_weeks = set(noaa[spec.TIME_KEY].dt.date)
    usdm = readers.discover_usdm(roots.usdm)
    usgs_run = Path(usgs_run) if usgs_run is not None else readers.discover_usgs_run(roots.usgs)
    usgs_paths = readers.usgs_weeks(usgs_run)
    usgs_weeks = set(usgs_paths)

    source_weeks = {
        "nldas": nldas_weeks,
        "noaa": noaa_weeks,
        "usdm": set(usdm.paths),
        "usgs": usgs_weeks,
    }
    for source, weeks in source_weeks.items():
        _ensure_tuesday(weeks, source.upper())
    filtered = {
        source: {day for day in weeks if _in_range(day, start, end)}
        for source, weeks in source_weeks.items()
    }
    union = set().union(*filtered.values())
    intersection = set.intersection(*filtered.values())
    if strict:
        missing = {source: union - weeks for source, weeks in filtered.items()}
        if any(missing.values()):
            raise ValueError(f"Gold weeks are incomplete: {_missing_message(missing)}")
        selected = union
        dropped = set()
    else:
        selected = intersection
        dropped = union - intersection
    if not selected:
        raise ValueError("No common Gold week in the requested range")
    return {
        "weeks": tuple(sorted(selected)),
        "dropped": tuple(sorted(dropped)),
        "source_weeks": {source: tuple(sorted(weeks)) for source, weeks in filtered.items()},
        "usdm": usdm,
        "usgs": readers.UsgsSelection(run=usgs_run, paths=usgs_paths),
        "noaa_path": readers.noaa_path(roots.noaa),
    }


def plan(roots, *, start=None, end=None, strict=True, keep_r25=False, usgs_run=None):
    discovered = plan_source_weeks(roots, start=start, end=end, strict=strict, usgs_run=usgs_run)
    weeks = discovered["weeks"]
    first_year = weeks[0].year
    nldas = readers.read_nldas_year(roots.nldas, first_year)
    nldas = nldas[nldas[spec.TIME_KEY].dt.date == weeks[0]]
    if not keep_r25:
        nldas = nldas[nldas[spec.GRID_KEY].astype(str) != spec.R25]
    grid = tuple(merge.grid_order(nldas[spec.GRID_KEY].astype(str)))
    if not grid:
        raise ValueError("NLDAS Gold reference grid is empty")
    return MergePlan(
        weeks=weeks,
        grid=grid,
        source_weeks=discovered["source_weeks"],
        dropped_weeks=discovered["dropped"],
        usdm=discovered["usdm"],
        usgs=discovered["usgs"],
        noaa_path=discovered["noaa_path"],
        strict=strict,
    )


def output_names(name, output_format):
    names = [f"{name}.manifest.json"]
    if output_format in ("csv", "both"):
        names.append(f"{name}.csv")
    if output_format in ("parquet", "both"):
        names.append(f"{name}.parquet")
    return names


def skip_if_complete(output_dir, name, output_format, overwrite):
    if overwrite:
        return False
    return outputs_complete(output_dir, spec.COMPLETE_MARKER, output_names(name, output_format))


@contextmanager
def _atomic_output(target):
    """Atomic temp file with a Windows-safe fsync (``rb+`` instead of read-only ``rb``)."""
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".tmp")
    try:
        yield temporary
        with temporary.open("rb+") as handle:
            os.fsync(handle.fileno())
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    atomic_replace(temporary, target)


def _arrow_schema():
    try:
        import pyarrow as pa
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "The datamart needs pandas/pyarrow; install requirements-datamart.txt "
            "or the project's 'datamart' extra"
        ) from exc
    fields = [
        pa.field("time", pa.int64()),
        pa.field("grid", pa.string()),
        pa.field("lon", pa.float64()),
        pa.field("lat", pa.float64()),
        pa.field("drought", pa.string()),
    ]
    fields.extend(pa.field(column, pa.float64()) for column in spec.NUMERIC_COLUMNS[2:])
    return pa.schema(fields)


def _evidence(paths):
    return [
        {"path": str(path), "size_bytes": path.stat().st_size, "sha256": file_hash(path)}
        for path in sorted(paths)
    ]


def _manifest(roots, result, name, output_format, outputs, years):
    plan = result.plan
    selected = set(plan.weeks)
    usdm_files = _evidence(path for day, path in plan.usdm.paths.items() if day in selected)
    usgs_files = _evidence(path for day, path in plan.usgs.paths.items() if day in selected)
    nldas = {}
    for product in spec.NLDAS_PRODUCT_COLUMNS:
        partitions = readers.nldas_partitions(roots.nldas, product)
        nldas[product] = _evidence(path for year, path in partitions.items() if year in years)
    return {
        "manifest_version": 1,
        "name": name,
        "status": "complete",
        "format": output_format,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "strict": plan.strict,
        "columns": list(spec.OUTPUT_COLUMNS),
        "rows": result.rows,
        "weeks": {
            "count": len(plan.weeks),
            "start": plan.weeks[0].isoformat(),
            "end": plan.weeks[-1].isoformat(),
            "dropped": [day.isoformat() for day in plan.dropped_weeks],
        },
        "grids": {"count": len(plan.grid), "r25": bool("R25" in plan.grid)},
        "sources": {
            "nldas": {"root": str(roots.nldas), "products": nldas},
            "noaa": {
                "root": str(roots.noaa),
                "file": _evidence([plan.noaa_path])[0],
            },
            "usdm": {
                "root": str(roots.usdm),
                "files": usdm_files,
                "alternatives": {
                    day.isoformat(): count
                    for day, count in sorted(plan.usdm.alternatives.items())
                    if count > 1 and day in selected
                },
            },
            "usgs": {
                "root": str(roots.usgs),
                "run": str(plan.usgs.run),
                "files": usgs_files,
            },
        },
        "outputs": outputs,
    }


def build(
    roots,
    output_dir,
    *,
    name=spec.DEFAULT_NAME,
    output_format="both",
    start=None,
    end=None,
    strict=True,
    keep_r25=False,
    overwrite=False,
    usgs_run=None,
    log=print,
):
    if output_format not in spec.FORMATS:
        raise ValueError(f"Unknown output format: {output_format}")
    output_dir = Path(output_dir)
    if skip_if_complete(output_dir, name, output_format, overwrite):
        return {"status": "SKIPPED_EXISTING", "outputs": output_names(name, output_format)}
    result_plan = plan(
        roots, start=start, end=end, strict=strict, keep_r25=keep_r25, usgs_run=usgs_run
    )
    noaa = readers.read_noaa(roots.noaa)
    years = sorted({day.year for day in result_plan.weeks})
    csv_name = f"{name}.csv"
    parquet_name = f"{name}.parquet"
    csv_path = output_dir / csv_name
    parquet_path = output_dir / parquet_name
    rows = 0

    pa, pq = _pyarrow()
    schema = _arrow_schema()
    with ExitStack() as stack:
        csv_tmp = (
            stack.enter_context(_atomic_output(csv_path))
            if output_format in ("csv", "both")
            else None
        )
        parquet_tmp = (
            stack.enter_context(_atomic_output(parquet_path))
            if output_format in ("parquet", "both")
            else None
        )
        csv_handle = (
            csv_tmp.open("w", encoding="utf-8", newline="") if csv_tmp is not None else None
        )
        writer = (
            pq.ParquetWriter(str(parquet_tmp), schema, compression="snappy")
            if parquet_tmp is not None
            else None
        )
        try:
            first = True
            for year in years:
                weeks = tuple(day for day in result_plan.weeks if day.year == year)
                week_set = set(weeks)
                usdm = readers.read_usdm(
                    {day: path for day, path in result_plan.usdm.paths.items() if day in week_set}
                )
                usgs = readers.read_usgs_year(result_plan.usgs.run, year)
                nldas = readers.read_nldas_year(roots.nldas, year)
                merged = merge.merge_year(
                    nldas,
                    usdm,
                    usgs,
                    noaa,
                    weeks=weeks,
                    grid=result_plan.grid,
                    keep_r25=keep_r25,
                )
                if len(merged) != len(weeks) * len(result_plan.grid):
                    raise ValueError(f"Warehouse year {year} has an incomplete grid")
                rows += len(merged)
                if csv_handle is not None:
                    merged.to_csv(
                        csv_handle,
                        index=False,
                        header=first,
                        na_rep="NA",
                        lineterminator="\n",
                    )
                if writer is not None:
                    writer.write_table(
                        pa.Table.from_pandas(merged, schema=schema, preserve_index=False)
                    )
                log(f"merged {year}: {len(merged)} rows")
                first = False
        finally:
            if csv_handle is not None:
                csv_handle.flush()
                os.fsync(csv_handle.fileno())
                csv_handle.close()
            if writer is not None:
                writer.close()

    expected = len(result_plan.weeks) * len(result_plan.grid)
    if rows != expected:
        raise ValueError(f"Warehouse row count {rows} does not match the plan {expected}")
    outputs = {}
    for file_name, path in [(csv_name, csv_path), (parquet_name, parquet_path)]:
        if path.is_file():
            outputs[file_name] = {
                "path": str(path),
                "size_bytes": path.stat().st_size,
                "sha256": file_hash(path),
            }
    result = BuildResult(plan=result_plan, rows=rows, outputs=outputs)
    manifest = _manifest(roots, result, name, output_format, outputs, years)
    manifest_path = output_dir / f"{name}.manifest.json"
    write_json_atomic(manifest_path, manifest)
    write_completion_marker(
        output_dir,
        spec.COMPLETE_MARKER,
        {
            file_name: path
            for file_name, path in [
                (csv_name, csv_path),
                (parquet_name, parquet_path),
                (f"{name}.manifest.json", manifest_path),
            ]
            if path.is_file()
        },
    )
    return result.report()


def _pyarrow():
    try:
        import pyarrow as pa
        import pyarrow.parquet as pq
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "The datamart needs pandas/pyarrow; install requirements-datamart.txt "
            "or the project's 'datamart' extra"
        ) from exc
    return pa, pq
