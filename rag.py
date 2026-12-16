from dataclasses import dataclass, field

import chromadb
import config

from hebrew_bm25 import HebrewBM25
from models import get_embedding, generate_answer


# הנחיה להרחבת שאלות קצרות
EXPAND_PROMPT = """
תחום המסמכים: """ + config.DOMAIN + """

יש לנסח מחדש את שאלת המשתמש כשאלת חיפוש
מלאה וברורה בעברית.

כללים:

1. יש לשמור על המשמעות המקורית של השאלה.
2. אם קיים מונח מקצועי באנגלית יש להוסיף אותו
   בסוגריים, רק אם אינו מופיע כבר בשאלה.
3. אין לענות על השאלה.
4. יש להחזיר שאלה אחת בלבד.
5. אם השאלה מובנת אך אינה קשורה לתחום המסמכים,
   יש להחזיר אותה ללא שינוי.
6. יש להחזיר UNCLEAR רק כאשר השאלה חסרת משמעות
   או שלא ניתן להבין את כוונת המשתמש.
7. שאלה מחוץ לתחום אינה נחשבת לשאלה לא מובנת.

שאלה מקורית:
{question}

שאלה מורחבת:
"""

# הנחיה לטיפול בשאלות המשך
CONDENSE_PROMPT = """
תחום המסמכים: """ + config.DOMAIN + """

יש לנסח את שאלת ההמשך כשאלה עצמאית ומלאה
בהתבסס על היסטוריית השיחה.

אם מדובר בנושא חדש יש לשמור על משמעות השאלה.
אם קיים מונח מקצועי באנגלית יש להוסיף אותו בסוגריים.

אם השאלה אינה מובנת יש להחזיר UNCLEAR בלבד.

אין לענות על השאלה.

היסטוריית השיחה:
{history}

שאלת המשך:
{question}

שאלה עצמאית:
"""


# הנחיה ליצירת התשובה הסופית
ANSWER_PROMPT = """
תחום המסמכים: """ + config.DOMAIN + """

יש לפעול לפי הכללים הבאים:

1. יש לענות רק על סמך המידע שבקטעי המסמכים.
2. אסור להמציא מידע או להשתמש בידע כללי.
3. אם קיים מידע חלקי יש לענות רק על החלק שנמצא.
4. אם אין מידע מתאים יש להחזיר בדיוק את ההודעה:
""" + config.NOT_FOUND + """
5. יש לענות בעברית בצורה ברורה וקצרה.
6. אין לציין שמות מסמכים או מספרי קטעים.
7. יש להעתיק פקודות Git בדיוק כפי שהן מופיעות במסמכים.
8. פקודות רצופות יוצגו בבלוק קוד אחד.
9. יש להציג תהליכים לפי סדר השלבים המקורי.
10. היסטוריית השיחה משמשת להבנת ההקשר בלבד.
11. בשאלות המשך אין לחזור על שלבים שכבר הוסברו.
12. יש לציין פעם אחת אם קיימים ערכי דוגמה הדורשים החלפה.

היסטוריית השיחה:
{history}

קטעים מתוך המסמכים:
{context}

שאלת המשתמש:
{question}

שאלת החיפוש:
{search_query}

תשובה:
"""


NOT_FOUND = config.NOT_FOUND


# מבנה התשובה המוחזרת לממשק המשתמש
@dataclass
class Answer:
    text: str
    search_query: str
    expanded: bool
    sources: list = field(default_factory=list)


# המחלקה המרכזית של מערכת ה-RAG
class OrgBot:

    def __init__(self):

        # התחברות למסד הנתונים הווקטורי
        client = chromadb.PersistentClient(
            path=config.CHROMA_PATH
        )

        try:
            self.collection = client.get_collection(
                config.COLLECTION_NAME
            )

        except Exception as e:
            raise RuntimeError(
                "לא נמצא אינדקס. יש להריץ python ingest.py"
            ) from e

        # טעינת המסמכים והמטא-דאטה
        data = self.collection.get(
            include=["documents", "metadatas"]
        )

        if not data["ids"]:
            raise RuntimeError("האינדקס ריק")

        # שמירת הקטעים במילון לפי מזהה
        self.docs = {
            doc_id: (text, metadata or {})
            for doc_id, text, metadata in zip(
                data["ids"],
                data["documents"],
                data["metadatas"]
            )
        }

        # בניית מנגנון החיפוש המילולי
        self.bm25 = HebrewBM25(
            list(self.docs),
            [text for text, _ in self.docs.values()]
        )

        # שמירת מיקום כל קטע במסמך המקורי
        self.position = {}

        for doc_id, (_, meta) in self.docs.items():

            if meta.get("chunk_index") is not None:

                key = (
                    meta.get("file_path"),
                    int(meta["chunk_index"])
                )

                self.position[key] = doc_id


    # הוספת קטעים שכנים
    def with_neighbors(self, hits):

        if config.NEIGHBORS <= 0 or not self.position:
            return hits

        ids = []

        for doc_id, _, meta in hits:

            idx = meta.get("chunk_index")
            file_path = meta.get("file_path")

            if idx is None:
                if doc_id not in ids:
                    ids.append(doc_id)
                continue

            for offset in range(
                -config.NEIGHBORS,
                config.NEIGHBORS + 1
            ):

                neighbor_id = self.position.get(
                    (file_path, int(idx) + offset)
                )

                if neighbor_id and neighbor_id not in ids:
                    ids.append(neighbor_id)

        # שמירת סדר הרלוונטיות של הקבצים
        file_rank = {}

        for doc_id in ids:

            file_path = self.docs[doc_id][1].get(
                "file_path"
            )

            file_rank.setdefault(
                file_path,
                len(file_rank)
            )

        # סידור הקטעים לפי מיקומם במסמך
        ids.sort(
            key=lambda doc_id: (
                file_rank[
                    self.docs[doc_id][1].get("file_path")
                ],
                int(
                    self.docs[doc_id][1].get(
                        "chunk_index", 0
                    )
                )
            )
        )

        return [
            (doc_id, *self.docs[doc_id])
            for doc_id in ids
        ]


    # הכנת היסטוריית השיחה
    @staticmethod
    def format_history(history):

        if not history:
            return "(אין היסטוריית שיחה)"

        lines = []

        for question, answer in history[
            -config.HISTORY_TURNS:
        ]:

            short_answer = answer[
                :config.HISTORY_ANSWER_CHARS
            ]

            if len(answer) > config.HISTORY_ANSWER_CHARS:
                short_answer += "..."

            lines.append(
                f"משתמש: {question}\nבוט: {short_answer}"
            )

        return "\n\n".join(lines)


    # חילוץ השורה הראשונה מתשובת המודל
    @staticmethod
    def _first_line(response, fallback):

        text = response.strip()

        if not text:
            return fallback

        return text.splitlines()[0].strip() or fallback


    # הרחבת שאלות קצרות ושאלות המשך
    def expand_question(self, question, history=None):

        # כאשר קיימת היסטוריית שיחה
        if history:

            prompt = CONDENSE_PROMPT.format(
                history=self.format_history(history),
                question=question
            )

            response = generate_answer(prompt)

            return self._first_line(
                response, question
            ), True

        # שאלה ארוכה מספיק אינה דורשת הרחבה
        if len(question.split()) >= config.EXPAND_IF_WORDS_LESS_THAN:
            return question, False

        # הרחבת שאלה קצרה באמצעות SDK
        prompt = EXPAND_PROMPT.format(
            question=question
        )

        response = generate_answer(prompt)

        return self._first_line(
            response, question
        ), True


    # חיפוש היברידי
    def hybrid_search(self, query):

        # המרת השאלה לווקטור באמצעות SDK
        query_vector = get_embedding(query)

        # חיפוש סמנטי
        vector_results = self.collection.query(
            query_embeddings=[query_vector],
            n_results=min(
                config.CANDIDATES_PER_RETRIEVER,
                len(self.docs)
            )
        )

        vector_ids = vector_results["ids"][0]

        # חיפוש מילולי
        bm25_ids = self.bm25.search(
            query,
            config.CANDIDATES_PER_RETRIEVER
        )

        # מיזוג התוצאות באמצעות RRF
        scores = {}

        for ranking in (vector_ids, bm25_ids):

            for rank, doc_id in enumerate(ranking):

                scores[doc_id] = (
                    scores.get(doc_id, 0)
                    + 1 / (config.RRF_K + rank + 1)
                )

        # בחירת התוצאות הרלוונטיות ביותר
        best = sorted(
            scores,
            key=scores.get,
            reverse=True
        )[:config.TOP_K]

        return [
            (doc_id, *self.docs[doc_id])
            for doc_id in best
            if doc_id in self.docs
        ]


    # הפונקציה הראשית לקבלת שאלה ויצירת תשובה
    def ask(self, question, history=None):

        # הרחבת השאלה
        search_query, expanded = self.expand_question(
            question,
            history
        )

        # טיפול בשאלה שאינה מובנת
        if search_query.strip().upper().startswith("UNCLEAR"):

            return Answer(
                config.UNCLEAR,
                question,
                False
            )

        # שילוב השאלה המקורית והמורחבת
        query = (
            f"{question}\n{search_query}"
            if expanded
            else question
        )

        # ביצוע חיפוש היברידי
        hits = self.hybrid_search(query)

        # הוספת קטעים שכנים
        hits = self.with_neighbors(hits)

        # הדפסת מידע לטרמינל
        print(f"\n[Question] {question}")
        print(f"[Search] {search_query}")

        for _, text, meta in hits:

            print(
                f" - {meta.get('file_name', '?')}: "
                f"{text[:70]}"
            )

        # טיפול במקרה שלא נמצאו תוצאות
        if not hits:

            return Answer(
                NOT_FOUND,
                search_query,
                expanded
            )

        sources = []
        blocks = []

        # הכנת הקטעים עבור המודל
        for number, (_, text, meta) in enumerate(
            hits, 1
        ):

            name = meta.get("file_name", "מסמך")

            header = meta.get(
                "header_path", ""
            ).strip("/")

            sources.append(
                (name, header, text)
            )

            blocks.append(
                f"[{number}] מסמך: {name}\n"
                f"כותרת: {header}\n"
                f"{text}"
            )

        # בניית ה-Prompt הסופי
        prompt = ANSWER_PROMPT.format(
            history=self.format_history(history),
            context="\n\n---\n\n".join(blocks),
            question=question,
            search_query=search_query
        )

        # יצירת תשובה באמצעות Google SDK
        response = generate_answer(prompt)

        text = response.strip() or NOT_FOUND

        # החזרת התשובה לממשק המשתמש
        return Answer(
            text=text,
            search_query=search_query,
            expanded=expanded,
            sources=[] if NOT_FOUND in text else sources
        )