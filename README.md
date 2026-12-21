# 3GPP Spec Downloader

A small Python CLI for downloading 3GPP specifications from the
[3GPP FTP archive](https://www.3gpp.org/ftp/Specs/archive) and preparing them
for offline reading.

The repository also contains two independent curated lists:

- `doc_list.txt` — a broad reading list covering 5G core, security, and related
  specifications.
- `scas_list.txt` — 3GPP Security Assurance Specification (SCAS) documents.

The lists are independent; neither is a subset of the other.

## Requirements

- Python 3.8 or newer (standard library only)
- Network access to `ftp.3gpp.org` on TCP port 21
- Optional: LibreOffice (`soffice`) for PDF conversion

No `pip install` is required to run the script.

## Installation

```bash
git clone <repository-url>
cd 3gpp_spec_downloader
chmod +x spec_downloader.py
```

Alternatively, install it as a command:

```bash
python3 -m pip install .
3gpp-spec-downloader --help
```

## Quick start

Download every published version of TS 33.117 as ZIP files:

```bash
./spec_downloader.py -d 33.117
```

Download the latest Rel-16 and Rel-17 versions of every document in
`doc_list.txt`, extract the sources, convert them to PDF, and remove the
intermediate ZIP and DOC/DOCX files:

```bash
./spec_downloader.py -l doc_list.txt -v g,h --latest --pdf --purge
```

Download the latest Rel-20 SCAS documents into a separate directory:

```bash
./spec_downloader.py -l scas_list.txt -v k --latest --pdf --purge -o ~/3gpp/scas
```

## Usage

```text
usage: spec_downloader.py [-h] (-d DOCUMENT | -s SERIES | -l LIST)
                          [-v MAJOR_VERSION] [-e] [-o DOWNLOAD_PATH] [--pdf]
                          [--latest] [--purge] [--force] [--retries N] [-j N]

Downloads 3GPP specs. If no version parameter is given all versions are
downloaded.

options:
  -h, --help            show this help message and exit
  -d DOCUMENT, --document DOCUMENT
                        comma separated list of documents to download with
                        format <series>.<document_number>, e.g. 33.117
  -s SERIES, --series SERIES
                        comma separated list of numbers representing a 3GPP
                        spec series
  -l LIST, --list LIST  textfile including document list (line based, # starts
                        a comment) - document format e.g. 33.117
  -v MAJOR_VERSION, --major-version MAJOR_VERSION
                        comma separated list of single characters representing
                        3GPP spec major version(s), e.g. g,h
  -e, --extract         extracts .doc/.docx files from the downloaded zip
                        archives
  -o DOWNLOAD_PATH, --download-path DOWNLOAD_PATH
                        target path of download (default: directory of this
                        script)
  --pdf                 download direct PDFs when available, otherwise extract
                        .doc/.docx from archives and convert them to pdf
  --prefer-pdf          with --pdf, use the direct PDF snapshot even when the
                        archive has a newer version (never downgrade by
                        default)
  --latest              only latest (or latest per major version if -v is
                        given) document version is downloaded
  --purge               delete intermediate files: zip after extraction and
                        source documents after successful pdf conversion
  --force               download and process even if the requested output
                        already exists
  --retries N           attempts per FTP operation before giving up; failed
                        operations are retried with a growing delay (default:
                        5)
  --conversion-timeout N
                        seconds allowed for one LibreOffice conversion before
                        it is aborted (default: 600)
  -j N, --jobs N        number of archives extracted/converted in parallel;
                        only affects --extract and --pdf (default: 4)
```

`-d`, `-s`, and `-l` are mutually exclusive.

## Selecting documents

- `-d 33.117` — one specific document.
- `-d 33.117,33.501` — a comma-separated list.
- `-s 33` — every document in the 33 series. Without a version filter this
  downloads every version of every document and can be very large.
- `-l doc_list.txt` — one document per line in `<series>.<number>` format.

List files accept blank lines and `#` comments. Duplicate entries are ignored.
Multi-part documents use the archive format, for example `33.129-1` and
`38.101-2`.

## Version selection

3GPP major versions are encoded in the archive filename. For example,
`33117-k20.zip` is major version `k`, minor version `20`.

- No `-v` and no `--latest`: download all versions.
- `--latest` alone: download the newest version of each document.
- `-v g,h --latest`: download the newest version in each of the `g` and `h`
  lines.
- `-v g,h` without `--latest`: download every version in those major lines.

Common release letters:

| Major | Release |
| --- | --- |
| f | Rel-15 |
| g | Rel-16 |
| h | Rel-17 |
| i | Rel-18 |
| j | Rel-19 |
| k | Rel-20 |

Multi-part documents such as `33.129-1` are handled correctly; the version is
taken from the last hyphen-separated part of the archive name.

## Output

By default, files are written next to `spec_downloader.py`. Use `-o` to choose
another directory; missing directories are created automatically. The output
layout is flat.

For TS 33.117 version k20, the output is:

```text
33117-k20.zip      # downloaded archive
33117-k20.docx     # after --extract or --pdf
33117-k20.pdf      # after --pdf
```

Downloaded artifacts are ignored by Git.

The script skips a document when its requested final artifact already exists
in the output directory. The check depends on the requested work:

- plain download: `33117-k20.zip`
- `--extract`: `33117-k20.doc` or `33117-k20.docx`
- `--pdf`: `33117-k20.pdf`

Use `--force` to download and process again anyway. Without `--force`, an
existing ZIP is reused instead of downloading it a second time.

## Retries and resuming

The 3GPP FTP server occasionally resets connections, which aborts a listing or
download. Each FTP operation is retried up to `--retries` times (default 5)
with a fresh connection and a growing delay, so transient failures do not end
the run.

Runs are also resumable: existing artifacts are skipped and an existing ZIP is
reused. If a download or conversion still fails, fix the cause and run the same
command again; only the missing work is repeated. Conversion failures keep the
ZIP and source document so they can be retried.

## PDF conversion

When `--pdf` is used without `-e`, the downloader first checks 3GPP's direct
PDF tree:

```text
/Specs/PDF/<YYYY-MM>/Rel-<NN>/<series>_series/<filename>.pdf
# e.g. /Specs/PDF/2026-09/Rel-20/23_series/23502-k30.pdf
```

Direct PDFs are preferred over the ZIP + DOCX + LibreOffice path for the same
version. By default the archive listing is still consulted so a newer archive
version is not downgraded to an older PDF snapshot; only versions that are
missing from the PDF tree (or newer in the archive) need conversion. Pass
`--prefer-pdf` to use the newest PDF snapshot version even when the archive
has a newer release (for example to avoid an expensive conversion for a huge
document). If the PDF tree is unavailable, the downloader falls back to the
archive as before.

For archive fallbacks, `--pdf` requires LibreOffice in `PATH`. The script runs
it headlessly with a temporary user profile, then verifies that the expected
PDF was created.

`--pdf` extracts the source documents itself; adding `-e` is not necessary, and
combining `-e` with `--pdf` keeps the archive/extract path because source
DOC/DOCX files were explicitly requested.

Archives are extracted and converted in parallel (`--jobs`, default 4, capped
by the CPU count). Downloads stay sequential to avoid opening extra FTP
connections, but they keep running while the pool converts, so both stages
overlap. A bounded queue stops the downloader from racing ahead and filling
the disk. Each conversion uses its own temporary LibreOffice profile, so
parallel runs do not interfere. Raise `--jobs` on a fast machine; values above
6 mostly waste memory.

With `--purge`, the ZIP is deleted after successful extraction, and the source
DOC/DOCX file is deleted after a successful PDF conversion. If a conversion
fails (including an OOM kill or `--conversion-timeout`), the ZIP and source
DOC/DOCX file are kept in the output directory so the DOCX can be downloaded
directly from Spec Butler, and the failed files are listed again in the final
error summary. Run the command with a memory limit or from a cgroup when
converting large documents, so a runaway `soffice.bin` cannot exhaust the host.

## Troubleshooting

- **FTP connection hangs or is blocked**: TCP port 21 may be filtered. The
  same archive tree is available over HTTPS at
  `https://www.3gpp.org/ftp/Specs/archive/...`, but this script currently uses
  FTP only.
- **FTP errors such as `Connection reset by peer` or `Broken pipe`**: the
  server dropped the connection. The script reconnects and retries
  automatically; increase `--retries` if failures persist.
- **`--pdf requires LibreOffice (soffice) in PATH`**: install LibreOffice or
  omit `--pdf`.
- **A document is skipped unexpectedly**: its requested output already exists.
  Use `--force` to process it again.
- **A document in a list file is rejected**: use `<series>.<number>` format,
  for example `33.117`; comments start with `#`.
- **A conversion failed**: the ZIP and DOC/DOCX files are retained. Retry with
  `--pdf --force` after fixing LibreOffice.

## Development

Run the tests with:

```bash
python3 -m pip install -e ".[dev]"
python3 -m pytest
```

A quick syntax check works without installing anything:

```bash
python3 -m py_compile spec_downloader.py
```

## License

MIT — see [LICENSE](LICENSE).
