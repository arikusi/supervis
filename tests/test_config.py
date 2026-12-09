"""Tests for supervis.config module — TOML config system."""

from supervis.config import (
    Config,
    _apply_env,
    _apply_toml,
    _read_toml,
    load_config,
    load_project_instructions,
)


class TestConfig:
    def test_defaults(self):
        c = Config()
        assert c.model == "deepseek-flash"
        assert c.pro_model == "deepseek-v4-pro"
        assert c.auto_escalate is True
        assert c.thinking is True
        assert c.max_cost is None
        assert c.shell_timeout == 15
        assert c.claude_timeout == 1800
        assert c.claude_idle_timeout == 600
        assert c.permission_mode == "auto"
        assert c.verify == []
        assert c.worker_report is True
        assert c.persist is True
        assert c.audit is True
        assert c.compact_tokens == 100_000


class TestApplyToml:
    def test_flat_keys(self):
        c = Config()
        _apply_toml(c, {"api_key": "sk-test", "model": "deepseek-reasoner", "thinking": False})
        assert c.api_key == "sk-test"
        assert c.model == "deepseek-reasoner"
        assert c.thinking is False

    def test_behavior_section(self):
        c = Config()
        _apply_toml(c, {"behavior": {"max_cost": 2.5, "shell_timeout": 30}})
        assert c.max_cost == 2.5
        assert c.shell_timeout == 30

    def test_flat_behavior_keys(self):
        c = Config()
        _apply_toml(c, {"shell_timeout": 20, "truncation_limit": 8000})
        assert c.shell_timeout == 20
        assert c.truncation_limit == 8000

    def test_strips_whitespace(self):
        c = Config()
        _apply_toml(c, {"api_key": "  sk-test  ", "model": "  deepseek-chat  "})
        assert c.api_key == "sk-test"
        assert c.model == "deepseek-chat"


class TestApplyEnv:
    def test_deepseek_api_key(self, monkeypatch):
        c = Config()
        monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-env")
        _apply_env(c)
        assert c.api_key == "sk-env"

    def test_supervis_model(self, monkeypatch):
        c = Config()
        monkeypatch.setenv("SUPERVIS_MODEL", "deepseek-reasoner")
        _apply_env(c)
        assert c.model == "deepseek-reasoner"

    def test_supervis_thinking_off(self, monkeypatch):
        c = Config()
        monkeypatch.setenv("SUPERVIS_THINKING", "false")
        _apply_env(c)
        assert c.thinking is False

    def test_empty_env_ignored(self, monkeypatch):
        c = Config(api_key="original")
        monkeypatch.setenv("DEEPSEEK_API_KEY", "")
        _apply_env(c)
        assert c.api_key == "original"


class TestReadToml:
    def test_reads_valid_toml(self, tmp_path):
        f = tmp_path / "config.toml"
        f.write_text('api_key = "sk-test"\nmodel = "deepseek-chat"\n')
        data = _read_toml(f)
        assert data["api_key"] == "sk-test"

    def test_missing_file(self, tmp_path):
        data = _read_toml(tmp_path / "nonexistent.toml")
        assert data == {}

    def test_invalid_toml(self, tmp_path):
        f = tmp_path / "bad.toml"
        f.write_text("this is not [valid toml")
        data = _read_toml(f)
        assert data == {}


class TestLoadConfig:
    def test_global_config(self, tmp_path, monkeypatch):
        config_dir = tmp_path / ".config" / "supervis"
        config_dir.mkdir(parents=True)
        (config_dir / "config.toml").write_text('api_key = "sk-global"\nmodel = "deepseek-v4-pro"\n')

        monkeypatch.setattr("supervis.config._GLOBAL_CONFIG_FILE", config_dir / "config.toml")
        monkeypatch.setattr("supervis.config._OLD_CONFIG_FILE", config_dir / "old_config")
        monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
        monkeypatch.delenv("SUPERVIS_MODEL", raising=False)
        monkeypatch.delenv("SUPERVIS_THINKING", raising=False)

        config = load_config()
        assert config.api_key == "sk-global"
        assert config.model == "deepseek-v4-pro"

    def test_project_overrides_global(self, tmp_path, monkeypatch):
        config_dir = tmp_path / ".config" / "supervis"
        config_dir.mkdir(parents=True)
        (config_dir / "config.toml").write_text('api_key = "sk-global"\nmodel = "deepseek-v4-flash"\n')

        project_dir = tmp_path / "myproject"
        project_dir.mkdir()
        (project_dir / ".supervis").mkdir()
        (project_dir / ".supervis" / "config.toml").write_text('model = "deepseek-v4-pro"\nthinking = false\n')

        monkeypatch.setattr("supervis.config._GLOBAL_CONFIG_FILE", config_dir / "config.toml")
        monkeypatch.setattr("supervis.config._OLD_CONFIG_FILE", config_dir / "old_config")
        monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
        monkeypatch.delenv("SUPERVIS_MODEL", raising=False)
        monkeypatch.delenv("SUPERVIS_THINKING", raising=False)

        config = load_config(str(project_dir))
        assert config.api_key == "sk-global"
        assert config.model == "deepseek-v4-pro"
        assert config.thinking is False

    def test_env_overrides_all(self, tmp_path, monkeypatch):
        config_dir = tmp_path / ".config" / "supervis"
        config_dir.mkdir(parents=True)
        (config_dir / "config.toml").write_text('api_key = "sk-global"\n')

        monkeypatch.setattr("supervis.config._GLOBAL_CONFIG_FILE", config_dir / "config.toml")
        monkeypatch.setattr("supervis.config._OLD_CONFIG_FILE", config_dir / "old_config")
        monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-env")

        config = load_config()
        assert config.api_key == "sk-env"


class TestMigration:
    def test_migrates_old_format(self, tmp_path, monkeypatch):
        config_dir = tmp_path / ".config" / "supervis"
        config_dir.mkdir(parents=True)
        (config_dir / "config").write_text("DEEPSEEK_API_KEY=sk-old\n")

        monkeypatch.setattr("supervis.config._GLOBAL_CONFIG_DIR", config_dir)
        monkeypatch.setattr("supervis.config._GLOBAL_CONFIG_FILE", config_dir / "config.toml")
        monkeypatch.setattr("supervis.config._OLD_CONFIG_FILE", config_dir / "config")
        monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
        monkeypatch.delenv("SUPERVIS_MODEL", raising=False)
        monkeypatch.delenv("SUPERVIS_THINKING", raising=False)

        config = load_config()
        assert config.api_key == "sk-old"
        assert (config_dir / "config.toml").exists()
        assert (config_dir / "config").exists()  # old file not deleted


class TestLegacyMigration:
    def _load_with_global_model(self, model, tmp_path, monkeypatch):
        config_dir = tmp_path / ".config" / "supervis"
        config_dir.mkdir(parents=True)
        (config_dir / "config.toml").write_text(f'api_key = "sk"\nmodel = "{model}"\n')
        monkeypatch.setattr("supervis.config._GLOBAL_CONFIG_FILE", config_dir / "config.toml")
        monkeypatch.setattr("supervis.config._OLD_CONFIG_FILE", config_dir / "old_config")
        for var in ("DEEPSEEK_API_KEY", "SUPERVIS_MODEL", "SUPERVIS_THINKING", "SUPERVIS_AUTO_ESCALATE"):
            monkeypatch.delenv(var, raising=False)
        return load_config()

    def test_deepseek_chat_remaps_to_flash(self, tmp_path, monkeypatch):
        config = self._load_with_global_model("deepseek-chat", tmp_path, monkeypatch)
        assert config.model == "deepseek-flash"
        assert config.thinking is False

    def test_deepseek_reasoner_remaps_to_flash_thinking(self, tmp_path, monkeypatch):
        config = self._load_with_global_model("deepseek-reasoner", tmp_path, monkeypatch)
        assert config.model == "deepseek-flash"
        assert config.thinking is True

    def test_the_superseded_v4_flash_name_moves_to_the_current_one(self, tmp_path, monkeypatch, capsys):
        config = self._load_with_global_model("deepseek-v4-flash", tmp_path, monkeypatch)
        assert config.model == "deepseek-flash"
        assert config.thinking is True, "the thinking setting is the user's and is left alone"
        # A renamed default must not silently collapse the pro tier.
        assert config.pro_model == "deepseek-v4-pro"
        assert "retired" in capsys.readouterr().err

    def test_v4_model_not_remapped(self, tmp_path, monkeypatch):
        config = self._load_with_global_model("deepseek-v4-pro", tmp_path, monkeypatch)
        assert config.model == "deepseek-v4-pro"


class TestLoadProjectInstructions:
    def test_returns_content_when_file_exists(self, tmp_path):
        d = tmp_path / ".supervis"
        d.mkdir()
        (d / "SUPERVIS.md").write_text("Use TypeScript.\n")
        assert load_project_instructions(str(tmp_path)) == "Use TypeScript."

    def test_returns_none_when_no_directory(self, tmp_path):
        assert load_project_instructions(str(tmp_path)) is None

    def test_returns_none_when_file_missing(self, tmp_path):
        (tmp_path / ".supervis").mkdir()
        assert load_project_instructions(str(tmp_path)) is None

    def test_returns_none_when_file_empty(self, tmp_path):
        d = tmp_path / ".supervis"
        d.mkdir()
        (d / "SUPERVIS.md").write_text("")
        assert load_project_instructions(str(tmp_path)) is None

    def test_strips_whitespace(self, tmp_path):
        d = tmp_path / ".supervis"
        d.mkdir()
        (d / "SUPERVIS.md").write_text("  hello  \n\n")
        assert load_project_instructions(str(tmp_path)) == "hello"

    def test_falls_back_to_agents_md(self, tmp_path):
        """A project that already wrote its conventions down for other agents is not asked to repeat them."""
        (tmp_path / "AGENTS.md").write_text("Run `make test` before finishing.\n")
        assert load_project_instructions(str(tmp_path)) == "Run `make test` before finishing."

    def test_supervis_md_wins_over_agents_md(self, tmp_path):
        (tmp_path / "AGENTS.md").write_text("generic")
        (tmp_path / ".supervis").mkdir()
        (tmp_path / ".supervis" / "SUPERVIS.md").write_text("specific")
        assert load_project_instructions(str(tmp_path)) == "specific"

    def test_an_empty_supervis_md_falls_through(self, tmp_path):
        (tmp_path / "AGENTS.md").write_text("generic")
        (tmp_path / ".supervis").mkdir()
        (tmp_path / ".supervis" / "SUPERVIS.md").write_text("  \n")
        assert load_project_instructions(str(tmp_path)) == "generic"

    def test_a_very_long_file_is_capped(self, tmp_path):
        """The guide rides along on every request; an accidental megabyte would be paid for each turn."""
        (tmp_path / "AGENTS.md").write_text("x" * 100_000)
        text = load_project_instructions(str(tmp_path))
        assert len(text) < 25_000
        assert "the rest was left out" in text


class TestWorkerAndVerifySettings:
    def test_worker_section(self):
        c = Config()
        _apply_toml(c, {"worker": {"model": "opus", "effort": "high", "report": False, "permission_mode": "plan"}})
        assert c.worker_model == "opus"
        assert c.worker_effort == "high"
        assert c.worker_report is False
        assert c.permission_mode == "plan"

    def test_verify_takes_a_list_or_a_single_command(self):
        c = Config()
        _apply_toml(c, {"verify": ["ruff check .", " pytest -q ", ""]})
        assert c.verify == ["ruff check .", "pytest -q"]

        _apply_toml(c, {"verify": "make test"})
        assert c.verify == ["make test"]

    def test_top_level_settings(self):
        c = Config()
        _apply_toml(
            c,
            {
                "permission_mode": "acceptEdits",
                "persist": False,
                "audit": False,
                "reasoning_effort": "low",
                "compact_tokens": 50_000,
                "verify_timeout": 120,
                "claude_idle_timeout": 300,
            },
        )
        assert c.permission_mode == "acceptEdits"
        assert c.persist is False
        assert c.audit is False
        assert c.reasoning_effort == "low"
        assert c.compact_tokens == 50_000
        assert c.verify_timeout == 120
        assert c.claude_idle_timeout == 300

    def test_a_bad_value_costs_that_setting_only(self, capsys):
        c = Config()
        _apply_toml(
            c,
            {
                "permission_mode": "yolo",
                "max_turns": "many",
                "thinking": "perhaps",
                "verify": 42,
                "worker": {"effort": "ludicrous"},
                "shell_timeout": 30,
            },
        )
        assert c.permission_mode == "auto"
        assert c.max_turns == 50
        assert c.thinking is True
        assert c.verify == []
        assert c.worker_effort == ""
        assert c.shell_timeout == 30, "the settings that were fine still apply"
        err = capsys.readouterr().err
        for key in ("permission_mode", "max_turns", "thinking", "verify", "worker.effort"):
            assert f"ignoring {key}" in err, key

    def test_a_non_table_worker_section_is_ignored(self):
        c = Config()
        _apply_toml(c, {"worker": "opus"})
        assert c.worker_model == ""


class TestEnvSettings:
    def test_run_settings_from_the_environment(self, monkeypatch):
        c = Config()
        monkeypatch.setenv("SUPERVIS_PERMISSION_MODE", "acceptEdits")
        monkeypatch.setenv("SUPERVIS_WORKER_MODEL", "sonnet")
        monkeypatch.setenv("SUPERVIS_WORKER_EFFORT", "low")
        monkeypatch.setenv("SUPERVIS_MAX_COST", "1.5")
        monkeypatch.setenv("SUPERVIS_MAX_TURNS", "12")
        monkeypatch.setenv("SUPERVIS_AUTO_ESCALATE", "off")
        _apply_env(c)

        assert c.permission_mode == "acceptEdits"
        assert c.worker_model == "sonnet"
        assert c.worker_effort == "low"
        assert c.max_cost == 1.5
        assert c.max_turns == 12
        assert c.auto_escalate is False

    def test_the_update_check_can_be_switched_off_either_way(self, monkeypatch):
        c = Config()
        assert c.update_check is True
        _apply_toml(c, {"update_check": False})
        assert c.update_check is False

        c = Config()
        monkeypatch.setenv("SUPERVIS_UPDATE_CHECK", "0")
        _apply_env(c)
        assert c.update_check is False

    def test_verify_is_one_command_per_line(self, monkeypatch):
        c = Config(verify=["from the file"])
        monkeypatch.setenv("SUPERVIS_VERIFY", "ruff check .\n\n  pytest -q  \n")
        _apply_env(c)
        assert c.verify == ["ruff check .", "pytest -q"]

    def test_a_bad_environment_value_is_reported_and_skipped(self, monkeypatch, capsys):
        c = Config()
        monkeypatch.setenv("SUPERVIS_MAX_TURNS", "lots")
        monkeypatch.setenv("SUPERVIS_PERMISSION_MODE", "yolo")
        _apply_env(c)

        assert c.max_turns == 50
        assert c.permission_mode == "auto"
        err = capsys.readouterr().err
        assert "ignoring SUPERVIS_MAX_TURNS" in err
        assert "ignoring SUPERVIS_PERMISSION_MODE" in err
