"""AI coach: the client of an OpenAI-compatible model (Responses API, Chat Completions or Azure OpenAI v1; ai_coach in
config.py). It writes a text from the facts in coach_brief.py and the prompts in prompts/ (common.txt + system.txt), in every
language of the page in one call. No validator and no template: when the service fails, times out or the daily cost
cap is reached, there is no text and the page says the AI coach is not available right now.
"""
import asyncio
import datetime
import json
import logging
import os
import random
import re
import time
from pathlib import Path

import aiohttp

from . import constants as C
from .coach_brief import brief, finish

log = logging.getLogger("coach")
APP = Path(__file__).resolve().parent.parent
MOVE_NUMBER = re.compile(r"(?<!\w)\d+\.+\s?[KQRBNOa-h]")  # texts name moves without numbers (coach_brief G1); a match is logged


HR_NOTE = ('For Croatian ("hr"): the sides are "Bijeli" and "Crni", declined as nouns (Bijelog, Bijelom, '
           'Crnoga/Crnog, Crnom); the possessive is "Bijelog"/"Crnog" (never "Bijelijev"). Write natural Croatian '
           'sentences with the same content, not word-for-word translations.\n')


def read_secret(name):
    if os.environ.get(name):
        return os.environ[name]
    p = APP / "secrets.env"
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            k, _, v = line.partition("=")
            if k.strip() == name and v.strip():
                return v.strip().strip('"').strip("'")
    return None


def stage(lang):
    """Where a coach text is kept in a position's analysis: coach (English), coach_<lang> (other languages)."""
    return "coach" if lang == "en" else f"coach_{lang}"


class Coach:
    def __init__(self, cfg):
        c = cfg["ai_coach"]
        self.model = c.get("model", "gpt-6.2-sol")
        self.url = c.get("url", "https://api.openai.com/v1/chat/completions")
        self.cap = float(c.get("daily_cap_usd", 10))
        self.price_in, self.price_out = C.LLM_PRICES.get(self.model, next(iter(C.LLM_PRICES.values())))
        # Azure OpenAI (v1 API, model = deployment name, header api-key) or OpenAI directly (Authorization: Bearer)
        self.azure = ".azure.com" in self.url
        self.key = read_secret("AZURE_OPENAI_API_KEY" if self.azure else "OPENAI_API_KEY")
        ev = cfg["event"]
        common = (APP / "prompts" / "common.txt").read_text(encoding="utf-8").rstrip() + "\n"
        for k, v in (("{event_name}", ev["name"]), ("{event_kind}", ev["kind"]), ("{audience}", ev["audience"])):
            common = common.replace(k, v)
        self.system = common + (APP / "prompts" / "system.txt").read_text(encoding="utf-8")
        self.langs = cfg.get("_ai_language") or {}  # interface language code -> language the texts are written in
        self.page_langs = list(cfg.get("_langs") or ["en"])
        self.session = None
        self.spent = {}  # date -> usd
        self.stats = {"done": 0, "errors": 0, "over_cap": 0}
        # load tests only: HUMANBOARD_FAKE_AI_S=3.3 answers every call after that many seconds, with a placeholder
        # text and no cost (no request leaves the machine)
        self.fake = float(os.environ.get("HUMANBOARD_FAKE_AI_S") or 0) or None
        if self.fake:
            log.warning("fake AI coach: placeholder texts after %.1f s, nothing is sent", self.fake)
        elif not self.key:
            log.warning("API key missing (secrets.env): the AI coach is not available")

    def today_spent(self):
        return self.spent.get(datetime.date.today().isoformat(), 0.0)

    def available(self):
        return bool(self.key or self.fake) and self.today_spent() < self.cap

    def out_langs(self):
        """Languages each text is written in, in one call: English first, then the page's other languages."""
        return ["en"] + [c for c in self.page_langs if c != "en" and c in self.langs]

    def with_langs(self, system):
        """The prompt plus the answer format: one JSON object with the English text and faithful translations, so
        the languages cannot contradict each other (and the facts are sent once)."""
        others = [c for c in self.out_langs() if c != "en"]
        keys = ", ".join(['"en" (English)'] + [f'"{c}" ({self.langs[c]}, a faithful translation of the English '
                                               'text: same facts, same order, same moves)' for c in others])
        return (system.rstrip() + f"\n\nAnswer with a JSON object only, with these keys: {keys}. Write the English "
                "text first. Keep the moves exactly as given, in standard algebraic notation with English piece "
                "letters (Nf3, Bxe5, O-O). In every language, use the everyday chess words of that language and "
                "write the names of the sides (White, Black) with a capital letter.\n"
                + (HR_NOTE if "hr" in others else ""))

    def split(self, text):
        """{lang: text} from the model's JSON answer (a plain-text answer counts as English)."""
        s = text.strip()
        if s.startswith("```"):
            s = s.strip("`").removeprefix("json").strip()
        try:
            d = json.loads(s)
        except json.JSONDecodeError:
            return {"en": text.strip()}
        if not isinstance(d, dict):
            return {"en": text.strip()}
        return {k: str(v).strip() for k, v in d.items() if k in self.out_langs() and str(v).strip()}

    async def call(self, user, system=None):
        """One request (Responses API when the url ends in /responses, else Chat Completions): (text, usd)."""
        if self.fake:
            await asyncio.sleep(self.fake * random.uniform(0.6, 1.0))
            return json.dumps({c: f"[placeholder text, {len(user)} characters of facts]" for c in self.out_langs()}), 0.0
        if self.session is None:
            self.session = aiohttp.ClientSession()
        system = self.with_langs(system or self.system)
        user += "\n\nAnswer with the JSON object described in the instructions."  # JSON mode wants "json" in the input
        responses = self.url.rstrip("/").endswith("/responses")
        if responses:
            body = {"model": self.model, "instructions": system, "input": user, "max_output_tokens": C.LLM_MAX_TOKENS,
                    "text": {"format": {"type": "json_object"}}, "reasoning": {"effort": C.LLM_EFFORT}}
        else:
            body = {"model": self.model, "messages": [{"role": "system", "content": system},
                                                      {"role": "user", "content": user}],
                    "max_completion_tokens": C.LLM_MAX_TOKENS, "response_format": {"type": "json_object"},
                    "reasoning_effort": C.LLM_EFFORT}
        headers = {"api-key": self.key} if self.azure else {"Authorization": f"Bearer {self.key}"}
        async with self.session.post(self.url, json=body, headers=headers,
                                     timeout=aiohttp.ClientTimeout(total=C.LLM_TIMEOUT_S)) as r:
            data = await r.json(content_type=None)
            if r.status != 200:
                raise RuntimeError(f"HTTP {r.status}: {json.dumps(data)[:300]}")
        u = data.get("usage", {})
        tin = u.get("input_tokens", u.get("prompt_tokens", 0))
        tout = u.get("output_tokens", u.get("completion_tokens", 0))
        cost = tin * self.price_in / 1e6 + tout * self.price_out / 1e6
        day = datetime.date.today().isoformat()
        self.spent[day] = self.spent.get(day, 0.0) + cost
        if responses:
            text = data.get("output_text") or "".join(
                c.get("text", "") for item in data.get("output", []) if item.get("type") == "message"
                for c in item.get("content", []) if c.get("type") == "output_text")
        else:
            text = data["choices"][0]["message"]["content"] or ""
        text = text.strip()
        if not text:
            raise RuntimeError(f"empty answer (status {data.get('status')}, usage {u})")
        log.info("model call %d+%d tokens, $%.5f", tin, tout, cost)
        return text, cost

    async def write(self, g, ply, a, ai):
        """The coach text of position ply of game g in every language: {lang: {text, form, ms, usd?, standing?}}
        (form: coach_brief.FORMS, for the page; usd and standing in the English entry), or None when the AI coach is not
        available (no key, the daily cap reached, the call failed)."""
        if not self.key and not self.fake:
            return None
        if self.today_spent() >= self.cap:
            self.stats["over_cap"] += 1
            return None
        t0 = time.time()
        b = brief(g, ply, a, ai)
        try:
            text, cost = await self.call(b["text"])
        except Exception as e:
            self.stats["errors"] += 1
            log.warning("model call failed: %s", e)
            return None
        self.stats["done"] += 1
        ms = round((time.time() - t0) * 1000)
        out = {}
        for lang, s in finish(self.split(text), b["icon"]).items():
            out[lang] = {"text": s, "form": b["form"], "ms": ms}
            if lang == "en":
                out[lang]["usd"] = round(cost, 5)
                if b["standing"]:
                    out[lang]["standing"] = b["standing"]  # standing memory (coach_brief.summary_lines)
                if b.get("said"):
                    out[lang]["said"] = b["said"]  # what the text says (coach_brief G6)
            if MOVE_NUMBER.search(s):
                log.warning("coach text %s ply %d (%s) names a move with its number: %s", g.key, ply, lang, s)
        return out

    def status(self):
        return {**self.stats, "model": self.model, "spent_today_usd": round(self.today_spent(), 3), "cap_usd": self.cap,
                "key": bool(self.key), **({"fake_s": self.fake} if self.fake else {})}
