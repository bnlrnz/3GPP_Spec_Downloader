#!/usr/bin/env python3
"""Download 3GPP specification archives from the 3GPP FTP archive.

Optionally extract the downloaded archives, convert the resulting
.doc/.docx files to PDF with LibreOffice, and remove intermediate files.
"""

import argparse
import ftplib
import glob
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from collections import defaultdict
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from typing import Callable, Dict, List, Optional, Tuple, TypeVar

BASE_ADDRESS = "ftp.3gpp.org"
BASE_PATH = "/Specs/archive"
FTP_TIMEOUT = 30
FTP_RETRIES = 5
FTP_RETRY_DELAY = 2.0

# PDF conversion is process-bound. A small pool captures most of the speedup
# without exhausting memory on large document lists.
DEFAULT_JOBS = max(1, min(4, os.cpu_count() or 1))

T = TypeVar("T")

# Path of this script.
SCRIPT_PATH = pathlib.Path(__file__).parent.resolve()

DOC_SUFFIXES = {".doc", ".docx"}


def delete_file(filename: pathlib.Path) -> None:
    """Delete a file if it exists."""
    try:
        filename.unlink()
    except FileNotFoundError:
        pass


def cleanup_partial_downloads(download_path: pathlib.Path) -> int:
    """Remove ``*.part`` files left behind by an interrupted download run."""
    removed = 0
    for candidate in download_path.glob("*.part"):
        try:
            candidate.unlink()
            removed += 1
        except FileNotFoundError:
            pass
        except OSError as exc:
            print(
                f"Could not remove stale partial download {candidate}: {exc}",
                file=sys.stderr,
            )
    return removed


def parse_document(token: str) -> Tuple[str, str]:
    """Split a document identifier such as 33.117 into series and number."""
    series, separator, document = token.partition(".")
    if not separator or not series or not document:
        raise ValueError(
            f"invalid document '{token}', expected <series>.<number>, e.g. 33.117"
        )
    if not series.isdigit():
        raise ValueError(
            f"invalid series in '{token}', expected a number, e.g. 33.117"
        )
    return series, document


def read_list_file(filename: pathlib.Path) -> List[str]:
    """Read a line-based document list, ignoring comments and duplicates."""
    documents: List[str] = []

    with open(filename, "r", encoding="utf-8") as list_file:
        for line_number, raw_line in enumerate(list_file, 1):
            line = raw_line.split("#", 1)[0].strip()
            if not line:
                continue
            try:
                parse_document(line)
            except ValueError as exc:
                raise ValueError(f"{filename}:{line_number}: {exc}") from exc
            if line not in documents:
                documents.append(line)

    return documents


def parse_major_versions(value: Optional[str], parser: argparse.ArgumentParser) -> List[str]:
    """Parse the comma-separated major version argument."""
    versions: List[str] = []

    if not value:
        return versions

    for token in value.split(","):
        version = token.strip().lower()
        if not version:
            parser.error("empty major version in --major-version")
        if len(version) != 1:
            parser.error(
                f"invalid major version '{token}', expected a single character, e.g. g,h"
            )
        if version not in versions:
            versions.append(version)

    return versions


def collect_documents(args: argparse.Namespace, parser: argparse.ArgumentParser) -> Dict[str, List[str]]:
    """Build a mapping of series to document numbers from the CLI arguments."""
    # key: series, value: document list; an empty list means all documents
    doc_list: Dict[str, List[str]] = defaultdict(list)

    def add_document(token: str) -> None:
        series, document = parse_document(token)
        if document not in doc_list[series]:
            doc_list[series].append(document)

    if args.document:
        for token in args.document.split(","):
            token = token.strip()
            if not token:
                parser.error("empty document in --document")
            try:
                add_document(token)
            except ValueError as exc:
                parser.error(str(exc))

    if args.series:
        for token in args.series.split(","):
            series = token.strip()
            if not series:
                parser.error("empty series in --series")
            if not series.isdigit():
                parser.error(f"invalid series '{token}', expected a number, e.g. 33")
            doc_list[series] = []

    if args.list:
        try:
            documents = read_list_file(args.list)
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
        for token in documents:
            try:
                add_document(token)
            except ValueError as exc:
                parser.error(str(exc))

    if not doc_list:
        parser.error("no documents selected")

    return doc_list


def version_of(filename: str) -> Optional[str]:
    """Return the version part of an archive filename.

    The archive name is <document>-<version>.zip. Document identifiers may
    themselves contain hyphens (e.g. 33129-1-010.zip), so only the last
    hyphen separates the version.
    """
    stem = filename[:-4] if filename.lower().endswith(".zip") else filename
    document, separator, version = stem.rpartition("-")
    if not separator or not document or not version:
        return None
    return version


def select_versions(
    filenames: List[str], major_versions: List[str], latest_only: bool
) -> List[str]:
    """Select archive filenames for the requested major versions."""
    archives = sorted(
        filename for filename in filenames if filename.lower().endswith(".zip")
    )

    if not major_versions:
        if latest_only and archives:
            return [archives[-1]]
        return archives

    # key: major version, value: matching archives
    versions: Dict[str, List[str]] = defaultdict(list)
    for filename in archives:
        version = version_of(filename)
        if version is None:
            continue
        major_version = version[0]
        if major_version in major_versions:
            versions[major_version].append(filename)

    if latest_only:
        return [
            versions[major_version][-1]
            for major_version in major_versions
            if versions[major_version]
        ]

    selected: List[str] = []
    for major_version in major_versions:
        selected.extend(versions[major_version])
    return selected


def output_exists(
    base_name: str, path: pathlib.Path, extract: bool, pdf: bool
) -> bool:
    """Check whether the requested final artifact already exists."""
    if pdf:
        return (path / f"{base_name}.pdf").exists()

    if extract:
        pattern = f"{glob.escape(base_name)}.doc*"
        return any(
            candidate.suffix.lower() in DOC_SUFFIXES for candidate in path.glob(pattern)
        )

    return (path / f"{base_name}.zip").exists()


def convert_to_pdf(doc_path: pathlib.Path) -> bool:
    """Convert one .doc/.docx file to PDF using LibreOffice."""
    if shutil.which("soffice") is None:
        print(
            "soffice not found; install LibreOffice or omit --pdf",
            file=sys.stderr,
        )
        return False

    pdf_path = doc_path.with_suffix(".pdf")

    # A private profile avoids clashing with a running LibreOffice instance.
    # Convert into a temporary directory on the same filesystem and move the
    # result into place only after soffice succeeds, so a killed conversion
    # cannot leave a truncated PDF that output_exists() treats as complete.
    try:
        with tempfile.TemporaryDirectory(prefix="3gpp-soffice-") as profile, \
                tempfile.TemporaryDirectory(
                    prefix=".3gpp-convert-", dir=doc_path.parent
                ) as output_dir:
            result = subprocess.run(
                [
                    "soffice",
                    "--headless",
                    "--norestore",
                    f"-env:UserInstallation={pathlib.Path(profile).resolve().as_uri()}",
                    "--convert-to",
                    "pdf:writer_pdf_Export",
                    "--outdir",
                    output_dir,
                    str(doc_path),
                ],
                check=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )

            if result.returncode != 0:
                details = "\n".join(
                    (result.stderr or result.stdout or "").splitlines()[-20:]
                ).strip()
                if details:
                    print(details, file=sys.stderr)
                print(
                    f"Failed to convert {doc_path.name} "
                    f"(soffice exit code {result.returncode})",
                    file=sys.stderr,
                )
                return False

            produced = pathlib.Path(output_dir) / f"{doc_path.stem}.pdf"
            if not produced.exists():
                print(
                    f"soffice reported success but {produced.name} is missing",
                    file=sys.stderr,
                )
                return False
            os.replace(produced, pdf_path)
    except OSError as exc:
        print(
            f"Failed to store converted PDF for {doc_path.name}: {exc}",
            file=sys.stderr,
        )
        return False

    print(f"{doc_path.name} converted to pdf")
    return True


def extract_spec(zip_path: pathlib.Path) -> List[str]:
    """Extract .doc/.docx members from a ZIP and return their member names."""
    extracted: List[str] = []

    with zipfile.ZipFile(zip_path, "r") as archive:
        corrupt_member = archive.testzip()
        if corrupt_member is not None:
            raise zipfile.BadZipFile(f"corrupt member: {corrupt_member}")

        for member in archive.namelist():
            if pathlib.PurePosixPath(member).suffix.lower() not in DOC_SUFFIXES:
                continue
            archive.extract(member, zip_path.parent)
            extracted.append(member)

    return extracted


def process_archive(
    zip_path: pathlib.Path,
    download_path: pathlib.Path,
    extract: bool,
    pdf: bool,
    purge: bool,
) -> bool:
    """Extract and/or convert one archive. Remove intermediates on success."""
    if not (extract or pdf):
        return True

    try:
        extracted = extract_spec(zip_path)
    except (OSError, zipfile.BadZipFile) as exc:
        print(f"Failed to extract {zip_path.name}: {exc}", file=sys.stderr)
        return False

    if not extracted:
        print(f"No .doc/.docx files found in {zip_path.name}", file=sys.stderr)
        return False

    success = True

    if pdf:
        for member in extracted:
            doc_path = download_path / member
            if not convert_to_pdf(doc_path):
                success = False
                continue
            if purge:
                delete_file(doc_path)

    # Keep the archive if any requested step failed.
    if success and purge:
        delete_file(zip_path)

    return success


class ArchiveProcessor:
    """Extract and convert archives in the background.

    Downloads stay sequential, but a finished archive is handed to a small
    thread pool while the next one downloads, so conversion and network
    transfer overlap. At most `2 * jobs` archives may be queued, which keeps
    disk use bounded for long runs.
    """

    def __init__(
        self,
        download_path: pathlib.Path,
        extract: bool,
        pdf: bool,
        purge: bool,
        jobs: int,
    ) -> None:
        self.download_path = download_path
        self.extract = extract
        self.pdf = pdf
        self.purge = purge
        self.failures = 0

        self._pending: List[Future] = []
        self._max_pending = max(1, jobs * 2)
        self._executor = ThreadPoolExecutor(max_workers=max(1, jobs))

    def _process(self, zip_path: pathlib.Path) -> bool:
        try:
            return process_archive(
                zip_path, self.download_path, self.extract, self.pdf, self.purge
            )
        except Exception as exc:
            # One bad archive must not abort a long run.
            print(
                f"Failed to process {zip_path.name}: {exc}",
                file=sys.stderr,
            )
            return False

    def _collect(self, done) -> None:
        for future in done:
            if not future.result():
                self.failures += 1

    def submit(self, zip_path: pathlib.Path) -> None:
        """Queue an archive, waiting only when the queue is full."""
        self._pending.append(self._executor.submit(self._process, zip_path))
        if len(self._pending) >= self._max_pending:
            done, not_done = wait(self._pending, return_when=FIRST_COMPLETED)
            self._collect(done)
            self._pending = list(not_done)

    def close(self) -> None:
        """Wait for all queued archives and shut the pool down."""
        try:
            done, _ = wait(self._pending)
            self._collect(done)
            self._pending = []
        finally:
            self._executor.shutdown(wait=True)


def download_archive(
    ftp: ftplib.FTP, filename: str, destination: pathlib.Path
) -> None:
    """Download one archive to a temporary file and move it into place."""
    temporary_path = destination.with_name(
        f"{destination.name}.{os.getpid()}.part"
    )

    try:
        with open(temporary_path, "wb") as file_handle:
            ftp.retrbinary(f"RETR {filename}", file_handle.write)
        temporary_path.replace(destination)
    except Exception:
        delete_file(temporary_path)
        raise

    print(f"{destination} downloaded")


class FtpConnection:
    """An FTP session that reconnects and retries flaky operations.

    The 3GPP server occasionally resets connections or aborts a listing.
    Every operation is retried with a growing delay, reconnecting first
    because the control connection is unreliable after such an error.
    """

    def __init__(
        self,
        retries: int = FTP_RETRIES,
        delay: float = FTP_RETRY_DELAY,
    ) -> None:
        self.retries = max(1, retries)
        self.delay = delay
        self._ftp: Optional[ftplib.FTP] = None

    def close(self) -> None:
        """Close the current session if one is open."""
        if self._ftp is None:
            return
        try:
            self._ftp.quit()
        except ftplib.all_errors:
            self._ftp.close()
        self._ftp = None

    def _connect(self) -> ftplib.FTP:
        """Open a fresh anonymous session."""
        self.close()
        ftp = ftplib.FTP()
        ftp.connect(BASE_ADDRESS, timeout=FTP_TIMEOUT)
        ftp.login()
        self._ftp = ftp
        return ftp

    def run(self, operation: Callable[[ftplib.FTP], T]) -> T:
        """Run an FTP operation, retrying it on connection errors."""
        for attempt in range(1, self.retries + 1):
            try:
                ftp = self._ftp if self._ftp is not None else self._connect()
                return operation(ftp)
            except ftplib.all_errors as exc:
                self.close()
                # A 5xx reply (missing file, denied login) will not improve
                # by reconnecting; only retry transient failures.
                if isinstance(exc, ftplib.error_perm) or attempt == self.retries:
                    raise
                wait = self.delay * attempt
                print(
                    f"FTP error: {exc}; retrying in {wait:g}s "
                    f"(attempt {attempt}/{self.retries})",
                    file=sys.stderr,
                )
                if wait > 0:
                    time.sleep(wait)

        raise AssertionError("unreachable")


def list_directory(connection: FtpConnection, path: str) -> List[str]:
    """Change into a directory and return its entry names."""

    def operation(ftp: ftplib.FTP) -> List[str]:
        ftp.cwd(path)
        return [pathlib.PurePosixPath(name).name for name in ftp.nlst()]

    return connection.run(operation)


def process_series(
    connection: FtpConnection,
    series: str,
    requested_documents: List[str],
    major_versions: List[str],
    latest_only: bool,
    download_path: pathlib.Path,
    extract: bool,
    pdf: bool,
    purge: bool,
    force: bool,
    jobs: int,
) -> int:
    """Download and process all requested documents from one series."""
    failures = 0
    download_all_documents = not requested_documents

    try:
        entries = list_directory(connection, f"{BASE_PATH}/{series}_series")
    except ftplib.all_errors as exc:
        print(f"Failed to list series {series}: {exc}", file=sys.stderr)
        return failures + 1

    documents: List[Tuple[str, str]] = []
    for entry in entries:
        if entry.startswith(".") or "." not in entry:
            continue
        series_number, document_number = entry.split(".", 1)
        if download_all_documents or document_number in requested_documents:
            documents.append((series_number, document_number))

    processor = ArchiveProcessor(download_path, extract, pdf, purge, jobs)

    try:
        for series_number, document_number in sorted(documents):
            query = f"{BASE_PATH}/{series}_series/{series_number}.{document_number}"
            print(query)

            try:
                filenames = list_directory(connection, query)
            except ftplib.all_errors as exc:
                print(f"Failed to list {query}: {exc}", file=sys.stderr)
                failures += 1
                continue

            selected = select_versions(filenames, major_versions, latest_only)
            if not selected:
                print(f"No matching versions found in {query}", file=sys.stderr)
                continue

            for filename in selected:
                base_name = filename[:-4]
                zip_path = download_path / filename

                if not force and output_exists(
                    base_name, download_path, extract, pdf
                ):
                    print(
                        f"Requested artifact for {filename} exists in "
                        f"{download_path}. Skipping..."
                    )
                    continue

                if zip_path.exists() and not force:
                    print(f"Using existing {zip_path.name}")
                else:
                    try:
                        connection.run(
                            lambda ftp, name=filename, path=zip_path: download_archive(
                                ftp, name, path
                            )
                        )
                    except ftplib.all_errors as exc:
                        print(
                            f"Failed to download {filename}: {exc}",
                            file=sys.stderr,
                        )
                        failures += 1
                        continue

                processor.submit(zip_path)
    finally:
        processor.close()

    return failures + processor.failures


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Downloads 3GPP specs. If no version parameter is given all "
            "versions are downloaded."
        )
    )

    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "-d",
        "--document",
        type=str,
        help=(
            "comma separated list of documents to download with format "
            "<series>.<document_number>, e.g. 33.117"
        ),
    )
    group.add_argument(
        "-s",
        "--series",
        type=str,
        help="comma separated list of numbers representing a 3GPP spec series",
    )
    group.add_argument(
        "-l",
        "--list",
        type=pathlib.Path,
        help=(
            "textfile including document list (line based, # starts a comment) "
            "- document format e.g. 33.117"
        ),
    )

    parser.add_argument(
        "-v",
        "--major-version",
        type=str,
        help=(
            "comma separated list of single characters representing 3GPP spec "
            "major version(s), e.g. g,h"
        ),
    )
    parser.add_argument(
        "-e",
        "--extract",
        action="store_true",
        help="extracts .doc/.docx files from the downloaded zip archives",
    )
    parser.add_argument(
        "-o",
        "--download-path",
        type=pathlib.Path,
        default=SCRIPT_PATH,
        help="target path of download (default: directory of this script)",
    )
    parser.add_argument(
        "--pdf",
        action="store_true",
        help="extracts .doc/.docx files and tries to convert them to pdf",
    )
    parser.add_argument(
        "--latest",
        action="store_true",
        help=(
            "only latest (or latest per major version if -v is given) document "
            "version is downloaded"
        ),
    )
    parser.add_argument(
        "--purge",
        action="store_true",
        help=(
            "delete intermediate files: zip after extraction and source "
            "documents after successful pdf conversion"
        ),
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="download and process even if the requested output already exists",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=FTP_RETRIES,
        metavar="N",
        help=(
            "attempts per FTP operation before giving up; failed operations "
            f"are retried with a growing delay (default: {FTP_RETRIES})"
        ),
    )
    parser.add_argument(
        "-j",
        "--jobs",
        type=int,
        default=DEFAULT_JOBS,
        metavar="N",
        help=(
            "number of archives extracted/converted in parallel; only "
            f"affects --extract and --pdf (default: {DEFAULT_JOBS})"
        ),
    )

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.pdf and shutil.which("soffice") is None:
        parser.error("--pdf requires LibreOffice (soffice) in PATH")

    if args.retries < 1:
        parser.error("--retries must be at least 1")

    if args.jobs < 1:
        parser.error("--jobs must be at least 1")

    doc_list = collect_documents(args, parser)
    major_versions = parse_major_versions(args.major_version, parser)

    download_path = args.download_path.expanduser().resolve()
    try:
        download_path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(
            f"Could not create download directory {download_path}: {exc}",
            file=sys.stderr,
        )
        return 1

    cleanup_partial_downloads(download_path)

    failures = 0
    connection = FtpConnection(retries=args.retries)

    try:
        for series in sorted(doc_list):
            try:
                failures += process_series(
                    connection=connection,
                    series=series,
                    requested_documents=doc_list[series],
                    major_versions=major_versions,
                    latest_only=args.latest,
                    download_path=download_path,
                    extract=args.extract,
                    pdf=args.pdf,
                    purge=args.purge,
                    force=args.force,
                    jobs=args.jobs,
                )
            except ftplib.all_errors as exc:
                print(
                    f"FTP error while processing series {series}: {exc}",
                    file=sys.stderr,
                )
                failures += 1
            except OSError as exc:
                print(
                    f"I/O error while processing series {series}: {exc}",
                    file=sys.stderr,
                )
                failures += 1
    finally:
        connection.close()

    if failures:
        print(f"Finished with {failures} error(s).", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
