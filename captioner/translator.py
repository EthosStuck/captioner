"""Machine translation fallback for subtitles using DeepL."""

import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import List, Optional

logger = logging.getLogger(__name__)


class DeepLTranslator:
    """Translate SRT subtitle files using the DeepL API."""

    def __init__(
        self,
        api_key: str,
        api_url: Optional[str] = None,
        batch_size: int = 50,
    ):
        self.api_key = api_key
        self.batch_size = batch_size

        if api_url:
            self.api_url = api_url
        elif ":fx" in api_key:
            # DeepL free API keys historically end with ":fx"
            self.api_url = "https://api-free.deepl.com/v2/translate"
        elif api_key.lower().startswith("free-"):
            self.api_url = "https://api-free.deepl.com/v2/translate"
        else:
            # Pro keys default to the pro endpoint
            self.api_url = "https://api.deepl.com/v2/translate"

    def translate_srt(
        self,
        input_path: Path,
        output_path: Path,
        source_lang: str = "EN",
        target_lang: str = "ZH",
    ) -> None:
        """Translate an SRT file while preserving timings."""
        text = input_path.read_text(encoding="utf-8-sig")
        subs = list(__import__("srt").parse(text))
        if not subs:
            output_path.write_text(text, encoding="utf-8")
            return

        contents = [sub.content for sub in subs]
        translated = self._translate_texts(contents, source_lang, target_lang)
        for sub, new_content in zip(subs, translated):
            sub.content = new_content

        output_path.write_text(__import__("srt").compose(subs), encoding="utf-8")

    def _translate_texts(
        self,
        texts: List[str],
        source_lang: str,
        target_lang: str,
    ) -> List[str]:
        """Translate a list of subtitle texts in batches."""
        results: List[str] = []
        for i in range(0, len(texts), self.batch_size):
            chunk = texts[i : i + self.batch_size]
            results.extend(self._translate_chunk(chunk, source_lang, target_lang))
            if i + self.batch_size < len(texts):
                time.sleep(0.2)
        return results

    def _translate_chunk(
        self,
        chunk: List[str],
        source_lang: str,
        target_lang: str,
    ) -> List[str]:
        """Send one batched request to DeepL and return the translated texts."""
        data = {
            "source_lang": source_lang,
            "target_lang": target_lang,
            "preserve_formatting": "1",
            "tag_handling": "html",
            "text": chunk,
        }

        encoded = urllib.parse.urlencode(data, doseq=True).encode("utf-8")
        request = urllib.request.Request(
            self.api_url,
            data=encoded,
            headers={
                "Authorization": f"DeepL-Auth-Key {self.api_key}",
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": "captioner",
            },
            method="POST",
        )

        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                resp = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="ignore")
            raise RuntimeError(f"DeepL API error {e.code}: {body}") from e

        translations = resp.get("translations", [])
        if len(translations) != len(chunk):
            raise RuntimeError(
                f"DeepL returned {len(translations)} translations for {len(chunk)} texts"
            )

        return [t.get("text", "") for t in translations]
