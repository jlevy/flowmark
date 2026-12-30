from __future__ import annotations

from pathlib import Path

import pytest

from flowmark.linewrapping.markdown_filling import fill_markdown
from flowmark.preservation.bridge import InvalidTokenError
from flowmark.preservation.model import InvalidUtf8Error
from flowmark.reformat_api import reformat_file, reformat_files, reformat_text


def test_reformat_text_does_not_implicitly_dedent_markdown() -> None:
    source = "    \\[\\]\n"

    assert reformat_text(source, width=0, semantic=False) == "```\n\\[\\]\n```\n"
    assert fill_markdown(source, width=0, semantic=False, dedent_input=True) == "\\[\\]\n"


def test_file_io_is_strict_utf8_and_preserves_bom_while_normalizing_lf(tmp_path: Path) -> None:
    source = tmp_path / "source.md"
    output = tmp_path / "output.md"
    source.write_bytes(b"\xef\xbb\xbfprefix $x_1$\r\n")

    assert reformat_file(source, output, width=0)

    assert source.read_bytes() == b"\xef\xbb\xbfprefix $x_1$\r\n"
    assert output.read_bytes() == b"\xef\xbb\xbfprefix $x_1$\n"


def test_invalid_utf8_and_restoration_failure_cannot_mutate_an_inplace_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source.md"
    invalid = b"before\xffafter\n"
    source.write_bytes(invalid)

    with pytest.raises(InvalidUtf8Error, match="input is not valid UTF-8") as invalid_error:
        reformat_file(source, None, inplace=True, nobackup=True)
    assert str(invalid_error.value) == f"{source}: input is not valid UTF-8"
    assert source.read_bytes() == invalid

    original = b"before $x$ after\n"
    source.write_bytes(original)

    def fail_restoration(*_args: object) -> str:
        raise InvalidTokenError("injected restoration failure")

    monkeypatch.setattr(
        "flowmark.linewrapping.markdown_filling.restore_source",
        fail_restoration,
    )
    with pytest.raises(InvalidTokenError, match="injected"):
        reformat_file(source, None, inplace=True, nobackup=True)
    assert source.read_bytes() == original


def test_one_direct_file_can_use_atomic_output_but_multiple_files_cannot(
    tmp_path: Path,
) -> None:
    first = tmp_path / "first.md"
    second = tmp_path / "second.md"
    output = tmp_path / "output.md"
    source = "prefix $x_1$ suffix words\n"
    first.write_text(source)
    second.write_text("second\n")

    assert reformat_files([str(first)], str(output), width=14) == [str(first)]
    assert first.read_text() == source
    assert output.read_text() == "prefix $x_1$\nsuffix words\n"

    with pytest.raises(ValueError, match="Cannot specify output file"):
        reformat_files([str(first), str(second)], str(output), width=14)


def test_inplace_nobackup_passes_none_backup_suffix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from strif import atomic_output_file as real_atomic_output_file

    seen_suffixes: list[str | None] = []

    def tracking_atomic_output_file(
        dest_path: Path | str,
        *,
        backup_suffix: str | None = None,
        make_parents: bool = False,
    ) -> object:
        seen_suffixes.append(backup_suffix)
        return real_atomic_output_file(
            dest_path, backup_suffix=backup_suffix, make_parents=make_parents
        )

    monkeypatch.setattr(
        "flowmark.reformat_api.atomic_output_file",
        tracking_atomic_output_file,
    )

    no_backup_file = tmp_path / "nobackup.md"
    no_backup_file.write_text("Hello   world.\n")
    assert reformat_file(no_backup_file, None, inplace=True, nobackup=True)
    assert no_backup_file.read_text() == "Hello world.\n"
    assert not (tmp_path / "nobackup.md.orig").exists()
    assert seen_suffixes[-1] is None

    with_backup_file = tmp_path / "withbackup.md"
    with_backup_file.write_text("Hello   world.\n")
    assert reformat_file(with_backup_file, None, inplace=True, nobackup=False)
    assert with_backup_file.read_text() == "Hello world.\n"
    assert (tmp_path / "withbackup.md.orig").read_text() == "Hello   world.\n"
    assert seen_suffixes[-1] == ".orig"
