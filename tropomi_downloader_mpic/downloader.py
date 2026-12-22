#!/usr/bin/env python3

import argparse
import os
import re
import sys
from collections import defaultdict
from contextlib import redirect_stderr
from datetime import date as Date, datetime
from pathlib import Path
from urllib.parse import unquote, urlsplit

import earthaccess
from earthaccess.exceptions import LoginAttemptFailure, LoginStrategyUnavailable

DEFAULT_THREADS = 1
OUTPUT_DIR_TEMPLATE = "{level}/{product}/{mode}/{year}/{month}/{day}"  # Relative to --output_dir. Date fields refer to the granule sensing start.

def granule_subdirectory(filename):
    """
    Return the relative directory for a TROPOMI or TEMPO L2 granule.
    """

    # Accept paths and URLs as well as filenames; NASA links may use lowercase.
    basename = Path(unquote(urlsplit(str(filename)).path)).name.upper()

    # Separate TEMPO collections and versions by UTC sensing date.
    tempo = re.match(r"^(?P<collection>TEMPO_[A-Z0-9_]+_L2(?:_NRT)?)_(?P<version>V[0-9]+)_"
                     r"(?P<start>\d{8}T\d{6})Z_", basename)
    if tempo:
        start = datetime.strptime(tempo["start"], "%Y%m%dT%H%M%S")
        return Path("L2", tempo["collection"], tempo["version"], start.strftime("%Y/%m/%d"))

    # TROPOMI files encode the processing mode before the product.
    match = re.match(
        r"^S5P_(?P<mode>[A-Z0-9]+)_+(?P<level>L[12]B?)_+"
        r"(?P<product>[A-Z0-9_]+?)_+(?P<start>\d{8}T\d{6})_",
        basename,
    )

    if match is None:
        raise ValueError(f"Cannot infer output structure from filename: {filename}")

    # extract `start`, which refers to the sensing start time of the granule
    # e.g.: an orbit that begins on 2019-05-01 but reaches into 2019-05-02 will be stored under 2019/05/01.
    start = datetime.strptime(match["start"], "%Y%m%dT%H%M%S")

    relative_output_dir = Path(OUTPUT_DIR_TEMPLATE.format(
        level=match["level"],
        product=match["product"],
        mode=match["mode"],
        year=start.strftime("%Y"),
        month=start.strftime("%m"),
        day=start.strftime("%d"),
    ))

    return relative_output_dir


def _as_date(value, name):
    """
    Accept calendar dates as date objects or ISO strings.
    """

    # if value is an ISO string → convert to date object
    if isinstance(value, str):
        return Date.fromisoformat(value)

    # if value is already a date (not a datetime), return as is
    if isinstance(value, Date) and not isinstance(value, datetime):
        return value

    raise TypeError(f"{name} must be a datetime.date or YYYY-MM-DD string")


def download(
    product: str,
    *,
    dataset_version: str,
    output_dir: str | Path = ".",
    date: str | Date | None = None,
    date_start: str | Date | None = None,
    date_end: str | Date | None = None,
    threads: int = DEFAULT_THREADS,
):
    """
    Download granules belonging to the specified `product`.

    Supply either date or both date_start and date_end; boundary days are
    included.

    Authentication uses NETRC or ~/.netrc without prompting.
    """

    # User must specify either `date` or a combination of `date_start` and `date_end`
    if date is not None:
        if date_start is not None or date_end is not None:
            raise ValueError("date cannot be combined with date_start or date_end")
        date_start = date_end = _as_date(date, "date")
    elif date_start is None or date_end is None:
        raise ValueError("provide either date or both date_start and date_end")

    # Convert date strings supplied through the Python API to date objects
    else:
        date_start = _as_date(date_start, "date_start")
        date_end = _as_date(date_end, "date_end")

    # 'date_start' must be on or before 'date_end'
    if date_start > date_end:
        raise ValueError("date_start must be on or before date_end")

    # 'threads' must be an integer and at least 1
    if isinstance(threads, bool) or not isinstance(threads, int):
        raise TypeError("threads must be an integer")
    if threads < 1:
        raise ValueError("threads must be at least 1")

    # Resolve the output directory once for both display and downloading
    output_dir = Path(output_dir).expanduser().resolve()

    # Read Earthdata credentials from NETRC or the default ~/.netrc.
    netrc_path = Path(os.environ.get("NETRC", "~/.netrc")).expanduser()
    if not netrc_path.is_file():
        raise FileNotFoundError(
            f"Earthdata credentials file not found: {netrc_path}\n"
            "Create ~/.netrc with an entry for machine urs.earthdata.nasa.gov, "
            "including login and password, or set the environment variable `NETRC` to an existing credentials file.\n"
            "For more information, see the NASA credential setup instructions: "
            "https://urs.earthdata.nasa.gov/documentation/for_users/data_access/curl_and_wget "
            "or https://github.com/LeonKuhn/tropomi_downloader_mpic#authentication"
        )

    # prepare error message in case authentication fails
    authentication_error = (
        "Earthdata authentication failed. Check the credentials for "
        f"urs.earthdata.nasa.gov in {netrc_path}.\n"
        "For more information, see the NASA credential setup instructions: "
        "https://urs.earthdata.nasa.gov/documentation/for_users/data_access/curl_and_wget "
        "or https://github.com/LeonKuhn/tropomi_downloader_mpic#authentication"
    )
    try:
        auth = earthaccess.login(strategy="netrc", persist=False)
    except (LoginAttemptFailure, LoginStrategyUnavailable) as error:
        raise RuntimeError(authentication_error)
    if not auth.authenticated:
        raise RuntimeError(authentication_error)

    # Fetch granules from Earthdata
    print(f"Fetching granules for {product}...", end=" ", flush=True)
    # Route search output to stdout as well
    with redirect_stderr(sys.stdout):
        granules = earthaccess.search_data(
            short_name=product,
            version=dataset_version,
            cloud_hosted=True,
            temporal=(date_start, date_end),
        )

    if not granules:
        print("No matching granules found.")
        return

    print(f"Found {len(granules)}.")

    # In order to achieve our desired output directory tree, we must call earthacess.download once per output directory
    # (this is defined by `OUTPUT_DIR_TEMPLATE` above)
    granules_by_directory = defaultdict(list)
    for granule in granules:

        # extract the URL stored within the granule
        urls = granule.data_links()
        if len(urls) != 1:
            raise ValueError(f"Expected one data URL per granule, received {len(urls)}: {urls}")

        # extract the filename from the URL
        filename = urlsplit(urls[0]).path
        if not filename.lower().endswith(".nc"):
            raise ValueError(f"Expected a NetCDF (.nc) data URL, received: {urls[0]}")

        subdirectory = granule_subdirectory(filename)
        directory = output_dir / subdirectory
        granules_by_directory[directory].append(granule)

    # start download
    for directory, directory_granules in granules_by_directory.items():
        directory.mkdir(parents=True, exist_ok=True)
        print(f"Downloading {len(directory_granules)} granules to {directory}")
        # Route download output and progress bars to stdout
        with redirect_stderr(sys.stdout):
            earthaccess.download(
                directory_granules,
                local_path=directory,
                threads=threads,
                show_progress=True,
                pqdm_kwargs={"file": sys.stdout},
            )

    return


def main(argv=None):
    """
    Parse CLI arguments and download granules without interactive prompts.
    """

    parser = argparse.ArgumentParser(description="Download TROPOMI or TEMPO L2 granules from NASA Earthdata.")
    parser.add_argument("product", help="Earthdata product short name (e.g. 'S5P_L2__NO2____HiR' or 'TEMPO_NO2_L2')")
    parser.add_argument("--date", "-d", type=Date.fromisoformat, help="Single day to download (YYYY-MM-DD); use instead of --date_start and --date_end")
    parser.add_argument("--date_start", "-s", type=Date.fromisoformat, help="First day to include (YYYY-MM-DD)")
    parser.add_argument("--date_end", "-e", type=Date.fromisoformat, help="Last day to include (YYYY-MM-DD)")
    parser.add_argument("--dataset_version", "-v", required=True, help="Earthdata dataset version")
    parser.add_argument("--output_dir", "-o", type=Path, default=Path("."), help="Root directory for the inferred product/date directory structure (default: current working directory)")
    parser.add_argument("--threads", type=int, default=DEFAULT_THREADS, help="Number of download threads (default: %(default)s)")
    args = parser.parse_args(argv)

    print("Welcome to TROPOMI and TEMPO download (MPIC)")

    # Use the same download function as callers of the Python API
    try:
        download(
            args.product,
            date=args.date,
            date_start=args.date_start,
            date_end=args.date_end,
            dataset_version=args.dataset_version,
            output_dir=args.output_dir,
            threads=args.threads,
        )

    # Report invalid arguments through argparse
    except (ValueError, TypeError) as error:
        parser.error(str(error))

    # Exit the CLI on failure; the Python API raises exceptions instead
    except (FileNotFoundError, RuntimeError) as error:
        raise SystemExit(str(error)) from None

if __name__ == "__main__":
    main()
