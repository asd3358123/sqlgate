"""Policy loader tests: the happy path on the frozen example policy, plus the four
fail-closed validation rules. A policy is the whitelist; a misconfigured whitelist
must abort the load, never silently pass an unenforced field.
"""
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from sqlgate import config

POLICY_PATH = Path(__file__).resolve().parent.parent / "policies" / "example.yaml"


def _write_policy(tmp_path: Path, data: dict) -> Path:
    p = tmp_path / "policy.yaml"
    p.write_text(yaml.safe_dump(data), encoding="utf-8")
    return p


def test_load_example_policy_happy_path():
    policy = config.load_policy(POLICY_PATH)

    assert isinstance(policy, config.Policy)
    assert policy.version == 1
    # Frozen limits from the example file.
    assert policy.limits.max_statements == 200
    assert policy.limits.auto_max_rows == 10
    assert policy.limits.approved_max_rows == 1000

    # Declared databases + their whitelists.
    assert set(policy.databases_dict()) == {"main", "ledger"}
    assert policy.whitelist("main") == {"accounts", "wallets", "entitlements", "usage_counts"}
    assert policy.whitelist("ledger") == {"diamonds"}
    # An unknown db yields an empty whitelist, never a KeyError.
    assert policy.whitelist("does_not_exist") == set()

    # templates_for honours the per-template database pin.
    ids = {t.id for t in policy.templates_for("main", "accounts")}
    assert ids == {"subscription_reset", "subscription_insert"}
    # diamonds lives only in the ledger db; asking under main returns nothing.
    assert policy.templates_for("main", "diamonds") == []
    assert {t.id for t in policy.templates_for("ledger", "diamonds")} == {
        "diamond_credit",
        "diamond_insert",
    }


def test_reject_unknown_matcher_name(tmp_path):
    path = _write_policy(
        tmp_path,
        {
            "version": 1,
            "databases": {"main": {"tables": ["accounts"]}},
            "templates": [
                {
                    "id": "t",
                    "statement": "update",
                    "table": "accounts",
                    "where": {"matcher": "no_such_matcher"},
                }
            ],
        },
    )
    with pytest.raises(ValidationError, match="unknown matcher"):
        config.load_policy(path)


def test_reject_non_whitelisted_template_table(tmp_path):
    path = _write_policy(
        tmp_path,
        {
            "version": 1,
            "databases": {"main": {"tables": ["accounts"]}},
            "templates": [
                {
                    "id": "t",
                    "statement": "update",
                    "table": "ghost",  # not whitelisted anywhere
                    "where": {"matcher": "id_eq_or_in_ints"},
                }
            ],
        },
    )
    with pytest.raises(ValidationError, match="not whitelisted in any database"):
        config.load_policy(path)


def test_reject_duplicate_template_ids(tmp_path):
    tmpl = {
        "id": "dup",
        "statement": "update",
        "table": "accounts",
        "where": {"matcher": "id_eq_or_in_ints"},
    }
    path = _write_policy(
        tmp_path,
        {
            "version": 1,
            "databases": {"main": {"tables": ["accounts"]}},
            "templates": [tmpl, dict(tmpl)],
        },
    )
    with pytest.raises(ValidationError, match="duplicate template id"):
        config.load_policy(path)


def test_reject_auto_max_rows_over_approved_max_rows(tmp_path):
    path = _write_policy(
        tmp_path,
        {
            "version": 1,
            "limits": {"auto_max_rows": 2000, "approved_max_rows": 1000},
            "databases": {"main": {"tables": ["accounts"]}},
            "templates": [],
        },
    )
    with pytest.raises(ValidationError, match="must not exceed"):
        config.load_policy(path)
