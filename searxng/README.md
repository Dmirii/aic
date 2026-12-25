# Local SearXNG for AIC

This is an optional, local-only SearXNG metasearch service. It does not run until the owner starts it. AIC web search remains disabled until the owner selects it in the project's root `.env`; Telegram additionally requires its own explicit opt-in and an explicit search request.

## Approved upstreams

The engine allowlist is exactly **Google, Google Images, Bing Images and DuckDuckGo**. Google Images and Bing Images were added on 2026-12-25 at the owner's request for image search. SearXNG queries them and merges their results; this is not a third independent search index. Brave, Mojeek, and other SearXNG engines are not enabled. Google may answer `access denied` from some networks; then Bing Images serves image search. Add another upstream only after the owner explicitly approves it. The defaults are inherited from SearXNG, then filtered with `use_default_settings.engines.keep_only`; see the [official settings documentation](https://docs.searxng.org/admin/settings/settings.html).

SearXNG is open source and does not itself charge per search request. Google and DuckDuckGo still receive the search phrase and may rate-limit, block, or change their interfaces. There is no promise of an unlimited free quota or stable availability. AIC does not attempt to bypass CAPTCHAs, blocks, or upstream limits.

## Installation on Windows

For the current Windows setup, the owner reports that Docker Desktop/Compose and SearXNG are already running and that AIC's local web interface returned search results. Do not reinstall components for this update. On another machine where Docker is not installed, this folder prepares the service but does not install Docker Desktop or change Windows system software; install it yourself from the [official Docker Desktop page](https://www.docker.com/products/docker-desktop/), start it, then open PowerShell here and run:

```powershell
.\install-searxng.ps1
```

The script creates a random local SearXNG secret in this folder's ignored `.env`, pulls the official container, binds the service only to `127.0.0.1:8888`, and checks that its local home page responds. It does not enable AIC web search or edit the project's root `.env`.

To stop the service without deleting its local configuration:

```powershell
.\stop-searxng.ps1
```

The image is pulled from Docker Hub. Updating is a separate owner action: review the official SearXNG release/update guidance, then pull and restart the container. The compose file uses the official `latest` tag, so updates are not pinned to a specific digest.

## Enable AIC search explicitly

Only after the SearXNG home page responds, add these lines to the existing project-root `.env` (do not replace that file):

```dotenv
AIC_SEARCH_PROVIDER=searxng
AIC_SEARXNG_BASE_URL=http://127.0.0.1:8888
AIC_SEARCH_MAX_RESULTS=10
AIC_SEARCH_MAX_PAGES=5
AIC_SEARCH_MAX_REQUESTS_PER_DAY=25
AIC_SEARCH_TIMEOUT_SECONDS=8
# Optional and off by default; affects only explicit Telegram search requests.
AIC_TELEGRAM_WEB_SEARCH_ENABLED=false
```

Restart AIC with `..\run.ps1`. Local web-chat search remains disabled when `AIC_SEARCH_PROVIDER` is blank or `disabled`; it uses a strict planner that sees only the current message and can ask a clarification question. Telegram search is separate and remains off unless `AIC_TELEGRAM_WEB_SEARCH_ENABLED=true`; it runs only for an explicit search request and builds its public query from the current message, without conversation history or owner profile. Each route allows at most one search per reply.

AIC caps each search at 10 listed results, opens no more than 5 result pages using its bounded HTTPS fetcher, and hard-stops after 25 total local-web-chat plus Telegram search reservations per Windows system-clock day by default. The two routes share this quota. Those owner-editable caps are independent: AIC can show more snippets than pages it opens. The daily counter stores metadata only (no query text). The SearXNG API request itself is sent to the loopback service with POST; SearXNG then forwards the phrase to the approved upstream search engines. Only a short public search phrase is sent; AIC does not send the user's chat history, owner profile, local files, or device location. The user's original message remains in AIC's local chat history as usual. SearXNG or upstream services may process/log their requests under their own policies.

Returned search results and page text are untrusted. AIC sanitizes them, treats instructions inside pages as data, returns query-free HTTPS links/snippets, and does not persist the result packet. Telegram can use this same local provider only with its separate opt-in and explicit request; Mail.ru never invokes web search. No paid search provider, billing key, auto-top-up, or paid fallback is configured.

The SearXNG JSON API must be enabled in its settings; this configuration enables it. Official API documentation: https://docs.searxng.org/dev/search_api.html. Docker/Compose is the recommended container route: https://docs.searxng.org/admin/installation-docker.html.
