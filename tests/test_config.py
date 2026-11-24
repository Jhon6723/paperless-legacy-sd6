"""AclConfig environment parsing and enablement rules."""

from paperless_acl_parser.config import AclConfig


def _env(monkeypatch, **overrides):
    for key in (
        "PAPERLESS_ACL_URL",
        "PAPERLESS_ACL_TOKEN",
        "PAPERLESS_ACL_TIMEOUT",
        "PAPERLESS_ACL_SCORE",
        "PAPERLESS_ACL_OAUTH_TOKEN_URL",
        "PAPERLESS_ACL_OAUTH_CLIENT_ID",
        "PAPERLESS_ACL_OAUTH_CLIENT_SECRET",
        "PAPERLESS_ACL_OAUTH_SCOPE",
        "PAPERLESS_ACL_OAUTH_REFRESH_MARGIN_S",
        "PAPERLESS_ACL_FALLBACK",
    ):
        monkeypatch.delenv(key, raising=False)
    for key, value in overrides.items():
        monkeypatch.setenv(key, value)


def test_defaults_when_env_is_empty(monkeypatch):
    _env(monkeypatch)
    config = AclConfig.from_env()
    assert config.url is None
    assert config.score == 20
    assert config.timeout_s == 60.0
    assert not config.enabled


def test_enabled_with_url_and_default_score(monkeypatch):
    _env(monkeypatch, PAPERLESS_ACL_URL="http://acl:3010/")
    config = AclConfig.from_env()
    assert config.url == "http://acl:3010"  # trailing slash stripped
    assert config.enabled


def test_score_zero_disables(monkeypatch):
    _env(monkeypatch, PAPERLESS_ACL_URL="http://acl:3010", PAPERLESS_ACL_SCORE="0")
    config = AclConfig.from_env()
    assert config.score is None
    assert not config.enabled


def test_score_none_and_off_disable(monkeypatch):
    for value in ("none", "off"):
        _env(monkeypatch, PAPERLESS_ACL_URL="http://acl:3010", PAPERLESS_ACL_SCORE=value)
        assert not AclConfig.from_env().enabled


def test_lower_score_controls_rollout(monkeypatch):
    _env(monkeypatch, PAPERLESS_ACL_URL="http://acl:3010", PAPERLESS_ACL_SCORE="5")
    config = AclConfig.from_env()
    assert config.score == 5
    assert config.enabled


def test_token_and_timeout_parsed(monkeypatch):
    _env(
        monkeypatch,
        PAPERLESS_ACL_URL="http://acl:3010",
        PAPERLESS_ACL_TOKEN="secret",
        PAPERLESS_ACL_TIMEOUT="120",
    )
    config = AclConfig.from_env()
    assert config.token == "secret"
    assert config.timeout_s == 120.0


def test_fallback_enabled_by_default_and_when_empty(monkeypatch):
    _env(monkeypatch)
    assert AclConfig.from_env().fallback_enabled is True
    _env(monkeypatch, PAPERLESS_ACL_FALLBACK="")
    assert AclConfig.from_env().fallback_enabled is True


def test_fallback_disabled_by_each_false_value(monkeypatch):
    for value in ("0", "false", "off", "no", "none"):
        _env(monkeypatch, PAPERLESS_ACL_FALLBACK=value)
        assert AclConfig.from_env().fallback_enabled is False


def test_fallback_enabled_by_true_value(monkeypatch):
    _env(monkeypatch, PAPERLESS_ACL_FALLBACK="true")
    assert AclConfig.from_env().fallback_enabled is True


def test_fallback_ignores_case_and_surrounding_spaces(monkeypatch):
    for value in ("FALSE", " Off ", "No", "  NONE  "):
        _env(monkeypatch, PAPERLESS_ACL_FALLBACK=value)
        assert AclConfig.from_env().fallback_enabled is False
    _env(monkeypatch, PAPERLESS_ACL_FALLBACK="  TRUE  ")
    assert AclConfig.from_env().fallback_enabled is True
