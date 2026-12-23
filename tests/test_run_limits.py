"""Tests for the token and cost limits of ``brief run`` (synthetic answers, no network access)."""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

from review_ledger import brief, cli
from review_ledger.providers import ApiError, BriefError, ProbeResult, gemini, grok

GEMINI_ANSWER = {
    "candidates": [{"content": {"parts": [{"text": "No defect found."}]}, "finishReason": "STOP"}],
    "usageMetadata": {"promptTokenCount": 60, "candidatesTokenCount": 40, "totalTokenCount": 100},
    "modelVersion": "gemini-test-001",
}
GROK_ANSWER = {
    "id": "resp_1",
    "status": "completed",
    "model": "grok-test",
    "output": [{"type": "message", "content": [{"type": "output_text", "text": "No defect found."}]}],
    # 2,000,000,000 ticks are 0.20 USD
    "usage": {"input_tokens": 60, "output_tokens": 40, "total_tokens": 100, "cost_in_usd_ticks": 2 * 10**9},
}


def without_usage(answer: dict) -> dict:
    """Return a copy of ``answer`` that reports no usage at all."""
    return {key: value for key, value in answer.items() if key not in {"usageMetadata", "usage"}}


class RunLimitTests(unittest.TestCase):
    """A run stops before the next brief once its limit is reached or can no longer be checked."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "repository"
        self.queue = self.root / "reviews" / "queue"
        (self.queue / "briefs").mkdir(parents=True)
        self.sent = 0

    def add_briefs(self, *names: str, extra: str = "") -> None:
        for name in names:
            text = f"---\nid: {name}\nmodel: test-model\n{extra}---\nReview.\n"
            (self.queue / "briefs" / f"{name}.md").write_text(text, encoding="utf-8")

    def run_queue(self, provider: str, responses: list[object], **options: object) -> tuple[int, str, str]:
        """Run the queue against ``responses``; one more request than that is a test failure."""
        waiting = iter(responses)

        def call(*_args: object, **_kwargs: object) -> object:
            self.sent += 1
            response = next(waiting)
            if isinstance(response, Exception):
                raise response
            return copy.deepcopy(response)

        def stream(*_args: object, **_kwargs: object) -> object:
            return call()

        out, err = StringIO(), StringIO()
        module = {"gemini": gemini, "grok": grok}[provider]
        with (
            mock.patch.object(module, "call", call),
            mock.patch.object(module, "call_stream", stream),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            code = brief.run_queue(
                root=self.root,
                provider_name=provider,
                max_briefs=options.pop("max_briefs", 10),  # type: ignore[arg-type]
                sleep=lambda _seconds: None,
                environ={"GEMINI_API_KEY": "k-test", "XAI_API_KEY": "k-test"},
                **options,  # type: ignore[arg-type]
            )
        return code, out.getvalue(), err.getvalue()

    def answered(self) -> list[str]:
        return sorted(path.stem for path in (self.queue / "answers").glob("*.md"))

    def test_tokens_stop_the_run_before_the_next_brief(self) -> None:
        for provider, answer in (("gemini", GEMINI_ANSWER), ("grok", GROK_ANSWER)):
            with self.subTest(provider=provider):
                self.setUp()
                self.add_briefs("A", "B", "C", "D")
                code, out, _ = self.run_queue(provider, [answer, answer], max_tokens_per_run=150)
                self.assertEqual((code, self.sent, self.answered()), (0, 2, ["A", "B"]))
                self.assertIn("2 more brief(s) wait for the next run: this run used 200 tokens", out)
                self.assertIn("its limit is 150", out)
                # A new run starts at zero and goes on with the briefs that are left.
                code, out, _ = self.run_queue(provider, [answer, answer], max_tokens_per_run=150)
                self.assertEqual((code, self.answered()), (0, ["A", "B", "C", "D"]))
                self.assertNotIn("wait for the next run", out)

    def test_reaching_the_limit_exactly_stops_the_run(self) -> None:
        self.add_briefs("A", "B")
        _, out, _ = self.run_queue("gemini", [GEMINI_ANSWER], max_tokens_per_run=100)
        self.assertEqual(self.answered(), ["A"])
        self.assertIn("used 100 tokens and its limit is 100", out)

    def test_cost_stops_the_run_before_the_next_brief(self) -> None:
        self.add_briefs("A", "B", "C", "D")
        code, out, _ = self.run_queue("grok", [GROK_ANSWER] * 3, max_cost_usd=0.6)
        self.assertEqual((code, self.answered()), (0, ["A", "B", "C"]))
        self.assertIn("this run cost $0.600000 and its limit is $0.6", out)

    def test_no_limit_changes_nothing(self) -> None:
        self.add_briefs("A", "B", "C")
        answers = [GEMINI_ANSWER, without_usage(GEMINI_ANSWER), GEMINI_ANSWER]
        code, out, err = self.run_queue("gemini", answers)
        self.assertEqual((code, self.answered(), err), (0, ["A", "B", "C"], ""))
        self.assertNotIn("limit", out)

    def test_max_briefs_keeps_its_own_message(self) -> None:
        self.add_briefs("A", "B")
        _, out, _ = self.run_queue("gemini", [GEMINI_ANSWER], max_briefs=1, max_tokens_per_run=100)
        self.assertIn("1 more brief(s) wait for the next run\n", out)

    def test_missing_usage_is_not_free(self) -> None:
        cases = [
            ("gemini", without_usage(GEMINI_ANSWER), {"max_tokens_per_run": 1000}, "without a token count"),
            ("grok", without_usage(GROK_ANSWER), {"max_tokens_per_run": 1000}, "without a token count"),
            (
                "grok", {**GROK_ANSWER, "usage": {"total_tokens": 100}},
                {"max_cost_usd": 5.0}, "without a cost",
            ),
            (
                "gemini", {**GEMINI_ANSWER, "usageMetadata": {"totalTokenCount": -5}},
                {"max_tokens_per_run": 1000}, "without a token count",
            ),
        ]
        for provider, answer, limit, reason in cases:
            with self.subTest(provider=provider, limit=limit):
                self.setUp()
                self.add_briefs("A", "B")
                code, out, _ = self.run_queue(provider, [answer], **limit)
                self.assertEqual((code, self.sent, self.answered()), (0, 1, ["A"]))
                self.assertIn(reason, out)

    def test_answers_of_every_model_in_one_brief_count(self) -> None:
        self.add_briefs("A", "B", extra="fallback:\n  - second-model\n")
        cut = copy.deepcopy(GEMINI_ANSWER)
        cut["candidates"][0]["finishReason"] = "MAX_TOKENS"
        _, out, _ = self.run_queue("gemini", [cut, GEMINI_ANSWER], max_tokens_per_run=200)
        self.assertEqual((self.sent, self.answered()), (2, ["A"]))
        self.assertIn("used 200 tokens", out)

    def test_a_cut_off_answer_says_what_used_the_output_limit(self) -> None:
        gemini_cut = copy.deepcopy(GEMINI_ANSWER)
        gemini_cut["candidates"][0]["finishReason"] = "MAX_TOKENS"
        gemini_cut["usageMetadata"]["thoughtsTokenCount"] = 30
        grok_cut = {
            **GROK_ANSWER,
            "status": "incomplete",
            "incomplete_details": {"reason": "max_output_tokens"},
            "usage": {**GROK_ANSWER["usage"], "output_tokens_details": {"reasoning_tokens": 30}},
        }
        advice = "Lower `thinking` or raise `max_output_tokens` in the brief"
        cases = [
            ("gemini", gemini_cut, "MAX_TOKENS", " and used 30 tokens for thinking"),
            ("grok", grok_cut, "max_output_tokens", " and used 30 tokens for thinking"),
            ("gemini", without_usage(gemini_cut), "MAX_TOKENS", ""),
        ]
        for provider, answer, reason, thinking in cases:
            with self.subTest(provider=provider, thinking=thinking):
                self.setUp()
                self.add_briefs("A", extra="max_output_tokens: 50\n")
                code, out, err = self.run_queue(provider, [answer])
                self.assertEqual((code, self.answered()), (1, []))
                failed = json.loads((self.queue / "answers" / "A.failed.json").read_text(encoding="utf-8"))
                self.assertEqual(
                    failed["error"],
                    f"truncated answer (finish reason {reason}): "
                    f"it reached the output limit of 50 tokens{thinking}. {advice}",
                )
                self.assertIn(advice, out + err)

    def test_retries_count_what_a_broken_stream_reported(self) -> None:
        self.add_briefs("A", "B", extra="stream: true\n")
        half = {"candidates": [], "usageMetadata": {"totalTokenCount": 70}}
        broken = ApiError(503, "in the stream after 1 chunks: overloaded", partial=[half])
        _, out, _ = self.run_queue("gemini", [broken, broken, [GEMINI_ANSWER]], max_tokens_per_run=240)
        self.assertEqual((self.sent, self.answered()), (3, ["A"]))
        self.assertIn("used 240 tokens", out)

    def test_a_broken_stream_without_usage_is_not_free(self) -> None:
        self.add_briefs("A", "B", extra="stream: true\n")
        event = {"type": "response.created", "response": {"id": "r", "status": "in_progress", "usage": None}}
        broken = ApiError(0, "the stream ended after 1 chunks", partial=[event], busy=True)
        code, out, _ = self.run_queue("grok", [broken], max_tokens_per_run=1000)
        self.assertEqual((code, self.sent, self.answered()), (brief.BUSY, 1, []))
        self.assertIn("without a token count", out)

    def test_a_timeout_is_not_free(self) -> None:
        self.add_briefs("A", "B")
        code, out, _ = self.run_queue("gemini", [TimeoutError("timed out")], max_tokens_per_run=1000)
        self.assertEqual((code, self.sent), (brief.BUSY, 1))
        self.assertIn("1 more brief(s) wait for the next run: 1 request(s)", out)

    def test_an_http_error_without_an_answer_counts_as_zero(self) -> None:
        self.add_briefs("A", "B")
        busy = ApiError(429, "quota", retry_after=1.0, response=[{"error": {"message": "quota"}}])
        code, _, _ = self.run_queue("gemini", [busy, GEMINI_ANSWER, GEMINI_ANSWER], max_tokens_per_run=101)
        self.assertEqual((code, self.answered()), (0, ["A", "B"]))

    def test_an_adapter_that_cannot_read_the_answer_is_not_free(self) -> None:
        self.add_briefs("A", "B")
        with mock.patch.object(gemini, "render", side_effect=ValueError("unreadable answer")):
            code, out, err = self.run_queue("gemini", [GEMINI_ANSWER], max_tokens_per_run=1000)
        self.assertEqual((code, self.sent), (2, 1))
        self.assertIn("unreadable answer", err)
        self.assertIn("without a token count", out)

    def test_a_probe_is_not_free(self) -> None:
        (self.queue / "briefs" / "A.md").write_text("---\nmode: probe\n---\n", encoding="utf-8")
        self.add_briefs("B")
        result = ProbeResult("2026-01-01T00:00:00Z", [], [], "table\n", "table")
        with mock.patch.object(gemini.GeminiProvider, "probe", return_value=result):
            _, out, _ = self.run_queue("gemini", [], max_tokens_per_run=1000)
        self.assertEqual(self.answered(), ["A"])
        self.assertIn("without a token count", out)

    def test_a_cost_limit_refuses_a_provider_that_reports_no_cost(self) -> None:
        self.add_briefs("A", "B")
        code, _, err = self.run_queue("gemini", [], max_cost_usd=1.0)
        self.assertEqual((code, self.sent), (2, 0))
        self.assertIn("gemini does not report a cost", err)

    def test_command_line_wins_over_config(self) -> None:
        self.add_briefs("A", "B", "C")
        config = {"max_tokens_per_run": 100, "max_cost_usd": 0.2}
        (self.queue / "config.json").write_text(json.dumps(config), encoding="utf-8")
        _, out, _ = self.run_queue("grok", [GROK_ANSWER])
        self.assertEqual(self.answered(), ["A"])
        self.assertIn("its limit is 100", out)
        self.run_queue("grok", [GROK_ANSWER] * 2, max_tokens_per_run=5000, max_cost_usd=9.5)
        self.assertEqual(self.answered(), ["A", "B", "C"])

    def test_a_limit_never_sends_an_answered_brief_again(self) -> None:
        self.add_briefs("A")
        self.run_queue("gemini", [GEMINI_ANSWER])
        code, _, _ = self.run_queue("gemini", [], max_tokens_per_run=1)
        self.assertEqual((code, self.sent), (0, 1))

    def test_invalid_limits_end_with_exit_code_2(self) -> None:
        self.add_briefs("A")
        for option, value in (
            ("max_tokens_per_run", 0), ("max_tokens_per_run", -1), ("max_tokens_per_run", 1.5),
            ("max_tokens_per_run", True), ("max_cost_usd", 0.0), ("max_cost_usd", -0.1),
            ("max_cost_usd", float("nan")), ("max_cost_usd", float("inf")),
        ):
            with self.subTest(option=option, value=value):
                code, _, err = self.run_queue("grok", [], **{option: value})
                self.assertEqual((code, self.sent), (2, 0))
                self.assertIn(f"--{option.replace('_', '-')} must be a positive", err)

    def test_invalid_config_limits_end_with_exit_code_2(self) -> None:
        self.add_briefs("A")
        for option, value in (
            ("max_tokens_per_run", "0"), ("max_tokens_per_run", "null"), ("max_tokens_per_run", "10.0"),
            ("max_tokens_per_run", '"100"'), ("max_cost_usd", "true"), ("max_cost_usd", "NaN"),
            ("max_cost_usd", "1" + "0" * 400), ("max_cost_usd", "-1"),
        ):
            with self.subTest(option=option, value=value[:10]):
                config = self.queue / "config.json"
                config.write_text(f'{{"{option}": {value}}}', encoding="utf-8")
                with self.assertRaisesRegex(BriefError, f"'{option}' must be a positive"):
                    brief.load_config(config)
                self.assertEqual(self.run_queue("grok", [])[0], 2)

    def test_command_line_options_reach_the_run(self) -> None:
        with mock.patch.object(brief, "run_queue", return_value=0) as run:
            cli.main(["brief", "run", "--max-tokens-per-run", "5000", "--max-cost-usd", "0.25"])
        self.assertEqual(run.call_args.kwargs["max_tokens_per_run"], 5000)
        self.assertEqual(run.call_args.kwargs["max_cost_usd"], 0.25)
        for arguments in (["--max-tokens-per-run", "many"], ["--max-cost-usd", "cheap"]):
            with self.subTest(arguments=arguments), redirect_stderr(StringIO()):
                with self.assertRaises(SystemExit) as stop:
                    cli.main(["brief", "run", *arguments])
                self.assertEqual(stop.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
