import os
import pandas as pd
from collections import Counter, defaultdict
import numpy as np

# =========================
# PATHS
# =========================

DATA_DIR = "output"          # folder with CSV files
METADATA_XLSX = "metadata/deep_tcp.xlsx"
OUTPUT_DIR = "tables"

os.makedirs(OUTPUT_DIR, exist_ok=True)

import warnings
warnings.filterwarnings(
    "ignore",
    message="DataFrame is highly fragmented"
)


# =========================
# LOAD METADATA
# =========================

meta_raw = pd.read_excel(METADATA_XLSX)

# Collapse to one row per TCP (fast + no fragmentation)
meta = (
    meta_raw
    .sort_values("TCP")
    .groupby("TCP", as_index=False)
    .first()
    .copy()   # defragment → silences PerformanceWarning
)

# Build lookup (keep extra metadata for later use)
meta_lookup = (
    meta
    .set_index("TCP")[["item_title", "date_first_performance_brit_display", "Date", "year_int"]]
    .to_dict(orient="index")
)

# =========================
# HELPERS
# =========================

def clean_stress_pattern(s):
    """
    Keep only 0/1 characters.
    Returns list[int].

    NOTE: We prefer reading the stress column as string to preserve leading zeros.
    This function also tolerates numeric inputs as a fallback.
    """
    if s is None or (isinstance(s, float) and np.isnan(s)):
        return []
    if not isinstance(s, str):
        # fallback for numeric/object values
        try:
            # if it's a float like 1010.0, drop the .0
            if isinstance(s, float) and s.is_integer():
                s = str(int(s))
            else:
                s = str(s)
        except Exception:
            return []
    return [int(c) for c in s if c in ("0", "1")]

def normalize_meter(label):
    label = str(label).lower()
    if "iambic pentameter" in label and "feminine" not in label:
        return "ip"
    if "feminine" in label:
        return "ip_feminine"
    return "other"

def find_meter_column(df):
    """
    Robustly identify the meter label column.
    """
    candidates = [
        "Meter label",
        "Meter",
        "Meter_Label",
        "Meter classification",
        "Meter (auto)"
    ]
    for c in candidates:
        if c in df.columns:
            return c
    raise KeyError(
        f"No meter column found.\nAvailable columns:\n{list(df.columns)}"
    )

def find_stress_column(df):
    """
    Robustly identify the stress pattern column.
    """
    candidates = [
        "Stress pattern (0/1)",
        "Stress pattern",
        "stress pattern (0/1)",
        "stress pattern",
        "StressPattern",
        "Stress_Pattern",
        "Prominence (0/1)",
        "Prominence pattern (0/1)"
    ]
    for c in candidates:
        if c in df.columns:
            return c
    return None

def safe_mean(values):
    """
    Mean that returns NaN for empty lists (no NumPy warnings).
    """
    return np.mean(values) if values else np.nan

# =========================
# GLOBAL AGGREGATES
# =========================

global_stress_by_position = defaultdict(list)
global_caesura = Counter()

# =========================
# PER-PLAY (WIDE) TABLES
# =========================

master_basic = []   # meter + syllables + feminine (wide but readable)
master_rhythm = []  # caesura + stress indices (wide but readable)
tarlinskaja_b1 = []  # per-play stress frequencies laid out like Tarlinskaja Table B.1

# =========================
# PROCESS FILES
# =========================

for fname in sorted(os.listdir(DATA_DIR)):
    if not fname.endswith(".csv"):
        continue

    tcp_id = fname.replace(".csv", "")
    csv_path = os.path.join(DATA_DIR, fname)

    # Read header first so we can preserve leading zeros in stress patterns
    header_cols = list(pd.read_csv(csv_path, nrows=0).columns)

    # detect stress column name from header (before full read)
    stress_col_name = None
    for c in [
        "Stress pattern (0/1)",
        "Stress pattern",
        "stress pattern (0/1)",
        "stress pattern",
        "StressPattern",
        "Stress_Pattern",
        "Prominence (0/1)",
        "Prominence pattern (0/1)"
    ]:
        if c in header_cols:
            stress_col_name = c
            break

    # full read: force stress column to string if present (preserves leading zeros)
    if stress_col_name:
        df = pd.read_csv(csv_path, dtype={stress_col_name: str})
    else:
        df = pd.read_csv(csv_path)

    # --- metadata ---
    meta_row = meta_lookup.get(tcp_id, {})
    title = meta_row.get("item_title", tcp_id)
    # if item_title exists but is NaN/blank, fall back to TCP id
    if pd.isna(title) or str(title).strip().lower() in ("", "nan"):
        title = tcp_id

    perf = meta_row.get("date_first_performance_brit_display", None)
    date = meta_row.get("Date", None)  # fallback
    year = meta_row.get("year_int", None)  # fallback

    # prefer first-performance display string, otherwise year, otherwise old Date
    date_label = perf if (pd.notna(perf) and str(perf).strip().lower() not in ("", "nan")) else (year if pd.notna(year) else date)

    # --- key columns (safe) ---
    meter_col = find_meter_column(df)
    stress_col = find_stress_column(df)
    # prefer the header-detected name (it matches the dtype override above)
    if stress_col_name:
        stress_col = stress_col_name

    syl_col = "Total syllables (with contraction)"
    syl = df[syl_col] if syl_col in df.columns else pd.Series(dtype=float)

    fem_col = "Feminine rhyme"
    fem = df[fem_col].astype(str).str.lower().eq("yes") if fem_col in df.columns else pd.Series(dtype=bool)

    caesura_col = "Caesura position"
    has_caesura = caesura_col in df.columns

    # =========================
    # STRESS PROFILES (PER PLAY)
    # =========================

    play_stress = defaultdict(list)
    stress_lines_used = 0  # number of rows with at least one 0/1 digit

    for s in df[stress_col] if stress_col else []:
        pattern = clean_stress_pattern(s)
        if pattern:
            stress_lines_used += 1
        for i, val in enumerate(pattern):
            play_stress[i + 1].append(val)
            global_stress_by_position[i + 1].append(val)

    strong = [2, 4, 6, 8, 10]
    weak = [1, 3, 5, 7, 9]

    # Per-position % stressed (1–10) for Tarlinskaja-like table
    pos_pct = {}
    for p in range(1, 11):
        # default 0.0 if no observations for that position
        pos_pct[p] = (safe_mean(play_stress[p]) * 100) if play_stress[p] else 0.0

    mean_strong = safe_mean([np.mean(play_stress[p]) for p in strong if play_stress[p]])
    mean_weak = safe_mean([np.mean(play_stress[p]) for p in weak if play_stress[p]])

    # default 0.0 if missing
    mean_strong = mean_strong if not np.isnan(mean_strong) else 0.0
    mean_weak = mean_weak if not np.isnan(mean_weak) else 0.0
    contrast = (mean_strong - mean_weak)

    stress_pos10 = (safe_mean(play_stress[10]) * 100) if play_stress[10] else 0.0

    # =========================
    # CAESURA (PER PLAY, BINS)
    # =========================

    no_pause_pct = 0.0
    after4_pct = 0.0
    after5_pct = 0.0
    after6_pct = 0.0
    after7_pct = 0.0
    caesura_lines_used = 0  # number of non-null caesura rows used

    if has_caesura:
        c = df[caesura_col].dropna()
        # interpret 0 as "no clear pause" (as in your paper outline)
        n_c = len(c)
        caesura_lines_used = n_c
        if n_c > 0:
            c_int = c.astype(int)
            no_pause_pct = (c_int == 0).mean() * 100
            after4_pct = (c_int == 4).mean() * 100
            after5_pct = (c_int == 5).mean() * 100
            after6_pct = (c_int == 6).mean() * 100
            after7_pct = (c_int == 7).mean() * 100

    # =========================
    # WIDE PER-PLAY SUMMARY ROW
    # =========================

    meter_counts = Counter(df[meter_col].apply(normalize_meter))
    n_lines = len(df) if len(df) else np.nan

    # Table A: basic metrical profile (meter + syllables + feminine)
    master_basic.append({
        "Play": title,
        "TCP": tcp_id,
        "N lines": n_lines,

        "% iambic pentameter": (meter_counts["ip"] / n_lines * 100) if n_lines else np.nan,
        "% iambic pentameter (feminine)": (meter_counts["ip_feminine"] / n_lines * 100) if n_lines else np.nan,
        "% other meter": (meter_counts["other"] / n_lines * 100) if n_lines else np.nan,

        "% syllables = 10 (with contraction)": (syl == 10).mean() * 100 if len(syl) else np.nan,
        "% syllables = 11 (with contraction)": (syl == 11).mean() * 100 if len(syl) else np.nan,
        "% syllables ≤ 9 (with contraction)": (syl <= 9).mean() * 100 if len(syl) else np.nan,
        "% syllables ≥ 12 (with contraction)": (syl >= 12).mean() * 100 if len(syl) else np.nan,
        "Mean syllables (with contraction)": syl.mean() if len(syl) else np.nan,

        "Feminine ending %": fem.mean() * 100 if len(fem) else np.nan
    })

    # Table B: rhythm indices (caesura + stress summaries)
    master_rhythm.append({
        "Play": title,
        "TCP": tcp_id,
        "N lines": n_lines,
        "Stress lines used": stress_lines_used,
        "Caesura lines used": caesura_lines_used,

        "% caesura = 0 (no pause)": no_pause_pct,
        "% caesura after 4": after4_pct,
        "% caesura after 5": after5_pct,
        "% caesura after 6": after6_pct,
        "% caesura after 7": after7_pct,

        "Mean stress (strong positions 2,4,6,8,10) %": mean_strong * 100 if not np.isnan(mean_strong) else np.nan,
        "Mean stress (weak positions 1,3,5,7,9) %": mean_weak * 100 if not np.isnan(mean_weak) else np.nan,
        "Strong–weak contrast (S−W) %": contrast * 100 if not np.isnan(contrast) else np.nan,
        "Stress at position 10 %": stress_pos10
    })

    # =========================
    # TARLINSKAJA TABLE B.1-LIKE ROW
    # =========================

    tarlinskaja_b1.append({
        "Play": title,
        "Stress lines used": stress_lines_used,
        "2": pos_pct[2],
        "4": pos_pct[4],
        "6": pos_pct[6],
        "8": pos_pct[8],
        "10": pos_pct[10],
        "Mean (strong)": safe_mean([pos_pct[p] for p in strong if not np.isnan(pos_pct[p])]),
        "1": pos_pct[1],
        "3": pos_pct[3],
        "5": pos_pct[5],
        "7": pos_pct[7],
        "9": pos_pct[9],
        "Mean (weak)": safe_mean([pos_pct[p] for p in weak if not np.isnan(pos_pct[p])]),
        "Number of lines": n_lines
    })

# =========================
# SAVE TABLES (FEWER, WIDER)
# =========================

pd.DataFrame(master_basic).round(1).to_csv(f"{OUTPUT_DIR}/table_master_play_metrics_basic.csv", index=False)
pd.DataFrame(master_rhythm).round(1).to_csv(f"{OUTPUT_DIR}/table_master_play_metrics_rhythm.csv", index=False)
pd.DataFrame(tarlinskaja_b1).round(1).to_csv(f"{OUTPUT_DIR}/table_tarlinskaja_B1_style_stress.csv", index=False)

print("Wide play-level tables generated successfully.")
