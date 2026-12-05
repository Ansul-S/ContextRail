import io
import json
import os
import re
import shlex
import subprocess
import sys
import time
import unittest
from unittest import mock

from contextrail import doctor, handlers, status, statusline, store, usage
from tests.helpers import CR, ROOT, TempHome, assistant, user, write_transcript

SESSION = "ba911651-67f8-4392-8840-ee7852f17155"
POSIX_SHELL = "wrapping a status line runs it through a POSIX shell, so it works on macOS and Linux only"
INNER = "import json, sys; print(json.load(sys.stdin)['model']['display_name']); sys.exit(len(sys.argv) - 1)"


def sample(cwd, session_id=SESSION, window=1_000_000, used=5):
    """A status-line payload as Claude Code 2.1.308 sends it, trimmed."""
    return {
        "session_id": session_id,
        "transcript_path": f"/x/{session_id}.jsonl",
        "cwd": cwd,
        "model": {"id": "claude-haiku-5-5", "display_name": "Haiku 5.5"},
        "workspace": {"current_dir": cwd},
        "context_window": {
            "total_input_tokens": 50_591,
            "total_output_tokens": 4,
            "context_window_size": window,
            "current_usage": {
                "input_tokens": 2, "output_tokens": 4,
                "cache_creation_input_tokens": 24_901, "cache_read_input_tokens": 25_688,
            },
            "used_percentage": used,
            "remaining_percentage": 100 - used,
        },
        "exceeds_200k_tokens": False,
    }


class StatusLineTest(TempHome):
    def setUp(self):
        super().setUp()
        self.inner = self.tmp / "inner.py"
        self.inner.write_text(INNER, encoding="utf-8")
        os.environ.update(NO_COLOR="1", COLUMNS="120")  # TempHome restores the environment

    def status_input(self, **extra):
        return json.dumps(sample(str(self.repo), **extra)).encode()

    def run_cr(self, *args, stdin=b""):
        return subprocess.run(
            [sys.executable, str(CR), "statusline", *args], input=stdin, capture_output=True,
            env=dict(os.environ), timeout=30,
        )

    def report(self, session_id=SESSION):
        return store.read_json(self.home / "sessions" / f"{session_id}.json")

    def test_records_the_window_and_prints_its_own_line(self):
        result = self.run_cr(stdin=self.status_input())
        self.assertEqual((result.returncode, result.stderr), (0, b""))
        self.assertEqual(
            result.stdout.decode(),
            "━━━━━━━━━●┄┄┄┄┄┄┄┄◆┄┄┄┄┄  51k · handoff at 100k · 49k to go · 5% of 1M window · Haiku 5.5 · repo\n",
        )
        report = self.report()
        self.assertEqual((report["window"], report["used_pct"]), (1_000_000, 5))
        self.assertLess(abs(time.time() - report["ts"]), 30)

    @unittest.skipIf(os.name == "nt", POSIX_SHELL)
    def test_passes_the_wrapped_status_line_through(self):
        line = f"{shlex.quote(sys.executable)} {shlex.quote(str(self.inner))} | tr a-z A-Z"
        result = self.run_cr("--", line, stdin=self.status_input())
        self.assertEqual((result.returncode, result.stdout), (0, b"HAIKU 5.5\n"))
        self.assertEqual(self.report()["window"], 1_000_000)
        # As separate arguments it runs without a shell; a failing command keeps its output and exit code.
        result = self.run_cr("--", sys.executable, str(self.inner), "x", "y", stdin=self.status_input())
        self.assertEqual((result.returncode, result.stdout), (2, b"Haiku 5.5\n"))

    @unittest.skipIf(os.name == "nt", POSIX_SHELL)
    def test_a_slow_wrapped_command_is_cut_off(self):
        with mock.patch.object(statusline, "INNER_TIMEOUT", 0.3):
            start = time.time()
            self.assertEqual(statusline.show(["--", "sleep 5"], b"{}"), 0)
        self.assertLess(time.time() - start, 3)

    def test_malformed_input_never_breaks_it(self):
        for stdin in (b"", b"not json", b"[1, 2]", b'{"context_window": "x", "session_id": 7}', b"\xff\xfe{"):
            result = self.run_cr(stdin=stdin)
            self.assertEqual((result.returncode, result.stdout, result.stderr), (0, b"", b""), stdin)
        self.assertEqual(self.run_cr("--", "cat", stdin=b"not json").stdout, b"not json")
        self.assertFalse((self.home / "sessions").exists())
        self.assertFalse((self.home / "error.log").exists())

    def test_unsafe_session_ids_are_not_used_as_file_names(self):
        for bad in ("../../evil", ".hidden", "a/b", ""):
            statusline.record(sample(str(self.repo), session_id=bad))
            self.assertIsNone(usage.session_report(bad))
        self.assertFalse((self.home / "sessions").exists())

    def test_writes_at_most_every_few_seconds_and_prunes_old_reports(self):
        sessions = self.home / "sessions"
        sessions.mkdir(parents=True)
        old, recent = sessions / "old.json", sessions / "recent.json"
        for path, days in ((old, 8), (recent, 1)):
            path.write_text('{"window": 200000, "ts": 1}', encoding="utf-8")
            stamp = time.time() - days * 86_400
            os.utime(path, (stamp, stamp))
        statusline.record(sample(str(self.repo)))
        self.assertFalse(old.exists())
        self.assertTrue(recent.exists())
        first = self.report()["ts"]
        statusline.record(sample(str(self.repo)))
        self.assertEqual(self.report()["ts"], first)
        statusline.record(sample(str(self.repo), window=200_000))
        self.assertEqual(self.report()["window"], 200_000)

    def set_session(self, **fields):
        project = store.Project(self.repo)
        state = store.load_state(project)
        store.session(state, SESSION).update(fields)
        store.save_state(project, state)
        return project

    def line_at(self, tokens, **extra):
        payload = sample(str(self.repo), **extra)
        payload["context_window"].update(current_usage={"input_tokens": tokens}, used_percentage=None)
        return statusline.line(payload)

    def test_own_line_follows_the_session_state(self):
        self.assertEqual(self.line_at(52_000), statusline.EXAMPLE + " · Haiku 5.5 · repo")
        self.set_session(attempts=1)
        self.assertIn("  101k · ◆ handoff requested · 10% of 1M window", self.line_at(101_000))
        self.set_session(attempts=0, deferred_notice=True)
        self.assertIn("  103k · ◷ waiting for background tasks ·", self.line_at(103_000))
        self.assertIn("  90k · handoff at 100k · 10k to go ·", self.line_at(90_000))
        self.set_session(deferred_notice=False)
        self.assertIn("  104k · ◆ handoff due ·", self.line_at(104_000))
        project = self.set_session(saved_tokens=102_000)
        self.assertIn("  112k · ✓ saved · next at 142k ·", self.line_at(112_000))
        project.handoff.parent.mkdir(parents=True, exist_ok=True)
        project.handoff.write_text("# Handoff\n", encoding="utf-8")
        stamp = time.time() - 190
        os.utime(project.handoff, (stamp, stamp))
        self.assertEqual(
            self.line_at(112_000),
            "━━━━━━━━━━━━━━◇●┄┄┄◆┄┄┄┄  112k · ✓ saved 3m ago · next at 142k · 11% of 1M window · Haiku 5.5 · repo",
        )
        self.set_session(attempts=3, gave_up=True)
        self.assertIn("  150k · ✗ no handoff written · /contextrail:handoff ·", self.line_at(150_000))
        with mock.patch.dict(os.environ, {"CONTEXTRAIL_DISABLE": "1"}):
            self.assertIn("  52k · ContextRail off ·", self.line_at(52_000))
        fresh = sample(str(self.repo), session_id="new")
        fresh["context_window"].update(current_usage=None, used_percentage=None)
        self.assertTrue(statusline.line(fresh).startswith("●┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄◆┄┄┄┄┄  0k · handoff at 100k · 100k to go"))
        homeless = sample("")
        del homeless["workspace"]
        self.assertIn("  51k · handoff at 100k ·", statusline.line(homeless))

    def test_counts_from_the_session_start(self):
        payload = sample(str(self.repo))
        payload["transcript_path"] = str(self.transcript)
        write_transcript(self.transcript, [user(), assistant(50_591)])
        self.assertIn("  51k · handoff at 151k · 100k to go · 5% of 1M window", statusline.line(payload))
        # The start the Stop hook kept wins over the transcript.
        self.set_session(start_tokens=40_000)
        self.assertIn("  51k · handoff at 140k · 89k to go ·", statusline.line(payload))

    def test_rail_ends_at_the_wrap_up_point_or_past_the_next_request(self):
        self.assertTrue(self.line_at(130_000).startswith("━━━━━━━━━━━━━━━━━━◆━━━━●  130k"))
        self.assertTrue(self.line_at(400_000).startswith("━━━━━━━━━━━━━━━━━━◆━━━━●  400k"))
        self.set_session(saved_tokens=140_000)
        self.assertTrue(self.line_at(140_000).startswith("━━━━━━━━━━━━━━━━●┄┄┄◆┄┄┄  140k · ✓ saved · next at 180k"))
        self.assertTrue(self.line_at(160_000).startswith("━━━━━━━━━━━━━━━━◇━●┄◆┄┄┄  160k · ✓ saved · next at 180k"))
        # After a checkpoint, the final handoff is asked for at the wrap-up point, before saved + refresh.
        self.set_session(saved_tokens=110_000, saved_kind="checkpoint")
        self.assertIn("110k · ✓ saved · next at 130k", self.line_at(110_000))

    def test_parts_drop_out_on_narrow_terminals(self):
        expected = {
            "120": "52k · handoff at 100k · 48k to go · 5% of 1M window · Haiku 5.5 · repo",
            "80": "52k · handoff at 100k · 5% of 1M window",
            "60": "52k · handoff at 100k",
        }
        for columns, tail in expected.items():
            with mock.patch.dict(os.environ, {"COLUMNS": columns}):
                self.assertEqual(self.line_at(52_000), statusline.EXAMPLE[:24] + "  " + tail, columns)
        for columns in ("40", "", "wide"):
            with mock.patch.dict(os.environ, {"COLUMNS": columns}):
                text = self.line_at(52_000)
            if columns == "40":
                self.assertEqual(text, "━━━━━━●┄┄┄┄┄◆┄┄┄  52k · handoff at 100k")
            else:
                self.assertTrue(text.endswith("· Haiku 5.5 · repo"), columns)

    def test_colours_follow_the_terminal(self):
        del os.environ["NO_COLOR"]
        plain = re.compile(r"\x1b\[[0-9;]*m")
        with mock.patch.dict(os.environ, {"COLORTERM": "truecolor"}):
            text = self.line_at(52_000)
        self.assertTrue(text.startswith("\x1b[38;2;63;185;128m━━━━━━━━━\x1b[0m\x1b[1;38;2;63;185;128m●\x1b[0m"))
        self.assertEqual(plain.sub("", text), statusline.EXAMPLE + " · Haiku 5.5 · repo")
        with mock.patch.dict(os.environ, {"COLORTERM": ""}):
            text = self.line_at(120_000)
        self.assertNotIn("38;2;", text)
        self.assertIn("\x1b[38;5;", text)
        self.assertTrue(plain.sub("", text).startswith("━━━━━━━━━━━━━━━━━━◆━━━●┄  120k · ◆ handoff due"))
        for env in ({"NO_COLOR": "1"}, {"TERM": "dumb", "COLORTERM": "truecolor"}):
            with mock.patch.dict(os.environ, env):
                self.assertNotIn("\x1b", self.line_at(52_000))

    def test_colour_runs_from_green_to_amber_to_red(self):
        view = statusline._view(sample(str(self.repo)), 1_000_000)
        zone = [statusline._zone(tokens, view) for tokens in (0, 60_000, 80_000, 100_000, 115_000, 130_000, 500_000)]
        self.assertEqual(zone[:2], [statusline.GREEN] * 2)
        self.assertEqual((zone[3], zone[5], zone[6]), (statusline.AMBER, statusline.RED, statusline.RED))
        self.assertTrue(statusline.GREEN[0] < zone[2][0] < statusline.AMBER[0])
        self.assertTrue(statusline.AMBER[1] > zone[4][1] > statusline.RED[1])


    def test_lightning_draws_the_bolt_rail(self):
        os.environ["CONTEXTRAIL_LIGHTNING_TOKENS"] = "200000"
        self.assertEqual(
            self.line_at(152_000),
            "⚡━━━━━━━━━━━━━━━━━━●┄┄┄┄┄⚡  152k · new session at 200k · 48k to go · 15% of 1M window · Haiku 5.5 · repo",
        )
        self.assertTrue(self.line_at(205_000).startswith("⚡━━━━━━━━━━━━━━━━━━━━━━━●⚡  205k · ◆ handoff due ·"))
        for columns in ("120", "100", "80", "60"):
            with mock.patch.dict(os.environ, {"COLUMNS": columns}):
                text = self.line_at(152_000)
            # Each bolt takes two cells.
            self.assertLessEqual(len(text) + text.count("⚡"), max(int(columns) - 4, 50), columns)
            self.assertIn("new session at 200k", text)
        del os.environ["NO_COLOR"]
        with mock.patch.dict(os.environ, {"COLORTERM": "truecolor"}):
            text = self.line_at(152_000)
        self.assertIn("\x1b[38;2;59;158;255m━", text)
        self.assertIn("\x1b[38;2;66;90;122m┄", text)
        self.assertNotIn("230;167;46", text)  # no amber in Lightning Mode

class WindowSourceTest(TempHome):
    def test_hooks_use_the_reported_window(self):
        statusline.record(sample(str(self.repo), session_id=self.transcript.stem))
        self.at_tokens(102_000, model="claude-haiku-5-5")
        found = usage.last_usage(str(self.transcript))
        self.assertEqual((found.window, found.window_source), (1_000_000, "statusline"))
        out = handlers.on_stop(self.payload("Stop", last_assistant_message="ok"))
        self.assertIn("102,000 tokens of context (10% of a 1M window)", out["reason"])

    def test_precedence_and_freshness(self):
        statusline.record(sample(str(self.repo), session_id=self.transcript.stem, window=200_000))
        self.at_tokens(50_000, model="claude-opus-5-5[1m]")
        self.assertEqual(usage.last_usage(str(self.transcript)).window_source, "statusline")
        self.assertEqual(usage.last_usage(str(self.transcript), 500_000).window_source, "config")
        report = self.home / "sessions" / f"{self.transcript.stem}.json"
        report.write_text(json.dumps({"window": 200_000, "ts": time.time() - 25 * 3600}), encoding="utf-8")
        self.assertEqual(usage.last_usage(str(self.transcript)).window_source, "estimated")

    def test_status_and_doctor_name_the_source(self):
        folder = self.claude / "projects" / store.claude_slug(self.repo)
        folder.mkdir(parents=True)
        write_transcript(folder / f"{SESSION}.jsonl", [user(), assistant(50_000, model="claude-haiku-5-5")])
        statusline.record(sample(str(self.repo)))
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            status.main([str(self.repo)])
        self.assertIn("Window:    1,000,000 tokens, from the status line\n", out.getvalue())
        transcript = doctor.check_transcript(self.repo, {"window_tokens": None})
        self.assertIn("Window size from the status line", transcript.detail)
        self.assertIn("last reported a 1,000,000-token window just now", doctor.check_statusline().detail)


class CompactWindowTest(TempHome):
    """Since 2.1.336 Claude Code's used_percentage is a share of its auto-compact window, as /context shows it."""

    def payload(self, tokens, used, window=1_000_000, model="claude-opus-5-5", session_id=SESSION):
        data = sample(str(self.repo), session_id=session_id, window=window, used=used)
        data["model"] = {"id": model, "display_name": "Opus 5.5"}
        data["context_window"]["current_usage"] = {"input_tokens": 2, "cache_read_input_tokens": tokens - 2}
        return data

    def report(self):
        return store.read_json(self.home / "sessions" / f"{SESSION}.json")

    def test_works_out_the_window_from_the_share(self):
        # /context in a Claude Code 2.1.337 session: "244.6k / 400k (61%)".
        statusline.record(self.payload(244_600, 61))
        self.assertEqual((self.report()["window"], self.report()["compact_window"]), (1_000_000, 400_000))
        self.assertEqual(usage.reported_window(SESSION), (400_000, 1_000_000))
        # Early in a session the share says little, and the size most likely set is chosen.
        self.assertEqual(statusline.measure(self.payload(20_000, 5), {})["compact_window"], 400_000)
        self.assertEqual(statusline.measure(self.payload(17_000, 2), {})["compact_window"], 1_000_000)
        self.assertEqual(statusline.measure(self.payload(50_591, 25, window=200_000), {})["compact_window"], 200_000)
        # Before Claude Code 2.1.336 the share was of the whole window, and so is the window found.
        self.assertEqual(statusline.measure(self.payload(50_591, 5), {})["compact_window"], 1_000_000)

    def test_later_payloads_narrow_it_down_and_a_change_starts_again(self):
        statusline.record(self.payload(50_000, 13))  # 370k to 400k: 400k is the likeliest
        self.assertEqual(self.report()["compact_window"], 400_000)
        statusline.record(self.payload(100_000, 26))  # 377k to 392k, so not 400k: 380k
        self.assertEqual(self.report()["compact_window"], 380_000)
        statusline.record(self.payload(110_000, 18))  # /autocompact 600k in the session
        self.assertEqual(self.report()["compact_window"], 600_000)
        # Another model in the session, or a payload with nothing to go on.
        statusline.record(self.payload(110_000, 11, model="claude-sonnet-5-5"))
        self.assertEqual(self.report()["compact_window"], 1_000_000)
        self.assertEqual(statusline.compact_range(0, 5, 1_000_000), None)
        self.assertEqual(statusline.compact_range(50_000, None, 1_000_000), None)
        self.assertEqual(statusline.compact_range(50_000, 5, 200_000), None)  # numbers that don't fit together

    def test_the_rail_shows_claude_codes_share_of_its_window(self):
        os.environ.update(NO_COLOR="1", COLUMNS="120")
        payload = self.payload(307_561, 77)
        statusline.record(payload)
        text = statusline.line(payload)
        self.assertIn("  308k · ◆ handoff due · 77% of 400k window · Opus 5.5 · repo", text)
        # The hooks measure against the same window, so the request says what Claude Code shows.
        write_transcript(self.transcript.parent / f"{SESSION}.jsonl", [user(), assistant(2_000), assistant(307_561, model="claude-opus-5-5")])
        found = usage.last_usage(str(self.transcript.parent / f"{SESSION}.jsonl"))
        self.assertEqual(found.describe(), "307,561 tokens of context (77% of the 400k auto-compact window)")

    def test_a_report_from_an_earlier_version_still_counts(self):
        path = self.home / "sessions" / f"{SESSION}.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"window": 1_000_000, "used_pct": 5, "ts": time.time()}), encoding="utf-8")
        self.assertEqual(usage.reported_window(SESSION), (1_000_000, 1_000_000))


class ClaudeSettingTest(TempHome):
    def settings(self, folder, data):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "settings.json").write_text(json.dumps(data), encoding="utf-8")

    def window(self, model="claude-opus-5-5", tokens=50_000):
        write_transcript(self.transcript, [user(), assistant(tokens, model=model)])
        found = usage.last_usage(str(self.transcript), None, self.repo)
        return found.window, found.window_source

    def test_reads_the_size_claude_code_uses(self):
        self.assertEqual(self.window(), (400_000, "estimated"))
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "250k"}):
            self.assertEqual(self.window(), (250_000, "claude"))
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "50000"}):
            self.assertEqual(self.window(), (100_000, "claude"))  # Claude Code's minimum
        with mock.patch.dict(os.environ, {"DISABLE_AUTO_COMPACT": "1"}):
            self.assertEqual(self.window(), (1_000_000, "claude"))
        self.settings(self.claude, {"autoCompactWindow": 600_000})
        self.assertEqual(self.window(), (600_000, "claude"))
        self.assertEqual(self.window(model="claude-haiku-4-5"), (200_000, "claude"))  # never above the model's window
        # /autocompact saves a size per model; the project's settings come after the user's.
        self.settings(self.claude, {"modelSettings": {"opus": {"autoCompactWindow": "0.7M"}}})
        self.assertEqual(self.window(), (700_000, "claude"))
        self.assertEqual(self.window(model="claude-sonnet-5-5"), (400_000, "estimated"))
        self.settings(self.repo / ".claude", {"autoCompactWindow": "auto"})
        self.assertEqual(self.window(), (400_000, "estimated"))
        self.settings(self.repo / ".claude", {"autoCompactEnabled": False})
        self.assertEqual(self.window(), (1_000_000, "claude"))

    def test_sizes_as_settings_write_them(self):
        for value, size in ((400_000, 400_000), ("400000", 400_000), ("400k", 400_000), ("0.4M", 400_000),
                            ("1,000,000", 1_000_000), (True, None), ("auto", None), (0, None), ([1], None)):
            self.assertEqual(usage.parse_size(value), size, value)


class StatusSessionTest(TempHome):
    def test_status_reads_this_sessions_transcript(self):
        folder = self.claude / "projects" / store.claude_slug(self.repo)
        folder.mkdir(parents=True)
        write_transcript(folder / "mine.jsonl", [user(), assistant(50_000)])
        other = write_transcript(folder / "other.jsonl", [user(), assistant(90_000)])
        os.utime(other, (time.time() + 5, time.time() + 5))  # another session, written later
        for session, expected in (("mine", "50,000 tokens of context (≈25% of a 200k window, assumed), this session"),
                                  ("", "90,000 tokens of context (≈45% of a 200k window, assumed), latest session")):
            with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": session}):
                with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                    status.main([str(self.repo)])
            self.assertIn(f"Context:   {expected}\n", out.getvalue())


class PluginRootTest(TempHome):
    def test_written_by_the_session_start_hook_only(self):
        handlers.on_session_start({"cwd": str(self.repo), "source": "startup", "session_id": "doctor"})
        self.assertFalse((self.home / "plugin-root").exists())
        payload = json.dumps(self.payload("SessionStart", source="startup"))
        subprocess.run([sys.executable, str(CR), "session-start"], input=payload, text=True, env=dict(os.environ), timeout=30, encoding="utf-8")
        self.assertEqual((self.home / "plugin-root").read_text(encoding="utf-8").strip(), str(ROOT))


@unittest.skipIf(os.name == "nt", "the status-line launcher is a shell script, so it works on macOS and Linux only")
class SetupTest(TempHome):
    def setup_statusline(self):
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            code = doctor.main(["--setup-statusline"])
        return code, out.getvalue()

    def write_settings(self, settings):
        self.claude.mkdir(parents=True, exist_ok=True)
        path = self.claude / "settings.json"
        path.write_text(json.dumps(settings, indent=2), encoding="utf-8")
        return path

    def run_line(self, command, stdin):
        return subprocess.run(["/bin/sh", "-c", command], input=stdin, capture_output=True, env=dict(os.environ), timeout=30)

    def test_wraps_the_current_status_line_without_editing_settings(self):
        path = self.write_settings({"statusLine": {"type": "command", "command": "printf 'gsd %s' line | cat", "padding": 0}, "x": 1})
        before = path.read_bytes()
        code, out = self.setup_statusline()
        self.assertEqual(code, 0, out)
        self.assertEqual(path.read_bytes(), before)
        launcher = self.home / "bin" / "statusline"
        self.assertTrue(os.access(launcher, os.X_OK))
        self.assertEqual(launcher.stat().st_mode & 0o777, store.PRIVATE_PROGRAM)
        self.assertEqual((self.home / "bin").stat().st_mode & 0o777, store.PRIVATE_DIR)
        entry = {"type": "command", "command": f"{launcher} -- 'printf '\"'\"'gsd %s'\"'\"' line | cat'", "padding": 0}
        self.assertIn(f'  "statusLine": {json.dumps(entry)}\n', out)
        self.assertIn("ContextRail never edits that file", out)

        stdin = json.dumps(sample(str(self.repo))).encode()
        self.assertEqual(self.run_line(entry["command"], stdin).stdout, b"gsd line")
        self.assertEqual(store.read_json(self.home / "sessions" / f"{SESSION}.json")["window"], 1_000_000)
        # The plugin gone: the launcher still runs the wrapped status line, and nothing else.
        (self.home / "plugin-root").unlink()
        self.assertEqual(self.run_line(entry["command"], stdin).stdout, b"gsd line")
        self.assertEqual(self.run_line(str(launcher), stdin).stdout, b"")

        self.write_settings({"statusLine": entry})
        self.assertIn("already runs through ContextRail", self.setup_statusline()[1])

    def test_without_a_status_line_or_with_broken_settings(self):
        code, out = self.setup_statusline()
        self.assertEqual(code, 0)
        self.assertIn(json.dumps({"type": "command", "command": str(self.home / "bin" / "statusline")}), out)
        self.assertIn(statusline.EXAMPLE, out)
        self.write_settings({}).write_text("{", encoding="utf-8")
        code, out = self.setup_statusline()
        self.assertEqual(code, 1)
        self.assertIn("settings.json can't be read", out)

    def test_doctor_check(self):
        self.assertIn("not set up (optional)", doctor.check_statusline().detail)
        launcher = self.home / "bin" / "statusline"
        self.write_settings({"statusLine": {"type": "command", "command": f"{launcher} -- 'x'"}})
        self.assertEqual(doctor.check_statusline().status, "fail")
        self.setup_statusline()
        check = doctor.check_statusline()
        self.assertEqual((check.status, check.detail[:22]), ("warn", "set up in settings.jso"))
