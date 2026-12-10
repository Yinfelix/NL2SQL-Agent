import unittest
from unittest.mock import patch

import httpx
from openai import APIStatusError, APITimeoutError

from nl2sql_agent.core.llm_client import OpenAICompatibleLLM


class LLMClientTestCase(unittest.TestCase):
    def test_request_errors_do_not_expose_provider_payloads(self) -> None:
        secret = "test-sensitive-token"
        request = httpx.Request("POST", "https://api.example.com/v1")
        errors = (
            APIStatusError(
                f"echo {secret}",
                response=httpx.Response(401, request=request),
                body={"error": secret},
            ),
            APITimeoutError(request=request),
            RuntimeError(f"echo {secret}"),
        )
        llm = OpenAICompatibleLLM(secret, "https://api.example.com/v1", "test-model")
        for error in errors:
            with self.subTest(error_type=type(error).__name__):
                with patch.object(llm.client.chat.completions, "create", side_effect=error):
                    result = llm.chat_with_diagnostics("system", "question")
                self.assertEqual(result.failure_type, "request_error")
                self.assertTrue(result.failure_message)
                self.assertNotIn(secret, result.failure_message)
