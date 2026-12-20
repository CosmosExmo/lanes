import sys
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from lanelib import results


APPROVAL_LOG = (
    "2026-12-20T18:15:23.598439Z ERROR codex_app_server::bespoke_event_handling: client approval request failed\n"
    "2026-12-20T18:15:23.600645Z ERROR codex_core::tools::router: "
    r'error=exec_command failed: CreateProcess { message: "Rejected(\"approval request failed\")" }'
)
EFFORT_LOG = (
    r'{"status":"ERROR","response":"","error":"invalid model selection (--model '
    r'\"gemini-pro-orchestrator-argon\" --effort \"high\"): --effort is not supported for model '
    r'\"gemini-pro-orchestrator-argon\""}'
)


class ResultsCase(unittest.TestCase):
    def test_count_matches(self):
        cases = [
            (["denied", "^ERROR"], "ERROR denied\r\nDenied\nordinary", 2),
            (["[", "a{99999999999999999999}", "(" * 1000, "ready"], "READY\nwaiting", 1),
            (["[", None, 3], "any line", 0),
            (["a.b"], "a\nb", 0),
            (["^$"], "one\n\nthree\n", 1),
            (["denied"], "", 0),
            ([], "denied", 0),
        ]
        for patterns, text, expected in cases:
            with self.subTest(patterns=patterns[:2], text=text):
                self.assertEqual(results.count_matches(patterns, text), expected)

    def test_sandbox_denials(self):
        both = {"denied_patterns": ["client approval request failed", r"Rejected\(.*approval request failed"]}
        router = {"denied_patterns": ["error=exec_command failed: CreateProcess"]}
        log_next_second = APPROVAL_LOG.replace("18:15:23.", "18:15:24.")
        changed_fractions = APPROVAL_LOG.replace(".598439", ".701234").replace(".600645", ".702345")
        cases = [
            ("one refusal", both, APPROVAL_LOG, 1),
            ("two seconds", both, APPROVAL_LOG + "\n" + log_next_second, 2),
            ("same second repeated", both, APPROVAL_LOG + "\n" + changed_fractions, 2),
            ("same second separated", both, APPROVAL_LOG + "\nother log\n" + changed_fractions, 2),
            ("router only", router, APPROVAL_LOG + "\n" + changed_fractions, 2),
            ("generic", {"denied_patterns": ["refused"]}, "Request refused\nCommand refused\nOther\nrefused", 2),
            ("unconfigured", {}, APPROVAL_LOG, 0),
            ("bad regex", {"denied_patterns": ["["]}, APPROVAL_LOG, 0),
        ]
        for label, adapter, stderr, expected in cases:
            with self.subTest(label=label):
                self.assertEqual(results.sandbox_denials(adapter, stderr), expected)

    def test_rejected_effort(self):
        adapter = {"effort_rejected_patterns": ["[", r"--effort is not supported for model"]}
        cases = [
            (adapter, EFFORT_LOG, True),
            (adapter, "info\n--EFFORT IS NOT SUPPORTED FOR MODEL x\nmore", True),
            (adapter, "The requested model does not exist", False),
            ({}, EFFORT_LOG, False),
            ({"model_missing_patterns": ["unsupported", "--effort"]}, EFFORT_LOG, False),
        ]
        for config, text, expected in cases:
            with self.subTest(config=config, text=text):
                self.assertIs(results.rejected_effort(config, text), expected)

    def test_model_missing(self):
        adapter = {"model_missing_patterns": ["[", r"model .* (?:was not found|does not exist)", r"unknown model"]}
        cases = [
            (adapter, 'error: MODEL "name" WAS NOT FOUND', True),
            (adapter, "info\nerror: Unknown Model\nmore", True),
            (adapter, EFFORT_LOG, False),
            ({}, "Unknown model", False),
            ({"effort_rejected_patterns": ["unknown model"]}, "Unknown model", False),
        ]
        for config, text, expected in cases:
            with self.subTest(config=config, text=text):
                self.assertIs(results.model_missing(config, text), expected)

    def test_failure_reason(self):
        cases = [
            ((0,), None),
            ((None,), "killed or died"),
            ((124,), "timeout"),
            ((124, 90), "timeout after 90s"),
            ((124, 90, 0.99), "timeout after 90s"),
            ((124, 90, 1), "timeout after 90s (paused 1s not counted)"),
            ((124, 90, 3.8), "timeout after 90s (paused 3s not counted)"),
            ((127, 90, 3), "could not start the CLI"),
            ((-15,), "killed by signal 15"),
            ((2,), "exit code 2"),
        ]
        for args, expected in cases:
            with self.subTest(args=args):
                self.assertEqual(results.failure_reason(*args), expected)

    def test_failure_reason_platform(self):
        windows = sys.platform == "win32"
        platforms = [(windows, nullcontext()), (not windows, mock.patch.object(results.compat, "WINDOWS", not windows))]
        for win, context in platforms:
            cases = [
                (0xBFFFFFFF, "exit code 3221225471"),
                (0xC0000000, "crashed (0xC0000000)" if win else "exit code 3221225472"),
                (0xC0000005, "crashed (0xC0000005)" if win else "exit code 3221225477"),
            ]
            with context:
                for rc, expected in cases:
                    with self.subTest(windows=win, rc=rc):
                        self.assertEqual(results.failure_reason(rc), expected)

    def test_structured_answer(self):
        cases = [
            ("object", ' \n{"a": 1}\n', {"a": 1}),
            ("array", '[1, {"a": true}]', [1, {"a": True}]),
            ("bare scalar", '"only text"', None),
            ("bare prefixed", 'notes\n{"a": 1}', None),
            ("fenced scalar", "notes\n```json\nfalse\n```\n", False),
            ("fenced null", "```json\nnull\n```", None),
            ("last json", '```json\n{"a":1}\n```\n```json\n[2]\n```\n```text\n[3]\n```', [2]),
            ("different info", "```json example\n[1]\n```\n```JSON\n[2]\n```", None),
            ("nested in other fence", "````text\n```json\n[2]\n```\n````", None),
            ("indent and CRLF", "   ``` json\t\r\n  [2]\r\n  ```\t\r\n", [2]),
            ("tilde and longer close", "~~~json\n[2]\n~~~~", [2]),
            ("malformed closing", "```json\n[2]\n``` extra", None),
            ("malformed payload", "```json\n[1]\n```\n```json\n[2,\n```", None),
            ("unclosed after valid", "```json\n[1]\n```\n```json\n[2]", [1]),
            ("nonstandard constant", '{"bad": NaN}', None),
            ("unicode line separator", '```json\n["a\u2028b"]\n```', ["a\u2028b"]),
            ("malformed deep JSON", "[" * 10000 + "!", None),
            ("no text", None, None),
        ]
        for label, text, expected in cases:
            with self.subTest(label=label):
                self.assertEqual(results.structured_answer(text), expected)

    def test_field(self):
        obj = {"results": [{"name": "first"}, {"0": None, "items": [False]}], "0": "key"}
        cases = [
            ("results.0.name", "first"),
            ("results.1.0", None),
            ("results.01.items.0", False),
            ("0", "key"),
        ]
        for path, expected in cases:
            with self.subTest(path=path):
                self.assertEqual(results.field(obj, path), expected)
        missing = [
            ("missing.0", "missing"),
            ("results.9.name", "9"),
            ("results.-1", "-1"),
            ("results.name", "name"),
            ("results.0.name.0", "0"),
            ("results.0.nope", "nope"),
            ("results..name", ""),
        ]
        for path, segment in missing:
            with self.subTest(path=path):
                with self.assertRaises(KeyError) as error:
                    results.field(obj, path)
                self.assertEqual(error.exception.args, (segment,))

    def test_resolve_timeout(self):
        all_keys = {"cli:review": 120, "cli": 240, "review": 360}
        cases = [
            ({"timeouts": all_keys}, {"explicit": 15}, 15),
            ({"timeouts": all_keys}, {"explicit": 0}, 0),
            ({"timeouts": all_keys}, {}, 120),
            ({"timeouts": {"cli": 240, "review": 360}}, {}, 240),
            ({"timeouts": {"review": 360}}, {}, 360),
            ({"timeouts": {"cli:review": "120", "cli": 240}}, {}, 240),
            ({"timeouts": {"cli:review": True, "cli": 240.0, "review": 360}}, {}, 360),
            ({"timeouts": {"cli:review": 0, "cli": -10, "review": None}}, {"default": 90}, 90),
            ({"timeouts": "invalid"}, {}, 1800),
            ({}, {}, 1800),
        ]
        for cfg, options, expected in cases:
            with self.subTest(cfg=cfg, options=options):
                self.assertEqual(results.resolve_timeout(cfg, "cli", "review", **options), expected)

    def test_review_warning(self):
        author = SimpleNamespace(pool="author", needs_approval=False)
        other = SimpleNamespace(pool="other", needs_approval=False)
        approval = SimpleNamespace(pool="other", needs_approval=True)
        warning = "Review diversity is gone. author wrote the diff, and a same-pool review shares its blind spots."
        cases = [
            ([], None, None),
            ([author], "", None),
            ([], "author", warning),
            ([author], "author", warning),
            ([author, approval], "author", warning),
            ([approval, other], "author", None),
            ([author, other], "author", None),
        ]
        for candidates, pool, expected in cases:
            with self.subTest(candidates=candidates, pool=pool):
                self.assertEqual(results.review_warning(iter(candidates), pool), expected)
