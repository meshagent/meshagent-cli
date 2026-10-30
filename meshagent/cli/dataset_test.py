from meshagent.cli.testing import CliRunner
from datetime import datetime, timezone
import io
import json
import openpyxl
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from rich.text import Text
import zipfile

from meshagent.cli import dataset as dataset_module
from meshagent.cli.dataset import (
    _import_source,
    _sql_display_records,
    _write_sql_query_output,
    app,
)


def test_datasets_help_groups_branch_commands() -> None:
    result = CliRunner().invoke(app, ["--help"])

    assert result.exit_code == 0
    assert "branch" in result.output
    assert "branch-create" not in result.output
    assert "branch-delete" not in result.output


def test_datasets_branch_help_lists_branch_subcommands() -> None:
    result = CliRunner().invoke(app, ["branch", "--help"])

    assert result.exit_code == 0
    assert "list" in result.output
    assert "create" in result.output
    assert "delete" in result.output


def test_datasets_sql_help_lists_output_format_options() -> None:
    result = CliRunner().invoke(app, ["sql", "--help"])

    assert result.exit_code == 0
    output = Text.from_ansi(result.output).plain
    assert "--format" in output
    assert "excel" in output
    assert "--output" in output


def test_datasets_import_help_lists_formats_and_modes() -> None:
    result = CliRunner().invoke(app, ["import", "--help"])

    assert result.exit_code == 0
    output = Text.from_ansi(result.output).plain
    assert "--format" in output
    assert "parquet" in output
    assert "excel" in output
    assert "--mode" in output
    assert "merge" in output


async def _single_table_stream(table: pa.Table):
    yield table


async def _collect_tables(source) -> list[pa.Table]:
    tables = list[pa.Table]()
    async for batch in source.batches:
        if isinstance(batch, pa.RecordBatch):
            tables.append(pa.Table.from_batches([batch]))
        else:
            tables.append(batch)
    return tables


@pytest.mark.asyncio
async def test_write_sql_query_output_arrow_preserves_typed_table(tmp_path) -> None:
    table = pa.table(
        {
            "url": ["https://example.com"],
            "images": [[{"src": "image.jpg", "alt": "Example"}]],
        }
    )
    output = tmp_path / "result.arrow"

    await _write_sql_query_output(
        batches=_single_table_stream(table),
        schema=table.schema,
        output_format="arrow",
        output_path=str(output),
        pretty=False,
    )

    restored = pa.ipc.open_file(output).read_all()
    assert restored.equals(table)


@pytest.mark.asyncio
async def test_write_sql_query_output_parquet_preserves_typed_table(tmp_path) -> None:
    table = pa.table({"url": ["https://example.com"], "text": ["hello"]})
    output = tmp_path / "result.parquet"

    await _write_sql_query_output(
        batches=_single_table_stream(table),
        schema=table.schema,
        output_format="parquet",
        output_path=str(output),
        pretty=False,
    )

    restored = pq.read_table(output)
    assert restored.equals(table)


@pytest.mark.asyncio
async def test_write_sql_query_output_json_decodes_utf8_binary(tmp_path) -> None:
    table = pa.table({"data": [b'{"type":"meshagent.agent.turn.start"}']})
    output = tmp_path / "result.json"

    await _write_sql_query_output(
        batches=_single_table_stream(table),
        schema=table.schema,
        output_format="json",
        output_path=str(output),
        pretty=False,
    )

    assert json.loads(output.read_text(encoding="utf-8")) == [
        {"data": '{"type":"meshagent.agent.turn.start"}'}
    ]


@pytest.mark.asyncio
async def test_write_sql_query_output_json_decodes_arrow_json_extension(
    tmp_path,
) -> None:
    schema = pa.schema(
        [
            pa.field(
                "data",
                pa.string(),
                metadata={b"ARROW:extension:name": b"arrow.json"},
            )
        ]
    )
    table = pa.Table.from_arrays(
        [pa.array(['{"type":"meshagent.agent.turn.start","sequence":1}'])],
        schema=schema,
    )
    output = tmp_path / "result.json"

    await _write_sql_query_output(
        batches=_single_table_stream(table),
        schema=table.schema,
        output_format="json",
        output_path=str(output),
        pretty=False,
    )

    assert json.loads(output.read_text(encoding="utf-8")) == [
        {"data": {"type": "meshagent.agent.turn.start", "sequence": 1}}
    ]


def test_sql_display_records_decodes_arrow_json_extension() -> None:
    schema = pa.schema(
        [
            pa.field(
                "data",
                pa.string(),
                metadata={b"ARROW:extension:name": b"arrow.json"},
            )
        ]
    )
    table = pa.Table.from_arrays(
        [pa.array(['{"type":"meshagent.agent.turn.start","sequence":1}'])],
        schema=schema,
    )

    assert _sql_display_records(table) == [
        {"data": {"type": "meshagent.agent.turn.start", "sequence": 1}}
    ]


def test_sql_display_records_serializes_datetimes_for_json_output() -> None:
    table = pa.table({"timestamp": [datetime(2026, 5, 9, 18, 30, tzinfo=timezone.utc)]})

    assert _sql_display_records(table) == [{"timestamp": "2026-05-09T18:30:00+00:00"}]


@pytest.mark.asyncio
async def test_write_sql_query_output_json_encodes_non_utf8_binary(tmp_path) -> None:
    table = pa.table({"data": [b"\xff\x00"]})
    output = tmp_path / "result.json"

    await _write_sql_query_output(
        batches=_single_table_stream(table),
        schema=table.schema,
        output_format="json",
        output_path=str(output),
        pretty=False,
    )

    assert json.loads(output.read_text(encoding="utf-8")) == [
        {"data": {"base64": "/wA="}}
    ]


@pytest.mark.asyncio
async def test_write_sql_query_output_csv_stringifies_nested_columns(tmp_path) -> None:
    table = pa.table(
        {
            "url": ["https://example.com"],
            "images": [[{"src": "image.jpg", "alt": "Example"}]],
        }
    )
    output = tmp_path / "result.csv"

    await _write_sql_query_output(
        batches=_single_table_stream(table),
        schema=table.schema,
        output_format="csv",
        output_path=str(output),
        pretty=False,
    )

    text = output.read_text(encoding="utf-8")
    assert text.splitlines()[0] == '"url","images"'
    assert (
        '"https://example.com","[{""alt"":""Example"",""src"":""image.jpg""}]"' in text
    )


@pytest.mark.asyncio
async def test_write_sql_query_output_excel_writes_xlsx(tmp_path) -> None:
    table = pa.table(
        {
            "url": ["https://example.com"],
            "images": [[{"src": "image.jpg", "alt": "Example"}]],
            "long": ["x" * 40000],
        }
    )
    output = tmp_path / "result.xlsx"

    await _write_sql_query_output(
        batches=_single_table_stream(table),
        schema=table.schema,
        output_format="excel",
        output_path=str(output),
        pretty=False,
    )

    with zipfile.ZipFile(output) as workbook:
        sheet_xml = workbook.read("xl/worksheets/sheet1.xml").decode("utf-8")

    assert "<t>url</t>" in sheet_xml
    assert "<t>images</t>" in sheet_xml
    assert "<t>https://example.com</t>" in sheet_xml
    image_cell = next(
        cell.split("</t>", 1)[0]
        for cell in sheet_xml.split("<t>")
        if "image.jpg" in cell
    )
    assert json.loads(image_cell) == [{"src": "image.jpg", "alt": "Example"}]
    assert f"<t>{'x' * 32767}</t>" in sheet_xml
    assert f"<t>{'x' * 32768}</t>" not in sheet_xml


@pytest.mark.asyncio
@pytest.mark.parametrize("to_stdout", [False, True])
@pytest.mark.parametrize(
    "text",
    [
        "=1+1",
        "{=SUM(1,2)}",
        '=HYPERLINK("https://example.invalid", "label")',
        "https://example.invalid/report",
        "external:other.xlsx#Sheet1!A1",
        "file:///C:/report.txt",
        "ordinary 日本語",
    ],
)
async def test_excel_export_keeps_headers_and_strings_literal(
    tmp_path, monkeypatch, text, to_stdout
) -> None:
    table = pa.Table.from_arrays(
        [
            pa.array([text, "00123"]),
            pa.array([text, "+1"], type=pa.large_string()),
            pa.array([text, "@SUM(1,2)"]).dictionary_encode(),
        ],
        names=[text, "large", "dictionary"],
    )

    async def batches():
        for index in range(table.num_rows):
            yield table.slice(index, 1)

    output = tmp_path / "literal.xlsx"
    stream = io.BytesIO()
    if to_stdout:
        monkeypatch.setattr(dataset_module.sys, "stdout", io.TextIOWrapper(stream))
    await _write_sql_query_output(
        batches=batches(),
        schema=table.schema,
        output_format="excel",
        output_path=None if to_stdout else str(output),
        pretty=False,
    )
    data = stream.getvalue() if to_stdout else output.read_bytes()
    workbook = openpyxl.load_workbook(io.BytesIO(data), data_only=False)
    try:
        sheet = workbook.active
        assert sheet is not None
        for coordinate in ["A1", "A2", "B2", "C2"]:
            cell = sheet[coordinate]
            assert cell.value == text
            assert cell.data_type == "s"
            assert cell.hyperlink is None
        assert [sheet[name].value for name in ["A3", "B3", "C3"]] == [
            "00123",
            "+1",
            "@SUM(1,2)",
        ]
        assert sheet["A1"].font.bold
        assert sheet.freeze_panes == "A2"
        assert sheet.auto_filter.ref == "A1:C3"
    finally:
        workbook.close()
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        sheet_xml = archive.read("xl/worksheets/sheet1.xml")
        assert b"<f" not in sheet_xml
        assert b"<hyperlink" not in sheet_xml


@pytest.mark.asyncio
async def test_excel_export_preserves_non_string_types(tmp_path) -> None:
    when = datetime(2026, 5, 9, 18, 30)
    table = pa.table(
        {
            "integer": [42],
            "float": [1.25],
            "boolean": [True],
            "timestamp": [when],
            "null": [None],
            "binary": [b"\x00\xff"],
            "object": [{"value": "=1+1"}],
            "array": [["{=1+1}"]],
        }
    )
    output = tmp_path / "types.xlsx"
    await _write_sql_query_output(
        batches=_single_table_stream(table),
        schema=table.schema,
        output_format="excel",
        output_path=str(output),
        pretty=False,
    )
    workbook = openpyxl.load_workbook(output)
    try:
        sheet = workbook.active
        assert sheet is not None
        assert [sheet[c].value for c in ["A2", "B2", "C2", "D2", "E2"]] == [
            42,
            1.25,
            True,
            pytest.approx(openpyxl.utils.datetime.to_excel(when)),
            None,
        ]
        assert [sheet[c].data_type for c in ["A2", "B2", "C2", "D2"]] == [
            "n",
            "n",
            "b",
            "n",
        ]
        assert sheet["F2"].value == "00ff"
        assert json.loads(sheet["G2"].value) == {"value": "=1+1"}
        assert json.loads(sheet["H2"].value) == ["{=1+1}"]
    finally:
        workbook.close()


@pytest.mark.asyncio
async def test_import_source_streams_json_array_in_batches(tmp_path) -> None:
    path = tmp_path / "records.json"
    path.write_text(
        '[{"id":1,"name":"a"},{"id":2,"name":"b"},{"id":3,"name":"c"}]',
        encoding="utf-8",
    )

    source = _import_source(path=str(path), import_format="json", batch_size=2)
    tables = await _collect_tables(source)

    assert source.schema is None
    assert [table.num_rows for table in tables] == [2, 1]
    assert pa.concat_tables(tables).to_pylist() == [
        {"id": 1, "name": "a"},
        {"id": 2, "name": "b"},
        {"id": 3, "name": "c"},
    ]


@pytest.mark.asyncio
async def test_import_source_streams_json_lines_in_batches(tmp_path) -> None:
    path = tmp_path / "records.json"
    path.write_text(
        '{"id":1,"name":"a"}\n{"id":2,"name":"b"}\n{"id":3,"name":"c"}\n',
        encoding="utf-8",
    )

    source = _import_source(path=str(path), import_format="json", batch_size=2)
    tables = await _collect_tables(source)

    assert source.schema is None
    assert [table.num_rows for table in tables] == [2, 1]
    assert pa.concat_tables(tables).to_pylist() == [
        {"id": 1, "name": "a"},
        {"id": 2, "name": "b"},
        {"id": 3, "name": "c"},
    ]


@pytest.mark.asyncio
async def test_import_source_streams_arrow_batches(tmp_path) -> None:
    table = pa.table({"id": [1, 2], "name": ["a", "b"]})
    path = tmp_path / "records.arrow"
    with pa.ipc.new_file(path, table.schema) as writer:
        writer.write_table(table)

    source = _import_source(path=str(path), import_format="auto")
    tables = await _collect_tables(source)

    assert source.schema == table.schema
    assert pa.concat_tables(tables).equals(table)


@pytest.mark.asyncio
async def test_import_source_streams_csv_batches(tmp_path) -> None:
    path = tmp_path / "records.csv"
    path.write_text("id,name\n1,a\n2,b\n", encoding="utf-8")

    source = _import_source(path=str(path), import_format="csv")
    tables = await _collect_tables(source)

    assert [field.name for field in source.schema] == ["id", "name"]
    assert pa.concat_tables(tables).to_pylist() == [
        {"id": 1, "name": "a"},
        {"id": 2, "name": "b"},
    ]


@pytest.mark.asyncio
async def test_import_source_streams_parquet_batches(tmp_path) -> None:
    table = pa.table({"id": [1, 2, 3], "name": ["a", "b", "c"]})
    path = tmp_path / "records.parquet"
    pq.write_table(table, path)

    source = _import_source(path=str(path), import_format="auto", batch_size=2)
    tables = await _collect_tables(source)

    assert source.schema == table.schema
    assert [table.num_rows for table in tables] == [2, 1]
    assert pa.concat_tables(tables).equals(table)


@pytest.mark.asyncio
async def test_import_source_streams_excel_rows(tmp_path) -> None:
    table = pa.table({"id": [1, 2], "name": ["a", "b"]})
    path = tmp_path / "records.xlsx"
    await _write_sql_query_output(
        batches=_single_table_stream(table),
        schema=table.schema,
        output_format="excel",
        output_path=str(path),
        pretty=False,
    )

    source = _import_source(path=str(path), import_format="excel", batch_size=1)
    tables = await _collect_tables(source)

    assert source.schema is None
    assert [table.num_rows for table in tables] == [1, 1]
    assert pa.concat_tables(tables).to_pylist() == [
        {"id": 1, "name": "a"},
        {"id": 2, "name": "b"},
    ]
