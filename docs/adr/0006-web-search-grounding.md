# 0006. Web search grounding for the personal assistant

Status: accepted (2026-09-27). The owner answered both open questions: backend is a self-hosted
SearXNG instance; ship now as a standalone item (WI-3.16), not folded into the future WI-4.3 tool
framework.

## Context

Neither pillar can look anything up today. The contact pillar has one external-data precedent,
`weather_service.py`: a regex pre-filter (`is_weather_query`) decides whether to call Open-Meteo (no
key needed), and the result is injected as a plain-text fact block that the reply prompt is told to
use and not embellish. The assistant pillar has no such block yet and no web access of any kind.

`docs/assistant/IMPLEMENTATION_SPEC.md` already names web search as part of **Phase 4** (WI-4.1
Tool registry, WI-4.2 Consent Gate, WI-4.3 first read-only tools including web search and URL
fetch), deliberately deferred "after M1 is used for a few weeks" and scoped for *owner-approved,
general-purpose tool calls* (of which search is only one). That is the right home for search as an
autonomous, consent-gated action the assistant decides to take on its own. It is not a requirement
for a narrower, nearer-term feature: grounding a reply in fresh facts the *owner explicitly asked
for* ("что нового про..." / "сколько стоит..." / "когда выходит..."), the same shape as weather
today. This ADR is only about that narrower feature and the backend it would call; it does not
replace or pre-empt the Phase 4 tool framework, and reuses none of its consent machinery because a
directly-asked, directly-answered lookup is not the kind of unprompted action Consent Gate exists to
guard.

## Options for the search backend

Researched 2026-09-27; pricing and limits change, so re-check before committing spend.

**A. Ollama's hosted Web Search API** (`POST https://ollama.com/api/web_search`, plus
`/api/web_fetch` to retrieve one URL's cleaned content). This is a call to Ollama's own cloud
service, not something the local model does by itself — it needs a separate free Ollama account
and API key, independent of the local `qwen2.5:14b`/`bge-m3` install. Free tier is included; exact
rate limits are not published (reports describe session/weekly caps); higher limits need a paid
Ollama Cloud plan. Results: up to 10 `{title, url, content}` items per call.
[docs.ollama.com/capabilities/web-search](https://docs.ollama.com/capabilities/web-search),
[ollama.com/blog/web-search](https://ollama.com/blog/web-search).

**B. Self-hosted SearXNG.** An open-source metasearch engine that aggregates results from other
engines (Google, Bing, Brave, DuckDuckGo, ...) by querying them itself, not via their official
APIs — so an individual upstream engine can break or get blocked independently of SearXNG. Runs in
Docker next to Redis (Redis backs its rate limiter); the JSON API is **off by default** and must be
turned on in `settings.yml` (`formats: [html, json]`) or `?format=json` 403s. No API key, no
per-query cost, nothing leaves the owner's own server.
[docs.searxng.org/admin/installation-docker.html](https://docs.searxng.org/admin/installation-docker.html).

**C. Tavily.** A commercial search API built specifically for LLM/RAG use: returns already-cleaned
page content rather than raw result HTML. Free: 1,000 credits/month, no card required (a basic
search costs 1 credit); paid from $30/month for 4,000 credits, or pay-as-you-go at $0.008/credit.
For one owner's personal use, the free allowance is very likely enough.
[docs.tavily.com/documentation/api-credits](https://docs.tavily.com/documentation/api-credits).

**D. Brave Search API.** Its free tier was removed in February 2026; the account now gets $5 of
monthly credits (roughly 1,000 queries) before metered billing kicks in at about $4-5 per 1,000
queries. No longer meaningfully free; not recommended over Tavily's larger free allowance for this
exact use case.
[costbench.com/software/ai-search-apis/brave-search-api](https://costbench.com/software/ai-search-apis/brave-search-api/).

**E. An unofficial DuckDuckGo scraper** (e.g. the `duckduckgo-search` package). DuckDuckGo publishes
no search API; every such package scrapes the HTML result page, which its Terms of Service
prohibit, and DuckDuckGo actively rate-limits and CAPTCHA-walls automated traffic. Not recommended
for anything meant to work reliably.
[link.sc/blog/duckduckgo-search-api-guide](https://link.sc/blog/duckduckgo-search-api-guide).

## Recommendation

Design the service behind one small interface (`async def search(query) -> list[SearchResult]`,
`SearchResult(title, url, snippet)`), so the backend is a config choice, not a rewrite. Then, in
order of fit for this project:

1. **Self-hosted SearXNG**, if the owner wants to keep this fully in-house like the rest of the
   stack (local LLM, local embeddings): zero marginal cost, no query ever leaves the owner's own
   server, but it is one more Docker service on the VPS to run and occasionally notice when an
   upstream engine breaks.
2. **Tavily**, if the owner would rather add zero infrastructure and accept that queries go to a
   third party built for exactly this purpose: simplest integration, output already shaped for an
   LLM prompt, free allowance comfortably covers one personal user.
3. Ollama's own Web Search API is a reasonable middle ground (one less vendor to trust, since the
   owner already trusts Ollama for inference) but its rate limits are undocumented, so it is a
   secondary choice rather than the default.
4. Brave and DuckDuckGo scraping: not recommended (no longer free; against ToS, respectively).

## Shape of the feature, regardless of backend

- A cheap deterministic pre-filter first (a small keyword/pattern set, the same idea as
  `is_weather_query`), so ordinary chat never triggers a network call. A model-based classifier
  (the `assistant_memory_filter` / `assistant_task_extractor` pattern: cheap rule first, model only
  on doubt) is worth adding later if the keyword filter proves too blunt, not in a first version.
- One new context block in `assistant_context.py` (candidate placement: between directives and
  memory), carrying the fetched snippets and their source URLs, with an explicit rule alongside
  `CAPABILITY_RULES` that the assistant must say what it found and cite the URL, and — matching the
  existing "never claim an action you did not perform" rule — must not imply it searched when the
  pre-filter did not fire.
- The reply must show the source URL(s), so the owner can check them.
- Offline eval coverage mirrors `memory_filter`: the deterministic pre-filter's yes/no decisions are
  testable without network access and go in the assistant eval gate; the live network call is
  exercised manually (or against a recorded fixture), the same way LLM providers are `ping`-checked
  rather than gated in CI.
- A new data flow worth naming for WI-3.10 (export/delete) once this ships: the owner's own words
  (the query) leave the server to whichever backend is chosen, unless that backend is self-hosted.

## Decision (2026-09-27)

Self-hosted SearXNG, as a standalone WI-3.16 starting now. HelloMate talks to it as an HTTP
client over a configured base URL (`SEARXNG_BASE_URL`, the same shape as `LLM_BASE_URL` /
`WEATHER`'s keyless setup) and does not manage the SearXNG/Redis containers itself; the owner runs
them on their own infrastructure (kept out of this repository per the privacy rule), the same
split of responsibility as the local Ollama server today.

## Deployment (owner-run; no real host/IP in this repo)

SearXNG is its own, independent Docker Compose project — not part of this repository, the same
relationship the bot already has with its local Ollama server. Steps (adjust paths/names to your
box):

1. `mkdir -p /opt/searxng/searxng`
2. `/opt/searxng/docker-compose.yml`:
   ```yaml
   services:
     searxng:
       image: searxng/searxng:latest
       container_name: searxng
       volumes:
         - ./searxng:/etc/searxng:rw
       environment:
         - SEARXNG_BASE_URL=http://searxng:8080/
       restart: unless-stopped
       networks:
         - hellomate_default   # the network your HelloMate compose project already created;
                                 # confirm the exact name with `docker network ls`
   networks:
     hellomate_default:
       external: true
   ```
   No host port is published: SearXNG is reachable only from containers on that same network
   (i.e. from the bot container), never from the internet.
3. First run so the image writes its default `settings.yml` into the mounted volume, then stop:
   `cd /opt/searxng && docker compose up -d && sleep 5 && docker compose down`
4. Append to `searxng/settings.yml` (`use_default_settings` is already `true` in the generated
   file, so this only overrides what's listed):
   ```yaml
   server:
     secret_key: "GENERATE-YOUR-OWN-RANDOM-VALUE"   # e.g. `openssl rand -hex 32`
     limiter: false        # fine for a single trusted internal caller behind no public port
     image_proxy: false
   search:
     formats:
       - html
       - json
   ```
5. `docker compose up -d`, then verify from the same network:
   `docker run --rm --network hellomate_default curlimages/curl -s "http://searxng:8080/search?q=test&format=json"`
   — a JSON body (not HTML, not an error) means it works.
6. Set `SEARXNG_BASE_URL=http://searxng:8080` in the bot's `.env` and redeploy the bot so it
   joins/uses that value (see `.env.example`); do this together with deploying the code from
   WI-3.16, not before, so the container isn't restarted for a setting nothing reads yet.

## Consequences

- Whichever backend is chosen, it is a new place the owner's own words can leave the server (or a
  new Docker service to operate, for the self-hosted option) — worth a line in whatever privacy
  notes ship with WI-3.10.
- This does not replace Phase 4's tool framework: WI-4.3 remains the future home for the assistant
  *deciding on its own* to search as one of several consent-gated actions; this ADR only covers a
  direct, owner-asked lookup answered the same turn.
