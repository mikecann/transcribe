import importlib.util
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


SCRIPT = Path(__file__).with_name("transcribe.py")
SPEC = importlib.util.spec_from_file_location("transcribe_tool", SCRIPT)
transcribe_tool = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
sys.modules["transcribe_tool"] = transcribe_tool
SPEC.loader.exec_module(transcribe_tool)


class TranscribeSpeakerTests(unittest.TestCase):
    def test_repo_dotenv_is_loaded_next_to_script_regardless_of_cwd(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "clone"
            repo.mkdir()
            (root / ".env").write_text("HF_TOKEN=outside-repo\n", encoding="utf-8")
            (repo / ".env").write_text("HF_TOKEN=repo-token\n", encoding="utf-8")
            with patch.object(transcribe_tool, "__file__", str(repo / "transcribe.py")):
                with patch.dict(transcribe_tool.os.environ, {}, clear=True):
                    transcribe_tool.load_repo_dotenv()
                    self.assertEqual(transcribe_tool.resolve_huggingface_token(None), "repo-token")

    def test_reads_pyannote_community_output_shape(self):
        output = SimpleNamespace(
            speaker_diarization=[
                (SimpleNamespace(start=0.5, end=2.0), "SPEAKER_00"),
                (SimpleNamespace(start=2.0, end=3.5), "SPEAKER_01"),
            ],
        )

        self.assertEqual(
            transcribe_tool.speaker_turns_from_pyannote_output(output),
            [
                transcribe_tool.SpeakerTurn(0.5, 2.0, "SPEAKER_00"),
                transcribe_tool.SpeakerTurn(2.0, 3.5, "SPEAKER_01"),
            ],
        )

    def test_assigns_speaker_with_most_overlap(self):
        segments = [
            SimpleNamespace(start=0.0, end=3.0, text="Hello there"),
            SimpleNamespace(start=3.0, end=5.0, text="Nice to meet you"),
        ]
        turns = [
            transcribe_tool.SpeakerTurn(0.0, 1.0, "SPEAKER_00"),
            transcribe_tool.SpeakerTurn(1.0, 3.0, "SPEAKER_01"),
            transcribe_tool.SpeakerTurn(3.0, 5.0, "SPEAKER_00"),
        ]

        assigned = transcribe_tool.assign_speakers_to_segments(segments, turns)

        self.assertEqual(
            assigned,
            [
                transcribe_tool.TranscriptSegment(0.0, 3.0, "Hello there", "SPEAKER_01"),
                transcribe_tool.TranscriptSegment(3.0, 5.0, "Nice to meet you", "SPEAKER_00"),
            ],
        )

    def test_srt_includes_speaker_label_when_present(self):
        segments = [
            transcribe_tool.TranscriptSegment(0.0, 1.25, "Hello there", "SPEAKER_00"),
            transcribe_tool.TranscriptSegment(1.25, 3.0, "Nice to meet you", None),
        ]

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out.srt"
            transcribe_tool.write_srt(out, segments)

            self.assertEqual(
                out.read_text(encoding="utf-8"),
                "1\n"
                "00:00:00,000 --> 00:00:01,250\n"
                "[SPEAKER_00] Hello there\n\n"
                "2\n"
                "00:00:01,250 --> 00:00:03,000\n"
                "Nice to meet you\n\n",
            )

    def test_resolves_huggingface_token_from_common_env_names(self):
        old_hf = transcribe_tool.os.environ.get("HF_TOKEN")
        old_huggingface = transcribe_tool.os.environ.get("HUGGINGFACE_TOKEN")
        try:
            transcribe_tool.os.environ.pop("HF_TOKEN", None)
            transcribe_tool.os.environ["HUGGINGFACE_TOKEN"] = "from-env"

            self.assertEqual(transcribe_tool.resolve_huggingface_token(None), "from-env")
            self.assertEqual(transcribe_tool.resolve_huggingface_token("from-arg"), "from-arg")
        finally:
            if old_hf is None:
                transcribe_tool.os.environ.pop("HF_TOKEN", None)
            else:
                transcribe_tool.os.environ["HF_TOKEN"] = old_hf
            if old_huggingface is None:
                transcribe_tool.os.environ.pop("HUGGINGFACE_TOKEN", None)
            else:
                transcribe_tool.os.environ["HUGGINGFACE_TOKEN"] = old_huggingface

    def test_load_dotenv_file_sets_missing_values_without_overwriting_env(self):
        old_existing = transcribe_tool.os.environ.get("EXISTING_KEY")
        old_new = transcribe_tool.os.environ.get("NEW_KEY")
        try:
            transcribe_tool.os.environ["EXISTING_KEY"] = "from-env"
            transcribe_tool.os.environ.pop("NEW_KEY", None)

            with tempfile.TemporaryDirectory() as tmp:
                env_file = Path(tmp) / ".env"
                env_file.write_text(
                    "# comment\n"
                    "EXISTING_KEY=from-file\n"
                    "NEW_KEY=from-file\n",
                    encoding="utf-8",
                )

                transcribe_tool.load_dotenv_file(env_file)

            self.assertEqual(transcribe_tool.os.environ["EXISTING_KEY"], "from-env")
            self.assertEqual(transcribe_tool.os.environ["NEW_KEY"], "from-file")
        finally:
            if old_existing is None:
                transcribe_tool.os.environ.pop("EXISTING_KEY", None)
            else:
                transcribe_tool.os.environ["EXISTING_KEY"] = old_existing
            if old_new is None:
                transcribe_tool.os.environ.pop("NEW_KEY", None)
            else:
                transcribe_tool.os.environ["NEW_KEY"] = old_new

    def test_load_wav_for_pyannote_returns_waveform_dict(self):
        with tempfile.TemporaryDirectory() as tmp:
            wav_path = Path(tmp) / "sample.wav"
            with wave.open(str(wav_path), "wb") as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(16000)
                wav.writeframes((0).to_bytes(2, "little", signed=True) * 160)

            audio = transcribe_tool.load_wav_for_pyannote(wav_path)

        self.assertEqual(audio["sample_rate"], 16000)
        self.assertEqual(tuple(audio["waveform"].shape), (1, 160))


class TranscribePipelineTests(unittest.TestCase):
    def test_diarize_checks_its_token_before_the_slow_transcription(self):
        whisper = SimpleNamespace(WhisperModel=lambda *a, **k: self.fail("transcribed before checking the token"))
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "talk.mp4"
            video.write_bytes(b"")
            argv = ["transcribe", str(video), "--diarize", "--cpu"]
            # Only this one module is swapped: patch.dict(sys.modules) would also drop anything
            # imported meanwhile (numpy), which can't then be imported again in this process.
            saved = sys.modules.get("faster_whisper")
            sys.modules["faster_whisper"] = whisper
            self.addCleanup(lambda: sys.modules.pop("faster_whisper") if saved is None else sys.modules.__setitem__("faster_whisper", saved))
            with patch.object(sys, "argv", argv), \
                    patch.dict(transcribe_tool.os.environ, {}, clear=True), \
                    patch.object(transcribe_tool, "load_repo_dotenv", lambda: None), \
                    patch.object(transcribe_tool, "require_ffmpeg", return_value="ffmpeg"), \
                    patch.object(transcribe_tool, "extract_wav", lambda **k: None):
                with self.assertRaises(SystemExit) as raised:
                    transcribe_tool.main()
        self.assertNotEqual(raised.exception.code, 0)

    def test_ffmpeg_never_reads_the_callers_stdin(self):
        with patch.object(transcribe_tool, "has_audio_stream", return_value=True), \
                patch.object(transcribe_tool.subprocess, "run") as run:
            transcribe_tool.extract_wav(ffmpeg="ffmpeg", video=Path("in.mp4"), wav=Path("out.wav"))
        cmd = run.call_args.args[0]
        self.assertTrue("-nostdin" in cmd or run.call_args.kwargs.get("stdin") == transcribe_tool.subprocess.DEVNULL)

    def test_unreadable_file_is_not_reported_as_missing_audio(self):
        error = transcribe_tool.subprocess.CalledProcessError(1, ["ffprobe"], output="", stderr="in.mp4: Permission denied")
        with patch.object(transcribe_tool.shutil, "which", return_value="/usr/bin/ffprobe"), \
                patch.object(transcribe_tool.subprocess, "check_output", side_effect=error), \
                patch.object(transcribe_tool, "die", side_effect=SystemExit) as die:
            with self.assertRaises(SystemExit):
                transcribe_tool.extract_wav(ffmpeg="ffmpeg", video=Path("in.mp4"), wav=Path("out.wav"))
        message = die.call_args.args[0]
        self.assertNotIn("No audio stream", message)
        self.assertIn("Permission denied", message)

    @unittest.skipIf(sys.platform == "win32", "SIGTERM is TerminateProcess on Windows, which runs no finally")
    def test_sigterm_still_removes_the_temporary_wav(self):
        import os, signal, subprocess, textwrap, time
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stub = root / "stub"
            stub.mkdir()
            (stub / "faster_whisper.py").write_text(textwrap.dedent("""
                import time
                class WhisperModel:
                    def __init__(self, *a, **k):
                        open(__import__('os').environ['READY'], 'w').close()
                        time.sleep(60)
            """))
            video = root / "talk.mp4"
            video.write_bytes(b"")
            temp = root / "temp"
            temp.mkdir()
            env = dict(os.environ, PYTHONPATH=str(stub), TMPDIR=str(temp), READY=str(root / "ready"))
            driver = root / "driver.py"
            driver.write_text(textwrap.dedent(f"""
                import importlib.util, sys
                spec = importlib.util.spec_from_file_location("t", {str(SCRIPT)!r})
                t = importlib.util.module_from_spec(spec); sys.modules["t"] = t; spec.loader.exec_module(t)
                t.require_ffmpeg = lambda: "ffmpeg"
                t.extract_wav = lambda **k: None
                sys.argv = ["transcribe", {str(video)!r}, "--cpu"]
                t.main()
            """))
            proc = subprocess.Popen([sys.executable, str(driver)], env=env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            deadline = time.time() + 20
            while not (root / "ready").exists() and time.time() < deadline:
                time.sleep(0.05)
            self.assertTrue(list(temp.glob("*.wav")), "the run never created its temporary WAV")
            proc.send_signal(signal.SIGTERM)
            proc.wait(timeout=20)
            self.assertEqual(list(temp.glob("*.wav")), [])


if __name__ == "__main__":
    unittest.main()
