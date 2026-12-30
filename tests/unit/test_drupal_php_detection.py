"""Content detection contracts for Drupal and neighboring PHP and .m files."""

from pathlib import Path

import pytest

from chunkhound.core.detection import detect_language
from chunkhound.core.types.common import Language


@pytest.mark.parametrize(
    "extension",
    [".module", ".install", ".inc", ".theme", ".profile", ".engine", ".INC", ".MoDuLe"],
)
@pytest.mark.parametrize(
    ("content", "expected"),
    [(b"<?php\n", Language.PHP), (b"ordinary text", Language.UNKNOWN)],
    ids=["php", "not-php"],
)
def test_drupal_extension_requires_php_content(
    tmp_path: Path, extension: str, content: bytes, expected: Language
) -> None:
    path = tmp_path / f"demo{extension}"
    path.write_bytes(content)

    assert detect_language(path) is expected


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        pytest.param(b"<?php\n", Language.PHP, id="plain-tag"),
        pytest.param(b"<?php\r\n", Language.PHP, id="crlf-delimiter"),
        pytest.param(b"<?PHP\tx", Language.PHP, id="uppercase-tab"),
        pytest.param(b'<?php\fecho "FF-OK";', Language.UNKNOWN, id="form-feed"),
        pytest.param(b'<?php\vecho "VT-OK";', Language.UNKNOWN, id="vertical-tab"),
        pytest.param(b"\xef\xbb\xbf<?php\n", Language.PHP, id="bom"),
        pytest.param(b"#!/usr/bin/env php\n<?php\n", Language.PHP, id="php-shebang"),
        pytest.param(
            b"#!/usr/bin/env php\r<?php\recho 1;", Language.UNKNOWN, id="cr-shebang"
        ),
        pytest.param(b"\n\n  <?php ", Language.PHP, id="leading-whitespace"),
        pytest.param(b"<?php", Language.PHP, id="tag-only"),
        pytest.param(b"#!/bin/sh\n<?php\n", Language.PHP, id="shell-shebang"),
        pytest.param(b"<?phpX", Language.UNKNOWN, id="letter-delimiter"),
        pytest.param(b"<?php=", Language.UNKNOWN, id="equals-delimiter"),
        pytest.param(b"<?= $x", Language.UNKNOWN, id="short-echo"),
        pytest.param(b"<? echo 1;", Language.UNKNOWN, id="short-tag"),
        pytest.param(b"<html>\n<?php\n", Language.UNKNOWN, id="html-first"),
        pytest.param(
            b"#!/bin/sh\necho '<?php '\n", Language.UNKNOWN, id="quoted-shell-tag"
        ),
        pytest.param(b"", Language.UNKNOWN, id="empty"),
        pytest.param(b"\x00<?php\n", Language.UNKNOWN, id="nul-first"),
        pytest.param(b" " * 1024 + b"<?php\n", Language.UNKNOWN, id="tag-past-limit"),
        pytest.param(b" " * 1020 + b"<?php", Language.UNKNOWN, id="tag-crosses-limit"),
        pytest.param(
            b"\xef\xbb\xbf#!/bin/sh\n" + b" " * 1011 + b"<?php\n",
            Language.UNKNOWN,
            id="bom-and-shebang-count-toward-limit",
        ),
        pytest.param(b" " * 1019 + b"<?php", Language.PHP, id="limit-is-eof"),
        pytest.param(b" " * 1019 + b"<?php\tx", Language.PHP, id="limit-then-space"),
        pytest.param(b" " * 1019 + b"<?phpX", Language.UNKNOWN, id="limit-then-letter"),
    ],
)
def test_drupal_opening_tag_and_read_limit(
    tmp_path: Path, content: bytes, expected: Language
) -> None:
    path = tmp_path / "demo.install"
    path.write_bytes(content)

    assert detect_language(path) is expected


def test_missing_drupal_file_is_unknown(tmp_path: Path) -> None:
    assert detect_language(tmp_path / "missing.inc") is Language.UNKNOWN


def test_unreadable_drupal_path_is_unknown(tmp_path: Path) -> None:
    path = tmp_path / "directory.inc"
    path.mkdir()

    assert detect_language(path) is Language.UNKNOWN


@pytest.mark.parametrize(
    ("extension", "content", "expected"),
    [
        pytest.param(".php", b"no opening tag", Language.PHP, id="php-without-tag"),
        pytest.param(
            ".m", b"#import <Foundation/Foundation.h>", Language.OBJC, id="objc"
        ),
        pytest.param(".m", b"% MATLAB\nx = 1;", Language.MATLAB, id="matlab"),
    ],
)
def test_other_language_detection_is_unchanged(
    tmp_path: Path, extension: str, content: bytes, expected: Language
) -> None:
    path = tmp_path / f"demo{extension}"
    path.write_bytes(content)

    assert detect_language(path) is expected
