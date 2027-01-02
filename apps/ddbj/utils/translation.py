import re
import logging
import numpy as np
from Bio.Data import CodonTable
from Bio.Seq import Seq
from Bio.SeqFeature import BeforePosition, AfterPosition, FeatureLocation, ExactPosition

logger = logging.getLogger(__name__)


class _CodonCache(dict):
    """コドン（大文字）→ アミノ酸。初めてのコドンだけ Biopython に訳させて覚える。"""
    def __init__(self, table_id):
        self.table_id = table_id

    def __missing__(self, codon):
        aa = self[codon] = str(Seq(codon).translate(table=self.table_id))
        return aa


_codon_caches = {}


# NumPy でまとめて訳すための表（issue #28）。塩基 → 0..3（T C A G）、それ以外は 255
_BASES = "TCAG"
_BASE_INDEX = np.full(256, 255, dtype=np.uint8)
for _i, _b in enumerate(_BASES.encode("ascii")):
    _BASE_INDEX[_b] = _i
_np_tables = {}


def _np_table(table_id, cache):
    """コドン番号（16a + 4b + c）→ アミノ酸 1 文字の配列。中身は Biopython に訳させた _CodonCache と同じ。"""
    table = _np_tables.get(table_id)
    if table is None:
        aas = "".join(cache[a + b + c] for a in _BASES for b in _BASES for c in _BASES)
        table = _np_tables[table_id] = np.frombuffer(aas.encode("ascii"), dtype=np.uint8)
    return table


def translate_codons(seq, table_id):
    """長さが 3 の倍数の塩基配列（str）を訳す。結果もエラーも str(Seq(seq).translate(table=table_id)) と同じ。

    Biopython はコドンごとに曖昧塩基と終止コドンの判定を通るので、CDS が多いと遅い（2026-12-29）。
    ACGT だけの配列は NumPy で一度に引く（コドンを 1 つずつ辞書で引くループも遅いため。issue #28）。
    曖昧塩基（N、R など）・U・ASCII 以外を含む配列と、長さが 3 の倍数でない配列は、コドンごとに引く。
    """
    cache = _codon_caches.get(table_id)
    if cache is None:
        cache = _codon_caches[table_id] = _CodonCache(table_id)
    seq = seq.upper()
    if len(seq) % 3 == 0 and seq.isascii():
        idx = _BASE_INDEX[np.frombuffer(seq.encode("ascii"), dtype=np.uint8)]
        if not (idx == 255).any():
            idx = idx.reshape(-1, 3)
            codons = idx[:, 0] * 16 + idx[:, 1] * 4 + idx[:, 2]
            return _np_table(table_id, cache)[codons].tobytes().decode("ascii")
    return "".join([cache[seq[i:i + 3]] for i in range(0, len(seq), 3)])


def get_cds_translation_params(feature, default_table_id):
    """
    CDSフィーチャーの transl_table と codon_start を安全に取得する共通関数
    """
    table_id = default_table_id
    if "transl_table" in feature.qualifiers:
        try:
            table_id = int(feature.qualifiers["transl_table"][0])
        except ValueError:
            pass
    if table_id == 0:
        table_id = 1
        
    codon_start = 1
    if "codon_start" in feature.qualifiers:
        try:
            codon_start = int(feature.qualifiers["codon_start"][0])
        except ValueError:
            pass
    if codon_start not in [1, 2, 3]:
        codon_start = 1
        
    return table_id, codon_start

def get_insdc_translation(feature, record, table_id, codon_start, cv_terms=None):
    """
    INSDC仕様に準拠した翻訳アミノ酸配列を生成する（端数処理、M強制置換、transl_except対応）
    """
    try:
        nuc_seq = feature.extract(record.seq)
    except Exception as e:
        logger.debug(f"Failed to extract CDS sequence for translation: {e}", exc_info=True)
        return None

    cds_seq = nuc_seq[codon_start - 1:]
    main_len = len(cds_seq) - (len(cds_seq) % 3)
    main_seq = cds_seq[:main_len]
    remainder_seq = cds_seq[main_len:]

    aa_seq = translate_codons(str(main_seq), table_id) if main_len > 0 else ""
    loc = feature.location
    if not loc:
        return None

    first_part = loc.parts[0]
    last_part = loc.parts[-1]

    if loc.strand == -1:
        is_5_complete = not isinstance(first_part.end, AfterPosition)
        is_3_complete = not isinstance(last_part.start, BeforePosition)
    else:
        is_5_complete = not isinstance(first_part.start, BeforePosition)
        is_3_complete = not isinstance(last_part.end, AfterPosition)

    # 3' が不完全な場合の端数塩基のパディング処理
    if not is_3_complete and len(remainder_seq) > 0:
        padded_seq = str(remainder_seq).ljust(3, 'N')
        try:
            extra_aa = str(Seq(padded_seq).translate(table=table_id))
            if extra_aa != "X":
                aa_seq += extra_aa
        except Exception as e:
            logger.debug(f"Failed to translate 3' partial remainder codon: {e}", exc_info=True)

    # transl_except の処理
    if "transl_except" in feature.qualifiers:
        amino_acids_dict = cv_terms.get("amino_acids", {}) if cv_terms else {}
        aa_code_map = {k.lower(): v.get("code", "X") for k, v in amino_acids_dict.items()}
        
        aa_list = list(aa_seq)
        for te in feature.qualifiers["transl_except"]:
            match = re.search(r'pos:.*?(\d+)\.\.(\d+).*?aa:([a-zA-Z]{3,4})', te, re.IGNORECASE)
            if match:
                start_pos = int(match.group(1))
                end_pos = int(match.group(2))
                aa_code = match.group(3)
                
                aa_1letter = aa_code_map.get(aa_code.lower())
                
                if not aa_1letter:
                    if aa_code.lower() == "sec": aa_1letter = "U"
                    elif aa_code.lower() == "pyl": aa_1letter = "O"
                    elif aa_code.lower() == "ter": aa_1letter = "*"
                    else:
                        from Bio.Data.IUPACData import protein_letters_3to1
                        aa_1letter = protein_letters_3to1.get(aa_code.capitalize())
                
                if aa_1letter:
                    try:
                        te_loc = FeatureLocation(ExactPosition(start_pos-1), ExactPosition(end_pos), strand=loc.strand)
                        start_in_cds = 0
                        current_len = 0
                        for part in loc.parts:
                            p_start = int(part.start)
                            p_end = int(part.end)
                            
                            if (start_pos-1 >= p_start and start_pos-1 < p_end) or (end_pos > p_start and end_pos <= p_end):
                                if loc.strand == -1:
                                    offset = p_end - end_pos
                                else:
                                    offset = (start_pos-1) - p_start
                                start_in_cds = current_len + offset
                                break
                            current_len += len(part)
                        
                        aa_index = (start_in_cds - (codon_start - 1)) // 3
                        
                        if 0 <= aa_index < len(aa_list):
                            aa_list[aa_index] = aa_1letter
                    except Exception as e:
                        logger.debug(f"Failed to apply transl_except substitution: {e}", exc_info=True)
        aa_seq = "".join(aa_list)

    # 開始コドンの 'M' 強制変換ロジック
    if is_5_complete and codon_start == 1 and len(cds_seq) >= 3:
        first_codon = str(cds_seq[:3]).upper()
        try:
            start_codons = CodonTable.unambiguous_dna_by_id[table_id].start_codons
            if first_codon in start_codons:
                aa_seq = "M" + aa_seq[1:]
        except KeyError:
            pass

    if aa_seq.endswith("*"):
        aa_seq = aa_seq[:-1]

    return aa_seq