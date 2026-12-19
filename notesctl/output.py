import json

from .colors import C, safe_table_cell


def emit_json(value: object) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


def emit_table(rows: list[dict], columns: list[tuple[str, str]]) -> None:
    if not rows:
        print(C.dim("No results."))
        return
    widths = []
    for key, title in columns:
        width = len(title)
        for row in rows:
            width = max(width, len(safe_table_cell(row.get(key, ""))))
        widths.append(min(width, 48))
    header = "  ".join(title.ljust(width) for (_, title), width in zip(columns, widths))
    print(C.bold(header))
    print(C.dim("  ".join("-" * width for width in widths)))
    for row in rows:
        cells = []
        for (key, _title), width in zip(columns, widths):
            value = safe_table_cell(row.get(key, ""))
            if len(value) > width:
                value = value[: max(0, width - 1)] + "…"
            cells.append(value.ljust(width))
        print("  ".join(cells))
