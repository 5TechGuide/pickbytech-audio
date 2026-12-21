#!/usr/bin/env python3
"""
Generate broadcast-quality AI Neural MP3 narrations for PickByTech Blogger articles
using Microsoft Neural Voices (edge-tts) + ffmpeg (-16 LUFS, 64kbps mono 24kHz).

Outputs:
  - audio/<slug>.mp3
  - audio/manifest.json (consumed directly by PickByTech Blogger theme audio player)
"""
import argparse
import asyncio
import hashlib
import html
import json
import re
import subprocess
import sys
import tempfile
import urllib.request
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path

FEED_URL = "https://www.pickbytech.com/feeds/posts/default?alt=json&max-results=150"
DEFAULT_VOICE = "en-US-JennyNeural"
VOICE_LABEL = "Jenny (Neural)"


class ArticleScriptExtractor(HTMLParser):
    """Parse PickByTech Blogger HTML cleanly into structured spoken narration blocks."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.blocks = []
        self.tables = []
        self._tag_stack = []
        self._cur_block = None
        self._in_table = False
        self._table_rows = []
        self._cur_row = None
        self._cur_cell = None
        self._skip_depth = 0

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        attr_map = dict(attrs)
        self._tag_stack.append(tag)

        if tag in ("script", "style", "svg", "noscript"):
            self._skip_depth += 1
            return
        if self._skip_depth:
            return

        if tag == "table":
            self._in_table = True
            self._table_rows = []
            return
        if self._in_table:
            if tag == "tr":
                self._cur_row = []
            elif tag in ("th", "td") and self._cur_row is not None:
                self._cur_cell = []
            return

        style = (attr_map.get("style") or "").lower()
        cls = (attr_map.get("class") or "").lower()
        if "display:none" in style.replace(" ", "") or "separator" in cls:
            return

        if tag in ("h2", "h3", "p", "li", "blockquote"):
            self._cur_block = {"tag": tag, "parts": []}

    def handle_endtag(self, tag):
        tag = tag.lower()
        if self._tag_stack:
            self._tag_stack.pop()

        if tag in ("script", "style", "svg", "noscript") and self._skip_depth:
            self._skip_depth -= 1
            return
        if self._skip_depth:
            return

        if self._in_table:
            if tag in ("th", "td") and self._cur_cell is not None:
                txt = re.sub(r"\s+", " ", "".join(self._cur_cell)).strip()
                self._cur_row.append(txt)
                self._cur_cell = None
            elif tag == "tr" and self._cur_row is not None:
                if any(self._cur_row):
                    self._table_rows.append(self._cur_row)
                self._cur_row = None
            elif tag == "table":
                self._in_table = False
                if self._table_rows:
                    idx = len(self.tables)
                    self.tables.append(self._table_rows)
                    self.blocks.append({"tag": "table_ref", "idx": idx})
            return

        if tag in ("h2", "h3", "p", "li", "blockquote") and self._cur_block is not None:
            txt = re.sub(r"\s+", " ", "".join(self._cur_block["parts"])).strip()
            if txt:
                self.blocks.append({"tag": self._cur_block["tag"], "text": txt})
            self._cur_block = None

    def handle_data(self, data):
        if self._skip_depth:
            return
        if self._cur_cell is not None:
            self._cur_cell.append(data)
        elif self._cur_block is not None:
            self._cur_block["parts"].append(data)


def normalize_for_speech(text: str) -> str:
    """Make technical specs sound crisp and natural when spoken aloud."""
    t = html.unescape(text or "")
    t = re.sub(r"https?://\S+", "", t)
    t = t.replace("\u2014", ", ").replace("\u2013", " to ")
    t = t.replace("\u2264", "up to ").replace("\u2265", "at least ")
    t = re.sub(r"(?<!\w)<(\d)", r"under \1", t)
    t = re.sub(r"(?<!\w)>(\d)", r"over \1", t)
    t = t.replace("<", " ").replace(">", " ")
    t = re.sub(r"\s*&\s*", " and ", t)
    t = re.sub(r"(\d)\s*/\s*(\d)", r"\1, \2", t)
    t = re.sub(r"(\d)\s*Wh\b", r"\1 watt-hours", t)
    t = re.sub(r"(\d)\s*kWh\b", r"\1 kilowatt-hours", t)
    t = re.sub(r"(\d)\s*mAh\b", r"\1 milliamp-hours", t)
    t = re.sub(r"(\d)\s*ms\b", r"\1 milliseconds", t)
    t = re.sub(r"(\d)\s*dB\b", r"\1 decibels", t)
    t = re.sub(r"(\d)\s*kHz\b", r"\1 kilohertz", t)
    t = re.sub(r"(\d)\s*Hz\b", r"\1 hertz", t)
    t = re.sub(r"\blbs?\b", "pounds", t)
    t = re.sub(r"(\d+)\s*[x\u00d7]\s*(\d+)", r"\1 by \2", t)
    t = re.sub(r"^Pro:\s*", "Strength: ", t, flags=re.I)
    t = re.sub(r"^Con:\s*", "Trade-off: ", t, flags=re.I)
    t = re.sub(r"\s+", " ", t).strip()
    if t and t[-1] not in ".!?":
        t += "."
    return t


def build_narration_script(title: str, content_html: str) -> str:
    """Convert a PickByTech article HTML payload into clean podcast-ready narration."""
    parser = ArticleScriptExtractor()
    parser.feed(content_html or "")
    parser.close()

    lines = [f"PickByTech Audio Guide. {normalize_for_speech(title)}"]
    seen_norm = set()
    in_quick_picks = False

    for blk in parser.blocks:
        tag = blk["tag"]
        if tag == "table_ref":
            if in_quick_picks:
                rows = parser.tables[blk["idx"]]
                for row in rows[1:]:
                    if len(row) >= 4:
                        prod = re.sub(r"\u2193", "", row[0]).strip()
                        lines.append(
                            normalize_for_speech(
                                f"{prod}, best for {row[1]}. Key strength: {row[2]}. Main trade-off: {row[3]}"
                            )
                        )
            continue

        raw = blk["text"]
        low = raw.lower().strip()
        if (
            not raw
            or low.startswith("as an amazon associate")
            or low.startswith("image:")
            or low == "check price on amazon"
            or low == "price and availability checked on amazon"
            or low == "+ compare"
        ):
            continue

        # Deduplicate double-pasted intro paragraphs
        key = re.sub(r"[^a-z0-9]+", "", low)[:120]
        if len(key) > 35 and key in seen_norm:
            continue
        if len(key) > 35:
            seen_norm.add(key)

        if tag == "h2":
            in_quick_picks = low == "quick picks"
        elif tag == "h3":
            in_quick_picks = False

        # Numbered product headings: "1. Elgato Wave:3 — ..." -> "Pick 1: Elgato Wave:3, ..."
        m_num = re.match(r"^(\d+)\.\s+(.+)$", raw)
        if tag == "h2" and m_num:
            raw = f"Pick {m_num.group(1)}: {m_num.group(2)}"

        lines.append(normalize_for_speech(raw))

    lines.append("That wraps up this PickByTech guide. Thanks for listening.")
    return "\n\n".join(lines)


def slug_from_entry(entry: dict) -> str:
    for lnk in entry.get("link", []):
        if lnk.get("rel") == "alternate":
            href = (lnk.get("href") or "").split("?")[0].split("#")[0]
            part = href.rstrip("/").split("/")[-1]
            return re.sub(r"\.html$", "", part, flags=re.I)
    return ""


def chunk_script_batches(text: str, max_chars: int = 2400) -> list:
    paras = [p.strip() for p in text.split("\n\n") if p.strip()]
    batches = []
    cur = ""
    for p in paras:
        if len(cur) + len(p) + 2 <= max_chars:
            cur = f"{cur}\n\n{p}" if cur else p
        else:
            if cur:
                batches.append(cur)
            cur = p
    if cur:
        batches.append(cur)
    return batches


async def synthesize_batch(batch_text: str, out_file: Path, voice: str, attempts: int = 4) -> None:
    import edge_tts

    last_err = None
    for i in range(attempts):
        try:
            communicate = edge_tts.Communicate(batch_text, voice)
            await communicate.save(str(out_file))
            if out_file.exists() and out_file.stat().st_size > 1000:
                return
        except Exception as exc:
            last_err = exc
        await asyncio.sleep(1.5 * (i + 1))
    raise RuntimeError(f"TTS batch failed after {attempts} attempts: {last_err}")


async def synthesize_mp3(text: str, raw_mp3: Path, voice: str) -> None:
    batches = chunk_script_batches(text, max_chars=2400)
    part_files = []
    tmp_dir = Path(tempfile.mkdtemp(prefix="pk_tts_parts_"))
    try:
        for idx, batch in enumerate(batches):
            pf = tmp_dir / f"part_{idx:03d}.mp3"
            await synthesize_batch(batch, pf, voice)
            part_files.append(pf)
            if idx + 1 < len(batches):
                await asyncio.sleep(0.35)

        if len(part_files) == 1:
            part_files[0].replace(raw_mp3)
        else:
            list_txt = tmp_dir / "concat.txt"
            list_txt.write_text(
                "\n".join(f"file '{p.as_posix()}'" for p in part_files),
                encoding="utf-8",
            )
            subprocess.run(
                ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(list_txt), "-c", "copy", str(raw_mp3)],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
    finally:
        for p in tmp_dir.glob("*"):
            try:
                p.unlink()
            except Exception:
                pass
        try:
            tmp_dir.rmdir()
        except Exception:
            pass


def master_mp3(raw_mp3: Path, final_mp3: Path) -> int:
    """Normalize loudness to -16 LUFS and encode crisp 48kbps mono 24kHz MP3. Returns duration (secs)."""
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(raw_mp3),
        "-af",
        "loudnorm=I=-16:TP=-1.5:LRA=11",
        "-ac",
        "1",
        "-ar",
        "24000",
        "-b:a",
        "48k",
        str(final_mp3),
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    probe = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=noprint_wrappers=1:nokey=1",
        str(final_mp3),
    ]
    out = subprocess.check_output(probe, text=True).strip()
    return max(1, int(round(float(out))))


def fetch_feed(feed_url: str) -> list:
    req = urllib.request.Request(feed_url, headers={"User-Agent": "PickByTechAudioBot/1.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data.get("feed", {}).get("entry", [])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out-dir", default="audio", help="Output directory for MP3 files and manifest.json")
    ap.add_argument("--voice", default=DEFAULT_VOICE)
    ap.add_argument("--voice-label", default=VOICE_LABEL)
    ap.add_argument("--slug", help="Generate ONLY a specific post slug")
    ap.add_argument("--max-new", type=int, default=15, help="Max new/updated MP3s per run")
    ap.add_argument("--feed-file", help="Optional local feed JSON file instead of HTTP fetch")
    args = ap.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = out_dir / "manifest.json"
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    else:
        manifest = {"voice": args.voice_label, "updated": "", "items": {}}

    items = manifest.setdefault("items", {})

    if args.feed_file:
        entries = json.loads(Path(args.feed_file).read_text(encoding="utf-8")).get("feed", {}).get("entry", [])
    else:
        entries = fetch_feed(FEED_URL)

    generated = 0
    for entry in entries:
        sl = slug_from_entry(entry)
        if not sl or "welcome" in sl:
            continue
        if args.slug and sl != args.slug:
            continue

        title = html.unescape((entry.get("title") or {}).get("$t", "")).strip()
        content = (entry.get("content") or {}).get("$t") or (entry.get("summary") or {}).get("$t") or ""
        script = build_narration_script(title, content)
        h = hashlib.sha256(f"{args.voice}\n{script}".encode("utf-8")).hexdigest()[:16]

        mp3_path = out_dir / f"{sl}.mp3"
        prev = items.get(sl)
        if prev and prev.get("hash") == h and mp3_path.exists() and mp3_path.stat().st_size > 10000:
            continue

        print(f"Generating MP3 for {sl} ({len(script)} chars)...", flush=True)
        with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tf:
            raw_path = Path(tf.name)
        try:
            asyncio.run(synthesize_mp3(script, raw_path, args.voice))
            dur = master_mp3(raw_path, mp3_path)
            items[sl] = {
                "file": f"{sl}.mp3",
                "dur": dur,
                "size": mp3_path.stat().st_size,
                "voice": args.voice_label,
                "hash": h,
            }
            manifest["updated"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            manifest["voice"] = args.voice_label
            manifest_path.write_text(json.dumps(manifest, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
            generated += 1
            print(f"  -> OK {mp3_path.name}: {dur}s ({mp3_path.stat().st_size:,} bytes)", flush=True)
        finally:
            if raw_path.exists():
                raw_path.unlink()

        if args.max_new and generated >= args.max_new:
            break

    # Always write manifest so timestamp/structure is synced
    if not manifest_path.exists() or generated > 0:
        manifest["updated"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        manifest["voice"] = args.voice_label
        manifest_path.write_text(json.dumps(manifest, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")

    print(f"Done. Generated {generated} MP3(s). Total catalog: {len(items)}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
