import unittest

import support  # noqa: F401  (sys.path)
from claude_team import envguard


class ClaudeEnv(unittest.TestCase):
    BASE = {"HOME": "/h", "PATH": "/bin", "LANG": "en_US.UTF-8", "LC_CTYPE": "UTF-8", "TMPDIR": "/t",
            "GH_TOKEN": "x", "DEEPSEEK_API_KEY": "x", "COPILOT_TRAMPOLINE_TOKEN": "x", "GIT_CONFIG_COUNT": "3",
            "CMUX_SOCKET_CAPABILITY": "x", "CMUX_NEW_THING": "x", "ITERM2_COOKIE": "x", "CLAUDE_TEAM_HOME": "/r",
            "TEAM_PY_REEXEC": "1", "CLAUDE_CODE_USE_BEDROCK": "1", "AWS_PROFILE": "p", "SSH_AUTH_SOCK": "/s"}

    def test_starts_from_the_allow_list(self):
        env = envguard.claude_env(self.BASE)
        self.assertEqual(set(env), {"HOME", "PATH", "LANG", "LC_CTYPE", "TMPDIR", "CLAUDE_CODE_USE_BEDROCK",
                                    "AWS_PROFILE"})

    def test_env_pass_adds_names_but_never_terminal_control_or_team_state(self):
        env = envguard.claude_env(self.BASE, env_pass=("SSH_AUTH_SOCK", "CMUX_SOCKET_CAPABILITY", "CLAUDE_TEAM_HOME"))
        self.assertIn("SSH_AUTH_SOCK", env)
        self.assertNotIn("CMUX_SOCKET_CAPABILITY", env)
        self.assertNotIn("CLAUDE_TEAM_HOME", env)

    def test_extra_is_added_but_cannot_carry_never_passed_names(self):
        env = envguard.claude_env({}, extra={"CLAUDE_CONFIG_DIR": "/c"})
        self.assertEqual(env, {"CLAUDE_CONFIG_DIR": "/c"})
        with self.assertRaises(ValueError):
            envguard.claude_env({}, extra={"CMUX_SOCKET": "x"})

    def test_claude_config_dir_is_passed(self):
        # Another config dir is another daemon and roster: plugin calls must follow it.
        self.assertEqual(envguard.claude_env({"CLAUDE_CONFIG_DIR": "/c"}), {"CLAUDE_CONFIG_DIR": "/c"})

    def test_nvim_and_zellij_prefixes_are_never_passed(self):
        env = envguard.claude_env({"NVIM_APPNAME": "x", "ZELLIJ_NEW": "x"}, env_pass=("NVIM_APPNAME", "ZELLIJ_NEW"))
        self.assertEqual(env, {})

    def test_settings_env_takes_only_non_secret_provider_selectors(self):
        self.assertEqual(envguard.settings_env_problems({"ANTHROPIC_BASE_URL": "u", "AWS_PROFILE": "p"}), [])
        self.assertEqual(len(envguard.settings_env_problems({"ANTHROPIC_AUTH_TOKEN": "x", "FOO": "1"})), 2)

    def test_env_pass_problems(self):
        self.assertEqual(envguard.env_pass_problems(["SSH_AUTH_SOCK"]), [])
        problems = envguard.env_pass_problems(["bad name", "CMUX_X", "TEAM_PY_REEXEC", 3])
        self.assertEqual(len(problems), 4)

    def test_daemon_findings(self):
        names = ["HOME", "PATH", "AI_AGENT", "INVOCATION_ID", "CMUX_SOCKET_CAPABILITY", "GH_TOKEN", "AWS_SECRET_ACCESS_KEY",
                 "GIT_ASKPASS", "SSH_AUTH_SOCK"]
        f = envguard.daemon_env_findings(names, env_pass=("SSH_AUTH_SOCK",))
        self.assertEqual(f["refuse"], ["CMUX_SOCKET_CAPABILITY"])
        self.assertEqual(f["secret_shaped"], ["AWS_SECRET_ACCESS_KEY", "GH_TOKEN"])
        self.assertEqual(f["unexpected"], ["GIT_ASKPASS"])


if __name__ == "__main__":
    unittest.main()
