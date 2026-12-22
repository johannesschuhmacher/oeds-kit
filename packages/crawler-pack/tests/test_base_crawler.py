# SPDX-FileCopyrightText: Johannes Schuhmacher
#
# SPDX-License-Identifier: AGPL-3.0-or-later

import logging
import sys
from unittest.mock import patch

from crawler.common.crawler_logging import KeyMaskingFormatter
from crawler.common.kit_base import KitCrawler


class _Crawler(KitCrawler):
    def run(self):
        pass


def test_unwritable_log_file_does_not_abort_construction(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config = {"database_uri": "sqlite:///", "schema_name": "unit_test"}
    with patch(
        "crawler.common.crawler_logging.RotatingFileHandler", side_effect=PermissionError("denied")
    ):
        crawler = _Crawler("unit_test_crawler", config)

    assert not any(isinstance(h, logging.FileHandler) for h in crawler.logger.handlers)


def test_keys_in_urls_are_masked_in_messages_and_tracebacks():
    try:
        raise RuntimeError("599 for url: https://example.org/api?documentType=A44&securityToken=abc-123&periodStart=1")
    except RuntimeError:
        record = logging.LogRecord(
            "eia", logging.WARNING, "", 0, "Retrying: %s", ("/v2/data/?api_key=xyz789",), sys.exc_info()
        )

    text = KeyMaskingFormatter("%(message)s").format(record)

    assert "xyz789" not in text and "abc-123" not in text
    assert "api_key=***" in text
    assert "securityToken=***&periodStart=1" in text
