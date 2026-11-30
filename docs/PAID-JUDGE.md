# Run a paid text judge

An autonomous run can use GPT-4.1-mini through the OpenAI endpoint on Titus's personal OpenRouter account. Each expense runs one text completion and saves the provider's response and its reported dollar cost.

## Deployment

The versioned judge profile selects the permitted model, provider, context and output limits, and maximum text-token prices. Every request checks that profile against the public model endpoint. Update the profile and its tests together when changing the judge. [Judge profile](../config/openrouter-judge.json)

The operator selects the approved personal `OPENROUTER_API_KEY` through the existing secret launcher. Check the billing settings of that account once before exporting `RESEARCHER_OPENROUTER_TEXT_ONLY_ACCOUNT=1` in the launch environment. The selected route must use shared OpenRouter credits and public endpoint prices, with no private endpoint, external provider key (BYOK), or enforced paid plugin. Remove the declaration and verify again if the account, key, or settings change. The public endpoint lookup checks rates and token limits. Only the account owner can verify the account-specific settings. [OpenRouter plugin defaults](https://github.com/OpenRouterTeam/docs/blob/main/guides/features/plugins.mdx) and [provider routing](https://openrouter.ai/docs/guides/routing/provider-selection)

The inference key can read its remaining credit and budget through `GET /api/v1/key`. OpenRouter charges when the request finishes and its in-flight estimate excludes plugin and fixed fees. Its `stop_server_tools_when` cost threshold is checked after a server-tool turn has incurred the cost. Neither control verifies account plugin settings or supplies a whole-request dollar limit. [Credit and budget limits](https://github.com/OpenRouterTeam/docs/blob/main/api_reference/limits.mdx) and [server-tool cost condition](https://github.com/OpenRouterTeam/typescript-sdk/blob/main/docs/models/stopservertoolswhenmaxcost.mdx)

## One experiment item

Place these two files in the run directory. Replace the script path with the absolute path from the same Researcher checkout as the expense runner.

`judge-001.json` configures the model call. The output must be a fresh filename in the same directory.

```json
{
  "model": "openai/gpt-4.1-mini",
  "messages": [
    {"role": "system", "content": "Classify the item as round or square. Reply with one word."},
    {"role": "user", "content": "A coin"}
  ],
  "max_completion_tokens": 128,
  "output": "judge-001-response.json"
}
```

`expense-001.json` gives the ledger a unique operation ID and dollar reservation.

```json
{
  "id": "judge-001",
  "service": "personal OpenRouter text judge",
  "max_usd": "0.45",
  "argv": ["python3", "/path/to/researcher/scripts/paid_judge.py", "judge-001.json"]
}
```

Run `python3 /path/to/researcher/scripts/experiment_spend.py RUN_DIR run RUN_DIR/expense-001.json`. Read the label from `choices[0].message.content` in the saved response. Use a distinct operation ID and output file for each item.

The provider route must accept at most $0.40 per million input tokens, $1.60 per million output tokens and zero fixed fee. For 128 output tokens the reservation must cover $0.4192352, including all 1,047,576 tokens of possible input and message framing. A short request releases the unused reservation when OpenRouter reports its actual `usage.cost`. This bound depends on the deployment settings above. [GPT-4.1-mini limits](https://developers.openai.com/api/docs/models/gpt-4.1-mini), [public endpoint metadata](https://openrouter.ai/api/v1/models/openai/gpt-4.1-mini/endpoints), and [usage accounting](https://openrouter.ai/docs/cookbook/administration/usage-accounting)

A failure before submission records zero spend. A lost response or missing final cost leaves the reservation in place for reconciliation against provider activity. A truncated answer, unexpected tool use or wrong model fails the job and records any known charge. Check the original operation and its saved response before deciding whether another call is needed.
