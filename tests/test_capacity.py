from __future__ import annotations

from freellmpool.capacity import build_capacity_report
from freellmpool.key_inventory import KeyRecord
from freellmpool.models import Model, Provider


class FakeQuota:
    def __init__(self, snap):
        self._snap = snap

    def snapshot(self):
        return dict(self._snap)


def _catalog():
    return [
        Provider(
            id="keyless",
            label="Keyless",
            adapter="openai",
            base_url="https://example.test/v1",
            auth="none",
            models=(Model("a", rpd=10),),
        ),
        Provider(
            id="needskey",
            label="Needs Key",
            adapter="openai",
            base_url="https://example.test/v1",
            key_env="NEEDS_KEY",
            models=(Model("b", rpd=10),),
        ),
        Provider(
            id="low",
            label="Low",
            adapter="openai",
            base_url="https://example.test/v1",
            key_env="LOW_KEY",
            models=(Model("c", rpd=10),),
        ),
    ]


def test_capacity_marks_configured_missing_and_low_quota():
    report = build_capacity_report(
        target=3,
        env={"LOW_KEY": "value"},
        quota=FakeQuota({"low::c": 8}),
        catalog=_catalog(),
    )
    statuses = {p.provider_id: p.status for p in report.providers}
    assert statuses["keyless"] == "healthy"
    assert statuses["needskey"] == "missing"
    assert statuses["low"] == "low_quota"
    assert report.healthy_count == 1
    assert report.low_quota_count == 1


def test_capacity_never_marks_provider_without_enabled_models_healthy():
    zero_model_providers = [
        Provider(
            id="keyless-disabled",
            label="Keyless Disabled",
            adapter="openai",
            base_url="https://example.test/v1",
            auth="none",
            models=(Model("disabled", enabled=False),),
        ),
        Provider(
            id="configured-disabled",
            label="Configured Disabled",
            adapter="openai",
            base_url="https://example.test/v1",
            key_env="DISABLED_KEY",
            models=(),
        ),
    ]

    report = build_capacity_report(
        target=1,
        env={"DISABLED_KEY": "value"},
        quota=FakeQuota({}),
        catalog=zero_model_providers,
    )

    assert report.healthy_count == 0
    assert report.needs_action is True
    assert {row.status for row in report.providers} == {"disabled"}
    assert {row.reason for row in report.providers} == {"no enabled models"}
    assert report.checklist() == []


def test_capacity_checklist_returns_missing_key_provider():
    report = build_capacity_report(
        target=3,
        env={"NEEDS_KEY": "value"},
        quota=FakeQuota({}),
        catalog=_catalog(),
    )
    checklist = report.checklist()
    assert [p.provider_id for p in checklist] == ["low"]
    assert checklist[0].key_env == "LOW_KEY"


def test_inventory_expiry_marks_invalid_key():
    report = build_capacity_report(
        target=1,
        env={"NEEDS_KEY": "value"},
        quota=FakeQuota({}),
        catalog=[_catalog()[1]],
        inventory=[KeyRecord(provider="needskey", env_var="NEEDS_KEY", expires_at="2000-01-01")],
    )
    assert report.providers[0].status == "invalid_key"


def test_malformed_inventory_expiry_does_not_mask_expired_date():
    report = build_capacity_report(
        target=1,
        env={"NEEDS_KEY": "value"},
        quota=FakeQuota({}),
        catalog=[_catalog()[1]],
        inventory=[
            KeyRecord(provider="needskey", env_var="OLD_KEY", expires_at="2000-01-01"),
            KeyRecord(provider="needskey", env_var="NEEDS_KEY", expires_at="!garbage"),
        ],
    )
    assert report.providers[0].expires_at == "2000-01-01"
    assert report.providers[0].status == "invalid_key"


def test_inventory_expiry_compares_parsed_iso_dates():
    report = build_capacity_report(
        target=1,
        env={"NEEDS_KEY": "value"},
        quota=FakeQuota({}),
        catalog=[_catalog()[1]],
        inventory=[
            KeyRecord(provider="needskey", env_var="OLD_KEY", expires_at="20000101"),
            KeyRecord(provider="needskey", env_var="NEEDS_KEY", expires_at="2030-12-31"),
        ],
    )
    assert report.providers[0].expires_at == "2000-01-01"
    assert report.providers[0].status == "invalid_key"


def test_inventory_with_only_malformed_expiry_has_no_expiry():
    report = build_capacity_report(
        target=1,
        env={"NEEDS_KEY": "value"},
        quota=FakeQuota({}),
        catalog=[_catalog()[1]],
        inventory=[
            KeyRecord(provider="needskey", env_var="NEEDS_KEY", expires_at="!garbage")
        ],
    )
    assert report.providers[0].expires_at is None
    assert report.providers[0].status == "healthy"


def test_capacity_sorts_by_generosity_within_status():
    catalog = [
        Provider(
            id="small",
            label="Small",
            adapter="openai",
            base_url="https://example.test/v1",
            auth="none",
            models=(Model("a", rpd=10),),
        ),
        Provider(
            id="large",
            label="Large",
            adapter="openai",
            base_url="https://example.test/v1",
            auth="none",
            models=(Model("b", rpd=1000),),
        ),
    ]
    report = build_capacity_report(target=2, env={}, quota=FakeQuota({}), catalog=catalog)
    assert [p.provider_id for p in report.providers] == ["large", "small"]


def test_capacity_respects_explicitly_empty_catalog():
    report = build_capacity_report(catalog=[], env={}, quota=FakeQuota({}))
    assert report.providers == []
    assert report.healthy_count == 0
    assert report.needs_action


def test_capacity_honors_config_path_from_env(tmp_path):
    path = tmp_path / "profiles.toml"
    path.write_text(
        "[[provider]]\n"
        'id = "custom-capacity"\n'
        'base_url = "https://example.test/v1"\n'
        'auth = "none"\n'
        'models = [{ name = "custom-model", rpd = 42 }]\n'
    )
    report = build_capacity_report(env={"FREELLMPOOL_CONFIG": str(path)}, quota=FakeQuota({}))
    custom = [row for row in report.providers if row.provider_id == "custom-capacity"]
    assert len(custom) == 1
    assert custom[0].healthy and custom[0].quota_hint == 42


def test_capacity_honors_quota_path_from_env(tmp_path, monkeypatch):
    from freellmpool.quota import QuotaStore

    monkeypatch.setenv("FREELLMPOOL_QUOTA_PATH", str(tmp_path / "default.json"))
    path = tmp_path / "alternate.json"
    QuotaStore(path=path).record("keyless", "a", 10)
    env = {"FREELLMPOOL_QUOTA_PATH": str(path)}
    report = build_capacity_report(env=env, catalog=_catalog()[:1])
    [row] = report.providers
    assert row.used_today == 10 and row.status == "exhausted"
    override = build_capacity_report(env=env, catalog=_catalog()[:1], quota=FakeQuota({}))
    assert override.healthy_count == 1


def test_missing_settings_cover_keyless_optional_and_partly_configured(monkeypatch):
    from dataclasses import replace

    from freellmpool import capacity

    public, private, other = _catalog()
    catalog = [
        replace(public, extra_env=("ZONE",)),
        replace(private, extra_env=("REGION", "ZONE", "REGION")),
        replace(other, key_optional=True, extra_env=("ZONE", "REGION")),
    ]
    monkeypatch.setattr(capacity, "effective_env", lambda env: env)
    report = build_capacity_report(
        env={"NEEDS_KEY": "fixture", "ZONE": ""}, quota=FakeQuota({}), catalog=catalog
    )
    rows = {row.provider_id: row for row in report.checklist()}
    assert rows["keyless"].missing_env == ("ZONE",)
    assert rows["needskey"].missing_env == ("REGION", "ZONE")
    assert rows["needskey"].reason == "set REGION, ZONE"
    assert rows["low"].missing_env == ("ZONE", "REGION")
    assert all(not row.configured for row in rows.values())


def test_default_capacity_honors_registered_providers_and_overrides(monkeypatch):
    from dataclasses import replace

    from freellmpool import capacity, plugins

    default = _catalog()[0]
    replacement = replace(default, label="Inactive", models=())
    extra = replace(default, id="extra", label="Extra")
    monkeypatch.setattr(capacity, "load_catalog", lambda **_: [default])
    monkeypatch.setattr(plugins, "registered_providers", lambda: [replacement, extra])
    report = build_capacity_report(env={}, quota=FakeQuota({}))
    assert {(p.provider_id, p.label, p.status) for p in report.providers} == {
        ("keyless", "Inactive", "disabled"), ("extra", "Extra", "healthy"),
    }
    # Explicit callers retain control of membership, including an empty list.
    for catalog in ([default], []):
        scoped = build_capacity_report(env={}, quota=FakeQuota({}), catalog=catalog)
        assert [p.label for p in scoped.providers] == [p.label for p in catalog]


def test_capacity_cli_links_the_same_plugin_inventory_it_counts(tmp_path, monkeypatch, capsys):
    from dataclasses import replace

    from freellmpool import catalog, cli, key_inventory, plugins

    extra = replace(_catalog()[0], id="extra", label="Extra")
    external = catalog.parse_external_catalog({"providers": [{"name": "Extra", "models": []}]})
    monkeypatch.setenv("FREELLMPOOL_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(cli, "load_catalog", lambda **_: [])
    monkeypatch.setattr(catalog, "load_external_catalog", lambda: external)
    monkeypatch.setattr(plugins, "registered_providers", lambda: [extra])
    monkeypatch.setattr(key_inventory, "load_inventory", lambda: [])
    assert cli.main(["capacity", "status", "--all", "--target", "1"]) == 0
    output = capsys.readouterr().out
    assert "1/1 healthy providers" in output
    assert "1 linked locally, 0 external-only" in output
    assert "Action recommended" not in output


def test_large_shared_hint_does_not_make_a_fresh_small_catalog_low():
    from dataclasses import replace

    from freellmpool.mode import provider_headroom_rows, recommended_mode

    provider = replace(_catalog()[0], rpd=100)
    for used, expected, advice in [
        (0, "healthy", "normal"),
        (7, "healthy", "normal"),
        (8, "low_quota", "wise"),
        (10, "exhausted", "wise"),
    ]:
        counts = {"keyless::a": used}
        [row] = build_capacity_report(env={}, quota=FakeQuota(counts), catalog=[provider]).providers
        assert (row.status, row.quota_hint, row.used_today) == (expected, 100, used)
        headroom = provider_headroom_rows([provider], counts)
        assert headroom[0].remaining == 10 - used
        assert recommended_mode(headroom) == advice


def test_capacity_threshold_respects_both_model_caps_and_shared_history():
    from dataclasses import replace

    provider = replace(_catalog()[0], rpd=100, models=(Model("a", rpd=3), Model("b", rpd=7)))
    for used, status in [(79, "healthy"), (80, "low_quota"), (97, "low_quota"), (100, "exhausted")]:
        quota = FakeQuota({"keyless::retired": used})
        [row] = build_capacity_report(env={}, quota=quota, catalog=[provider]).providers
        assert row.status == status and row.quota_hint == 100


def test_capacity_separates_last_request_caution_from_percentage_warning():
    from dataclasses import replace

    from freellmpool.mode import provider_headroom_rows

    provider = replace(_catalog()[0], rpd=100, models=(Model("a", rpd=2),))
    counts = {"keyless::a": 1}
    [row] = build_capacity_report(env={}, quota=FakeQuota(counts), catalog=[provider]).providers
    [headroom] = provider_headroom_rows([provider], counts)
    assert row.status == "healthy"
    assert (headroom.remaining, headroom.status) == (1, "low")


def test_capacity_uncapped_model_can_use_remaining_shared_allowance():
    from dataclasses import replace

    from freellmpool.mode import provider_headroom_rows

    provider = replace(_catalog()[0], rpd=100, models=(Model("a", rpd=2), Model("b")))
    counts = {"keyless::a": 2}
    [row] = build_capacity_report(env={}, quota=FakeQuota(counts), catalog=[provider]).providers
    [headroom] = provider_headroom_rows([provider], counts)
    assert row.status == "healthy"
    assert (headroom.remaining, headroom.status) == (98, "available")
