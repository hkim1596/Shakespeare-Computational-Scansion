import csv
import json
import os
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Dict, Iterable, List
import re
import statistics
import tempfile
import shutil
from typing import Dict, Iterable, List
from concurrent.futures import ThreadPoolExecutor, as_completed

try:
	from openai import OpenAI
except Exception as exc:  # pragma: no cover - runtime environment dependency
	print("OpenAI package is required. Install with: pip install openai", file=sys.stderr)
	raise


# =========================
# Configuration
# =========================
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY")
if not OPENAI_API_KEY:
	raise RuntimeError("OPENAI_API_KEY environment variable is not set")
MODEL_NAME = "gpt-5-mini"  # GPT 5 mini model name
CHUNK_SIZE = 25
TESTING = False  # if True, process only the first chunk per file

# Performance controls
MAX_WORKERS = 8  # number of parallel API calls per file (tune 2–8)
FAILED_CHUNK_RETRIES = 3  # sequential retry attempts for chunks that still fail after parallel execution

PRINT_EACH_LINE = False  # set True only when debugging

# CSV encoding: use UTF-8 with BOM so Excel (especially on macOS) reliably detects UTF-8
CSV_ENCODING = "utf-8-sig"

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
INPUT_DIR = os.path.join(BASE_DIR, "input")
OUTPUT_DIR = os.path.join(BASE_DIR, "output")


os.makedirs(OUTPUT_DIR, exist_ok=True)

def temp_output_path(final_path: str) -> str:
	"""Return a local temp-file path for writing, then we move to final_path.

	This avoids intermittent timeouts when the project folder is on a networked/
	synced filesystem (e.g., Dropbox).
	"""
	base = os.path.basename(final_path)
	# create a deterministic per-run temp folder
	tmp_dir = os.path.join(tempfile.gettempdir(), "early_modern_scansion_tmp")
	os.makedirs(tmp_dir, exist_ok=True)
	return os.path.join(tmp_dir, base)


def update_process_time_log(file_name: str, seconds: float) -> None:
	"""Append (safely) a per-file processing-time row to output/process_times.csv.

	We rewrite the whole log to a temp file and then move into OUTPUT_DIR to
	avoid intermittent timeouts on synced/network filesystems.
	"""
	final_log_path = os.path.join(OUTPUT_DIR, "process_times.csv")
	tmp_log_path = temp_output_path(final_log_path)

	rows: List[Dict[str, str]] = []
	if os.path.exists(final_log_path):
		try:
			with open(final_log_path, "r", newline="", encoding=CSV_ENCODING) as f:
				reader = csv.DictReader(f)
				for r in reader:
					if r:
						rows.append(dict(r))
		except Exception as exc:
			print(f"Warning: could not read existing process time log: {exc}", file=sys.stderr)

	rows.append(
		{
			"file_name": file_name,
			"process_seconds": f"{seconds:.2f}",
		}
	)

	with open(tmp_log_path, "w", newline="", encoding=CSV_ENCODING) as f:
		writer = csv.DictWriter(f, fieldnames=["file_name", "process_seconds"])
		writer.writeheader()
		for r in rows:
			writer.writerow(r)

	shutil.move(tmp_log_path, final_log_path)


# Columns written to the output CSV. Act/Scene come from TEI, not the model.
MODEL_COLUMNS = [
    "Original line (old spelling)",
    "Modernized line",
    "Syllables (modernized, no contraction)",
    "Syllables (original, no contraction)",
    "Syllables (modernized, with contraction)",
    "Stress pattern (0/1)",
    "Total syllables (no contraction)",
    "Total syllables (with contraction)",
    "Caesura position",
    "Feminine rhyme",
    "Meter",
    "Word boundary positions (after syllables)",
    "Strong syntactic break positions (after syllables)",
]

CSV_COLUMNS = [
    "Act",
    "Scene",
    *MODEL_COLUMNS,
]


@dataclass
class VerseLine:
    original: str
    act: str = ""   # act label (may be blank if the TEI has no acts)
    scene: str = "" # scene label (may be blank)


def normalize_whitespace(text: str) -> str:
	return " ".join(text.split())


# ========== NOS-style metrics helpers ==========

def strip_line_end_punct(text: str) -> str:
	# Remove trailing punctuation but keep internal apostrophes/hyphens
	return re.sub(r"[\s\]\)\}.,;:!?]+$", "", text.strip())


def tokenize_words(text: str) -> List[str]:
	# Simple word tokenizer for Early Modern text (keeps apostrophes inside tokens)
	return [w for w in re.split(r"\s+", normalize_whitespace(text)) if w]


def rhyme_key_orthographic(last_word: str) -> str:
	"""A conservative orthographic rhyme proxy.

	We use the last 3 alphabetic characters of the final token (lowercased).
	This is NOT phonetic rhyme, but is stable and easy to compute.
	"""
	w = re.sub(r"[^A-Za-z]", "", last_word).lower()
	if len(w) < 3:
		return ""
	return w[-3:]


def extract_prose_word_count(xml_path: str) -> int:
	"""Count words in TEI <p> elements (rough proxy for prose amount).

	This intentionally ignores verse lines (<l>) and counts prose by words,
	which is closer to Spevack-style prose measurement than line counts.
	"""
	count = 0
	try:
		for _, elem in ET.iterparse(xml_path, events=("end",)):
			tag_name = elem.tag.split("}")[-1]
			if tag_name == "p":
				text = "".join(elem.itertext())
				normalized = normalize_whitespace(text)
				if normalized:
					count += len(tokenize_words(normalized))
				elem.clear()
	except ET.ParseError as exc:
		print(f"XML parse error (prose count) in {xml_path}: {exc}", file=sys.stderr)
	return count


def extract_speech_word_counts(xml_path: str) -> List[int]:
	"""Extract per-<sp> speech word counts (approximate 'speech length' index).

	Each <sp> is treated as one 'speech'. We count words in its textual content,
	including both <l> and <p> descendants.
	"""
	counts: List[int] = []
	try:
		for _, elem in ET.iterparse(xml_path, events=("end",)):
			tag_name = elem.tag.split("}")[-1]
			if tag_name == "sp":
				text = "".join(elem.itertext())
				normalized = normalize_whitespace(text)
				if normalized:
					counts.append(len(tokenize_words(normalized)))
				elem.clear()
	except ET.ParseError as exc:
		print(f"XML parse error (speech lengths) in {xml_path}: {exc}", file=sys.stderr)
	return counts


def count_rhymed_lines(lines: List['VerseLine']) -> int:
	"""Count rhymed verse lines by adjacent orthographic rhyme key.

	This approximates Table 25.2's 'Rhymed Lines' using a simple adjacent-line
	rhyme heuristic. When two consecutive lines rhyme, we count BOTH lines as
	rhymed and advance by 2 (couplet counting).
	"""
	# Build rhyme keys from last word of each line
	keys: List[str] = []
	for ln in lines:
		clean = strip_line_end_punct(ln.original)
		toks = tokenize_words(clean)
		last = toks[-1] if toks else ""
		keys.append(rhyme_key_orthographic(last))

	rhymed = 0
	i = 0
	while i < len(keys) - 1:
		k1 = keys[i]
		k2 = keys[i + 1]
		if k1 and k1 == k2:
			rhymed += 2
			i += 2
		else:
			i += 1
	return rhymed


def compute_speech_length_index(speech_word_counts: List[int]) -> Dict[str, str]:
	"""Compute the NOS Table 25.4-style speech-length index fields.

	Returns:
	- mode_words: most frequent speech length (words)
	- pct_3_6_of_3_10: speeches of 3–6 words as % of speeches of 3–10 words
	"""
	if not speech_word_counts:
		return {"mode_words": "0", "pct_3_6_of_3_10": "0.00"}

	modes = statistics.multimode(speech_word_counts)
	mode_val = min(modes) if modes else 0

	denom = sum(1 for n in speech_word_counts if 3 <= n <= 10)
	numer = sum(1 for n in speech_word_counts if 3 <= n <= 6)
	pct = (numer / denom) * 100 if denom else 0.0

	return {"mode_words": str(mode_val), "pct_3_6_of_3_10": f"{pct:.2f}"}


def iter_xml_files(root_dir: str) -> Iterable[str]:
	for current_root, _, files in os.walk(root_dir):
		for name in files:
			if name.lower().endswith(".xml"):
				yield os.path.join(current_root, name)

def extract_lines(xml_path: str) -> List[VerseLine]:
    lines: List[VerseLine] = []

    current_act = ""
    current_scene = ""

    act_stack: List[tuple[str, str]] = []
    scene_stack: List[str] = []

    tag_stack: List[str] = []
    in_main_body = False
    nested_body_depth = 0

    try:
        for event, elem in ET.iterparse(xml_path, events=("start", "end")):
            tag_name = elem.tag.split("}")[-1]

            if event == "start":
                parent_tag = tag_stack[-1] if tag_stack else None

                if tag_name == "body":
                    # Only treat <text><body> as the main play body
                    if parent_tag == "text" and not in_main_body:
                        in_main_body = True
                        nested_body_depth = 0
                    elif in_main_body:
                        # nested body inside main body, e.g. floatingText/letter
                        nested_body_depth += 1

                if in_main_body and nested_body_depth == 0 and tag_name == "div":
                    div_type = (elem.attrib.get("type") or elem.attrib.get("subtype") or "").strip().lower()
                    div_n = (elem.attrib.get("n") or "").strip()

                    if div_type == "act":
                        act_stack.append((current_act, current_scene))
                        current_act = div_n or ""
                        current_scene = ""
                    elif div_type == "scene":
                        scene_stack.append(current_scene)
                        current_scene = div_n or ""

                tag_stack.append(tag_name)

            else:  # end
                if in_main_body and nested_body_depth == 0 and tag_name == "l":
                    text = "".join(elem.itertext())
                    normalized = normalize_whitespace(text)
                    if normalized:
                        lines.append(VerseLine(original=normalized, act=current_act, scene=current_scene))
                    elem.clear()

                elif in_main_body and nested_body_depth == 0 and tag_name == "div":
                    div_type = (elem.attrib.get("type") or elem.attrib.get("subtype") or "").strip().lower()
                    if div_type == "scene":
                        current_scene = scene_stack.pop() if scene_stack else ""
                    elif div_type == "act":
                        prev_act, prev_scene = act_stack.pop() if act_stack else ("", "")
                        current_act, current_scene = prev_act, prev_scene
                    elem.clear()

                if tag_name == "body":
                    if in_main_body and nested_body_depth > 0:
                        nested_body_depth -= 1
                    elif in_main_body and nested_body_depth == 0:
                        in_main_body = False
                        elem.clear()

                if tag_stack:
                    tag_stack.pop()

    except ET.ParseError as exc:
        print(f"XML parse error in {xml_path}: {exc}", file=sys.stderr)

    return lines



def chunked(items: List[VerseLine], chunk_size: int) -> Iterable[List[VerseLine]]:
	for idx in range(0, len(items), chunk_size):
		yield items[idx: idx + chunk_size]


def build_prompt(chunk: List[VerseLine]) -> str:
    numbered = [f"{i + 1}. {line.original}" for i, line in enumerate(chunk)]
    columns = "\n".join([f"- {name}" for name in MODEL_COLUMNS])
    return (
        "Analyze the following Early Modern English verse lines. "
        "Return ONLY valid JSON with a top-level object containing a 'rows' array. "
        "Each row must be an object with EXACTLY these keys:\n"
        f"{columns}\n\n"
		"STRICT FORMATTING RULES (must follow exactly):\n"
		"\nIMPORTANT INTERPRETATION RULE (do NOT ignore):\n"
		"- The 'Stress pattern (0/1)' must represent NEUTRAL LINGUISTIC/PHRASAL STRESS (prosodic prominence) as a native speaker would read the line, NOT a metrical template.\n"
		"- Do NOT force an alternating 010101... pattern. Do NOT regularize or 'repair' stress to make the line iambic.\n"
		"- Meter is DESCRIPTIVE, not prescriptive: assign stresses first, then label the meter that best fits.\n"
		"- It is normal for iambic pentameter to have stresses on weak positions and missing stress on strong positions; preserve those deviations.\n"
		"- Function words (articles, most prepositions, conjunctions) are usually unstressed unless clearly emphasized by contrast.\n\n"
		"OUTPUT SHAPE (JSON):\n"
		"- Return ONLY valid JSON: {\\\"rows\\\": [ ... ]}.\n"
		"- 'rows' must be an array of objects, one object per input line, in the SAME ORDER as the numbered lines.\n"
		"- Each row object must contain EXACTLY these 13 keys (no extras, no missing):\n"
		"  1. Original line (old spelling)\n"
		"  2. Modernized line\n"
		"  3. Syllables (modernized, no contraction)\n"
		"  4. Syllables (original, no contraction)\n"
		"  5. Syllables (modernized, with contraction)\n"
		"  6. Stress pattern (0/1)\n"
		"  7. Total syllables (no contraction)\n"
		"  8. Total syllables (with contraction)\n"
		"  9. Caesura position\n"
		" 10. Feminine rhyme\n"
		" 11. Meter\n"
		" 12. Word boundary positions (after syllables)\n"
		" 13. Strong syntactic break positions (after syllables)\n\n"
		"FIELD-BY-FIELD RULES (covers ALL 13 columns):\n"
		"1) 'Original line (old spelling)'\n"
		"   - MUST reproduce the input line EXACTLY (spacing normalized is OK, but do not change spelling).\n"
		"2) 'Modernized line'\n"
		"   - Light modernization ONLY: expand obsolete spellings to modern forms where obvious (e.g., 'doe'->'do', 'hee'->'he').\n"
		"   - Keep word order and meaning; do NOT paraphrase.\n"
		"   - Keep contractions as needed for naturalness, but do not invent new words.\n"
		"3) Syllables fields (ALL THREE must follow the SAME strict format):\n"
		"   - Output must be a single string that uses metrical-word separators: ' | ' (space-bar-space).\n"
		"   - Inside each metrical word, write orthographic words separated by a single space.\n"
		"   - Each orthographic word MUST be annotated with its syllable position range in parentheses.\n"
		"     Examples: to(1) be(2) | or(3) not(4) | ques-tion(10-11)\n"
		"   - Use hyphen ONLY to show multi-syllable word internal segmentation (e.g., ques-tion).\n"
		"   - Positions MUST start at 1 and be continuous with no gaps.\n"
		"   - Metrical words should reflect clitic grouping in verse (e.g., 'the CHILD', 'to GIVE'), not arbitrary chunking.\n"
		"   - 'Syllables (modernized, no contraction)': modernized words, no elision/contraction in syllable count.\n"
		"   - 'Syllables (original, no contraction)': original spelling, no elision/contraction in syllable count.\n"
		"   - 'Syllables (modernized, with contraction)': allow common verse contractions/elisions (e.g., o'er, e'en, i'th') when they plausibly occur.\n"
		"4) 'Total syllables (no contraction)'\n"
		"   - Integer count (numeric). Must equal the FINAL syllable position used in the two no-contraction syllable strings.\n"
		"5) 'Total syllables (with contraction)'\n"
		"   - Integer count (numeric). Must equal the FINAL syllable position used in the contracted syllable string.\n"
		"6) 'Stress pattern (0/1)'\n"
		"   - A string of 0/1 with length EXACTLY = Total syllables (with contraction).\n"
		"   - 1 = stressed/prominent syllable; 0 = unstressed/weak syllable in a neutral reading.\n"
		"   - Do NOT default to perfect iambic alternation. Deviations are expected and should appear.\n"
		"   - Treat strong/weak metrical positions as analytical AFTER the fact; do not force stresses into S positions.\n"
		"7) 'Meter'\n"
		"   - Brief DESCRIPTIVE label based on your stress pattern + syllable count.\n"
		"   - Use iambic pentameter when 10 syllables and broadly iambic; if 11 syllables with an extra final syllable, label 'iambic pentameter (feminine ending)'.\n"
		"   - If not broadly iambic, use labels like 'irregular', 'split line', 'overflow', 'extra syllable'.\n"
		"   - Do not choose a meter first and then shape the stress pattern to match it.\n"
		"8) 'Feminine rhyme'\n"
		"   - Exactly 'yes' or 'no'.\n"
		"   - 'yes' if the line ends with an extra syllable beyond 10 (typically Total syllables (with contraction) == 11) that functions as a feminine ending; otherwise 'no'.\n"
		"9) 'Caesura position'\n"
		"   - Numeric only. Use 0 if no clear mid-line pause; otherwise an integer 2–11 indicating the syllabic position AFTER which a plausible pause occurs.\n"
		"   - A caesura is a CANDIDATE pause; do not force a pause at position 5.\n"
		"   - Prefer to align caesura with strong syntactic breaks when present, but do not invent punctuation-based pauses.\n"
		"   - If you mark a strong syntactic break, consider whether the same position should be the caesura (but they are not always identical).\n"
		"10) 'Word boundary positions (after syllables)'\n"
		"   - JSON array of integers from 2–11.\n"
		"   - Record EVERY boundary between metrical words (i.e., after the final syllable of each metrical word), including the line-final boundary at 10 or 11.\n"
		"   - Do NOT include position 1.\n"
		"11) 'Strong syntactic break positions (after syllables)'\n"
		"   - JSON array of integers from 2–11 OR [0] to indicate a run-on line with no strong break.\n"
		"   - Strong breaks are defined SOLELY by SYNTAX, not punctuation or editorial line-end commas/periods.\n"
		"     Do NOT treat commas/semicolons/dashes as decisive; punctuation varies by edition and often mismatches syntax.\n"
		"   - Count a STRONG break (///) at:\n"
		"     (a) sentence boundary, or sentence↔clause boundary,\n"
		"     (b) boundary between narrator/reporting clause and direct speech: 'For shame,' /// he cries, /// 'let go',\n"
		"     (c) boundary between a direct address and the rest of the utterance: Take all my loves, /// my love, /// yea, take them all.\n"
		"   - Do NOT mark weaker links (/, //). Only include the strongest syntactic joints.\n"
		"   - If multiple strong breaks occur in one line, include ALL their positions in the array (sorted ascending).\n"
		"   - If no strong break occurs within the line (i.e., the syntax runs through), return [0].\n"
		"   - Hint (for plausibility, not a rule): in early/constrained verse, strong breaks often cluster after syllable 4–5;\n"
		"     in later/looser verse they often shift to 6–7. Use syntax first, then check if the position seems plausible.\n\n"
		"SANITY CHECK BEFORE YOU RETURN JSON:\n"
		"- If most of your stress strings look identical (e.g., 0101010101), you are over-regularizing. Keep natural variation.\n"
		"\nLines:\n"
		+ "\n".join(numbered)
	)


def call_gpt(client: OpenAI, chunk: List[VerseLine]) -> List[Dict[str, str]]:
	"""Call the model for one chunk with retries/backoff.

	Parallel execution can trigger rate limits; this uses exponential backoff.
	"""
	prompt = build_prompt(chunk)
	max_attempts = 6
	backoff = 1.0
	last_exc: Exception | None = None

	for attempt in range(1, max_attempts + 1):
		try:
			response = client.chat.completions.create(
				model=MODEL_NAME,
				messages=[{"role": "user", "content": prompt}],
				response_format={"type": "json_object"},
			)
			content = response.choices[0].message.content or ""
			payload = json.loads(content)
			rows = payload.get("rows", [])
			if not isinstance(rows, list):
				raise ValueError("Response JSON does not contain a valid 'rows' list.")
			return rows
		except Exception as exc:
			last_exc = exc
			msg = str(exc).lower()
			# Backoff on rate limiting / transient errors
			is_rate = "rate" in msg or "429" in msg or "too many" in msg
			is_timeout = "timeout" in msg or "timed out" in msg
			is_transient = is_rate or is_timeout or "temporar" in msg or "unavailable" in msg

			if attempt == max_attempts or not is_transient:
				raise

			# jitterless exponential backoff
			time.sleep(backoff)
			backoff = min(backoff * 2.0, 30.0)

	# Should not reach here
	if last_exc:
		raise last_exc
	return []


def normalize_row(row: Dict[str, str], line: VerseLine) -> Dict[str, str]:
    normalized: Dict[str, str] = {}
    for col in CSV_COLUMNS:
        if col == "Act":
            normalized[col] = line.act or ""
            continue
        if col == "Scene":
            normalized[col] = line.scene or ""
            continue
        if col == "Original line (old spelling)":
            normalized[col] = line.original
            continue

        value = row.get(col, "")
        if value is None:
            normalized[col] = ""
            continue

        # Serialize list-like JSON fields consistently
        if col in (
            "Word boundary positions (after syllables)",
            "Strong syntactic break positions (after syllables)",
        ):
            if isinstance(value, list):
                # store as comma-separated integers, e.g., "2,4,6,8"
                try:
                    normalized[col] = ",".join(str(int(x)) for x in value)
                except Exception:
                    normalized[col] = ",".join(str(x) for x in value)
            else:
                normalized[col] = str(value)
            continue

        # Encourage numeric-only for these fields
        if col in (
            "Total syllables (no contraction)",
            "Total syllables (with contraction)",
            "Caesura position",
        ):
            # keep only digits (and optional leading minus, though not expected)
            s = str(value).strip()
            # If it's already clean numeric, keep it; otherwise best-effort extract.
            if s.isdigit() or (s.startswith("-") and s[1:].isdigit()):
                normalized[col] = s
            else:
                digits = "".join(ch for ch in s if ch.isdigit())
                normalized[col] = digits if digits else "0"
            continue

        normalized[col] = str(value)
    return normalized


def process_file(client: OpenAI, xml_path: str) -> None:
	start_time = time.time()
	file_name = os.path.splitext(os.path.basename(xml_path))[0]
	final_output_path = os.path.join(OUTPUT_DIR, f"{file_name}.csv")
	output_path = temp_output_path(final_output_path)

	lines = extract_lines(xml_path)
	if not lines:
		print(f"No verse lines found in {xml_path}")
		return

	# NOS-style per-file metrics computed directly from TEI (no GPT required)
	rhymed_lines = count_rhymed_lines(lines)
	prose_words = extract_prose_word_count(xml_path)
	verse_words = sum(len(tokenize_words(ln.original)) for ln in lines)
	total_words = prose_words + verse_words
	prose_pct = (prose_words / total_words) * 100 if total_words else 0.0
	speech_counts = extract_speech_word_counts(xml_path)
	speech_index = compute_speech_length_index(speech_counts)

	total_lines = len(lines)
	total_chunks = (total_lines + CHUNK_SIZE - 1) // CHUNK_SIZE
	print(f"Processing {xml_path} ({total_lines} lines, {total_chunks} chunks)")

	feminine_yes_count = 0

	# Vertical statistics counters (Tarlinskaja-style) for this file
	positions = list(range(2, 12))  # 2–11
	wb_counts = {p: 0 for p in positions}
	ssb_counts = {p: 0 for p in positions}
	lines_counted_for_stats = 0

	with open(output_path, "w", newline="", encoding=CSV_ENCODING) as csv_file:
		writer = csv.DictWriter(csv_file, fieldnames=CSV_COLUMNS)
		writer.writeheader()

		# Build chunks once so we can schedule them in parallel
		chunks = list(chunked(lines, CHUNK_SIZE))
		if TESTING:
			chunks = chunks[:1]

		# Submit chunk jobs
		results_by_chunk: Dict[int, List[Dict[str, str]]] = {}
		failed_chunks: Dict[int, str] = {}

		def _run_chunk(idx_1based: int, ch: List[VerseLine]) -> List[Dict[str, str]]:
			# Worker function executed in threads
			return call_gpt(client, ch)

		def _write_ready_chunks() -> None:
			nonlocal next_to_write, feminine_yes_count, lines_counted_for_stats
			while next_to_write in results_by_chunk:
				ch = chunks[next_to_write - 1]
				rows = results_by_chunk.pop(next_to_write)

				if len(rows) != len(ch):
					print(
						f"Warning: row count mismatch (chunk {next_to_write} expected {len(ch)}, got {len(rows)}).",
						file=sys.stderr,
					)

				for j, line in enumerate(ch):
					row_data = rows[j] if j < len(rows) else {}
					normalized = normalize_row(row_data, line)
					writer.writerow(normalized)

					if normalized.get("Feminine rhyme", "").strip().lower() == "yes":
						feminine_yes_count += 1

					# Update vertical statistics
					lines_counted_for_stats += 1
					wb_raw = normalized.get("Word boundary positions (after syllables)", "").strip()
					if wb_raw:
						for part in wb_raw.split(","):
							part = part.strip()
							if part.isdigit():
								p = int(part)
								if p in wb_counts:
									wb_counts[p] += 1

					ssb_raw = normalized.get("Strong syntactic break positions (after syllables)", "").strip()
					if ssb_raw:
						for part in ssb_raw.split(","):
							part = part.strip()
							if part.isdigit():
								p = int(part)
								if p in ssb_counts:
									ssb_counts[p] += 1

					# Optional verbose printing
					if PRINT_EACH_LINE:
						print("---")
						for col in CSV_COLUMNS:
							print(f"{col}: {normalized[col]}")

				next_to_write += 1

		max_workers = 1 if TESTING else max(1, int(MAX_WORKERS))
		print(f"Using parallel chunk calls: max_workers={max_workers}")

		with ThreadPoolExecutor(max_workers=max_workers) as ex:
			future_map = {}
			for i, ch in enumerate(chunks, start=1):
				print(f"Queue chunk {i}/{len(chunks)}", flush=True)
				future = ex.submit(_run_chunk, i, ch)
				future_map[future] = i

			next_to_write = 1
			for fut in as_completed(future_map):
				idx = future_map[fut]
				try:
					rows = fut.result()
					results_by_chunk[idx] = rows
					print(f"Chunk {idx}/{len(chunks)} completed", flush=True)
				except Exception as exc:
					failed_chunks[idx] = str(exc)
					print(f"API error on chunk {idx}: {exc}", file=sys.stderr)

				# Write any chunks that are ready in order
				_write_ready_chunks()

		# Retry failed chunks sequentially so one missing chunk does not block all later writes.
		if failed_chunks:
			print(
				f"Retrying {len(failed_chunks)} failed chunk(s) sequentially (up to {FAILED_CHUNK_RETRIES} attempt(s) each)...",
				flush=True,
			)
			still_failed: Dict[int, str] = {}
			for idx in sorted(failed_chunks):
				ch = chunks[idx - 1]
				last_error = failed_chunks[idx]
				succeeded = False
				for retry_num in range(1, FAILED_CHUNK_RETRIES + 1):
					try:
						print(
							f"Retry chunk {idx}/{len(chunks)} attempt {retry_num}/{FAILED_CHUNK_RETRIES}",
							flush=True,
						)
						rows = call_gpt(client, ch)
						results_by_chunk[idx] = rows
						print(f"Chunk {idx}/{len(chunks)} recovered on retry {retry_num}", flush=True)
						succeeded = True
						break
					except Exception as exc:
						last_error = str(exc)
						print(
							f"Retry error on chunk {idx} attempt {retry_num}: {exc}",
							file=sys.stderr,
						)
				if not succeeded:
					still_failed[idx] = last_error

			# After retries, flush any chunks that are now ready in order.
			_write_ready_chunks()
			failed_chunks = still_failed

		# Final write flush in case there were no failures or retries filled gaps.
		_write_ready_chunks()

		if failed_chunks:
			failed_chunks_sorted = ",".join(str(x) for x in sorted(failed_chunks))
			print(
				f"Warning: {len(failed_chunks)} chunk(s) still failed after retry: {failed_chunks_sorted}",
				file=sys.stderr,
			)

		if next_to_write <= len(chunks):
			print(
				f"Warning: output stopped before chunk {next_to_write}; incomplete CSV written for {file_name}.",
				file=sys.stderr,
			)

	# Move main CSV into final destination
	shutil.move(output_path, final_output_path)
	print(f"Wrote line-level CSV: {final_output_path}")

	# Write per-file vertical statistics summary
	final_stats_path = os.path.join(OUTPUT_DIR, f"{file_name}__vertical_stats.csv")
	stats_path = temp_output_path(final_stats_path)
	with open(stats_path, "w", newline="", encoding=CSV_ENCODING) as stats_file:
		fieldnames = ["Type", "Position", "Count", "Percent_of_lines", "Total_lines"]
		w = csv.DictWriter(stats_file, fieldnames=fieldnames)
		w.writeheader()
		denom = max(lines_counted_for_stats, 1)
		for p in positions:
			w.writerow(
				{
					"Type": "Word boundaries",
					"Position": str(p),
					"Count": str(wb_counts[p]),
					"Percent_of_lines": f"{(wb_counts[p] / denom) * 100:.2f}",
					"Total_lines": str(lines_counted_for_stats),
				}
			)
		for p in positions:
			w.writerow(
				{
					"Type": "Strong syntactic breaks",
					"Position": str(p),
					"Count": str(ssb_counts[p]),
					"Percent_of_lines": f"{(ssb_counts[p] / denom) * 100:.2f}",
					"Total_lines": str(lines_counted_for_stats),
				}
			)

	# Move stats file into final destination
	shutil.move(stats_path, final_stats_path)
	print(f"Wrote vertical statistics: {final_stats_path}")

	# Write NOS-inspired summary metrics for this file
	final_nos_path = os.path.join(OUTPUT_DIR, f"{file_name}__nos_metrics.csv")
	nos_path = temp_output_path(final_nos_path)
	with open(nos_path, "w", newline="", encoding=CSV_ENCODING) as nos_file:
		fieldnames = ["Metric", "Value"]
		w = csv.DictWriter(nos_file, fieldnames=fieldnames)
		w.writeheader()
		# Table 25.2-style
		w.writerow({"Metric": "Verse lines", "Value": str(total_lines)})
		w.writerow({"Metric": "Rhymed lines (adjacent orthographic proxy)", "Value": str(rhymed_lines)})
		rhyme_pct = (rhymed_lines / total_lines) * 100 if total_lines else 0.0
		w.writerow({"Metric": "Rhyme (%)", "Value": f"{rhyme_pct:.2f}"})
		w.writerow({"Metric": "Prose words", "Value": str(prose_words)})
		w.writerow({"Metric": "Verse words", "Value": str(verse_words)})
		w.writerow({"Metric": "Prose (%) by word count", "Value": f"{prose_pct:.2f}"})
		# Table 25.4-style speech length index
		w.writerow({"Metric": "Speech length mode (words)", "Value": speech_index["mode_words"]})
		w.writerow({"Metric": "Speeches 3–6 as % of speeches 3–10", "Value": speech_index["pct_3_6_of_3_10"]})
		w.writerow({"Metric": "Total speeches (counted by <sp>)", "Value": str(len(speech_counts))})
		# Your scansion-derived aggregate
		fem_pct = (feminine_yes_count / max(lines_counted_for_stats, 1)) * 100
		w.writerow({"Metric": "Feminine endings (%)", "Value": f"{fem_pct:.2f}"})
		w.writerow({"Metric": "Lines counted for vertical stats", "Value": str(lines_counted_for_stats)})

	shutil.move(nos_path, final_nos_path)
	print(f"Wrote NOS-style metrics: {final_nos_path}")

	elapsed = time.time() - start_time
	print(f"Processed {file_name} in {elapsed:.2f} seconds")
	update_process_time_log(file_name, elapsed)


def main() -> None:
	if not os.path.isdir(INPUT_DIR):
		print(f"Input directory not found: {INPUT_DIR}", file=sys.stderr)
		sys.exit(1)

	client = OpenAI(api_key=OPENAI_API_KEY)
	xml_files = list(iter_xml_files(INPUT_DIR))
	if not xml_files:
		print(f"No XML files found under {INPUT_DIR}")
		return

	print(f"Found {len(xml_files)} XML file(s).")
	for index, xml_path in enumerate(xml_files, start=1):
		print(f"\nFile {index}/{len(xml_files)}")
		process_file(client, xml_path)


if __name__ == "__main__":
	main()
