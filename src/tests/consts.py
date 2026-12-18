import json

from mlpa.core.classes import AuthorizedChatRequest, ChatRequest

TEST_USER_ID = "test-user-id"
TEST_KEY_ID_B64 = "dGVzdC1rZXktaWQ="
TEST_FXA_TOKEN = "test-fxa-token"
TEST_BUNDLE_ID = "com.test.bundle"

SAMPLE_REQUEST = AuthorizedChatRequest(
    user="test-user-123:ai",
    service_type="ai",
    purpose="chat",
    model="test-model",
    messages=[{"role": "user", "content": "Hello"}],
    temperature=0.7,
    top_p=0.9,
    max_completion_tokens=150,
)

MOCK_MODEL_NAME = "mock"

SAMPLE_CHAT_REQUEST = ChatRequest(
    model=MOCK_MODEL_NAME,
    messages=[{"role": "user", "content": "Hello"}],
    temperature=0.7,
    top_p=0.9,
    max_completion_tokens=150,
)

SUCCESSFUL_CHAT_RESPONSE = {
    "id": "2834283423498234",
    "created": 1750000000,
    "model": "test-model",
    "object": "chat.completion",
    "choices": [
        {
            "finish_reason": "stop",
            "index": 0,
            "message": {
                "content": "I'd be happy to help with that! (mocked)",
                "role": "assistant",
            },
        }
    ],
    "usage": {"completion_tokens": 27, "prompt_tokens": 18, "total_tokens": 45},
}

MOCK_CHAT_RESPONSE = {
    "choices": [{"message": {"content": "mock completion response"}}],
    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    "model": "mock",
}

MOCK_SEARCH_RESPONSE = {
    "results": [
        {
            "title": "mock search response",
            "url": "https://example.com",
            "snippet": "mock search response",
        }
    ],
}

MOCK_STREAMING_CHUNKS = [
    'data: {"choices":[{"delta":{"content":"mock token 1"}}]}\n\n',
    'data: {"choices":[{"delta":{"content":"mock token 2"}}]}\n\n',
    "data: [DONE]\n\n",
]

MOCK_JWKS_RESPONSE = {
    "keys": [
        {"kty": "RSA", "kid": "test-key-id", "use": "sig", "n": "test-n", "e": "AQAB"}
    ]
}

MOCK_FXA_USER_DATA = {
    "user": TEST_USER_ID,
    "client_id": "test-client-id",
    "scope": ["profile:uid"],
    "generation": 1,
    "profile_changed_at": 1234567890,
}

MOCK_LITELLM_GLOBAL_BUDGET_ERROR_TEXT = json.dumps(
    {
        "error": {
            "message": "ExceededBudget: User=default_user_id over budget. Spend=9.1e-05, Budget=1e-05",
            "type": "budget_exceeded",
            "code": "400",
        }
    }
)

# Shape of a prod LiteLLM 500 wrapping an Exa 503: the Exa body is a
# JSON-escaped string inside LiteLLM's `error.message`.
LITELLM_WRAPPED_EXA_OVERLOADED_TEXT = json.dumps(
    {
        "error": {
            "message": (
                "litellm.APIConnectionError: Exa_aiException - "
                '{"requestId":"abc123","error":"Exa is temporarily over capacity. '
                'Please retry with exponential backoff.","tag":"SERVICE_OVERLOADED"}'
                "No fallback model group found for original model_group=exa-search"
            ),
            "type": None,
            "param": None,
            "code": "500",
        }
    }
)

# Shape of a LiteLLM 503 for the `exa` answer model: Exa's status is kept and
# its body is a Python repr inside `error.message`.
LITELLM_EXA_ANSWER_OVERLOADED_TEXT = json.dumps(
    {
        "error": {
            "message": (
                "litellm.ServiceUnavailableError: ServiceUnavailableError: "
                "OpenAIException - Error code: 503 - {'requestId': 'abc123', "
                "'error': 'Exa is temporarily over capacity.', "
                "'tag': 'SERVICE_OVERLOADED'}. Received Model Group=exa"
            ),
            "type": None,
            "param": None,
            "code": "503",
        }
    }
)
