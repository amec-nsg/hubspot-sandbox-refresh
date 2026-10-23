from __future__ import annotations

from pathlib import Path

import pytest

from hubspot_sandbox_refresh.config import CONFIG_FILE, DATA_DIR, resolve_account
from hubspot_sandbox_refresh.main import parse_args


def _make_account(accounts_dir: Path, name: str, *, env: bool = True) -> Path:
    root = accounts_dir / name
    root.mkdir(parents=True)
    if env:
        (root / ".env").write_text("HUBSPOT_PROD_TOKEN=x\nHUBSPOT_SANDBOX_TOKEN=y\n")
    return root


def test_resolve_account_maps_to_account_directory(tmp_path: Path) -> None:
    root = _make_account(tmp_path, "empire")

    paths = resolve_account("empire", accounts_dir=tmp_path)

    assert paths.name == "empire"
    assert paths.config == root / CONFIG_FILE
    assert paths.data_dir == root / DATA_DIR
    assert paths.env_file == root / ".env"


def test_resolve_account_unknown_lists_available(tmp_path: Path) -> None:
    _make_account(tmp_path, "empire")
    _make_account(tmp_path, "genius")

    with pytest.raises(ValueError, match="available: empire, genius"):
        resolve_account("other", accounts_dir=tmp_path)


def test_resolve_account_requires_env_file(tmp_path: Path) -> None:
    _make_account(tmp_path, "genius", env=False)

    with pytest.raises(ValueError, match="has no"):
        resolve_account("genius", accounts_dir=tmp_path)


@pytest.mark.parametrize("name", ["", "..", "../empire", "a/b", ".hidden"])
def test_resolve_account_rejects_path_like_names(tmp_path: Path, name: str) -> None:
    with pytest.raises(ValueError, match="invalid account name"):
        resolve_account(name, accounts_dir=tmp_path)


def test_parse_args_account_sets_config_and_data_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    _make_account(Path("accounts"), "empire")

    args = parse_args(["load", "--account", "empire"])

    assert args.config == Path("accounts/empire") / CONFIG_FILE
    assert args.data_dir == Path("accounts/empire") / DATA_DIR
    assert args.account_paths.env_file == Path("accounts/empire/.env")


def test_parse_args_without_account_keeps_cwd_defaults() -> None:
    args = parse_args(["load"])

    assert args.config == CONFIG_FILE
    assert args.data_dir == DATA_DIR
    assert args.account_paths is None


@pytest.mark.parametrize("flag", [["--config", "x.toml"], ["--data-dir", "d"]])
def test_parse_args_account_rejects_path_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: list[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    _make_account(Path("accounts"), "empire")

    with pytest.raises(SystemExit):
        parse_args(["load", "--account", "empire", *flag])


def test_parse_args_unknown_account_is_a_parse_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    with pytest.raises(SystemExit):
        parse_args(["load", "--account", "nope"])
