"""C-W3-28: the default price book is a GENERATED block (cost-optimizer scripts/rate_card_export.py, ADR-0162 in the
Force-Field harness repo). These tests pin what the generator leaves behind: the markers, the source hash and fetch
date, no placeholder, whole non-negative integer units, and the cells it rounded up (each one listed in the block)."""

import re
from pathlib import Path

from field_core import pricing
from field_core.pricing import DEFAULT_BOOK, DEFAULT_PRICES

SRC = Path(pricing.__file__).read_text(encoding="utf-8")
BEGIN = "# BEGIN GENERATED (scripts/rate_card_export.py)"
END = "# END GENERATED (scripts/rate_card_export.py)"


def _block() -> str:
    assert SRC.count(BEGIN) == 1 and SRC.count(END) == 1
    return SRC.split(BEGIN, 1)[1].split(END, 1)[0]


def test_the_generated_block_names_its_source_hash_and_fetch_date():
    block = _block()
    assert re.search(r"# GENERATED card_canonical_sha256: [0-9a-f]{64}\n", block)
    assert re.search(r"# GENERATED card_source_sha256: [0-9a-f]{64} ", block)
    assert "fetched=2026-11-14" in block
    assert re.search(r'PRICE_BOOK_SOURCE = \(.*canonical sha256 [0-9a-f]{64}\)"\n\)', block, re.DOTALL)


def test_the_block_holds_no_placeholder_and_only_whole_non_negative_units():
    assert "[placeholder]" not in SRC
    assert DEFAULT_PRICES
    for model, price in DEFAULT_PRICES.items():
        for value in (price.input_units, price.output_units, price.cache_read_units):
            assert type(value) is int and value >= 0, model
    assert DEFAULT_BOOK.book_id == "anthropic-rate-card-2026-11-14"


def test_every_rounded_cell_is_listed_in_the_block_and_nothing_else_is_rounded():
    listed = re.search(r"# GENERATED --round-up[^\n]*", _block()).group(0)
    cells = sorted(re.findall(r"(claude-[a-z0-9-]+) cache_read", listed))
    assert cells == ["claude-fable-5-1", "claude-haiku-5-5", "claude-mythos-5-1"]


def test_the_models_the_book_added_are_priced_not_left_unpriced():
    for model in ("claude-fable-5-2", "claude-mythos-5-2"):
        assert DEFAULT_BOOK.is_priced(model)
        assert DEFAULT_BOOK.cost_units(model, 1_000_000, 0) == 80_000_000  # $8 per MTok at 1e-7 USD
