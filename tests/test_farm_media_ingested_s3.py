"""Tests for the checker's S3 credential path.

The bug these pin: ``fetch_s3_keys`` probed ``vault.get_aws_credentials()``,
which the vault does not implement. Creds silently came back empty, the S3
client went anonymous, every listing raised, and a blanket ``except Exception:
return None`` turned that into ``on_s3=unknown`` for all 1052 videos. A genuine
auth failure and an empty bucket were indistinguishable.
"""

import sys
import types

import pytest

import farm_media_ingested as m


@pytest.fixture
def fake_vault(monkeypatch):
    """Install a stub app.vault whose get_value returns nelanco creds."""

    class Vault:
        def __init__(self):
            self.keys = {
                "aws_access_key_nelanco": "  AKIATEST  ",
                "aws_secret_key_nelanco": "  secret123  ",
            }

        def get_value(self, key):
            return self.keys.get(key)

    mod = types.ModuleType("app.vault")
    mod.get_vault = lambda: Vault()
    pkg = types.ModuleType("app")
    pkg.vault = mod
    monkeypatch.setitem(sys.modules, "app", pkg)
    monkeypatch.setitem(sys.modules, "app.vault", mod)
    return Vault()


def test_credentials_use_get_value_and_are_stripped(fake_vault):
    """The vault has no get_aws_credentials(); we must use get_value keys."""
    creds = m._s3_credentials()
    assert creds == {
        "aws_access_key_id": "AKIATEST",
        "aws_secret_access_key": "secret123",
    }


def test_credentials_do_not_rely_on_a_guessed_vault_method(monkeypatch):
    """A vault exposing ONLY get_aws_credentials must not be trusted.

    Guards against regressing to the probe that broke on_s3.
    """

    class OnlyGuessed:
        def get_aws_credentials(self):  # pragma: no cover - must not be called
            raise AssertionError("get_aws_credentials must not be used")

    mod = types.ModuleType("app.vault")
    mod.get_vault = lambda: OnlyGuessed()
    pkg = types.ModuleType("app")
    pkg.vault = mod
    monkeypatch.setitem(sys.modules, "app", pkg)
    monkeypatch.setitem(sys.modules, "app.vault", mod)

    assert m._s3_credentials() == {}


def test_credentials_empty_when_vault_unavailable(monkeypatch):
    monkeypatch.setitem(sys.modules, "app", None)
    monkeypatch.setitem(sys.modules, "app.vault", None)
    assert m._s3_credentials() == {}


def test_listing_failure_reports_a_reason_not_silent_none(monkeypatch):
    """An auth/network failure must be explainable, not lumped in as unknown."""

    class Boom:
        def get_paginator(self, _name):
            raise RuntimeError("AccessDenied")

    fake_boto3 = types.ModuleType("boto3")
    fake_boto3.client = lambda *a, **k: Boom()
    monkeypatch.setitem(sys.modules, "boto3", fake_boto3)
    monkeypatch.setattr(m, "_s3_credentials", lambda: {})

    errors = []
    assert m.fetch_s3_keys(errors=errors) is None
    assert len(errors) == 1
    assert "AccessDenied" in errors[0]


def test_client_construction_failure_reports_a_reason(monkeypatch):
    fake_boto3 = types.ModuleType("boto3")

    def explode(*a, **k):
        raise RuntimeError("NoRegionError")

    fake_boto3.client = explode
    monkeypatch.setitem(sys.modules, "boto3", fake_boto3)
    monkeypatch.setattr(m, "_s3_credentials", lambda: {})

    errors = []
    assert m.fetch_s3_keys(errors=errors) is None
    assert "NoRegionError" in errors[0]


def test_successful_listing_returns_keys_for_both_prefixes(monkeypatch):
    class Pager:
        def __init__(self, prefix):
            self.prefix = prefix

        def paginate(self, Bucket, Prefix):  # noqa: N803 - boto3 kwarg name
            assert Bucket == m.DEFAULT_BUCKET
            yield {
                "Contents": [
                    {"Key": f"{Prefix}farm/{self.prefix}1.jpg"},
                    {"Key": f"{Prefix}farm/{self.prefix}2.jpg"},
                ]
            }

    class Client:
        def get_paginator(self, _name):
            return self

        def paginate(self, Bucket, Prefix):  # noqa: N803
            return Pager("x").paginate(Bucket, Prefix)

    fake_boto3 = types.ModuleType("boto3")
    fake_boto3.client = lambda *a, **k: Client()
    monkeypatch.setitem(sys.modules, "boto3", fake_boto3)
    monkeypatch.setattr(m, "_s3_credentials", lambda: {})

    keys = m.fetch_s3_keys()
    assert keys is not None
    assert len(keys) == 4
    assert "raw/farm/x1.jpg" in keys
    assert "previews/farm/x2.jpg" in keys


def test_on_s3_is_evaluated_not_unknown_when_keys_are_supplied():
    """With a real key set, on_s3 must resolve to a bool, never None."""
    item = {
        "file": "V1.MOV",
        "raw_url": f"https://s3.us-east-1.amazonaws.com/{m.DEFAULT_BUCKET}/raw/f/V1.MOV",
    }
    crit = m.check_item(item, tree_paths=set(), s3_keys={"raw/f/V1.MOV"})
    assert crit["kind"] == "video"
    assert crit["criteria"]["on_s3"] is True

    crit = m.check_item(item, tree_paths=set(), s3_keys={"raw/f/OTHER.MOV"})
    assert crit["criteria"]["on_s3"] is False

    crit = m.check_item(item, tree_paths=set(), s3_keys=None)
    assert crit["criteria"]["on_s3"] is None
