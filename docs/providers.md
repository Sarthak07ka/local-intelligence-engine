# Model providers

The CLI uses no cloud provider by default. A run requires an explicit model selection. Local Ollama sources remain on the configured loopback daemon. For explicit hosted use, supply `--remote-config PATH` and keep the credential in an environment variable referenced by the configuration. The hosted adapter sends selected source files, the repair objective, and failure output to the provider. Read the provider's billing and data policy before enabling it.

Example JSON values are illustrative. Obtain the model name, compatible output mode and current rate from the provider. One dollar is 1,000,000 microusd.

```json
{
  "provider": "openrouter",
  "model": "YOUR_PROVIDER_MODEL_ID",
  "token_env": "OPENROUTER_API_KEY",
  "allow_source_upload": true,
  "allow_paid": false,
  "input_microusd_per_million": 0,
  "output_microusd_per_million": 0,
  "budget_microusd": 0,
  "context_limit": 32000,
  "output_limit": 4096
}
```

Set zero rates only for models you have verified are free. Non-zero rates require `allow_paid: true` and a positive budget. The runtime reserves a conservative estimate from the configured rates and input size before each request. It records provider-reported token usage when present. The preflight limit depends on supplied prices and model behavior, and cannot replace account-level spending controls. Hosted calls have no automatic fallback. Recover an interrupted hosted run with a local adapter.

Provider protocols and available modes vary by model. The adapter uses non-streaming Chat Completions for OpenAI, OpenRouter, NVIDIA NIM, Gemini's compatibility endpoint and custom HTTPS endpoints. Use `provider: compatible` and the user-authorized `base_url` for a custom endpoint. Anthropic uses Messages with a forced structured proposal tool. These adapters have mocked contract tests. Live hosted requests, streaming, model discovery and provider health monitoring have yet to be verified or implemented as applicable.

## Official references

- [OpenAI Chat Completions](https://platform.openai.com/docs/api-reference/chat/create)
- [OpenRouter API overview](https://openrouter.ai/docs/api/reference/overview)
- [NVIDIA NIM API reference](https://docs.nvidia.com/nim/large-language-models/latest/api-reference.html)
- [Gemini OpenAI compatibility](https://ai.google.dev/gemini-api/docs/openai)
- [Anthropic Messages API](https://platform.claude.com/docs/en/api/messages/create)
- [Ollama generate](https://docs.ollama.com/api/generate) and [local/cloud configuration](https://docs.ollama.com/faq)
