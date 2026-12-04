import zipfile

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
