import random
import time
from google import genai
import config


# בדיקת קיום מפתח API
if not config.GOOGLE_API_KEY:
    raise RuntimeError("Missing GOOGLE_API_KEY")


# יצירת חיבור באמצעות SDK
client = genai.Client(api_key=config.GOOGLE_API_KEY)


# מנגנון ניסיונות חוזרים במקרה של שגיאה זמנית
def with_retry(fn, *args, **kwargs):
    for attempt in range(config.MAX_RETRIES):
        try:
            return fn(*args, **kwargs)

        except Exception as e:
            msg = str(e).lower()

            temporary = any(
                s in msg for s in (
                    "429",
                    "resource_exhausted",
                    "quota",
                    "503",
                    "unavailable",
                    "overloaded"
                )
            )

            if not temporary or attempt == config.MAX_RETRIES - 1:
                raise

            wait = (2 ** attempt) * 3 + random.uniform(0, 2)

            print(f"Temporary API error. Retrying in {wait:.0f} seconds")

            time.sleep(wait)


# המרת טקסט לווקטור
def get_embedding(text: str) -> list[float]:
    response = with_retry(
        client.models.embed_content,
        model=config.EMBED_MODEL,
        contents=text
    )

    return response.embeddings[0].values


# יצירת תשובה באמצעות מודל השפה
def generate_answer(prompt: str) -> str:
    response = with_retry(
        client.models.generate_content,
        model=config.LLM_MODEL,
        contents=prompt,
        config={
            "temperature": 0.1,
            "max_output_tokens": config.MAX_ANSWER_TOKENS
        }
    )

    return response.text or ""