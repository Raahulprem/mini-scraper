#!/usr/bin/env python3
import argparse, json, re, time, sys, os, signal
from pathlib import Path
import pandas as pd
import requests
from bs4 import BeautifulSoup
from tenacity import retry, stop_after_attempt, wait_exponential

DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; MiniScraper/1.1; +https://example.com/bot)",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9"
}

EMAIL_RE = re.compile(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", re.I)
SHOULD_STOP = False  # flipped true on SIGINT/SIGTERM for graceful shutdown

def _signal_handler(signum, frame):
    global SHOULD_STOP
    SHOULD_STOP = True
    log(f"Received signal {signum}. Finishing current item then stopping gracefully…", "SIGNAL")

signal.signal(signal.SIGINT, _signal_handler)
signal.signal(signal.SIGTERM, _signal_handler)

def log(msg: str, level: str = "INFO"):
    print(f"[{level}] {msg}", file=sys.stdout, flush=True)

def clean(text: str) -> str:
    if not text: return ""
    return re.sub(r"\s+", " ", text).strip()

@retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=0.8, min=1, max=6))
def fetch(url: str, timeout=20):
    resp = requests.get(url, headers=DEFAULT_HEADERS, timeout=timeout)
    resp.raise_for_status()
    return resp.text

def extract_jsonld_emails(soup: BeautifulSoup):
    emails = []
    for tag in soup.find_all("script", type=lambda t: t and "ld+json" in t):
        try:
            data = json.loads(tag.string or "{}")
        except Exception:
            continue
        def walk(node):
            if isinstance(node, dict):
                for k,v in node.items():
                    if k and isinstance(k, str) and k.lower() in ("email","emails"):
                        if isinstance(v, list):
                            for e in v: emails.append(str(e))
                        else:
                            emails.append(str(v))
                    walk(v)
            elif isinstance(node, list):
                for i in node: walk(i)
        walk(data)
    return list({e for e in emails if EMAIL_RE.search(e or "")})

def first_match(soup: BeautifulSoup, selector: str):
    el = soup.select_one(selector) if selector else None
    if not el: return ""
    if el.has_attr("href"): return clean(el.get("href"))
    if el.has_attr("content"): return clean(el.get("content"))
    if el.has_attr("title"): return clean(el.get("title"))
    if el.has_attr("alt"): return clean(el.get("alt"))
    return clean(el.get_text(" "))

def meta_description(soup: BeautifulSoup):
    md = soup.select_one("meta[name='description'], meta[name='og:description'], meta[property='og:description']")
    return clean(md.get("content")) if md and md.has_attr("content") else ""

def maybe_email(text: str):
    m = EMAIL_RE.search(text or "")
    return m.group(0) if m else ""

def scrape_page(html: str, cfg: dict):
    soup = BeautifulSoup(html, "lxml")
    out = {}
    for name, selector in cfg.get("fields", {}).items():
        out[name] = first_match(soup, selector)
    if cfg.get("fallbacks", {}).get("try_jsonld_email", True):
        jsonld_emails = extract_jsonld_emails(soup)
        out["email_jsonld"] = jsonld_emails[0] if jsonld_emails else ""
    if cfg.get("fallbacks", {}).get("try_meta_description", True):
        out["meta_description"] = meta_description(soup)
    if not out.get("about_text"):
        long_p = max((clean(p.get_text(" ")) for p in soup.find_all("p")), key=lambda s: len(s), default="")
        out["about_text"] = long_p[:2000]
    if not out.get("email_from_page") and not out.get("email_jsonld"):
        out["email_guess"] = maybe_email(soup.get_text(" "))
    return out

def write_jsonl(lines, fp):
    for rec in lines:
        fp.write(json.dumps(rec, ensure_ascii=False) + "\n")

def load_checkpoint(path: Path):
    if not path.exists():
        return {"next_index": 0}
    try:
        return json.loads(path.read_text() or "{}") or {"next_index": 0}
    except Exception:
        return {"next_index": 0}

def save_checkpoint(path: Path, idx: int):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps({"next_index": idx}, indent=2))
    tmp.replace(path)

def main():
    ap = argparse.ArgumentParser(description="CSV → scrape → JSONL with batching & resume")
    ap.add_argument("--input", required=True, help="Input CSV path")
    ap.add_argument("--output_jsonl", required=True, help="Output JSONL file (appends if exists and --resume true)")
    ap.add_argument("--config", required=True, help="Selector config JSON")
    ap.add_argument("--checkpoint", default=None, help="Checkpoint file (default: <output_jsonl>.ckpt.json)")
    ap.add_argument("--batch_size", type=int, default=50, help="Lines per write batch")
    ap.add_argument("--resume", action="store_true", help="Resume from checkpoint if present")
    args = ap.parse_args()

    cfg = json.loads(Path(args.config).read_text())
    url_col = cfg.get("url_column", "profile_url")

    df = pd.read_csv(args.input)
    if url_col not in df.columns:
        raise SystemExit(f"Missing column: {url_col}")

    ckpt_path = Path(args.checkpoint) if args.checkpoint else Path(args.output_jsonl + ".ckpt.json")
    ckpt = load_checkpoint(ckpt_path) if args.resume else {"next_index": 0}
    start_idx = int(ckpt.get("next_index", 0))

    total = len(df)
    if start_idx >= total:
        log(f"No work to do. Checkpoint {start_idx} >= total rows {total}.", "DONE")
        return

    mode = "a" if (Path(args.output_jsonl).exists() and args.resume) else "w"
    with open(args.output_jsonl, mode, encoding="utf-8") as fp:
        log(f"Starting enrichment {start_idx}/{total} → writing to {args.output_jsonl} (batch={args.batch_size})", "START")

        batch = []
        for i in range(start_idx, total):
            row = df.iloc[i].to_dict()
            url = str(row.get(url_col, "")).strip()
            log(f"[{i+1}/{total}] {url}", "FETCH")

            result = {
                "_row_index": i,
                "_timestamp": int(time.time()),
                "source_row": row,
                "enrichment": {},
                "status": "ok"
            }

            if not url or not url.startswith("http"):
                result["status"] = "skip"
                result["error"] = "missing_or_invalid_url"
                batch.append(result)
            else:
                try:
                    html = fetch(url)
                    data = scrape_page(html, cfg)
                    result["enrichment"] = data
                    batch.append(result)
                    log(f"✓ enriched {url} ({len([k for k,v in data.items() if v])} fields)", "SUCCESS")
                except Exception as e:
                    result["status"] = "error"
                    result["error"] = str(e)[:400]
                    batch.append(result)
                    log(f"✗ {url} -> {e}", "ERROR")

            # flush batch
            if len(batch) >= args.batch_size:
                write_jsonl(batch, fp)
                fp.flush()
                os.fsync(fp.fileno())
                save_checkpoint(ckpt_path, i + 1)
                log(f"Flushed batch ({len(batch)} lines). Checkpoint at index {i+1}.", "BATCH")
                batch = []

            # polite delay
            time.sleep(float(cfg.get("delay_seconds", 0.8)))

            # graceful stop
            if SHOULD_STOP:
                log("Stop requested. Flushing partial batch and exiting…", "STOP")
                if batch:
                    write_jsonl(batch, fp); fp.flush(); os.fsync(fp.fileno())
                    save_checkpoint(ckpt_path, i + 1)
                    log(f"Flushed final partial batch ({len(batch)}). Checkpoint at index {i+1}.", "BATCH")
                log("Exited gracefully.", "DONE")
                return

        # final flush
        if batch:
            write_jsonl(batch, fp)
            fp.flush(); os.fsync(fp.fileno())
            save_checkpoint(ckpt_path, total)
            log(f"Final flush ({len(batch)}). Checkpoint at index {total}.", "BATCH")

    log(f"✅ Fully enriched. Output: {args.output_jsonl}", "DONE")

if __name__ == "__main__":
    main()
