import ftplib
import threading
import zipfile
from pathlib import Path

import pytest

import spec_downloader as sd


def test_parse_document():
    assert sd.parse_document("33.117") == ("33", "117")
    assert sd.parse_document("38.101-2") == ("38", "101-2")


@pytest.mark.parametrize("value", ["33", ".117", "33.", "x.117", ""])
def test_parse_document_invalid(value):
    with pytest.raises(ValueError):
        sd.parse_document(value)


def test_read_list_file_ignores_comments_blank_lines_and_duplicates(tmp_path):
    list_file = tmp_path / "documents.txt"
    list_file.write_text(
        "# comment line\n"
        "\n"
        "33.117\n"
        "33.501  # trailing comment\n"
        "33.117\n",
        encoding="utf-8",
    )

    assert sd.read_list_file(list_file) == ["33.117", "33.501"]


def test_read_list_file_reports_line_numbers(tmp_path):
    list_file = tmp_path / "documents.txt"
    list_file.write_text("33.117\nnot-a-document\n", encoding="utf-8")

    with pytest.raises(ValueError, match="2"):
        sd.read_list_file(list_file)


def test_version_of_handles_multi_part_documents():
    assert sd.version_of("33117-k20.zip") == "k20"
    assert sd.version_of("33129-1-010.zip") == "010"
    assert sd.version_of("README") is None


def test_select_all_versions_without_filters():
    filenames = [
        "33117-h10.zip",
        "33117-g00.zip",
        "33117-h00.zip",
        "README.txt",
    ]

    assert sd.select_versions(filenames, [], False) == [
        "33117-g00.zip",
        "33117-h00.zip",
        "33117-h10.zip",
    ]


def test_select_latest_without_major_version():
    filenames = ["33117-g00.zip", "33117-h10.zip", "33117-k20.zip"]

    assert sd.select_versions(filenames, [], True) == ["33117-k20.zip"]


def test_select_latest_per_major_version():
    filenames = [
        "33117-g00.zip",
        "33117-g10.zip",
        "33117-h00.zip",
        "33117-k20.zip",
    ]

    assert sd.select_versions(filenames, ["g", "h"], True) == [
        "33117-g10.zip",
        "33117-h00.zip",
    ]


def test_select_all_versions_of_selected_majors():
    filenames = [
        "33117-g00.zip",
        "33117-g10.zip",
        "33117-h00.zip",
        "33117-k20.zip",
    ]

    assert sd.select_versions(filenames, ["g"], False) == [
        "33117-g00.zip",
        "33117-g10.zip",
    ]


def test_select_versions_for_multi_part_document():
    filenames = [
        "33129-1-000.zip",
        "33129-1-010.zip",
        "33129-1-j00.zip",
        "33129-1-k10.zip",
    ]

    assert sd.select_versions(filenames, ["0"], False) == [
        "33129-1-000.zip",
        "33129-1-010.zip",
    ]
    assert sd.select_versions(filenames, ["0"], True) == ["33129-1-010.zip"]


def test_output_exists_for_download_only(tmp_path):
    base_name = "33117-k20"
    (tmp_path / f"{base_name}.zip").touch()

    assert sd.output_exists(base_name, tmp_path, extract=False, pdf=False)
    assert not sd.output_exists(base_name, tmp_path, extract=True, pdf=False)
    assert not sd.output_exists(base_name, tmp_path, extract=False, pdf=True)


def test_output_exists_for_extraction(tmp_path):
    base_name = "33117-k20"
    (tmp_path / f"{base_name}.docx").touch()

    assert sd.output_exists(base_name, tmp_path, extract=True, pdf=False)
    assert not sd.output_exists(base_name, tmp_path, extract=False, pdf=False)


def test_output_exists_for_pdf(tmp_path):
    base_name = "33117-k20"
    (tmp_path / f"{base_name}.pdf").touch()

    assert sd.output_exists(base_name, tmp_path, extract=False, pdf=True)
    assert sd.output_exists(base_name, tmp_path, extract=True, pdf=True)
    assert not sd.output_exists(base_name, tmp_path, extract=False, pdf=False)


def _make_archive(path, member="33117-k20.docx"):
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(member, "document")
    return path


def test_process_archive_extracts_and_keeps_zip_without_purge(tmp_path):
    zip_path = _make_archive(tmp_path / "33117-k20.zip")

    assert sd.process_archive(zip_path, tmp_path, extract=True, pdf=False, purge=False)
    assert (tmp_path / "33117-k20.docx").exists()
    assert zip_path.exists()


def test_process_archive_extracts_and_purges_zip(tmp_path):
    zip_path = _make_archive(tmp_path / "33117-k20.zip")

    assert sd.process_archive(zip_path, tmp_path, extract=True, pdf=False, purge=True)
    assert (tmp_path / "33117-k20.docx").exists()
    assert not zip_path.exists()


def test_process_archive_without_requested_outputs_keeps_zip(tmp_path):
    zip_path = _make_archive(tmp_path / "33117-k20.zip")

    assert sd.process_archive(zip_path, tmp_path, extract=False, pdf=False, purge=True)
    assert zip_path.exists()


def test_process_archive_rejects_corrupt_zip(tmp_path):
    zip_path = tmp_path / "33117-k20.zip"
    zip_path.write_text("not a zip", encoding="utf-8")

    assert not sd.process_archive(
        zip_path, tmp_path, extract=True, pdf=False, purge=True
    )
    assert zip_path.exists()


def _make_multi_archive(path, members):
    with zipfile.ZipFile(path, "w") as archive:
        for member in members:
            archive.writestr(member, "document")
    return path


def test_process_archive_converts_multiple_documents_and_purges(
    tmp_path, monkeypatch
):
    zip_path = _make_multi_archive(
        tmp_path / "33117-k20.zip",
        ["33117-k20.docx", "33117-k20-annex.docx"],
    )
    converted = []

    def fake_convert(doc_path):
        converted.append(doc_path.name)
        doc_path.with_suffix(".pdf").write_text("pdf", encoding="utf-8")
        return True

    monkeypatch.setattr(sd, "convert_to_pdf", fake_convert)

    assert sd.process_archive(
        zip_path, tmp_path, extract=False, pdf=True, purge=True
    )

    assert sorted(converted) == ["33117-k20-annex.docx", "33117-k20.docx"]
    assert not zip_path.exists()
    assert not (tmp_path / "33117-k20.docx").exists()
    assert (tmp_path / "33117-k20.pdf").exists()
    assert (tmp_path / "33117-k20-annex.pdf").exists()


def test_process_archive_keeps_sources_when_conversion_fails(tmp_path, monkeypatch):
    zip_path = _make_multi_archive(
        tmp_path / "33117-k20.zip",
        ["33117-k20.docx", "33117-k20-annex.docx"],
    )

    def fake_convert(doc_path):
        if doc_path.name == "33117-k20-annex.docx":
            return False
        doc_path.with_suffix(".pdf").write_text("pdf", encoding="utf-8")
        return True

    monkeypatch.setattr(sd, "convert_to_pdf", fake_convert)

    assert not sd.process_archive(
        zip_path, tmp_path, extract=False, pdf=True, purge=True
    )

    assert zip_path.exists()
    assert (tmp_path / "33117-k20-annex.docx").exists()
    # Successful conversions are still purged; the archive is kept for retry.
    assert not (tmp_path / "33117-k20.docx").exists()


def test_process_archive_reports_archive_without_documents(tmp_path):
    zip_path = _make_multi_archive(tmp_path / "33117-k20.zip", ["readme.txt"])

    assert not sd.process_archive(
        zip_path, tmp_path, extract=True, pdf=False, purge=True
    )
    assert zip_path.exists()


def test_archive_processor_converts_in_parallel(tmp_path, monkeypatch):
    barrier = threading.Barrier(2, timeout=5)

    def fake_process(zip_path, *args, **kwargs):
        barrier.wait()
        return True

    monkeypatch.setattr(sd, "process_archive", fake_process)

    processor = sd.ArchiveProcessor(tmp_path, False, True, False, jobs=2)
    processor.submit(tmp_path / "33116-j00.zip")
    processor.submit(tmp_path / "33117-j00.zip")
    processor.close()

    assert processor.failures == 0


def test_archive_processor_counts_failures_and_continues(tmp_path, monkeypatch):
    def fake_process(zip_path, *args, **kwargs):
        if zip_path.name == "33116-j00.zip":
            raise OSError("boom")
        return zip_path.name != "33117-j00.zip"

    monkeypatch.setattr(sd, "process_archive", fake_process)

    processor = sd.ArchiveProcessor(tmp_path, False, True, False, jobs=2)
    for name in ("33116-j00.zip", "33117-j00.zip", "33118-j00.zip"):
        processor.submit(tmp_path / name)
    processor.close()

    assert processor.failures == 2


def test_archive_processor_submit_does_not_block_downloads(tmp_path, monkeypatch):
    release = threading.Event()
    started = threading.Event()

    def fake_process(zip_path, *args, **kwargs):
        started.set()
        release.wait(timeout=5)
        return True

    monkeypatch.setattr(sd, "process_archive", fake_process)

    processor = sd.ArchiveProcessor(tmp_path, False, True, False, jobs=2)
    processor.submit(tmp_path / "33116-j00.zip")
    assert started.wait(timeout=5)

    # The queue bound is 2 * jobs; submitting below it must return while the
    # conversion is still running.
    submitter = threading.Thread(
        target=processor.submit, args=(tmp_path / "33117-j00.zip",)
    )
    submitter.start()
    submitter.join(timeout=5)

    release.set()
    assert not submitter.is_alive()
    processor.close()
    assert processor.failures == 0


class _FailingFTP:
    def retrbinary(self, command, callback):
        callback(b"partial data")
        raise OSError("connection lost")


def test_download_archive_removes_partial_file_on_failure(tmp_path):
    destination = tmp_path / "33117-k20.zip"

    with pytest.raises(OSError):
        sd.download_archive(_FailingFTP(), "33117-k20.zip", destination)

    assert not destination.exists()
    assert not list(tmp_path.glob("*.part"))


def test_cleanup_partial_downloads_removes_only_parts(tmp_path):
    stale = tmp_path / "33117-k20.zip.1234.part"
    stale.write_bytes(b"partial")
    complete = tmp_path / "33117-k20.zip"
    complete.write_bytes(b"complete")

    assert sd.cleanup_partial_downloads(tmp_path) == 1
    assert not stale.exists()
    assert complete.read_bytes() == b"complete"


def test_convert_to_pdf_writes_atomically(tmp_path, monkeypatch):
    doc = tmp_path / "33117-k20.docx"
    doc.write_bytes(b"doc")
    monkeypatch.setattr(sd.shutil, "which", lambda name: "/usr/bin/soffice")
    seen = {}

    def fake_run(argv, **kwargs):
        output_dir = Path(argv[argv.index("--outdir") + 1])
        seen["output_dir"] = output_dir
        assert output_dir != tmp_path
        (output_dir / "33117-k20.pdf").write_bytes(b"pdf")
        return sd.subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(sd.subprocess, "run", fake_run)

    assert sd.convert_to_pdf(doc)
    assert (tmp_path / "33117-k20.pdf").read_bytes() == b"pdf"
    assert not seen["output_dir"].exists()


def test_convert_to_pdf_failure_does_not_leave_partial_pdf(tmp_path, monkeypatch):
    doc = tmp_path / "33117-k20.docx"
    doc.write_bytes(b"doc")
    final_pdf = tmp_path / "33117-k20.pdf"
    final_pdf.write_bytes(b"previous")
    monkeypatch.setattr(sd.shutil, "which", lambda name: "/usr/bin/soffice")

    def fake_run(argv, **kwargs):
        output_dir = Path(argv[argv.index("--outdir") + 1])
        (output_dir / "33117-k20.pdf").write_bytes(b"truncated")
        return sd.subprocess.CompletedProcess(argv, -9, stdout="", stderr="killed")

    monkeypatch.setattr(sd.subprocess, "run", fake_run)

    assert not sd.convert_to_pdf(doc)
    assert final_pdf.read_bytes() == b"previous"
    assert not list(tmp_path.glob(".3gpp-convert-*"))


class _FlakyFTP:
    def __init__(self, failures):
        self.failures = failures
        self.calls = 0

    def nlst(self):
        self.calls += 1
        if self.calls <= self.failures:
            raise OSError("connection reset by peer")
        return ["/Specs/archive/33_series/33117-k20.zip"]

    def quit(self):
        pass


def _connection_with(fake, retries=3):
    connection = sd.FtpConnection(retries=retries, delay=0)
    connection._ftp = fake
    connection._connect = lambda: fake
    return connection


def test_ftp_connection_retries_after_connection_error():
    fake = _FlakyFTP(failures=2)
    connection = _connection_with(fake)

    assert connection.run(lambda ftp: ftp.nlst()) == [
        "/Specs/archive/33_series/33117-k20.zip"
    ]
    assert fake.calls == 3


def test_ftp_connection_does_not_retry_permanent_errors():
    class _MissingFileFTP(_FlakyFTP):
        def nlst(self):
            self.calls += 1
            raise ftplib.error_perm("550 The system cannot find the file specified.")

    fake = _MissingFileFTP(failures=0)
    connection = _connection_with(fake)

    with pytest.raises(ftplib.error_perm):
        connection.run(lambda ftp: ftp.nlst())

    assert fake.calls == 1


def test_ftp_connection_gives_up_after_last_attempt():
    fake = _FlakyFTP(failures=5)
    connection = _connection_with(fake, retries=2)

    with pytest.raises(OSError):
        connection.run(lambda ftp: ftp.nlst())

    assert fake.calls == 2


class _DirectoryFTP:
    def __init__(self):
        self.directory = None

    def cwd(self, path):
        self.directory = path

    def nlst(self):
        return ["/Specs/archive/33_series/33.117", "README.txt"]

    def quit(self):
        pass


def test_list_directory_changes_directory_and_returns_names():
    fake = _DirectoryFTP()
    connection = _connection_with(fake)

    assert sd.list_directory(connection, "/Specs/archive/33_series") == [
        "33.117",
        "README.txt",
    ]
    assert fake.directory == "/Specs/archive/33_series"


class _FlakyDownloadFTP:
    def __init__(self, failures):
        self.failures = failures
        self.calls = 0

    def retrbinary(self, command, callback):
        self.calls += 1
        if self.calls <= self.failures:
            callback(b"partial data")
            raise OSError("broken pipe")
        callback(b"complete data")

    def quit(self):
        pass


def test_download_retries_and_leaves_only_complete_file(tmp_path):
    destination = tmp_path / "33117-k20.zip"
    connection = _connection_with(_FlakyDownloadFTP(failures=1))

    connection.run(
        lambda ftp: sd.download_archive(ftp, "33117-k20.zip", destination)
    )

    assert destination.read_bytes() == b"complete data"
    assert not list(tmp_path.glob("*.part"))
