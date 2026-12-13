"""
News fetcher and OpenRouter AI quote generator tailored for 20-25 yo (Global News).
- Pulls top 25 global stories from Google News RSS.
- Filters out hyper-local American news in favour of globally resonant stories
  (Big Tech, AI, global economy, pop culture, internet trends).
- Uses few-shot user/assistant message turns for reliable output on small free models.
- Enforces Structured JSON Output via json_schema strict mode: {"chosen_story": "...", "quote": "..."}
- Hard cap: 70 characters (fits safely on Snapchat caption bar on all screen sizes).
"""

import json
import logging
import os
import random
import re
import time
import xml.etree.ElementTree as ET
from pathlib import Path
import requests

logger = logging.getLogger("snap-bot")

GOOGLE_NEWS_RSS = "https://news.google.com/rss?hl=en-US&gl=US&ceid=US:en"

# Ordered list of RSS feeds: Google News primary, then independent global/tech fallbacks
# so a Google 429 rate-limit does not abort the bot run.
RSS_FEEDS = [
    GOOGLE_NEWS_RSS,
    "https://feeds.bbci.co.uk/news/world/rss.xml",
    "https://feeds.bbci.co.uk/news/technology/rss.xml",
    "https://www.theguardian.com/world/rss",
    "https://feeds.npr.org/1001/rss.xml",
]

_RSS_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

_NEWS_CACHE_FILE = Path(__file__).resolve().parent / ".news_cache.json"
_DEFAULT_CACHE_TTL_SEC = 14400  # 4 hours


def _read_news_cache(max_age_sec: int | None) -> list[str] | None:
    """Return cached headlines if present (and within max_age_sec when specified)."""
    if not _NEWS_CACHE_FILE.exists():
        return None
    try:
        payload = json.loads(_NEWS_CACHE_FILE.read_text(encoding="utf-8"))
        headlines = payload.get("headlines")
        ts = float(payload.get("timestamp", 0))
        if not isinstance(headlines, list) or not headlines:
            return None
        if max_age_sec is not None and (time.time() - ts) > max_age_sec:
            return None
        return [str(h) for h in headlines if h]
    except Exception as e:
        logger.debug(f"Could not read news cache: {e}")
        return None


def _write_news_cache(headlines: list[str], source: str) -> None:
    """Persist fetched headlines locally to reduce repeated RSS requests."""
    try:
        payload = {
            "timestamp": time.time(),
            "source": source,
            "headlines": headlines,
        }
        _NEWS_CACHE_FILE.write_text(json.dumps(payload), encoding="utf-8")
    except OSError as e:
        logger.debug(f"Could not write news cache: {e}")


def _parse_rss_headlines(xml_bytes: bytes, count: int, strip_source_suffix: bool) -> list[str]:
    """Extract up to `count` unique headlines from RSS XML bytes."""
    root = ET.fromstring(xml_bytes)
    headlines: list[str] = []
    for item in root.findall(".//item")[:count]:
        title_node = item.find("title")
        if title_node is not None and title_node.text:
            raw_title = title_node.text.strip()
            clean_title = raw_title.rsplit(" - ", 1)[0].strip() if strip_source_suffix else raw_title
            if clean_title and clean_title not in headlines:
                headlines.append(clean_title)
    return headlines


def _fetch_rss_feed(url: str, count: int, max_retries: int = 2) -> list[str]:
    """Fetch and parse a single RSS feed, retrying briefly on HTTP 429 / 5xx."""
    is_google = "news.google.com" in url
    for attempt in range(1, max_retries + 1):
        resp = requests.get(url, headers=_RSS_HEADERS, timeout=12)
        if resp.status_code == 429 or resp.status_code >= 500:
            retry_after_raw = resp.headers.get("Retry-After", "").strip()
            if retry_after_raw.isdigit() and int(retry_after_raw) > 15:
                raise RuntimeError(
                    f"HTTP {resp.status_code} from {url} (Retry-After={retry_after_raw}s; skipping)"
                )
            if attempt == max_retries:
                raise RuntimeError(f"HTTP {resp.status_code} from {url} after {max_retries} attempts")
            delay = int(retry_after_raw) if retry_after_raw.isdigit() else (2 * attempt + random.uniform(0.5, 1.5))
            logger.warning(f"RSS {url} returned HTTP {resp.status_code}; retrying in {delay:.1f}s...")
            time.sleep(delay)
            continue

        resp.raise_for_status()
        return _parse_rss_headlines(resp.content, count=count, strip_source_suffix=is_google)

    return []


def fetch_top_news(count: int = 25, cache_ttl_sec: int = _DEFAULT_CACHE_TTL_SEC) -> list[str]:
    """Fetch top headlines (up to `count`) with caching, 429 backoff, and fallback RSS feeds."""
    cached = _read_news_cache(max_age_sec=cache_ttl_sec)
    if cached:
        logger.info(f"Using {len(cached[:count])} cached headlines (TTL {cache_ttl_sec}s).")
        return cached[:count]

    errors: list[str] = []
    for url in RSS_FEEDS:
        try:
            headlines = _fetch_rss_feed(url, count=count)
            if headlines:
                logger.info(f"Fetched {len(headlines)} global headlines from {url} (target: up to {count}).")
                _write_news_cache(headlines, source=url)
                return headlines
            errors.append(f"{url}: empty feed")
        except Exception as e:
            logger.warning(f"Failed to fetch RSS from {url}: {e}")
            errors.append(f"{url}: {e}")

    stale = _read_news_cache(max_age_sec=None)
    if stale:
        logger.warning(f"All RSS feeds failed; falling back to stale cached headlines ({len(stale[:count])}).")
        return stale[:count]

    raise RuntimeError(f"Failed to fetch news headlines from all RSS feeds: {'; '.join(errors)}")


def generate_news_quote(
    api_key: str = "",
    model: str = "openrouter/free",
    headlines: list[str] = None,
) -> str:
    """
    Call OpenRouter with Few-Shot Examples and Structured JSON Output.
    Picks globally relatable stories (avoiding hyper-local US niches).
    Outputs a complete caption strictly <= 80 characters.
    """
    if not api_key:
        api_key = os.getenv("OPENROUTER_API_KEY", "").strip()

    if not api_key:
        raise ValueError(
            "OpenRouter API key is required but missing! Please set 'openrouter_api_key' "
            "in config.json or set the OPENROUTER_API_KEY environment variable."
        )

    if not headlines:
        headlines = fetch_top_news(count=25)

    news_text = "\n".join(f"{i+1}. {h}" for i, h in enumerate(headlines))

    # System prompt: role + rules only. No examples here — those go as message turns below.
    system_instruction = (
        "You are a witty 22-year-old writing a daily Snapchat caption for urban friends "
        "in India aged 20-25 who follow global tech, AI, and internet culture.\n\n"
        "RULES:\n"
        "- Choose the single most globally resonant story: tech/AI breakthroughs, "
        "viral internet moments, absurd world news, or relatable work struggles.\n"
        "- Skip hyper-local American stories: obscure US comedians, state-level bills, college sports.\n"
        "- Write a punchy one-liner: sarcastic, self-aware, or mildly absurd.\n"
        "- Quote must be 45–75 characters. No emojis. No quotation marks. Full sentence.\n"
        "- Respond with ONLY a valid JSON object with keys \"chosen_story\" and \"quote\"."
    )

    # Few-shot examples as real user/assistant turns — far more effective than
    # inline text examples for small free-tier models.
    few_shot_messages = [
        {
            "role": "user",
            "content": "News: Microsoft Teams suffers global outage affecting millions",
        },
        {
            "role": "assistant",
            "content": '{"chosen_story": "Microsoft Teams Outage", "quote": "Teams crashed and nobody in corporate knows how to work"}',
        },
        {
            "role": "user",
            "content": "News: AI model scores 98 percent on medical licensing exam",
        },
        {
            "role": "assistant",
            "content": '{"chosen_story": "AI Passes Medical Exam", "quote": "AI becoming a doctor while I still Google if colds need rest"}',
        },
        {
            "role": "user",
            "content": "News: Crypto market drops 15 percent in overnight flash crash",
        },
        {
            "role": "assistant",
            "content": '{"chosen_story": "Crypto Flash Crash", "quote": "Portfolio down 15 percent, instant noodles are back on the menu"}',
        },
    ]

    user_prompt = (
        f"Today's top {len(headlines)} global news stories:\n{news_text}\n\n"
        "Pick the single best story and write your Gen Z Snapchat caption."
    )

    # Strict JSON schema: OpenRouter enforces the shape, so we can parse
    # the content directly with json.loads - no regex needed.
    _QUOTE_SCHEMA = {
        "type": "json_schema",
        "json_schema": {
            "name": "snap_quote",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": {
                    "chosen_story": {
                        "type": "string",
                        "description": "Short title of the chosen news story (3-8 words)",
                    },
                    "quote": {
                        "type": "string",
                        "description": (
                            "Witty Gen Z one-liner reaction, 45-75 characters, "
                            "no emojis, no quotation marks, full coherent sentence"
                        ),
                    },
                },
                "required": ["chosen_story", "quote"],
                "additionalProperties": False,
            },
        },
    }

    max_attempts = 3
    last_error: str | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            resp = requests.post(
                "https://openrouter.ai/api/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": model,
                    "messages": [
                        {"role": "system", "content": system_instruction},
                        *few_shot_messages,
                        {"role": "user", "content": user_prompt},
                    ],
                    "response_format": _QUOTE_SCHEMA,
                    "provider": {"require_parameters": True},
                    "plugins": [{"id": "response-healing"}],
                    # High token budget so reasoning/thinking models finish their
                    # chain-of-thought and still have room to emit the full JSON.
                    "max_tokens": 4096,
                    "temperature": 0.7,
                },
                timeout=45,
            )

            if resp.status_code != 200:
                raise RuntimeError(
                    f"OpenRouter API returned HTTP {resp.status_code}: {resp.text}"
                )

            data = resp.json()
            logger.debug(f"OpenRouter raw response: {data}")

            choices = data.get("choices", [])
            if not choices:
                raise RuntimeError(f"No choices in OpenRouter response: {data}")

            choice = choices[0]
            msg = choice.get("message", {})
            finish_reason = choice.get("finish_reason")
            used_model = data.get("model", model)
            raw_text = (msg.get("content") or "").strip()
            if not raw_text:
                has_reasoning = bool(msg.get("reasoning") or msg.get("reasoning_content"))
                last_error = (
                    f"empty content (model={used_model}, finish_reason={finish_reason}, "
                    f"has_reasoning={has_reasoning})"
                )
                logger.warning(
                    f"Attempt {attempt}/{max_attempts}: {last_error}, retrying..."
                )
                if attempt < max_attempts:
                    time.sleep(1.5 * attempt + random.uniform(0.2, 0.8))
                continue

            # With json_schema strict mode + require_parameters the content IS the JSON object.
            try:
                parsed = json.loads(raw_text)
            except json.JSONDecodeError as je:
                raise RuntimeError(
                    f"OpenRouter returned non-JSON despite json_schema mode "
                    f"(model={used_model}, finish_reason={finish_reason}): {je} | raw: {raw_text}"
                ) from je

            if not isinstance(parsed, dict):
                raise RuntimeError(
                    f"OpenRouter returned non-object JSON (model={used_model}): {parsed!r}"
                )

            chosen_story = str(parsed.get("chosen_story", "")).strip()
            caption = str(parsed.get("quote", "")).strip()

            if not caption:
                raise RuntimeError(f"'quote' key missing or empty in response: {parsed}")

            # Validate that the caption is a real sentence (reject accidental stubs)
            if len(caption) < 20:
                raise RuntimeError(
                    f"Generated caption is too short (got {caption!r}). Full response: {parsed}"
                )

            # Clean any quotes, asterisks, formatting artifacts
            cleaned_caption = caption.strip("\"'`*# \n\r")
            # Hard cap at 75 chars — safe for Snapchat caption bar on all screen sizes
            final_quote = cleaned_caption[:75].strip()

            if chosen_story:
                logger.info(f"Chosen News Story: \"{chosen_story}\"")
            logger.info(f"Generated Gen Z Quote ({len(final_quote)} chars): \"{final_quote}\"")

            return final_quote

        except Exception as e:
            last_error = str(e)
            logger.error(f"OpenRouter API call failed (attempt {attempt}/{max_attempts}): {e}")
            if attempt == max_attempts:
                raise RuntimeError(f"OpenRouter generation failed after {max_attempts} attempts: {e}") from e
            logger.warning(f"Retrying ({attempt}/{max_attempts})...")
            time.sleep(1.5 * attempt + random.uniform(0.2, 0.8))

    raise RuntimeError(
        f"OpenRouter returned empty content after {max_attempts} attempts"
        + (f" ({last_error})" if last_error else "")
    )


def sanitize_for_adb(text: str) -> str:
    """
    Sanitize text for 'adb shell input text':
    - Expands contractions so words aren't dropped (we're -> were, that's -> thats)
    - Replaces spaces with '%s'
    - Strips shell-breaking characters
    """
    contractions = {
        r"\bwe're\b": "were",
        r"\bthat's\b": "thats",
        r"\bit's\b": "its",
        r"\bdon't\b": "dont",
        r"\bcan't\b": "cant",
        r"\bwon't\b": "wont",
        r"\bi'm\b": "im",
        r"\byou're\b": "youre",
        r"\bthey're\b": "theyre",
        r"\bthere's\b": "theres",
    }
    cleaned = text
    for pattern, repl in contractions.items():
        cleaned = re.sub(pattern, repl, cleaned, flags=re.IGNORECASE)

    # Remove remaining quotes
    cleaned = cleaned.replace("'", "").replace('"', "")
    # Keep safe chars
    safe_chars = re.sub(r"[^a-zA-Z0-9\s.,!?-]", "", cleaned)
    words = safe_chars.split()
    return "%s".join(words)
