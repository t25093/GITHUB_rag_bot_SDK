"""python ingest.py --preview  |  python ingest.py"""
import argparse
import re
from pathlib import Path
from functools import lru_cache

import config

MARKDOWN_EXT = {".md", ".markdown"}


def strip_front_matter(doc):
    """העברת שדות פשוטים מתחילת המסמך למטא־דאטה."""
    match = re.match(r"\A\s*---[ \t]*\n(.*?)\n---[ \t]*(?:\n|$)", doc["text"], re.S)
    if match:
        for line in match[1].splitlines():
            key, sep, value = line.partition(":")
            if sep and key.strip() not in {"", "file_path", "file_name"}:
                doc["metadata"][key.strip()] = value.strip()
        doc["text"] = doc["text"][match.end():].lstrip()


def load_documents():
    folder = Path(config.DATA_DIR)
    if not folder.is_dir():
        raise FileNotFoundError(folder)
    docs = []
    for file in sorted(folder.rglob("*")):
        if not file.is_file() or file.name.lower() == "readme.md":
            continue
        ext = file.suffix.lower()
        if ext in MARKDOWN_EXT | {".txt"}:
            text = file.read_text(encoding="utf-8-sig")
        elif ext == ".pdf":
            from pypdf import PdfReader
            text = "\n".join(page.extract_text() or "" for page in PdfReader(file).pages)
        elif ext == ".docx":
            import docx2txt
            text = docx2txt.process(str(file))
        else:
            continue
        meta = {"file_name": file.name, "file_path": file.relative_to(folder).as_posix()}
        doc = {"text": text, "metadata": meta}
        strip_front_matter(doc)
        if doc["text"].strip():
            docs.append(doc)
        else:
            print("Skipped empty document:", file)
    if not docs:
        raise ValueError("No readable documents found")
    return docs


def body_length(text):
    return len("".join(line for line in text.splitlines()
                       if not line.lstrip().startswith("#")).strip())


def split_markdown(doc):
    """חלוקה לפי כותרות תוך שמירת ההיררכיה והתעלמות מכותרות בתוך קוד."""
    chunks, lines, headers = [], [], {}
    fence = None

    def save_chunk():
        text = "\n".join(lines).strip()
        if text:
            meta = {**doc["metadata"], "header_path": "/".join(headers.values())}
            chunks.append({"text": text, "metadata": meta})
        lines.clear()

    for line in doc["text"].splitlines():
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if marker:
            if fence is None:
                fence = marker[1]
            elif marker[1].startswith(fence) and not line[marker.end():].strip():
                fence = None
        heading = re.match(r"^ {0,3}(#{1,6})\s+(.+)$", line)
        if heading and fence is None:
            save_chunk()
            level = len(heading[1])
            headers = {k: v for k, v in headers.items() if k < level}
            headers[level] = heading[2].strip()
        lines.append(line)
    save_chunk()
    return chunks


def merge_tiny_chunks(chunks):
    """הפונקציה מקבלת קטעים של מסמך אחד בלבד."""
    merged, pending = [], ""
    for chunk in chunks:
        text = pending + chunk["text"]
        if body_length(text) < config.MIN_BODY_CHARS:
            pending = text + "\n\n"
        else:
            merged.append({**chunk, "text": text})
            pending = ""
    if pending:
        merged.append({**chunks[-1], "text": pending.strip()})
    return merged


@lru_cache(maxsize=1)
def tokenizer():
    import tiktoken
    return tiktoken.get_encoding("cl100k_base")


def split_long_text(text, title=""):
    """חיתוך ללא חפיפה. עדיפות לגבול פסקה, משפט או מילה."""
    encode = tokenizer().encode_ordinary
    limit = config.MAX_CHUNK_TOKENS
    if limit < 1 or config.CHUNK_OVERLAP != 0:
        raise ValueError("Expected a positive token limit and zero overlap")
    prefix = ""
    while text:
        if len(encode(prefix + text)) <= limit:
            yield prefix + text
            break
        low, high = 0, min(len(text), limit * 128)
        while low < high:
            mid = (low + high + 1) // 2
            if len(encode(prefix + text[:mid])) <= limit:
                low = mid
            else:
                high = mid - 1
        if not low:
            raise ValueError("Token limit too small for heading or character")
        cut = low
        for sep in ("\n\n", "\n", ". ", "? ", "! ", " "):
            pos = text.rfind(sep, low // 2, low)
            if pos >= 0:
                cut = pos + len(sep)
                break
        part = text[:cut].rstrip()
        if len(encode(prefix + part)) > limit:
            cut, part = low, text[:low]
        if part:
            yield prefix + part
        text = text[cut:].lstrip()
        prefix = f"[{title}]\n" if title and not text.startswith("#") else ""
        if len(encode(prefix)) >= limit // 2:
            prefix = ""


def split_documents(documents):
    chunks = []
    for doc in documents:
        ext = Path(doc["metadata"]["file_name"]).suffix.lower()
        sections = merge_tiny_chunks(split_markdown(doc)) if ext in MARKDOWN_EXT else [doc]
        position = 0
        for section in sections:
            meta = section["metadata"]
            for part in split_long_text(section["text"], meta.get("header_path", "")):
                chunks.append({"text": part, "metadata": {**meta, "chunk_index": position}})
                position += 1
    return chunks


def embedding_text(chunk):
    meta = chunk["metadata"]
    context = [f"{key}: {meta[key]}" for key in
               ("file_name", "title", "topic", "language", "header_path") if meta.get(key)]
    return "\n".join(context + ["", chunk["text"]]).strip()


def embed_batch(batch):
    """שימוש באותו לקוח Google Gen AI SDK שמוגדר בקובץ models.py."""
    from models import client, with_retry
    result = with_retry(client.models.embed_content, model=config.EMBED_MODEL,
                        contents=[embedding_text(c) for c in batch])
    vectors = [item.values for item in result.embeddings or []]
    if len(vectors) != len(batch) or not all(vectors):
        raise ValueError("Incomplete embedding response")
    return vectors


def build_index(chunks):
    import chromadb
    if not chunks or config.EMBED_BATCH_SIZE < 1:
        raise ValueError("Empty index or invalid batch size")
    db = chromadb.PersistentClient(path=config.CHROMA_PATH)
    size = config.EMBED_BATCH_SIZE
    # השלמת כל קריאות ה־SDK לפני עדכון האוסף הקיים
    vectors = []
    for start in range(0, len(chunks), size):
        vectors.extend(embed_batch(chunks[start:start + size]))
        print(f"Embedded {len(vectors)}/{len(chunks)}")
    if len({len(v) for v in vectors}) != 1:
        raise ValueError("Inconsistent vector dimensions")

    collection = db.get_or_create_collection(
        name=config.COLLECTION_NAME, metadata={"hnsw:space": config.DISTANCE_METRIC})
    old_ids = set(collection.get(include=[])["ids"])
    ids = [f"{m['file_path']}:{m['chunk_index']}" for m in (c["metadata"] for c in chunks)]
    for start in range(0, len(chunks), size):
        span = slice(start, start + size)
        collection.upsert(ids=ids[span], embeddings=vectors[span],
                          documents=[c["text"] for c in chunks[span]],
                          metadatas=[c["metadata"] for c in chunks[span]])
    # האוסף מיועד רק למסמכים שבתיקיית הנתונים
    stale = sorted(old_ids - set(ids))
    for start in range(0, len(stale), size):
        collection.delete(ids=stale[start:start + size])
    count = collection.count()
    if count != len(chunks):
        raise RuntimeError("Unexpected number of stored chunks")
    return count


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--preview", action="store_true", help="Skip Gemini and ChromaDB")
    args = parser.parse_args()
    docs = load_documents()
    chunks = split_documents(docs)
    print(f"Documents: {len(docs)} | Chunks: {len(chunks)}")
    if args.preview:
        for chunk in chunks[:2]:
            print(chunk["metadata"], chunk["text"][:100])
    else:
        print("Stored vectors:", build_index(chunks))


if __name__ == "__main__":
    main()
