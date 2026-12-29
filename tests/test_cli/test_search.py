"""Tests for bactopia.cli.search."""

from click.testing import CliRunner

from bactopia.cli.search import search

SRA_RECORD = {
    "experiment_accession": "SRX33263877",
    "instrument_platform": "ILLUMINA",
    "fastq_bytes": "0;0",
    "base_count": "1000",
    "read_count": "10",
    "tax_id": "1280",
    "scientific_name": "Staphylococcus aureus",
}


def _invoke_search(mocker, tmp_path, args):
    mock_run_info = mocker.patch(
        "bactopia.cli.search.get_run_info",
        return_value=[True, [dict(SRA_RECORD)], "sra"],
    )
    result = CliRunner().invoke(
        search,
        [
            "--query",
            "1280",
            "--provider",
            "sra",
            "--only-provider",
            "--outdir",
            str(tmp_path),
            *args,
        ],
    )
    assert result.exit_code == 0, result.output
    return mock_run_info.call_args.kwargs["api_key"]


def test_ncbi_api_key_option_overrides_env(mocker, tmp_path, monkeypatch):
    monkeypatch.setenv("NCBI_API_KEY", "env-key")
    assert _invoke_search(mocker, tmp_path, ["--ncbi-api-key", "cli-key"]) == "cli-key"


def test_ncbi_api_key_from_env(mocker, tmp_path, monkeypatch):
    monkeypatch.setenv("NCBI_API_KEY", "env-key")
    assert _invoke_search(mocker, tmp_path, []) == "env-key"


def test_ncbi_api_key_default_none(mocker, tmp_path, monkeypatch):
    monkeypatch.delenv("NCBI_API_KEY", raising=False)
    assert _invoke_search(mocker, tmp_path, []) is None
