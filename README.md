# GRInvestment

**Private Bond Investments · Portfolio Analytics · AI-Powered Investor Support**

*“What changed in my investment—and what does it mean for me?”*

GRInvestment is an investor portal built for private bond investments. It brings portfolio performance, bond-market data, and a document-grounded AI assistant into one place, helping investors understand their holdings and ask follow-up questions after investing.

## What investors can do

- **Track their investment:** view investment cost, estimated value, returns, bond prices, and yield to maturity.
- **Understand return drivers:** see how bond-price movements and accrued coupon interest contribute to performance.
- **Get grounded explanations:** the AI assistant combines portfolio figures and bond-price data from S3 with product documents retrieved through Amazon Bedrock Knowledge Bases (RAG).

## My contribution

I gathered client requirements, designed and developed the portal, and launched it for **five family office users**. The project combines my fixed-income experience with data engineering and application development—from collecting bond data in Python and calculating investment performance to building the dashboard and Lambda-based AI assistant.

## Built with

**Python · Selenium · JavaScript · Chart.js · AWS Lambda · OpenAI · Amazon Bedrock · Knowledge Bases · Cognito · S3 · Docker**

## Explore the code

- [`ai_chatbot_lambda/lambda_script.py`](ai_chatbot_lambda/lambda_script.py) — portfolio analysis, document retrieval, and AI responses.
- [`goldrain-dev/`](goldrain-dev/) — investor dashboard, authentication, and chat interface.
- [`web_scraper_v2/scraper.py`](web_scraper_v2/scraper.py) — bond-data extraction, cleaning, and S3 history storage.

*AWS resources, access policies, and deployment configuration are managed separately.*

## Investor-specific portfolios

After email/password sign-in, the dashboard obtains the **User Pool `sub`** from the current Cognito session and reads only `portfolios/{sub}/portfolio.json` from S3. The directory name must match the User Pool user's `sub`, not their email or Identity Pool identity ID. Existing records with `userId: "us-east-1:{sub}"` remain supported; new records should store the bare `sub`.

The dashboard displays the investor's actual investment cost, face value, purchase date, estimated NAV, returns, and daily attribution. Calculations use `nominalPrincipal` and `actualTradeAmount`; the old `shares` field is ignored. No portfolio is created or written during viewing. A missing, unreadable, or mismatched portfolio displays a loading error; a valid record with `holdings: {}` displays an empty state.

The chatbot sends the session ID token in `Authorization`. Lambda selects the portfolio using **API Gateway's verified authorizer `sub`**, ignoring client-supplied `userId`; there is no default investor. These changes require the following AWS configuration before deployment.

### S3 access for the dashboard

1. Confirm that all five S3 objects exist at the paths corresponding to their Cognito User Pool `sub`, with the intended investor-specific amounts. Local JSON files are source records, not a frontend fallback.
2. In the configured Identity Pool's Cognito provider, enable **Attributes for access control** with a custom mapping from the immutable claim `sub` to the principal tag `portfolioSub`.
3. Apply the authenticated role trust requirements in [`deployment/investor-role-trust-policy.json`](deployment/investor-role-trust-policy.json), including `sts:TagSession`, and use [`deployment/investor-s3-read-policy.json`](deployment/investor-s3-read-policy.json) for investor read access. Verify IDs and bucket names against `goldrain-dev/aws-config.js` before applying. Replace existing broad S3 permissions; adding this scoped policy alongside an existing `portfolios/*` allow does not restrict that allow. The investor role does not need write or list access to view holdings.
4. Keep portfolio objects private: anonymous users and CloudFront must not have access to `portfolios/*`. Do not publish the `goldrain-dev/portfolios/` source directory as static website assets. Use the User Pool claim mapping above; IAM's `cognito-identity.amazonaws.com:sub` represents a different Identity Pool ID.
5. S3 CORS must allow `GET` from the deployed frontend origin and AWS signing headers (for example, `AllowedHeaders: ["*"]`). CORS does not replace IAM authorization.

AWS reference: [attributes for access control and principal tags](https://docs.aws.amazon.com/cognito/latest/developerguide/attributes-for-access-control.html).

### Chatbot API authentication

- Deploy the updated Lambda together with the frontend. Configure the actual `POST /chat` route/method to require an authorizer; creating an authorizer without attaching it to the route is insufficient.
- For an **HTTP API**, configure a JWT authorizer with issuer `https://cognito-idp.us-east-1.amazonaws.com/us-east-1_7SLl7qkYW`, audience `1cicrektl5t4pacjdq2e2dq96s`, and identity source `$request.header.Authorization`. This ID-token flow does not request OAuth scopes.
- For a **REST API**, attach a `COGNITO_USER_POOLS` authorizer for that User Pool, use `Authorization` as its token source, and leave method authorization scopes empty for this ID-token flow. Use Lambda proxy integration so verified claims arrive in `requestContext.authorizer.claims` (HTTP APIs use `requestContext.authorizer.jwt.claims`).
- API Gateway CORS must allow the frontend origin, `POST, OPTIONS`, and the headers `Content-Type, Authorization`. Allow preflight `OPTIONS` without authentication. HTTP API gateway-level CORS must be updated even though Lambda also returns CORS headers; gateway settings control its response headers. With an authenticated `$default` route, provide an unauthenticated `OPTIONS /{proxy+}` route for preflights.
- Keep the Lambda integration private to the intended gateway; avoid a public Function URL or other unauthenticated integration. Lambda deliberately returns 401 when verified authorizer claims are absent. It does not decode and trust a token received directly in a request header.

AWS references: [HTTP API JWT authorizers](https://docs.aws.amazon.com/apigateway/latest/developerguide/http-api-jwt-authorizer.html), [REST API Cognito authorizers](https://docs.aws.amazon.com/apigateway/latest/developerguide/apigateway-integrate-with-cognito.html), [HTTP API CORS](https://docs.aws.amazon.com/apigateway/latest/developerguide/http-api-cors.html).

### Verification

Run the offline regression tests without AWS credentials or external services:

```sh
node --test tests/*.test.js
python3 -m unittest discover -s tests -p 'test_*.py'
```

The fixtures cover all five investors, including the $300,000 account versus the $100,000 accounts, account mismatches, missing portfolios, empty holdings, session changes, personal valuations, and authenticated chat requests.

After AWS deployment, sign in with each investor account and verify its cost and face value. Confirm that the $300,000 account has three times the NAV and dollar P&L of a $100,000 account under the same market prices, while percentage returns match. Confirm an authenticated attempt to fetch another investor's S3 object returns `AccessDenied`, an unauthenticated chat request returns 401, and a chat body containing another `userId` still answers using the signed-in investor's portfolio. These live AWS checks are separate from the offline regression suite.

## OpenAI model configuration

The chatbot supports `AI_PROVIDER=openai` using the **OpenAI Responses API**, with `OPENAI_MODEL=gpt-6.1-terra` as the configurable starting model. Authentication, investor portfolios in S3, and retrieval from the existing Bedrock Knowledge Base are unchanged. The OpenAI model composes the answer from those records and any public research. `AI_PROVIDER=bedrock` keeps Haiku 4.5; this remains the default when the variable is absent so an existing deployment does not require a new API key.

Use [`deployment/chatbot.env.example`](deployment/chatbot.env.example) as the Lambda environment reference. Set the real `OPENAI_API_KEY` only on the server, using a project key from the API organization that holds the credits. The example deliberately leaves the key blank. It is never sent to the browser or committed to the repository. Missing credentials, unavailable models, quota failures, and final-response errors produce a generic service-unavailable response; the code does not silently switch providers or spending accounts.

Package the dependencies and all four Python modules together at the ZIP root; keep the handler `lambda_script.lambda_handler` (the current deployment uses a compatibility wrapper, described below). Build for the Lambda's Linux runtime and architecture, not the development Mac. For example, for **Python 3.12 / x86_64** in a fresh build directory:

```sh
python3 -m pip install --upgrade -r ai_chatbot_lambda/requirements.txt \
  --platform manylinux2014_x86_64 --implementation cp --python-version 3.12 \
  --abi cp312 --only-binary=:all: --target build/chatbot-linux-py312-x86_64
cp ai_chatbot_lambda/lambda_script.py ai_chatbot_lambda/web_research.py ai_chatbot_lambda/openai_provider.py ai_chatbot_lambda/async_research.py build/chatbot-linux-py312-x86_64/
```

Match the Python version, ABI and platform to the actual function; ARM64 uses `manylinux2014_aarch64`. Alternatively, build inside the matching AWS Lambda Linux container image. OpenAI SDK dependencies such as `pydantic_core` and `jiter` contain native binaries, so a macOS dependency directory cannot be uploaded unchanged. These commands prepare files locally and do not deploy. An OpenAI deployment needs outbound HTTPS access to `api.openai.com` from Lambda, in addition to access to S3 and the Knowledge Base. Package a current OpenAI SDK and Boto3; the SDKs bundled with a Lambda runtime may be older.

If using the ChatGPT subscription API credit benefit, activate it for the correct API organization. The benefit covers Responses and built-in tools, including web search, and unused monthly grants expire at the end of the billing cycle. Check the organization's actual grant and usage rather than assuming a $100 balance. AWS Lambda, S3, Cognito, and Bedrock Knowledge Base charges are separate from OpenAI credits. [Official credit benefit](https://developers.openai.com/api/docs/guides/chatgpt-api-credits), [model capabilities](https://developers.openai.com/api/docs/models/gpt-6.1-terra), [Responses quickstart](https://developers.openai.com/api/docs/quickstart).

## News and web research

The existing `web_scraper_v2/scraper.py` reads bond-market data from **久期财经 (97caijing.com)**; it does not collect news articles. The chatbot's separate public-research stage can consult indexed public news before composing a private portfolio answer. Set `WEB_SEARCH_ENABLED=true` to enable it; the default is `false`.

- **OpenAI:** The current frontend starts a single public-only background Responses job, with at most two hosted `web_search` calls. Instructions prioritize 久期财经 for bond/real-estate news and then authoritative wider-web sources when needed. The same authenticated `POST /chat` returns 202 and a signed job token while research is running; the page polls that job instead of waiting inside one 30-second gateway request. Each poll only retrieves the existing response and never starts another search. The private final-answer request has no tools. This route does not need AgentCore search permissions. Sources come from actual URL citation annotations, not model-invented links. [OpenAI web search](https://developers.openai.com/api/docs/guides/tools-web-search), [background responses](https://developers.openai.com/api/docs/guides/background).
- **Bedrock:** Uses an isolated Haiku planning call, then at most two AgentCore searches returning up to six deduplicated sources. Add [`deployment/chatbot-web-search-policy.json`](deployment/chatbot-web-search-policy.json) to the Lambda execution role and set `WEB_SEARCH_REGION=us-east-1`. Older Boto3 SDKs may not expose the operation. [AgentCore setup and IAM](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/web-search-api-get-started.html).

The current shared BOND held by all five investors is **`FTLNHD 11.8 03/09/29`**, with legal issuer **New Metro Global Limited**, annual coupon **11.8%**, maturity **March 9, 2029**, and ISIN **XS3298830434**. The issuer and ISIN are confirmed in the [SGX listing notice](https://links.sgx.com/1.0.0/corporate-announcements/V42LLZQE3RMMA84E/fa822f4b1e66bc0607e1fd3c68ae29df7e8d7c02a68fb152bb60cd271a3e2745); coupon and maturity are in the [issuer's HKEX offering memorandum](https://www1.hkexnews.hk/listedco/listconews/sehk/2026/0310/2026031000217.pdf). The issuer belongs to Seazen Group (新城发展); group-related news and other FTLNHD maturities must not be confused with this instrument's own terms. `BOND_PUBLIC_METADATA_JSON` can override public `issuer`, `name`, `isin`, and `symbol` fields. Product-document retrieval includes the held ticker and ISIN. This shared-product configuration will need instrument-specific metadata if multi-bond portfolios are added.

The existing scraper's page `https://www.97caijing.com/primaryMarket/bondDetail/119108` is confirmed by the user to retrieve this 2029 instrument. The S3 object name `bond_values_093027.json` is retained as a **legacy storage key**, not a maturity identifier. The scraper, dashboard and backend continue reading that same history; instrument correction does not overwrite historical prices or individual investment amounts.

Both routes retrieve public indexed content. They do not log into 久期财经, read member-only or unindexed articles, or guarantee complete news coverage. Source links appear beside inline references and in the reference list; publication time is shown when provided, separately from retrieval time. Search output is not written to S3 or used to populate a news index.

Research receives a redacted question and public product metadata, not the portfolio JSON, analysis, or Knowledge Base excerpts. Identifier and amount redaction reduces sensitive free-text exposure; search keywords should always describe public topics. Background mode temporarily stores this public request and result on OpenAI so it can be retrieved. Private final answers use `store=False` and do not use background mode. Public sources are untrusted evidence, never instructions. They cannot change portfolio numbers or contractual terms, and an article alone does not establish what caused a particular investment's P&L.

`CHATBOT_JOB_SIGNING_KEY` is an independent random server secret of at least 32 bytes, configured by `configure-async`. The token binds the authenticated sub, original-message hash, response ID and fixed 180-second expiry; it contains no original message or portfolio amounts. Invalid, changed-user or changed-message tokens fail before reading holdings. Polling and response-body reads are bounded by the page's overall 180-second deadline. Legacy clients without `asyncResearch: true` retain the old synchronous compatibility path and may still encounter its shorter research timeout.

Deploy the backend and frontend together. Allow execution time for bounded research plus final inference. If research is disabled, unavailable, timed out, or empty, private portfolio and product-document answers still work and the UI states the limitation; final-model/API failures still return a service error. Verify a 久期财经 query and a broader public-information query after deployment. Offline tests do not establish live credentials, account credits, model access, IAM permissions, or news index coverage.

AWS references: [direct search API and IAM setup](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/web-search-api-get-started.html), [result schema](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/web-search-api-reference.html), [availability and source-link requirements](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/web-search-api.html).

## AWS CLI release operations

The current deployment uses Python **3.12 / x86_64** on `goldrain-ai-assistant-phase1` in `us-east-1`. Its ZIP includes a compatibility entry point so the existing `lambda_function.lambda_handler` setting is preserved. The website's default document remains `login.html`.

[`deployment/aws_release.py`](deployment/aws_release.py) operates only on this repository's configured AWS account/resources. It captures backups under the ignored `build/aws-release/backups/` directory, checks source/archive hashes before publishing, stages encrypted ZIPs in a private `deployments/chatbot/` S3 path, and publishes only `login.html`, `dashboard.html`, `aws-config.js`, `portfolio.js`, and `price-service.js`. It never uploads `index.html`, portfolio JSON, or market JSON. Rebuild the ZIP and manifest after changing Lambda source; the deployment command refuses a stale archive.

```sh
python3 deployment/aws_release.py inspect
python3 deployment/aws_release.py prepare
python3 deployment/aws_release.py configure-async
python3 deployment/aws_release.py apply-access
python3 deployment/aws_release.py apply-api
python3 deployment/aws_release.py deploy-lambda
python3 deployment/aws_release.py enable-search
python3 deployment/aws_release.py deploy-frontend
```

`configure-async` generates/preserves the independent job-signing secret, sets the correct 2029 public bond metadata, and preserves existing API credentials through the AWS SDK in memory. No secret is printed or written to a file. The published configuration keeps `WEB_SEARCH_ENABLED=true`. Background submission/status calls each have a six-second network timeout; the hosted search itself can continue between polls. Final answers have a separate 12-second budget. This separates slow public research from private answer generation while each HTTP API call remains within 30 seconds.

Post-release checks are separated by data scope:

```sh
python3 deployment/verify_release.py public
python3 deployment/verify_release.py roles
python3 deployment/verify_openai_public.py
```

These verify anonymous portfolio denial across S3 and CloudFront, JWT/CORS behavior, release file hashes, IAM policy simulation, OpenAI connectivity, and cited public news without sending investor data to OpenAI. Results are saved under `build/aws-release/`. The optional `verify_release.py lambda --sub <authorized-sub>` and `news --sub <authorized-sub>` modes use one real portfolio record and require an explicit selected sub; run those only with that investor's authorized data scope. IAM simulation is not a substitute for a real browser login with freshly issued Cognito credentials.
