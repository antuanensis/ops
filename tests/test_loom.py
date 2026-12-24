import copy
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from loom import engine, policy

ROOT = Path(__file__).resolve().parents[1]
BRIEF_PATH = ROOT / "briefs" / "form-field-2026-12-24.json"


def load_brief() -> dict:
    return json.loads(BRIEF_PATH.read_text(encoding="utf-8"))


def run_cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "loom", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


def allowed_dep() -> dict:
    return {
        "id": "dep",
        "kind": "code",
        "profile": "general",
        "permissions": {"run": "allow", "use_output": "allow", "commercial": "allow"},
        "terms": {"name": "t", "version": "1", "digest": "d"},
        "expires": None,
    }


class PolicyTests(unittest.TestCase):
    def test_general_local_is_allowed(self):
        result = policy.evaluate([allowed_dep()], purpose="local_evaluation", profile="general")
        self.assertEqual(result["decision"], "ALLOW")

    def test_noncommercial_adapter_denies_commercial_work(self):
        dep = allowed_dep()
        dep["permissions"]["commercial"] = "deny"
        result = policy.evaluate([dep], purpose="commercial", profile="general")
        self.assertEqual(result["decision"], "DENY")
        self.assertTrue(any("commercial" in reason for reason in result["reasons"]))

    def test_unknown_permission_holds(self):
        dep = allowed_dep()
        del dep["permissions"]["use_output"]
        result = policy.evaluate([dep], purpose="local_evaluation", profile="general")
        self.assertEqual(result["decision"], "HOLD")

    def test_expired_terms_hold(self):
        dep = allowed_dep()
        dep["expires"] = "2020-01-01"
        result = policy.evaluate([dep], purpose="local_evaluation", profile="general", as_of="2026-12-24")
        self.assertEqual(result["decision"], "HOLD")

    def test_restricted_dependency_in_general_job_is_denied(self):
        dep = allowed_dep()
        dep["profile"] = "restricted"
        result = policy.evaluate([dep], purpose="local_evaluation", profile="general")
        self.assertEqual(result["decision"], "DENY")
        self.assertTrue(any("profile" in reason for reason in result["reasons"]))

    def test_missing_profile_or_expiry_holds(self):
        dep = allowed_dep()
        del dep["profile"]
        self.assertEqual(policy.evaluate([dep])["decision"], "HOLD")
        dep = allowed_dep()
        del dep["expires"]
        self.assertEqual(policy.evaluate([dep])["decision"], "HOLD")

    def test_malformed_field_types_hold_instead_of_crashing(self):
        dep = allowed_dep()
        dep["permissions"] = "allow-everything"
        dep["terms"] = ["not", "a", "dict"]
        self.assertEqual(policy.evaluate([dep])["decision"], "HOLD")
        dep = allowed_dep()
        dep["expires"] = 12345
        self.assertEqual(policy.evaluate([dep])["decision"], "HOLD")


class AdmissionTests(unittest.TestCase):
    def test_valid_brief_admits(self):
        result = engine.admit(load_brief(), as_of="2026-12-24")
        self.assertEqual(result["decision"], "ALLOW")

    def test_expired_evidence_holds_before_render(self):
        brief = load_brief()
        brief["evidence"][0]["expires"] = "2020-01-01"
        with self.assertRaises(engine.PolicyStop) as ctx:
            engine.admit(brief, as_of="2026-12-24")
        self.assertEqual(ctx.exception.decision, "HOLD")

    def test_modified_fact_breaks_digest_and_holds(self):
        brief = load_brief()
        brief["evidence"][0]["fact"] += " (edited)"
        with self.assertRaises(engine.PolicyStop) as ctx:
            engine.admit(brief, as_of="2026-12-24")
        self.assertEqual(ctx.exception.decision, "HOLD")

    def test_missing_evidence_reference_holds(self):
        brief = load_brief()
        brief["story"]["beats"][0]["evidence_ids"] = ["missing"]
        with self.assertRaises(engine.PolicyStop) as ctx:
            engine.admit(brief, as_of="2026-12-24")
        self.assertEqual(ctx.exception.decision, "HOLD")

    def test_restricted_profile_brief_is_held(self):
        brief = load_brief()
        brief["profile"] = "restricted"
        with self.assertRaises(engine.PolicyStop) as ctx:
            engine.admit(brief, as_of="2026-12-24")
        self.assertEqual(ctx.exception.decision, "HOLD")

    def test_incomplete_evidence_or_dependency_holds(self):
        brief = load_brief()
        del brief["evidence"][0]["expires"]
        with self.assertRaises(engine.PolicyStop) as ctx:
            engine.admit(brief, as_of="2026-12-24")
        self.assertEqual(ctx.exception.decision, "HOLD")
        brief = load_brief()
        del brief["dependencies"][0]["expires"]
        with self.assertRaises(engine.PolicyStop) as ctx:
            engine.admit(brief, as_of="2026-12-24")
        self.assertEqual(ctx.exception.decision, "HOLD")
        brief = load_brief()
        brief["dependencies"][0]["permissions"] = ["run"]
        with self.assertRaises(engine.PolicyStop) as ctx:
            engine.admit(brief, as_of="2026-12-24")
        self.assertEqual(ctx.exception.decision, "HOLD")

    def test_blocked_adapter_never_calls_renderer(self):
        brief = load_brief()
        brief["purpose"] = "commercial"
        brief["dependencies"][0]["permissions"]["commercial"] = "deny"
        calls = []

        def spy_render(*args, **kwargs):
            calls.append(1)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            brief_path = tmp_path / "brief.json"
            brief_path.write_text(json.dumps(brief), encoding="utf-8")
            with self.assertRaises(engine.PolicyStop) as ctx:
                engine.run_edition(brief_path, tmp_path / "out", render=spy_render)
            self.assertEqual(ctx.exception.decision, "DENY")
            self.assertEqual(calls, [])
            self.assertFalse((tmp_path / "out" / "packages").exists())

    def test_overflowing_text_is_refused(self):
        brief = load_brief()
        brief["story"]["beats"][0]["text"] = " ".join(["overflow"] * 120)
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(engine.RenderError):
                engine.render_package(brief, Path(tmp) / "package")


class EndToEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.out = Path(cls.tmp.name) / "out"
        result = run_cli("run", "--brief", str(BRIEF_PATH), "--out", str(cls.out))
        assert result.returncode == 0, result.stderr
        cls.created = json.loads(result.stdout)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_package_layout_and_private_manifest_separation(self):
        self.assertEqual(self.created["status"], "created")
        package = self.out / "packages" / "form-field" / "2026-12-24"
        actual = {p.relative_to(package).as_posix() for p in package.rglob("*") if p.is_file()}
        self.assertEqual(actual, engine.expected_files(4))
        manifest_path = self.out / "state" / "private" / "form-field" / "2026-12-24.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["policy"]["decision"], "ALLOW")
        self.assertEqual(set(manifest["files"]), actual)
        self.assertFalse((package / "manifest.json").exists())
        caption = (package / "caption.txt").read_text(encoding="utf-8")
        credits = (package / "credits.txt").read_text(encoding="utf-8")
        srt = (package / "episode.srt").read_text(encoding="utf-8")
        self.assertIn("One dot", caption)
        self.assertIn("MathWorld", credits)
        self.assertEqual(srt.count("-->"), 4)

    def test_verify_command_succeeds(self):
        result = run_cli(
            "verify",
            "--out",
            str(self.out),
            "--channel",
            "form-field",
            "--date",
            "2026-12-24",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["status"], "verified")

    def test_repeating_slot_reuses_files_without_rerender(self):
        package = self.out / "packages" / "form-field" / "2026-12-24"
        before = {p.name: (p.stat().st_mtime_ns, p.stat().st_size) for p in package.rglob("*") if p.is_file()}
        result = run_cli("run", "--brief", str(BRIEF_PATH), "--out", str(self.out))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["status"], "reused")
        after = {p.name: (p.stat().st_mtime_ns, p.stat().st_size) for p in package.rglob("*") if p.is_file()}
        self.assertEqual(before, after)
        calls = []

        def spy_render(*args, **kwargs):
            calls.append(1)

        reused = engine.run_edition(BRIEF_PATH, self.out, render=spy_render)
        self.assertEqual(reused["status"], "reused")
        self.assertEqual(calls, [])

    def test_replay_reproduces_same_digests(self):
        result = run_cli(
            "replay",
            "--out",
            str(self.out),
            "--channel",
            "form-field",
            "--date",
            "2026-12-24",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["status"], "replayed")
        self.assertTrue(payload["match"])

    def test_different_plan_for_occupied_slot_holds(self):
        brief = load_brief()
        brief["story"]["caption"] += " changed"
        with tempfile.TemporaryDirectory() as tmp:
            brief_path = Path(tmp) / "brief.json"
            brief_path.write_text(json.dumps(brief), encoding="utf-8")
            result = run_cli("run", "--brief", str(brief_path), "--out", str(self.out))
            self.assertEqual(result.returncode, 3)
            self.assertEqual(json.loads(result.stdout)["decision"], "HOLD")

    def test_tampered_caption_fails_verify(self):
        with tempfile.TemporaryDirectory() as tmp:
            copied = Path(tmp) / "out"
            shutil.copytree(self.out / "packages", copied / "packages")
            shutil.copytree(self.out / "state", copied / "state")
            package = copied / "packages" / "form-field" / "2026-12-24"
            caption = package / "caption.txt"
            caption.write_text(caption.read_text(encoding="utf-8").replace("One", "Two", 1), encoding="utf-8")
            result = run_cli(
                "verify",
                "--out",
                str(copied),
                "--channel",
                "form-field",
                "--date",
                "2026-12-24",
            )
            self.assertEqual(result.returncode, 1)
            self.assertIn("digest mismatch", result.stderr)

    def test_unexpected_file_fails_verify(self):
        with tempfile.TemporaryDirectory() as tmp:
            copied = Path(tmp) / "out"
            shutil.copytree(self.out / "packages", copied / "packages")
            shutil.copytree(self.out / "state", copied / "state")
            package = copied / "packages" / "form-field" / "2026-12-24"
            (package / "extra.txt").write_text("extra\n", encoding="utf-8")
            result = run_cli(
                "verify",
                "--out",
                str(copied),
                "--channel",
                "form-field",
                "--date",
                "2026-12-24",
            )
            self.assertEqual(result.returncode, 1)
            self.assertIn("layout mismatch", result.stderr)

    def test_extra_empty_directory_and_missing_file_fail_verify(self):
        with tempfile.TemporaryDirectory() as tmp:
            copied = Path(tmp) / "out"
            shutil.copytree(self.out / "packages", copied / "packages")
            shutil.copytree(self.out / "state", copied / "state")
            package = copied / "packages" / "form-field" / "2026-12-24"
            (package / "empty").mkdir()
            result = run_cli(
                "verify", "--out", str(copied), "--channel", "form-field", "--date", "2026-12-24"
            )
            self.assertEqual(result.returncode, 1)
            self.assertIn("unexpected directory", result.stderr)
            (package / "empty").rmdir()
            (package / "cover.png").unlink()
            result = run_cli(
                "verify", "--out", str(copied), "--channel", "form-field", "--date", "2026-12-24"
            )
            self.assertEqual(result.returncode, 1)
            self.assertIn("layout mismatch", result.stderr)

    def test_replay_fails_if_stored_package_was_tampered(self):
        with tempfile.TemporaryDirectory() as tmp:
            copied = Path(tmp) / "out"
            shutil.copytree(self.out / "packages", copied / "packages")
            shutil.copytree(self.out / "state", copied / "state")
            package = copied / "packages" / "form-field" / "2026-12-24"
            (package / "caption.txt").write_text("tampered\n", encoding="utf-8")
            result = run_cli(
                "replay", "--out", str(copied), "--channel", "form-field", "--date", "2026-12-24"
            )
            self.assertEqual(result.returncode, 1)

    def test_verify_rejects_manifest_for_another_channel(self):
        with tempfile.TemporaryDirectory() as tmp:
            copied = Path(tmp) / "out"
            shutil.copytree(self.out / "packages", copied / "packages")
            shutil.copytree(self.out / "state", copied / "state")
            manifest = copied / "state" / "private" / "form-field" / "2026-12-24.json"
            other = copied / "state" / "private" / "other-channel" / "2026-12-24.json"
            other.parent.mkdir(parents=True)
            shutil.copy(manifest, other)
            result = run_cli(
                "verify", "--out", str(copied), "--channel", "other-channel", "--date", "2026-12-24"
            )
            self.assertEqual(result.returncode, 1)
            self.assertIn("edition does not match", result.stderr)

    def test_expired_plan_holds_on_reuse(self):
        brief = load_brief()
        brief["evidence"][0]["expires"] = "2020-01-01"
        with tempfile.TemporaryDirectory() as tmp:
            copied = Path(tmp) / "out"
            shutil.copytree(self.out / "packages", copied / "packages")
            shutil.copytree(self.out / "state", copied / "state")
            manifest_path = copied / "state" / "private" / "form-field" / "2026-12-24.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["plan"] = copy.deepcopy(brief)
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            brief_path = Path(tmp) / "brief.json"
            brief_path.write_text(json.dumps(brief), encoding="utf-8")
            result = run_cli("run", "--brief", str(brief_path), "--out", str(copied))
            self.assertEqual(result.returncode, 3)
            self.assertEqual(json.loads(result.stdout)["decision"], "HOLD")
            result = run_cli(
                "replay", "--out", str(copied), "--channel", "form-field", "--date", "2026-12-24"
            )
            self.assertEqual(result.returncode, 3)
            self.assertEqual(json.loads(result.stdout)["decision"], "HOLD")

    def test_commercial_nc_adapter_denies_via_cli_before_render(self):
        brief = load_brief()
        brief["purpose"] = "commercial"
        brief["dependencies"][0]["permissions"]["commercial"] = "deny"
        with tempfile.TemporaryDirectory() as tmp:
            brief_path = Path(tmp) / "brief.json"
            brief_path.write_text(json.dumps(brief), encoding="utf-8")
            out = Path(tmp) / "out"
            result = run_cli("run", "--brief", str(brief_path), "--out", str(out))
            self.assertEqual(result.returncode, 4)
            self.assertEqual(json.loads(result.stdout)["decision"], "DENY")
            self.assertFalse((out / "packages").exists())


if __name__ == "__main__":
    unittest.main()
