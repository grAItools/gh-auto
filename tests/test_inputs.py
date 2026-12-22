"""Tests for action inputs, loops, sessions and effective tool levels."""

from __future__ import annotations

import unittest
from unittest.mock import mock_open, patch

from gh_auto.inputs import (
    effective_tools,
    loop_settings,
    read_inputs,
    session_artifact_name,
    session_cache_prefix,
    session_thread,
    split_model,
)


def inputs(overrides: dict[str, str] | None = None, *, files: bool = True) -> dict[str, object]:
    values = {"model": "a/b", **(overrides or {})}
    env = {f"INPUT_{name.upper()}": value for name, value in values.items()}
    return read_inputs(env, files=files)


class InputsTest(unittest.TestCase):
    def test_validation_and_defaults(self) -> None:
        settings = inputs()
        self.assertEqual(settings["harness"], "opencode")
        self.assertEqual(settings["trigger_phrases"], ["@harness"])
        self.assertEqual(settings["tools"], "auto")
        self.assertEqual(settings["allow_domains"], [])
        self.assertEqual(settings["max_steps"], 200)
        self.assertEqual(settings["timeout_minutes"], 30)
        self.assertEqual(settings["session"], "auto")
        self.assertEqual(settings["session_store"], "artifact")
        self.assertEqual(settings["ask_mode"], "auto")
        self.assertEqual(settings["max_iterations"], 0)
        self.assertEqual(settings["working_directory"], ".")
        self.assertTrue(settings["annotations"])
        self.assertFalse(settings["open_pr"])
        self.assertEqual(effective_tools("auto", "tag"), "edit")
        self.assertEqual(effective_tools("auto", "automation"), "read-only")
        self.assertEqual(effective_tools("full", "tag"), "full")
        with self.assertRaisesRegex(ValueError, "harness must be one of"):
            inputs({"harness": "nope"})
        with self.assertRaisesRegex(ValueError, "positive"):
            inputs({"max_steps": "-1"})
        self.assertEqual(split_model("openrouter/qwen/qwen3"), {"provider": "openrouter", "id": "qwen/qwen3"})
        self.assertEqual(split_model("bare"), {"provider": "", "id": "bare"})
        self.assertEqual(split_model(""), {"provider": "", "id": ""})

    def test_only_pi_and_opencode_are_accepted(self) -> None:
        self.assertEqual(inputs({"harness": "pi"})["harness"], "pi")
        self.assertEqual(inputs({"harness": "opencode"})["harness"], "opencode")
        for harness in ("codex", "openclaw"):
            with self.subTest(harness=harness), self.assertRaisesRegex(
                ValueError, f'Input harness must be one of pi, opencode; got "{harness}"'
            ):
                inputs({"harness": harness})

    def test_model_must_have_a_provider_and_an_id(self) -> None:
        self.assertEqual(inputs({"model": "unknown/a/model"})["model"], "unknown/a/model")
        for model in ("bare", "/model", "provider/"):
            with self.subTest(model=model), self.assertRaisesRegex(ValueError, "provider/model"):
                inputs({"model": model})
        with self.assertRaisesRegex(ValueError, "Input required and not supplied: model"):
            read_inputs({})

    def test_extra_models_are_of_the_provider_of_model(self) -> None:
        self.assertEqual(inputs({})["extra_models"], [])
        self.assertEqual(inputs({"model": "cscs/big", "extra_models": "small, cscs/other\ncscs/org/name\nbig\ncscs/big\nsmall"})["extra_models"],
                         ["cscs/small", "cscs/other", "cscs/org/name"])
        for entry in ("openai/gpt-5", "cscsx/m", "/m", "cscs/"):
            with self.subTest(entry=entry), self.assertRaisesRegex(ValueError, r'extra_models: .* is not a model of the provider "cscs"'):
                inputs({"model": "cscs/big", "extra_models": entry})

    def test_dropped_inputs_are_neither_read_nor_returned(self) -> None:
        dropped = {
            "harness_version": "not-a-version",
            "base_url": "https://untrusted.invalid",
            "api_key_env": "SECRET",
            "budget_usd": "-1",
            "sandbox": "not-valid",
            "additional_permissions": "actions: read",
            "setup_node": "not-a-boolean",
        }
        settings = inputs(dropped)
        for name in dropped:
            with self.subTest(name=name):
                self.assertNotIn(name, settings)

    def test_list_inputs_lines_commas_and_escaped_commas(self) -> None:
        self.assertEqual(inputs({"allow_bash": "npm test*\nnpm run lint*"})["allow_bash"], ["npm test*", "npm run lint*"])
        self.assertEqual(inputs({"allow_bash": "npm test*, npm run lint*"})["allow_bash"], ["npm test*", "npm run lint*"])
        self.assertEqual(
            inputs({"allow_bash": r"git log --format=%h\,%s*" + "\nnpm test*"})["allow_bash"],
            ["git log --format=%h,%s*", "npm test*"],
        )

    def test_allow_domains_is_a_list_input(self) -> None:
        self.assertEqual(
            inputs({"allow_domains": "example.com, api.example.org\n*.example.net"})["allow_domains"],
            ["example.com", "api.example.org", "*.example.net"],
        )

    def test_json_inputs_inline_and_from_files(self) -> None:
        settings = inputs({
            "harness_config": '{"permission":{"edit":"deny"}}',
            "json_schema": '{"type":"object"}',
            "mcp_config": '{"local":{"command":"server","args":["--safe"],"env":{"A":"1"}}}',
        })
        self.assertEqual(settings["harness_config"], {"permission": {"edit": "deny"}})
        self.assertEqual(settings["json_schema"], {"type": "object"})
        self.assertEqual(
            settings["mcp_config"], {"local": {"command": "server", "args": ["--safe"], "env": {"A": "1"}}}
        )
        with patch("builtins.open", mock_open(read_data='{"from":"file"}')) as opened:
            self.assertEqual(inputs({"harness_config": "config.json"})["harness_config"], {"from": "file"})
            opened.assert_called_once_with("config.json", encoding="utf-8")

    def test_json_files_are_not_read_when_disabled(self) -> None:
        with patch("builtins.open", mock_open(read_data="{}")) as opened:
            settings = inputs({
                "harness_config": "config.json",
                "mcp_config": "mcp.json",
                "json_schema": "schema.json",
            }, files=False)
            opened.assert_not_called()
        self.assertIsNone(settings["harness_config"])
        self.assertIsNone(settings["mcp_config"])
        self.assertIsNone(settings["json_schema"])

    def test_invalid_json_is_rejected(self) -> None:
        for name in ("harness_config", "mcp_config", "json_schema"):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, f"Input {name} is not valid JSON"):
                inputs({name: "{broken"})

    def test_harness_config_is_json_only_even_at_a_toml_path(self) -> None:
        with patch("builtins.open", mock_open(read_data="answer = 42")):
            with self.assertRaisesRegex(ValueError, "Input harness_config is not valid JSON"):
                inputs({"harness_config": "config.toml"})
        with patch("builtins.open", mock_open(read_data='{"answer":42}')):
            self.assertEqual(inputs({"harness_config": "config.toml"})["harness_config"], {"answer": 42})

    def test_mcp_rejects_url_servers_because_the_sandbox_has_no_network(self) -> None:
        with self.assertRaisesRegex(ValueError, 'entry "docs".*sandbox has no network'):
            inputs({"mcp_config": '{"docs":{"url":"https://docs.invalid","headers":{"A":"x"}}}'})

    def test_mcp_rejects_non_local_fields(self) -> None:
        with self.assertRaisesRegex(ValueError, "only command, args, env.*headers"):
            inputs({"mcp_config": '{"local":{"command":"server","headers":{"A":"x"}}}'})
        with self.assertRaisesRegex(ValueError, 'entry "local" must be an object'):
            inputs({"mcp_config": '{"local":"server"}'})

    def test_mcp_rejects_an_entry_without_a_command(self) -> None:
        for entry in ("{}", '{"args":["x"]}', '{"command":""}', '{"command":["npx"]}'):
            with self.subTest(entry=entry), self.assertRaisesRegex(ValueError, 'mcp_config entry "local" needs a command'):
                inputs({"mcp_config": f'{{"local":{entry}}}'})

    def test_other_validation_messages(self) -> None:
        with self.assertRaisesRegex(ValueError, 'Input open_pr must be a boolean, got "perhaps"'):
            inputs({"open_pr": "perhaps"})
        with self.assertRaisesRegex(ValueError, "Input commit_mode must be one of"):
            inputs({"commit_mode": "sometimes"})
        with self.assertRaisesRegex(ValueError, "Input timeout_minutes must be a positive number"):
            inputs({"timeout_minutes": "NaN"})
        self.assertEqual(inputs({"max_iterations": "2.9"})["max_iterations"], 2)


class LoopAndSessionTest(unittest.TestCase):
    def test_loop_settings(self) -> None:
        self.assertEqual(loop_settings(inputs()), {"max_iterations": 1, "until": ""})
        self.assertEqual(loop_settings(inputs({"loop_until": "npm test"})), {"max_iterations": 5, "until": "npm test"})
        self.assertEqual(loop_settings(inputs({"max_iterations": "3"})), {"max_iterations": 3, "until": ""})

    def test_conversation_key(self) -> None:
        issue = {"number": 7, "is_pr": False}
        self.assertEqual(session_thread(inputs(), issue, "tag"), "issue-7")
        self.assertEqual(session_thread(inputs(), {"number": 9, "is_pr": True}, "tag"), "pr-9")
        self.assertIsNone(session_thread(inputs(), issue, "automation"))
        self.assertEqual(session_thread(inputs({"session": "on"}), issue, "automation"), "issue-7")
        self.assertIsNone(session_thread(inputs({"session": "off"}), issue, "tag"))
        self.assertEqual(session_thread(inputs({"session_key": "my chat/1"}), {}, "automation"), "my-chat-1")
        self.assertEqual(session_cache_prefix("pi", "pr-9"), "harness-session-v1-pi-pr-9-")
        self.assertEqual(session_artifact_name("pi", "pr-9"), "harness-session-v1-pi-pr-9")
        self.assertEqual(session_thread(inputs({"open_pr": "true"}), {"run_id": "55"}, "automation"), "run-55")
        self.assertIsNone(session_thread(inputs(), {"run_id": "55"}, "automation"))
        self.assertIsNone(session_thread(inputs({"session_key": "x"}), issue, "skip"))


if __name__ == "__main__":
    unittest.main()
