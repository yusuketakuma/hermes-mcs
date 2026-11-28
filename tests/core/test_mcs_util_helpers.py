"""Synthetic checks for the shared error-code, strict-JSON, text-hash and JST day-boundary helpers."""
import hashlib
import json

import pytest
import mcs_util as util


def test_safe_error_code_keeps_registered_value_error():
    assert util.safe_error_code(ValueError("bad_page")) == "bad_page"


def test_safe_error_code_hides_free_text_value_error():
    assert util.safe_error_code(ValueError("free text /tmp/x")) == "ValueError"


@pytest.mark.parametrize("text", [
    "患者データが不正です",               # Japanese free text is not a code
    "xoxb1234567890abcdefghijklmnop",    # ASCII token-shaped secret
    "bad_page\nINJECTED",                # newline never echoes
    "https://example.invalid/path?token=abc",
    "/Users/someone/private/file.txt",
    "SELECT * FROM patients WHERE id=1",
    "unregistered_code_123",             # code-shaped but not registered
    "slack_setup_",                      # concatenation prefix, not a complete code
    "bad_page_v2",                       # registered code plus dynamic suffix
])
def test_safe_error_code_never_echoes_unregistered_text(text):
    assert util.safe_error_code(ValueError(text)) == "ValueError"


def test_safe_error_code_rejects_dynamic_prefix_concatenation():
    detail = "workspace"
    assert util.safe_error_code(ValueError("slack_setup_" + detail)) == "ValueError"


def test_safe_error_code_uses_type_name_for_other_errors():
    assert util.safe_error_code(OSError("bad_page")) == "OSError"
    assert util.safe_error_code(ValueError("bad_page", "extra")) == "ValueError"


def test_unique_pairs_rejects_duplicate_key():
    assert json.loads('{"a": 1, "b": 2}', object_pairs_hook=util.unique_pairs) == {"a": 1, "b": 2}
    with pytest.raises(ValueError, match="^duplicate_key$"):
        json.loads('{"a": 1, "a": 2}', object_pairs_hook=util.unique_pairs)


@pytest.mark.parametrize("raw", ['{"x": NaN}', '{"x": Infinity}', '{"x": -Infinity}'])
def test_reject_constant_rejects_nonfinite(raw):
    with pytest.raises(ValueError, match="^invalid_number$"):
        json.loads(raw, parse_constant=util.reject_constant)


@pytest.mark.parametrize("raw", ['{"a": 1, "a": 2}', '{"x": NaN}', '{"x": 1e999}'])
def test_load_config_treats_duplicate_key_and_nonfinite_numbers_as_malformed(tmp_path, raw):
    with pytest.raises(ValueError):
        util.parse_config(raw.encode("utf-8"))
    path = tmp_path / "config.json"
    path.write_text(raw)
    assert util.load_config(str(path)) == {}


def test_text_sha256_matches_hashlib():
    text = "合成テキスト sample"
    assert util.text_sha256(text) == hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_strict_json_accepts_finite_object():
    assert util.strict_json('{"a": 1.5, "b": [2]}') == {"a": 1.5, "b": [2]}


@pytest.mark.parametrize("raw, code", [
    ('{"a": 1, "a": 2}', "duplicate_json_key"),
    ('{"x": NaN}', "nonfinite_json_number"),
    ('{"x": -Infinity}', "nonfinite_json_number"),
    ('{"x": 1e999}', "nonfinite_json_number"),
])
def test_strict_json_rejects_with_distinct_codes(raw, code):
    with pytest.raises(ValueError, match=f"^{code}$"):
        util.strict_json(raw)


@pytest.mark.parametrize("now", [
    "2032-06-01T00:00:00+09:00",   # the first instant of the JST day
    "2032-06-01T08:59:59+09:00",   # before UTC midnight
    "2032-06-01T23:59:59+09:00",   # the last second of the JST day
])
def test_jst_day_start_is_jst_midnight(now):
    from datetime import datetime
    midnight = datetime.fromisoformat("2032-06-01T00:00:00+09:00").timestamp()
    assert util.jst_day_start(datetime.fromisoformat(now).timestamp()) == midnight
    assert util.jst_day_start(midnight - 1) == midnight - 86400
