"""CLI command for querying ENA/SRA for public sequencing accessions."""

import datetime
import logging
import random
import sys
from pathlib import Path

import pandas as pd
import requests
import rich
import rich.console
import rich.traceback
import rich_click as click

import bactopia
from bactopia.cli.common import common_options, setup_logging
from bactopia.databases.ena import get_run_info
from bactopia.databases.ncbi import get_ncbi_genome_size, is_biosample
from bactopia.utils import chunk_list

# Set up Rich
stderr = rich.console.Console(stderr=True)
rich.traceback.install(console=stderr, width=200, word_wrap=True, extra_lines=1)
click.rich_click.USE_RICH_MARKUP = True
click.rich_click.OPTION_GROUPS = {
    "bactopia-search": [
        {"name": "Required Options", "options": ["--query"]},
        {
            "name": "Query Options",
            "options": [
                "--exact-taxon",
                "--provider",
                "--only-provider",
                "--ncbi-api-key",
                "--limit",
                "--accession-limit",
                "--biosample-subset",
                "--include-empty",
            ],
        },
        {
            "name": "Filtering Options",
            "options": [
                "--min-base-count",
                "--min-read-length",
                "--min-coverage",
            ],
        },
        {
            "name": "Additional Options",
            "options": [
                "--genome-size",
                "--use-ncbi-genome-size",
                "--outdir",
                "--prefix",
                "--force",
                "--verbose",
                "--silent",
                "--version",
                "--help",
            ],
        },
    ]
}


def parse_accessions(
    results: dict,
    min_read_length: int,
    min_base_count: int,
    genome_size: int,
    genome_sizes: dict,
) -> list:
    """
    _summary_

    Args:
        results (dict): _description_
        min_read_length (int): _description_
        min_base_count (int): _description_
        genome_size (int): _description_
        genome_sizes (dict): _description_

    Returns:
        list: _description_
    """
    accessions = []
    filtered = {
        "min_base_count": 0,
        "min_read_length": 0,
        "technical": 0,
        "filtered": [],
    }
    for result in results:
        instrument_key = (
            "instrument_platform"
            if "instrument_platform" in result
            else "instrument_model_desc"
        )
        if (
            result[instrument_key] == "ILLUMINA"
            or result[instrument_key] == "OXFORD_NANOPORE"
        ):
            technology = (
                "ont" if result[instrument_key] == "OXFORD_NANOPORE" else "illumina"
            )
            passes = True
            reason = []
            if not result["fastq_bytes"]:
                passes = False
                reason.append("Missing FASTQs")
                filtered["technical"] += 1
            else:
                if min_read_length:
                    total_fastqs = len(result["fastq_bytes"].rstrip(";").split(";"))
                    read_length = int(
                        float(result["base_count"])
                        / (float(result["read_count"]) * total_fastqs)
                    )
                    if read_length < min_read_length:
                        passes = False
                        reason.append(
                            f"Failed mean read length ({read_length} bp) filter, expected > {min_read_length} bp"
                        )
                        filtered["min_read_length"] += 1

                if min_base_count:
                    if float(result["base_count"]) < min_base_count:
                        passes = False
                        reason.append(
                            f"Failed base count ({result['base_count']} bp) filter, expected > {min_base_count} bp"
                        )
                        filtered["min_base_count"] += 1

            # Genome size
            gsize = genome_size
            if not gsize and genome_sizes:
                if result["tax_id"]:
                    if result["tax_id"] in genome_sizes:
                        if "expected_ungapped_length" in genome_sizes[result["tax_id"]]:
                            gsize = genome_sizes[result["tax_id"]][
                                "expected_ungapped_length"
                            ]
                        else:
                            logging.warning(
                                f"Could not find genome size for {result['scientific_name']} (Tax ID {result['tax_id']})"
                            )
                    else:
                        logging.warning(
                            f"Could not find genome size for {result['scientific_name']} (Tax ID {result['tax_id']})"
                        )
                else:
                    logging.warning(
                        f"Accession ({result['experiment_accession']}) does not have a tax_id associated with it."
                    )
                    result["scientific_name"] = "UNKNOWN_SPECIES"

            if passes:
                accessions.append(
                    f"{result['experiment_accession']}\t{technology}\t{result['scientific_name']}\t{gsize}"
                )
            else:
                filtered["filtered"].append(
                    {
                        "accession": result["experiment_accession"],
                        "technology": technology,
                        "scientific_name": result["scientific_name"],
                        "genome_size": gsize,
                        "reason": ";".join(reason),
                    }
                )
    return [list(set(accessions)), filtered]


def parse_query(q, accession_limit, exact_taxon=False):
    """Return the query based on if Taxon ID or BioProject/Study accession."""
    import re

    queries = []
    if Path(q).exists():
        with open(q, "r") as handle:
            for line in handle:
                line = line.rstrip()
                if line:
                    queries.append(line)
    elif "," in q:
        queries = q.split(",")
    else:
        queries.append(q)
    results = []
    bioproject_accessions = []
    biosample_accessions = []
    experiment_accessions = []
    run_accessions = []

    for query in queries:
        query = query.strip()
        if not query:
            continue
        try:
            taxon_id = int(query)
            if exact_taxon:
                results.append(
                    ["taxon", f"tax_eq({taxon_id})", f"txid{taxon_id}[Organism:noexp]"]
                )
            else:
                results.append(
                    [
                        "taxon_tree",
                        f"tax_tree({taxon_id})",
                        f"txid{taxon_id}[Organism:exp]",
                    ]
                )
        except ValueError:
            # It is a accession or scientific name
            # Test Accession
            # Thanks! https://ena-docs.readthedocs.io/en/latest/submit/general-guide/accessions.html#accession-numbers
            if re.match(r"^PRJ[EDN][A-Z][0-9]+$|^[EDS]RP[0-9]{6,}$", query):
                bioproject_accessions.append(query)
            elif re.match(r"^SAM[EDN][A-Z]?[0-9]+$|^[EDS]RS[0-9]{6,}$", query):
                biosample_accessions.append(query)
            elif re.match(r"^[EDS]RX[0-9]{6,}$", query):
                experiment_accessions.append(query)
            elif re.match(r"^[EDS]RR[0-9]{6,}$", query):
                run_accessions.append(query)
            else:
                # Assuming it is a scientific name
                results.append(["taxon_name", f'tax_name("{query}")', f"'{query}'"])

    # Split the accessions into set number
    for chunk in chunk_list(bioproject_accessions, accession_limit):
        results.append(["bioproject_accession", ",".join(chunk), " OR ".join(chunk)])
    for chunk in chunk_list(biosample_accessions, accession_limit):
        results.append(["biosample_accession", ",".join(chunk), " OR ".join(chunk)])
    for chunk in chunk_list(experiment_accessions, accession_limit):
        results.append(["experiment_accession", ",".join(chunk), " OR ".join(chunk)])
    for chunk in chunk_list(run_accessions, accession_limit):
        results.append(["run_accession", ",".join(chunk), " OR ".join(chunk)])

    return results


@click.command()
@common_options
@click.option(
    "--query",
    "-q",
    required=True,
    help="Taxon ID or Study, BioSample, or Run accession (can also be comma separated or a file of accessions)",
)
@click.option("--exact-taxon", is_flag=True, help="Exclude Taxon ID descendants")
@click.option(
    "--provider",
    default="ena",
    show_default=True,
    type=click.Choice(["ena", "sra"], case_sensitive=False),
    help="Provider to query first, falls back to the other",
)
@click.option(
    "--only-provider",
    is_flag=True,
    help="Only query the given --provider, skip fallback",
)
@click.option(
    "--outdir", "-o", default="./", show_default=True, help="Directory to write output"
)
@click.option(
    "--prefix",
    "-p",
    default="bactopia",
    show_default=True,
    help="Prefix to use for output file names",
)
@click.option(
    "--limit",
    "-l",
    default=1000000,
    show_default=True,
    help="Maximum number of results (per query) to return",
)
@click.option(
    "--accession-limit",
    "-al",
    default=5000,
    show_default=True,
    help="Maximum number of accessions to query at once",
)
@click.option(
    "--biosample-subset",
    default=0,
    show_default=True,
    help="If a BioSample has multiple Experiments, maximum number to randomly select (0 = disabled)",
)
@click.option(
    "--min-base-count",
    "-mbc",
    default=0,
    show_default=True,
    help="Filters samples based on minimum base pair count (0 = disabled)",
)
@click.option(
    "--min-read-length",
    "-mrl",
    default=0,
    show_default=True,
    help="Filters samples based on minimum mean read length (0 = disabled)",
)
@click.option(
    "--min-coverage",
    "-mc",
    default=0,
    show_default=True,
    help="Filter samples based on minimum coverage (requires --genome_size, 0 = disabled)",
)
@click.option(
    "--genome-size",
    "-gsize",
    default=0,
    show_default=True,
    help="Genome size to be used for all samples, and for calculating min coverage",
)
@click.option(
    "--use-ncbi-genome-size",
    is_flag=True,
    help="If available, use NCBI genome size for species",
)
@click.option(
    "--ncbi-api-key",
    "-k",
    envvar="NCBI_API_KEY",
    help="The API key to use for the NCBI API (If set, falls back on NCBI_API_KEY environment variable)",
)
@click.option(
    "--include-empty",
    is_flag=True,
    help="Include metadata columns that are empty for all rows",
)
@click.option("--force", is_flag=True, help="Overwrite existing reports")
def search(
    query,
    exact_taxon,
    provider,
    only_provider,
    outdir,
    prefix,
    limit,
    accession_limit,
    biosample_subset,
    min_base_count,
    min_read_length,
    min_coverage,
    genome_size,
    use_ncbi_genome_size,
    ncbi_api_key,
    include_empty,
    force,
    verbose,
    silent,
):
    """Query against ENA and SRA for public accessions to process with Bactopia"""
    setup_logging(verbose, silent)

    # if not os.path.exists(args.outdir):
    #    os.makedirs(args.outdir, exist_ok=True)

    if min_coverage and genome_size:
        if min_base_count:
            logging.error(
                "--min-base-count cannot be used with --min-coverage/--genome-size. Exiting...",
                file=sys.stderr,
            )
            sys.exit(1)
        else:
            min_base_count = min_coverage * genome_size
    elif min_coverage or genome_size:
        logging.error(
            "--min-coverage and --genome-size must be used together. Exiting...",
            file=sys.stderr,
        )
        sys.exit(1)

    if biosample_subset > 0:
        if not is_biosample(query):
            logging.error(
                "--biosample-subset requires a single BioSample. Input query: {query} is not a BioSample. Exiting...",
                file=sys.stderr,
            )
            sys.exit(1)

    results = []

    accessions = []
    filtered = {
        "min_base_count": 0,
        "min_read_length": 0,
        "technical": 0,
        "filtered": {},
    }
    summary = []
    queries = parse_query(query, accession_limit, exact_taxon=exact_taxon)
    i = 1

    # Output files
    metadata_file = f"{outdir}/{prefix}-metadata.txt".replace("//", "/")
    accessions_file = f"{outdir}/{prefix}-accessions.txt".replace("//", "/")
    filtered_file = f"{outdir}/{prefix}-filtered.txt".replace("//", "/")
    summary_file = f"{outdir}/{prefix}-search.txt".replace("//", "/")

    if not force:
        existing = [
            f
            for f in [metadata_file, accessions_file, filtered_file, summary_file]
            if Path(f).exists()
        ]
        if existing:
            logging.error(
                f"Output files already exist: {', '.join(existing)}. "
                "Use --force to overwrite."
            )
            sys.exit(1)

    genome_sizes = get_ncbi_genome_size() if use_ncbi_genome_size else None
    for query_type, ena_query, sra_query in queries:
        logging.info(f"Submitting query (type - {query_type})")
        is_accession = True if query_type.endswith("accession") else False
        success, query_results, source = get_run_info(
            sra_query,
            ena_query,
            is_accession,
            limit=limit,
            provider=provider,
            only_provider=only_provider,
            api_key=ncbi_api_key,
        )
        results += query_results
        if success:
            query_accessions, query_filtered = parse_accessions(
                query_results,
                min_read_length=min_read_length,
                min_base_count=min_base_count,
                genome_size=genome_size,
                genome_sizes=genome_sizes,
            )

            # Fallback: provider returned results but none passed filtering
            if not query_accessions and not only_provider:
                fallback = "sra" if source == "ena" else "ena"
                logging.info(
                    f"Accession found on {source.upper()}, but missing "
                    f"metadata, checking {fallback.upper()}..."
                )
                fb_success, fb_results, fb_source = get_run_info(
                    sra_query,
                    ena_query,
                    is_accession,
                    limit=limit,
                    provider=fallback,
                    only_provider=True,
                    api_key=ncbi_api_key,
                )
                if fb_success:
                    results += fb_results
                    source = fb_source
                    query_accessions, query_filtered = parse_accessions(
                        fb_results,
                        min_read_length=min_read_length,
                        min_base_count=min_base_count,
                        genome_size=genome_size,
                        genome_sizes=genome_sizes,
                    )

            WARNING_MESSAGE = None
            if len(query_accessions):
                if query_type == "biosample" and biosample_subset > 0:
                    if len(query_accessions) > biosample_subset:
                        WARNING_MESSAGE = f"WARNING: Selected {biosample_subset} Experiment accession(s) from a total of {len(query_accessions)}"
                        query_accessions = random.sample(
                            query_accessions, biosample_subset
                        )
                accessions = list(set(accessions + query_accessions))
            else:
                if query_results:
                    WARNING_MESSAGE = f"WARNING: {query} did not return any Illumina or Ont results from {source.upper()}."
                else:
                    WARNING_MESSAGE = f"WARNING: {query} did not return any results from {source.upper()}."

            filtered["min_base_count"] += query_filtered["min_base_count"]
            filtered["min_read_length"] += query_filtered["min_read_length"]
            filtered["technical"] += query_filtered["technical"]
            for filtered_sample in query_filtered["filtered"]:
                filtered["filtered"][filtered_sample["accession"]] = filtered_sample[
                    "reason"
                ]

            # Create Summary
            query_string = query
            if query_type == "accession":
                total_accessions = len(query.split(","))
                if total_accessions > 5:
                    query_string = f"{total_accessions} accessions were queried"
                else:
                    query_string = query
            if len(queries) > 1:
                summary.append(f"QUERY ({i} of {len(queries)}): {query_string}")
                i += 1
            else:
                summary.append(f"QUERY: {query_string}")
            summary.append(
                f"DATE: {datetime.datetime.now().replace(microsecond=0).isoformat()}"
            )
            summary.append(f"PROVIDER: {source.upper()}")
            summary.append(f"LIMIT: {limit}")
            summary.append(f"RESULTS: {len(results)} ({metadata_file})")
            summary.append(
                f"ILLUMINA ACCESSIONS: {len(query_accessions)} ({accessions_file})"
            )

            if WARNING_MESSAGE:
                summary.append(f"\t{WARNING_MESSAGE}")

            if min_read_length or min_base_count:
                summary.append(f"FILTERED ACCESSIONS: {len(filtered['filtered'])}")
                if min_read_length:
                    summary.append(
                        f"\tFAILED MIN READ LENGTH ({min_read_length} bp): {query_filtered['min_read_length']}"
                    )
                if min_base_count:
                    summary.append(
                        f"\tFAILED MIN BASE COUNT ({min_base_count} bp): {query_filtered['min_base_count']}"
                    )
            else:
                summary.append("FILTERED ACCESSIONS: no filters applied")

            summary.append(f"\tMISSING FASTQS: {filtered['technical']}")
            summary.append("")
        else:
            logging.error(f"ERROR: Unable to retrieve metadata for query ({query})")

    if not results:
        logging.error("No results found, skipping output files.")
        sys.exit(1)

    # Output the results
    logging.info(f"Writing results to {metadata_file}")
    with open(metadata_file, "w") as output_fh:
        df = pd.DataFrame.from_dict(results)
        if not include_empty:
            logging.debug(f"Removing empty columns from {metadata_file}")
            df.replace("", float("NaN"), inplace=True)
            df.dropna(inplace=True, how="all", axis=1)
            df.replace(float("NaN"), "", inplace=True)
        df.to_csv(output_fh, sep="\t", index=False)

    logging.info(f"Writing accessions to {accessions_file}")
    with open(accessions_file, "w") as output_fh:
        output_fh.write("accession\truntype\tspecies\tgenome_size\n")
        for accession in accessions:
            output_fh.write(f"{accession}\n")

    logging.info(f"Writing filtered accessions to {filtered_file}")
    with open(filtered_file, "w") as output_fh:
        output_fh.write("accession\treason\n")
        for accession, reason in filtered["filtered"].items():
            output_fh.write(f"{accession}\t{reason}\n")

    logging.info(f"Writing summary to {summary_file}")
    with open(summary_file, "w") as output_fh:
        output_fh.write("\n".join(summary))


def main():
    if len(sys.argv) == 1:
        search.main(["--help"])
    else:
        search()


if __name__ == "__main__":
    main()
