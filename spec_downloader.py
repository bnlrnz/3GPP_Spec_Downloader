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
import re
import shutil
import signal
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
PDF_BASE_PATH = "/Specs/PDF"
FTP_TIMEOUT = 30
FTP_RETRIES = 5
FTP_RETRY_DELAY = 2.0
CONVERSION_TIMEOUT = 600.0
_PDF_SNAPSHOT_RE = re.compile(r"^\d{4}-\d{2}$")
_RELEASE_DIR_RE = re.compile(r"^Rel-(\d+)$")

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
    """Return the version part of a spec filename.

    Names are <document>-<version>.zip or <document>-<version>.pdf. Document
    identifiers may themselves contain hyphens (e.g. 33129-1-010.zip), so only
    the last hyphen separates the version.
    """
    stem = filename
    for suffix in (".zip", ".pdf"):
        if filename.lower().endswith(suffix):
            stem = filename[: -len(suffix)]
            break
    document, separator, version = stem.rpartition("-")
    if not separator or not document or not version:
        return None
    return version


def select_versions(
    filenames: List[str],
    major_versions: List[str],
    latest_only: bool,
    suffix: Optional[str] = ".zip",
) -> List[str]:
    """Select filenames for the requested major versions."""
    archives = sorted(
        filename
        for filename in filenames
        if suffix is None or filename.lower().endswith(suffix)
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


def select_downloads(
    archive_filenames: List[str],
    pdf_filenames: List[str],
    major_versions: List[str],
    latest_only: bool,
    prefer_pdf: bool = False,
) -> List[str]:
    """Pick the selected versions, preferring a PDF over the same archive."""
    if prefer_pdf:
        pdf_selected = select_versions(
            pdf_filenames, major_versions, latest_only, suffix=".pdf"
        )
        if pdf_selected:
            return pdf_selected
    chosen: Dict[str, str] = {}
    for filename in archive_filenames:
        if filename.lower().endswith(".zip"):
            chosen[filename[:-4]] = filename
    for filename in pdf_filenames:
        if filename.lower().endswith(".pdf"):
            # Same version available directly as PDF: avoid ZIP + LibreOffice.
            chosen[filename[:-4]] = filename
    return select_versions(list(chosen.values()), major_versions, latest_only, suffix=None)


def release_letter(directory: str) -> Optional[str]:
    """Map a PDF release directory name such as Rel-20 to major version 'k'."""
    match = _RELEASE_DIR_RE.fullmatch(directory)
    if not match:
        return None
    number = int(match.group(1))
    if number < 10:
        return None
    letter = chr(ord("a") + number - 10)
    return letter if "a" <= letter <= "z" else None


def output_exists(
    base_name: str, path: pathlib.Path, extract: bool, pdf: bool
) -> bool:
    """Check whether the requested final artifact already exists."""
    if pdf:
        return (path / f"{base_name}.pdf").exists()

    if extract:
        pattern = f"{glob.escape(base_name)}.[dD][oO][cC]*"
        return any(
            candidate.suffix.lower() in DOC_SUFFIXES and candidate.is_file()
            for candidate in path.glob(pattern)
        )

    return (path / f"{base_name}.zip").exists()


def _signal_name(number: int) -> str:
    try:
        return signal.Signals(number).name
    except ValueError:
        return f"signal {number}"


def convert_to_pdf(doc_path: pathlib.Path, timeout: float = CONVERSION_TIMEOUT) -> bool:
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
            command = [
                "soffice",
                "--headless",
                "--norestore",
                f"-env:UserInstallation={pathlib.Path(profile).resolve().as_uri()}",
                "--convert-to",
                "pdf:writer_pdf_Export",
                "--outdir",
                output_dir,
                str(doc_path),
            ]
            process = subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            try:
                stdout, stderr = process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except (ProcessLookupError, OSError):
                    process.kill()
                process.communicate()
                print(
                    f"Failed to convert {doc_path.name} "
                    f"(timed out after {timeout:g}s)",
                    file=sys.stderr,
                )
                return False
            returncode = process.returncode

            if returncode != 0:
                details = "\n".join(
                    (stderr or stdout or "").splitlines()[-20:]
                ).strip()
                if details:
                    print(details, file=sys.stderr)
                reason = (
                    f"killed by {_signal_name(-returncode)}"
                    if returncode < 0
                    else f"soffice exit code {returncode}"
                )
                print(
                    f"Failed to convert {doc_path.name} ({reason}); "
                    f"source document kept in {doc_path.parent}",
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
    conversion_timeout: float = CONVERSION_TIMEOUT,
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
            if not convert_to_pdf(doc_path, timeout=conversion_timeout):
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
        conversion_timeout: float = CONVERSION_TIMEOUT,
    ) -> None:
        self.download_path = download_path
        self.extract = extract
        self.pdf = pdf
        self.purge = purge
        self.jobs = jobs
        self.conversion_timeout = conversion_timeout
        self.failures = 0
        self.failure_details: List[str] = []

        self._pending: List[Future] = []
        self._names: Dict[Future, str] = {}
        self._max_pending = max(1, jobs * 2)
        self._executor = ThreadPoolExecutor(max_workers=max(1, jobs))

    def _process(self, zip_path: pathlib.Path) -> bool:
        try:
            return process_archive(
                zip_path,
                self.download_path,
                self.extract,
                self.pdf,
                self.purge,
                conversion_timeout=self.conversion_timeout,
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
                name = self._names.pop(future, None)
                if name:
                    self.failure_details.append(
                        f"{name}: conversion failed; source document kept for download"
                    )

    def submit(self, zip_path: pathlib.Path) -> None:
        """Queue an archive, waiting only when the queue is full."""
        future = self._executor.submit(self._process, zip_path)
        self._names[future] = zip_path.stem
        self._pending.append(future)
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
                # A 5xx reply (missing file, denied login) will not improve
                # by reconnecting; only retry transient failures. Keep the
                # session open for permanent errors such as absent PDF dirs.
                if isinstance(exc, ftplib.error_perm):
                    raise
                self.close()
                if attempt == self.retries:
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


def list_directory_optional(connection: FtpConnection, path: str) -> List[str]:
    """List a directory, treating a missing/permission-denied path as empty."""
    try:
        return list_directory(connection, path)
    except ftplib.error_perm:
        return []


class PdfSource:
    """Direct PDF releases under /Specs/PDF/<snapshot>/Rel-NN/<series>_series."""

    def __init__(
        self,
        connection: FtpConnection,
        snapshot_path: str,
        release_dirs: List[str],
    ) -> None:
        self.connection = connection
        self.snapshot_path = snapshot_path
        self.release_dirs = release_dirs
        self._series: Dict[str, Dict[str, str]] = {}

    def for_series(self, series: str) -> Dict[str, str]:
        """Map PDF filename -> full remote path for one series."""
        if series not in self._series:
            files: Dict[str, str] = {}
            for release_dir in self.release_dirs:
                directory = f"{self.snapshot_path}/{release_dir}/{series}_series"
                for name in list_directory_optional(self.connection, directory):
                    if name.lower().endswith(".pdf"):
                        files[name] = f"{directory}/{name}"
            self._series[series] = files
        return self._series[series]

    def for_document(
        self, series: str, series_number: str, document_number: str
    ) -> Dict[str, str]:
        prefix = f"{series_number}{document_number}-"
        return {
            name: remote_path
            for name, remote_path in self.for_series(series).items()
            if name.startswith(prefix)
        }


def discover_pdf_source(
    connection: FtpConnection, major_versions: List[str]
) -> Optional[PdfSource]:
    """Find the newest PDF snapshot and release dirs matching the filters."""
    try:
        entries = list_directory(connection, PDF_BASE_PATH)
    except ftplib.all_errors as exc:
        print(
            f"PDF source unavailable ({exc}); using archive conversion",
            file=sys.stderr,
        )
        return None
    snapshots = sorted(
        (entry for entry in entries if _PDF_SNAPSHOT_RE.fullmatch(entry)),
        reverse=True,
    )
    if not snapshots:
        return None
    snapshot_path = f"{PDF_BASE_PATH}/{snapshots[0]}"
    try:
        entries = list_directory(connection, snapshot_path)
    except ftplib.all_errors as exc:
        print(
            f"Failed to list PDF snapshot {snapshot_path} ({exc}); "
            "using archive conversion",
            file=sys.stderr,
        )
        return None
    releases = sorted(
        entry
        for entry in entries
        if release_letter(entry) is not None
        and (not major_versions or release_letter(entry) in major_versions)
    )
    if not releases:
        return None
    return PdfSource(connection, snapshot_path, releases)


def _record_failure(failures_out: Optional[List[str]], message: str) -> None:
    if failures_out is not None:
        failures_out.append(message)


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
    pdf_source: Optional[PdfSource] = None,
    prefer_pdf: bool = False,
    conversion_timeout: float = CONVERSION_TIMEOUT,
    failures_out: Optional[List[str]] = None,
) -> int:
    """Download and process all requested documents from one series."""
    failures = 0
    download_all_documents = not requested_documents

    try:
        entries = list_directory(connection, f"{BASE_PATH}/{series}_series")
    except ftplib.all_errors as exc:
        print(f"Failed to list series {series}: {exc}", file=sys.stderr)
        _record_failure(failures_out, f"series {series}: {exc}")
        return failures + 1

    documents: List[Tuple[str, str]] = []
    for entry in entries:
        if entry.startswith(".") or "." not in entry:
            continue
        series_number, document_number = entry.split(".", 1)
        if download_all_documents or document_number in requested_documents:
            documents.append((series_number, document_number))

    processor = ArchiveProcessor(
        download_path, extract, pdf, purge, jobs, conversion_timeout=conversion_timeout
    )

    try:
        for series_number, document_number in sorted(documents):
            query = f"{BASE_PATH}/{series}_series/{series_number}.{document_number}"
            print(query)

            try:
                filenames = list_directory(connection, query)
            except ftplib.all_errors as exc:
                print(f"Failed to list {query}: {exc}", file=sys.stderr)
                failures += 1
                _record_failure(failures_out, f"{series}.{document_number}: listing failed: {exc}")
                continue

            pdf_paths: Dict[str, str] = {}
            if pdf_source is not None:
                try:
                    pdf_paths = pdf_source.for_document(
                        series, series_number, document_number
                    )
                except ftplib.all_errors as exc:
                    print(
                        f"Failed to list PDF source for {series}.{document_number}: "
                        f"{exc}; falling back to archives",
                        file=sys.stderr,
                    )

            selected = select_downloads(
                filenames,
                list(pdf_paths),
                major_versions,
                latest_only,
                prefer_pdf=prefer_pdf,
            )
            if not selected:
                print(f"No matching versions found in {query}", file=sys.stderr)
                continue

            for filename in selected:
                base_name = filename[:-4]

                if not force and output_exists(
                    base_name, download_path, extract, pdf
                ):
                    print(
                        f"Requested artifact for {filename} exists in "
                        f"{download_path}. Skipping..."
                    )
                    continue

                destination = download_path / filename
                remote_path = pdf_paths.get(filename) or f"{query}/{filename}"

                if destination.exists() and not force:
                    print(f"Using existing {destination.name}")
                else:
                    try:
                        connection.run(
                            lambda ftp, name=remote_path, path=destination: download_archive(
                                ftp, name, path
                            )
                        )
                    except ftplib.all_errors as exc:
                        print(
                            f"Failed to download {filename}: {exc}",
                            file=sys.stderr,
                        )
                        failures += 1
                        _record_failure(failures_out, f"{filename}: download failed: {exc}")
                        continue

                if filename.lower().endswith(".pdf"):
                    continue
                processor.submit(destination)
    finally:
        processor.close()
        if failures_out is not None:
            failures_out.extend(processor.failure_details)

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
        help=(
            "download direct PDFs when available, otherwise extract .doc/.docx "
            "from archives and convert them to pdf"
        ),
    )
    parser.add_argument(
        "--prefer-pdf",
        action="store_true",
        help=(
            "with --pdf, use the direct PDF snapshot even when the archive has "
            "a newer version (never downgrade by default)"
        ),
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
        "--conversion-timeout",
        type=float,
        default=CONVERSION_TIMEOUT,
        metavar="N",
        help=(
            "seconds allowed for one LibreOffice conversion before it is "
            f"aborted (default: {CONVERSION_TIMEOUT:g})"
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

    if args.prefer_pdf and not args.pdf:
        parser.error("--prefer-pdf requires --pdf")

    if args.prefer_pdf and args.extract:
        parser.error("--prefer-pdf cannot be combined with --extract")

    if args.retries < 1:
        parser.error("--retries must be at least 1")

    if args.jobs < 1:
        parser.error("--jobs must be at least 1")

    if args.conversion_timeout <= 0:
        parser.error("--conversion-timeout must be positive")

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
    failure_details: List[str] = []
    connection = FtpConnection(retries=args.retries)
    pdf_source = (
        discover_pdf_source(connection, major_versions)
        if args.pdf and not args.extract
        else None
    )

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
                    pdf_source=pdf_source,
                    prefer_pdf=args.prefer_pdf,
                    conversion_timeout=args.conversion_timeout,
                    failures_out=failure_details,
                )
            except ftplib.all_errors as exc:
                print(
                    f"FTP error while processing series {series}: {exc}",
                    file=sys.stderr,
                )
                failures += 1
                _record_failure(failure_details, f"series {series}: {exc}")
            except OSError as exc:
                print(
                    f"I/O error while processing series {series}: {exc}",
                    file=sys.stderr,
                )
                failures += 1
                _record_failure(failure_details, f"series {series}: {exc}")
    finally:
        connection.close()

    if failures:
        print(f"Finished with {failures} error(s).", file=sys.stderr)
        seen = set()
        for detail in failure_details:
            if detail in seen:
                continue
            seen.add(detail)
            print(f"  - {detail}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
