import unittest

from support import TempDir, make_team_root
from claude_team import config
from claude_team.errors import EnvironmentProblem
from claude_team.root import find_root


class FindRoot(unittest.TestCase):
    def test_walks_up_to_a_live_home(self):
        with TempDir() as d:
            root = make_team_root(d / "ctx")
            (root / "a" / "b").mkdir(parents=True)
            self.assertEqual(find_root(cwd=root / "a" / "b"), root)

    def test_skips_a_tracked_copy_without_team_local_json(self):
        with TempDir() as d:
            root = make_team_root(d / "ctx")
            copy = make_team_root(root / "worktree", live=False)
            self.assertEqual(find_root(cwd=copy), root)

    def test_project_dir_wins_over_cwd(self):
        # A seat working in a task worktree outside the root (R1).
        with TempDir() as d:
            root = make_team_root(d / "ctx")
            other = make_team_root(d / "other")
            outside = d / "worktrees" / "x"
            outside.mkdir(parents=True)
            self.assertEqual(find_root(cwd=outside, project_dir=root), root)
            self.assertEqual(find_root(cwd=other, project_dir=root), root)

    def test_explicit_root_is_checked(self):
        with TempDir() as d:
            root = make_team_root(d / "ctx")
            self.assertEqual(find_root(root / ".team"), root)
            with self.assertRaises(EnvironmentProblem):
                find_root(make_team_root(d / "dead", live=False))

    def test_nothing_qualifies(self):
        with TempDir() as d:
            with self.assertRaises(EnvironmentProblem) as cm:
                find_root(cwd=d)
            self.assertEqual(cm.exception.code, 4)


class LoadTeam(unittest.TestCase):
    def test_reads_seats_and_claude_table(self):
        with TempDir() as d:
            root = make_team_root(d, name="t", seats=(("core", "repo", "active"), ("cmux", "repo", "lazy")),
                                  claude={"env_pass": ["SSH_AUTH_SOCK"], "provider_check": "bedrock"})
            team = config.load_team(root)
            self.assertEqual(team.members(), ["supervisor", "core", "cmux"])
            self.assertEqual(team.seat("cmux").staffing, "lazy")
            self.assertEqual(team.env_pass, ("SSH_AUTH_SOCK",))
            self.assertEqual(team.provider_check, "bedrock")

    def test_autocompact_is_auto_or_at_least_100k(self):
        with TempDir() as d:
            for value, want in ((None, None), ("auto", "auto"), (100000, "100000")):
                root = make_team_root(d / str(value), claude={"autocompact": value} if value else None)
                self.assertEqual(config.load_team(root).autocompact, want)
            for bad in (99999, "200k", True):
                root = make_team_root(d / f"bad-{bad}", claude={"autocompact": bad})
                with self.assertRaises(EnvironmentProblem):
                    config.load_team(root)

    def test_a_team_on_another_host_is_refused(self):
        with TempDir() as d:
            root = make_team_root(d)
            toml = root / ".team" / "team.toml"
            toml.write_text(toml.read_text().replace('host = "claude"', 'host = "copilot"'))
            with self.assertRaises(EnvironmentProblem):
                config.load_team(root)

    def test_bad_env_pass_is_an_environment_error(self):
        with TempDir() as d:
            root = make_team_root(d, claude={"env_pass": ["CMUX_SOCKET_CAPABILITY"]})
            with self.assertRaises(EnvironmentProblem):
                config.load_team(root)

    def test_plugin_name_comes_from_the_manifest(self):
        with TempDir() as d:
            (d / ".claude-plugin").mkdir()
            (d / ".claude-plugin" / "plugin.json").write_text('{"name": "renamed", "version": "9.9.9"}')
            self.assertEqual(config.plugin_name(d), "renamed")
            self.assertEqual(config.plugin_version(d), "9.9.9")


if __name__ == "__main__":
    unittest.main()
