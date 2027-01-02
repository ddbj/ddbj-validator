import bisect
import re
import logging
from common.rules.base import BaseRule
from Bio.SeqFeature import CompoundLocation, BeforePosition, AfterPosition
from Bio.Data import CodonTable
from Bio.Seq import Seq
from apps.ddbj.utils.location import get_introns_from_join, get_feature_positions, has_remote_part
from apps.ddbj.utils.features import is_pseudogene
from apps.ddbj.db_metadata import get_expected_transl_table
from apps.ddbj.parser import _parse_location_string
from intervaltree import IntervalTree
from apps.ddbj.utils.translation import get_cds_translation_params, get_insdc_translation, translate_codons

logger = logging.getLogger(__name__)

# AXS5290 で探す N の連続の最短長
MIN_N_STRETCH = 100
_N_STRETCH_PATTERN = re.compile(r'[Nn]{%d,}' % MIN_N_STRETCH)
# 連続の終わりを探すときに一度に比べる長さ（大きい順に試して半分ずつにする）
_N_STRETCH_STEPS = [1 << k for k in range(12, -1, -1)]


def _n_stretches(seq_str):
    """配列中の N の連続（MIN_N_STRETCH 以上）を (start, end) の 0 始まり半開区間で返す。

    re.finditer(r'[Nn]{100,}') と同じ結果になる。正規表現は 1 文字ずつ進むので、1.5 GB の
    FASTA でこれだけで十数秒かかっていた（2026-11-05）。配列は小文字で持っていて N の大小が
    混ざることはまず無いので、片方しか無ければ str.find（C の部分文字列探索）で連続の頭を探し、
    終わりは大きな塊から startswith で比べて延ばす。大小が混ざる配列だけ正規表現で探す。
    """
    has_upper = 'N' in seq_str
    has_lower = 'n' in seq_str
    if has_upper and has_lower:
        return [(m.start(), m.end()) for m in _N_STRETCH_PATTERN.finditer(seq_str)]
    if not (has_upper or has_lower):
        return []
    c = 'N' if has_upper else 'n'
    seed = c * MIN_N_STRETCH
    chunks = [(c * size, size) for size in _N_STRETCH_STEPS]
    stretches = []
    pos = 0
    while True:
        start = seq_str.find(seed, pos)
        if start < 0:
            break
        # 前の連続の終わり（pos）の文字は N ではないので、見つかった位置が連続の先頭になる
        end = start + MIN_N_STRETCH
        for chunk, size in chunks:
            while seq_str.startswith(chunk, end):
                end += size
        stretches.append((start, end))
        pos = end
    return stretches

# 翻訳ヘルパーは apps/ddbj/utils/translation.py に一本化（get_cds_translation_params / get_insdc_translation）。
# 旧 get_conceptual_translation は未使用（transl_except 非対応の簡易版）だったため削除した。

# 機器モデル名 → シーケンスプラットフォームの判定テーブル（_determine_platform 用）。
# 完全一致を先に評価し、その後で正規表現を「リストの順序どおり」に評価する（順序依存のため変更不可）。
_PLATFORM_EXACT_MAP = {
    "UG 100": "ULTIMA",
    "GENIUS": "GENAPSYS", "Genapsys Sequencer": "GENAPSYS", "GS111": "GENAPSYS",
    "GenoCare 1600": "GENEMIND", "GenoLab M": "GENEMIND", "FASTASeq 300": "GENEMIND",
    "SURFSeq 5000": "GENEMIND", "SURFSeq Q": "GENEMIND",
    "Tapestri": "TAPESTRI",
    "Sentosa SQ301": "VELA_DIAGNOSTICS",
    "Saluseq Nimbo": "SALUS", "Salus Pro": "SALUS", "Salus EVO": "SALUS",
    "G-seq500": "GENEUS_TECH",
    "G4": "SINGULAR_GENOMICS",
}
# (正規表現パターン, フラグ, プラットフォーム) を上から順に評価する。
_PLATFORM_REGEX_RULES = [
    (r'454', re.IGNORECASE, "LS454"),
    (r'illumina|nextseq|hiseq', re.IGNORECASE, "ILLUMINA"),
    (r'solid', re.IGNORECASE, "ABI_SOLID"),
    (r'pacbio', re.IGNORECASE, "PACBIO_SMRT"),
    (r'onso|revio', re.IGNORECASE, "PACBIO_SMRT"),
    (r'bgiseq|mgiseq|cycloneseq', re.IGNORECASE, "BGISEQ"),
    (r'dnbseq', re.IGNORECASE, "DNBSEQ"),
    # 「Nanopore …」表記は model の綴りに依らず OXFORD_NANOPORE と判定する。
    # （後段の case-sensitive な r'ION' は MinION/GridION/PromethION のみ拾い、
    #  "MinINO" のような綴り違いを取りこぼすため、語そのものを補完する。）
    (r'nanopore', re.IGNORECASE, "OXFORD_NANOPORE"),
    (r'AB 5500', 0, "ABI_SOLID"),
    (r'Ion', 0, "ION_TORRENT"),
    (r'Sequel', 0, "PACBIO_SMRT"),
    (r'ION', 0, "OXFORD_NANOPORE"),
    (r'AB 3', 0, "CAPILLARY"),
    (r'Helicos HeliScope', 0, "HELICOS"),
    (r'Complete', 0, "COMPLETE_GENOMICS"),
    (r'Element', 0, "ELEMENT"),
]

class AXS2080(BaseRule):
    rule_id = "AXS2080"
    internal_ignore = False  # 表の Internal ignore: false（公開を止める error）
    alternate_id = "JP0039"
    target = "source"
    description = "The source feature location exceeds the sequence length."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        seq_len = len(record.seq)
        if seq_len == 0 or record.id == "COMMON": 
            return results
        
        for feature in self.get_features(record, "source"):
            if feature.location:
                # リモートエントリを除外したローカルパーツのみを抽出
                local_parts = [p for p in getattr(feature.location, "parts", [feature.location]) if getattr(p, "ref", None) is None]
                if not local_parts:
                    continue
                
                # ローカルパーツの中での最大値を計算
                end_val = max(int(p.end) for p in local_parts)
                if end_val > seq_len:
                    msg = f"{self.description} (Sequence length: {seq_len}, Local location end: {end_val})"
                    results.append(self.feature_result(record, feature, msg, level="error"))
                    
        return results


class AXS2090(BaseRule):
    rule_id = "AXS2090"
    internal_ignore = False  # 表の Internal ignore: false（公開を止める error）
    alternate_id = "JP1034"
    target = "location"
    description = "Location is out of the sequence range."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        seq_len = len(record.seq)
        if seq_len == 0 or record.id == "COMMON": 
            return results
        
        for feature in self.get_features(record):
            if feature.type == "source": 
                continue
                
            if feature.location:
                # リモートエントリを除外したローカルパーツのみを抽出
                local_parts = [p for p in getattr(feature.location, "parts", [feature.location]) if getattr(p, "ref", None) is None]
                if not local_parts:
                    continue
                
                # ローカルパーツの中での最小startと最大endを計算
                start_val = min(int(p.start) for p in local_parts)
                end_val = max(int(p.end) for p in local_parts)
                
                if start_val < 0 or end_val > seq_len:
                    msg = f"{self.description} (Sequence length: {seq_len}, Local location range: {start_val+1}..{end_val})"
                    results.append(self.feature_result(record, feature, msg, level="error"))
                    
        return results
        

class AXS5090(BaseRule):
    rule_id = "AXS5090"
    internal_ignore = False  # 表の Internal ignore: false（公開を止める error）
    alternate_id = "JP0045"
    target = "sequence"
    description = "Sequences annotated as gap or assembly_gap must consist entirely of 'N'."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        if record.id == "COMMON":
            return results

        for f_type in ("gap", "assembly_gap"):
            for feature in self.get_features(record, f_type):
                if not feature.location:
                    continue
                try:
                    feat_seq = str(feature.extract(record.seq)).upper()
                    if feat_seq and len(feat_seq.replace('N', '')) > 0:
                        results.append(self.feature_result(record, feature, self.description, level="error"))
                except Exception as e:
                    logger.debug(f"Failed to extract gap/assembly_gap sequence ({f_type}): {e}", exc_info=True)
                    
        return results
        
class AXS5100(BaseRule):
    rule_id = "AXS5100"
    alternate_id = "JP0112"
    target = "sequence"
    description = "Consecutive 'N's is longer than the corresponding gap feature."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        if record.id == "COMMON":
            return results

        seq_str = str(record.seq).upper()
        seq_len = len(seq_str)
        if seq_len == 0:
            return results

        for f_type in ("gap", "assembly_gap"):
            for feature in self.get_features(record, f_type):
                if not feature.location:
                    continue
                
                try:
                    parts = getattr(feature.location, "parts", [feature.location])
                    is_extended = False
                    
                    for part in parts:
                        start = int(part.start)
                        end = int(part.end)
                        
                        if start > 0 and seq_str[start - 1] == 'N':
                            is_extended = True
                        if end < seq_len and seq_str[end] == 'N':
                            is_extended = True
                            
                    if is_extended:
                        results.append(self.feature_result(record, feature, self.description, level="warning"))
                except Exception as e:
                    logger.debug(f"Failed to check consecutive Ns around gap feature ({f_type}): {e}", exc_info=True)
                    
        return results                

class AXS5290(BaseRule):
    rule_id = "AXS5290"
    alternate_id = "JP0046"
    target = "gap"
    description = "Consecutive 'N's must be annotated with a gap or assembly_gap feature."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        if record.id == "COMMON":
            return results

        seq_str = str(record.seq)
        if not seq_str:
            return results

        n_stretches = _n_stretches(seq_str)
        if not n_stretches:
            return results

        gap_intervals = []
        for f_type in ("gap", "assembly_gap"):
            for feature in self.get_features(record, f_type):
                if feature.location:
                    parts = getattr(feature.location, "parts", [feature.location])
                    for part in parts:
                        gap_intervals.append((int(part.start), int(part.end)))

        # gap を並べて、接する・重なるものをまとめた区間にしておく（2026-10-31）。
        # 以前は N の連続ごとに gap を全部調べ直していて、assembly_gap が 100 万ある登録で
        # このルールだけで数分かかっていた。N の連続の先頭から gap で途切れずに覆える範囲は、
        # 先頭を含むまとめた区間の終わりまでなので、二分探索で 1 回引けばよい。
        merged = []
        for g_start, g_end in sorted(gap_intervals):
            if g_end <= g_start:
                continue
            if merged and g_start <= merged[-1][1]:
                if g_end > merged[-1][1]:
                    merged[-1][1] = g_end
            else:
                merged.append([g_start, g_end])
        merged_starts = [m[0] for m in merged]

        for n_start, n_end in n_stretches:
            uncovered_start = n_start
            i = bisect.bisect_right(merged_starts, n_start) - 1
            if i >= 0 and merged[i][1] > n_start:
                uncovered_start = merged[i][1]

            if uncovered_start < n_end:
                msg = f"{self.description} (Found >= 100 'N's at {n_start + 1}..{n_end})"
                results.append(self.format_result(
                    entry_id=record.id,
                    message=msg,
                    level="warning",
                    feature_type="sequence",
                    location=f"{n_start + 1}..{n_end}"
                ))

        return results
        
class AXS5210(BaseRule):
    """assembly_gap の合計が配列長の 50% を超えていれば warning。

    entry 単位の指摘なので details 行に location 列が出ない（reporter の show_location は
    常に False。feature_type="sequence" の行は line も [FILE] になる）。どこがどれだけ効いて
    いるのか分かるよう、**gap の実数・比率・本数・最長 gap の位置を message に入れる**。
    gap 1 本ごとに 1 件出すことはしない（実データで 1 entry に gap が 2,000 本を超える例がある）。
    """
    rule_id = "AXS5210"
    alternate_id = "SVP0020, AXS0001"
    target = "gap"
    description = "Gap content exceeds 50% of sequence."
    requires_rdb = False

    def validate(self, record, context):
        results = []
        seq_len = len(record.seq)
        
        if seq_len == 0:
            return results
            
        total_gap_length = 0
        gap_count = 0
        longest_len = 0
        longest_loc = ""
        for feature in self.get_features(record, "assembly_gap"):
            if not feature.location:
                continue
            gap_len = len(feature.location)
            total_gap_length += gap_len
            gap_count += 1
            if gap_len > longest_len:
                longest_len = gap_len
                longest_loc = getattr(feature, "original_location", "") or str(feature.location)
                
        gap_ratio = total_gap_length / seq_len
        if gap_ratio > 0.5:
            # 値は entry ごとに違うので `(Found: ...)` の体裁にする。summary は 2 件以上のとき
            # これを `(Example: ...)` へ書き換えるので、代表値だと分かる形で出る（reporter の既存挙動）。
            gaps_label = "gap" if gap_count == 1 else "gaps"
            detail = (f"(Found: {total_gap_length:,} / {seq_len:,} bases are gaps, {gap_ratio:.1%}; "
                      f"{gap_count:,} {gaps_label}, longest {longest_len:,} bases at {longest_loc})")
            results.append(self.format_result(
                entry_id=record.id, message=f"{self.description} {detail}", level="warning",
                feature_type="sequence"
            ))
            
        return results
        
class AXS6810(BaseRule):
    rule_id = "AXS6810"
    alternate_id = "SVP0510, AXS0002"
    target = "CDS, intron"
    description = "Non-canonical splice sites: GT-AG/GC-AG rule violation."
    requires_rdb = False

    def validate(self, record, context):
        results = []

        for feature in self.get_features(record, "intron"):
            if not feature.location:
                continue
            # 他の entry を指す part（remote location）は配列を取り出せない（extract が例外を出し、
            # この entry の検査がまとめて抜けていた）。引用先は ANN2140 で手で確かめてもらう
            if has_remote_part(feature.location):
                continue

            seq = feature.location.extract(record.seq).upper()
            seq_str = str(seq)
            if len(seq_str) >= 4:
                # canonical は GT-AG に加え、2 番目に多い GC-AG も許容（warning 多発防止）
                if not (seq_str.startswith(("GT", "GC")) and seq_str.endswith("AG")):
                    loc_str = getattr(feature, 'original_location', str(feature.location))
                    msg = f"{self.description} (Found: {seq_str[:2]}-{seq_str[-2:]} at {loc_str})"
                    results.append(self.feature_result(record, feature, msg, level="warning"))
                        
        for feature in self.get_features(record, "CDS"):
            if not feature.location:
                continue
                
            strand = feature.location.strand
            loc_str = getattr(feature, 'original_location', str(feature.location))
            
            for intron in get_introns_from_join(feature, len(record.seq)):
                intron_seq = record.seq[intron["start"]:intron["end"]]
                if strand == -1:
                    intron_seq = intron_seq.reverse_complement()
                
                intron_str = str(intron_seq).upper()
                if len(intron_str) >= 4:
                    # canonical は GT-AG に加え GC-AG も許容（warning 多発防止）
                    if not (intron_str.startswith(("GT", "GC")) and intron_str.endswith("AG")):
                        msg = f"{self.description} (Found: {intron_str[:2]}-{intron_str[-2:]} in CDS at {loc_str})"
                        results.append(self.feature_result(record, feature, msg, level="warning"))
                        
        return results
        
class AXS6820(BaseRule):
    rule_id = "AXS6820"
    alternate_id = "AXS0003"
    target = "feature"
    description = "Introns (3, 6 or 9 bp) consist entirely of stop codons."
    requires_rdb = True

    def validate(self, record, context):
        results = []
        
        table_id = get_expected_transl_table(record, context.tax_data)
        
        if table_id == 0:
            return results
            
        try:
            stop_codons = set(CodonTable.unambiguous_dna_by_id[table_id].stop_codons)
        except KeyError:
            stop_codons = {'TAA', 'TAG', 'TGA'}

        def check_intron_seq(seq_str, feature):
            if len(seq_str) % 3 != 0:
                return
            codons = [seq_str[i:i+3] for i in range(0, len(seq_str), 3)]
            if all(codon in stop_codons for codon in codons):
                msg = f"{self.description} (Found: {seq_str})"
                results.append(self.feature_result(record, feature, msg, level="warning"))

        for feature in self.get_features(record, "intron"):
            if not feature.location:
                continue
            # 他の entry を指す part（remote location）は配列を取り出せないので見ない（ANN2140）
            if has_remote_part(feature.location):
                continue

            length = len(feature.location)
            if length in [3, 6, 9]:
                seq_str = str(feature.location.extract(record.seq)).upper()
                check_intron_seq(seq_str, feature)
                    
        for feature in self.get_features(record, "CDS"):
            if not feature.location:
                continue
                
            strand = feature.location.strand
            for intron in get_introns_from_join(feature, len(record.seq)):
                if intron["length"] in [3, 6, 9]:
                    intron_seq = record.seq[intron["start"]:intron["end"]]
                    if strand == -1:
                        intron_seq = intron_seq.reverse_complement()
                        
                    seq_str = str(intron_seq).upper()
                    check_intron_seq(seq_str, feature)
                        
        return results
        
class DRA_CROSSCHECK_VALIDATOR(BaseRule):
    rule_id = "DRA_CROSSCHECK_MASTER"
    target = "DBLINK"
    description = "Inconsistent SRA Experiment metadata"
    requires_rdb = True
    requires_auth = True
    is_file_level = True
    
    # このマスタークラスを構成するルールIDのリスト (テスト判定用)
    sub_rules = ["ANN0500", "ANN0510", "ANN0520", "ANN0530", "ANN0540", "ANN0550"]
    
    def validate_file(self, records, context, ann_path=None, seq_path=None):
        results = []
        rules = context.dra_crosscheck_dict.get("external_db", [])
        dra_lib_meta = context.dra_lib_meta or {}
        
        if not rules or not dra_lib_meta:
            return results

        datatypes = context.active_datatypes
        if not datatypes:
            return results

        matched_rules = []
        for rule in rules:
            rule_dts = [d.upper() for d in rule.get("datatypes", [])]
            if any(dt in rule_dts for dt in datatypes):
                matched_rules.append(rule)

        if not matched_rules:
            return results

        for entry_id, record in records.items():
            for feature in self.get_features(record, "DBLINK"):
                drrs = [d.strip().upper() for d in feature.qualifiers.get("sequence read archive", []) if d.strip().upper().startswith("DRR")]
                
                if not drrs:
                    continue
                    
                for drr_upper in drrs:
                    if drr_upper in dra_lib_meta:
                        meta = dra_lib_meta[drr_upper]
                        source = meta.get("source", "")
                        selection = meta.get("selection", "")
                        strategy = meta.get("strategy", "")
                        drx = meta.get("drx", "UNKNOWN")

                        for rule in matched_rules:
                            group = rule.get("group_name", "")
                            
                            if group == "TRANSCRIPTOMIC":
                                id_source, id_strat, id_sel = "ANN0500", "ANN0520", "ANN0540"
                                desc_prefix = "TSA"
                            else:
                                id_source, id_strat, id_sel = "ANN0510", "ANN0530", "ANN0550"
                                desc_prefix = "Genomic data types WGS/TLS/HTG"

                            valid_sources = rule.get("valid_library_source", [])
                            inv_selections = rule.get("invalid_library_selection", [])
                            inv_strategies = rule.get("invalid_library_strategy", [])

                            if valid_sources and source and source not in valid_sources:
                                msg = f"{desc_prefix}: Inconsistent SRA Experiment LIBRARY_SOURCE (Found: '{source}' in {drx} for {drr_upper})"
                                res = self.feature_result(record, feature, msg, level="warning", qualifier="sequence read archive", rule=id_source)
                                results.append(res)

                            if inv_strategies and strategy in inv_strategies:
                                msg = f"{desc_prefix}: Inconsistent SRA Experiment LIBRARY_STRATEGY (Found: '{strategy}' in {drx} for {drr_upper})"
                                res = self.feature_result(record, feature, msg, level="warning", qualifier="sequence read archive", rule=id_strat)
                                results.append(res)

                            if inv_selections and selection in inv_selections:
                                msg = f"{desc_prefix}: Inconsistent SRA Experiment LIBRARY_SELECTION (Found: '{selection}' in {drx} for {drr_upper})"
                                res = self.feature_result(record, feature, msg, level="warning", qualifier="sequence read archive", rule=id_sel)
                                results.append(res)

        return results
        
class ANN0560(BaseRule):
    rule_id = "ANN0560"
    target = "DBLINK"
    description = "Inconsistent Sequencing Technology and SRA Experiment PLATFORM."
    requires_rdb = True
    requires_auth = True
    is_file_level = True

    def validate_file(self, records, context, ann_path=None, seq_path=None):
        results = []
        dra_lib_meta = context.dra_lib_meta or {}
        if not dra_lib_meta:
            return results

        seq_techs_raw = []
        ann_platforms = set()
        
        for entry_id, record in records.items():
            for feature in self.get_features(record, "ST_COMMENT"):
                for q_name, q_values in feature.qualifiers.items():
                    if q_name.lower() == "sequencing technology":
                        for val in q_values:
                            for tech in val.split(";"):
                                tech_clean = tech.strip()
                                if tech_clean:
                                    seq_techs_raw.append(tech_clean)
                                    plat = self._determine_platform(tech_clean)
                                    if plat != "UNKNOWN":
                                        ann_platforms.add(plat)

        if not ann_platforms:
            return results

        tech_str = "; ".join(seq_techs_raw)

        for entry_id, record in records.items():
            for feature in self.get_features(record, "DBLINK"):
                drrs = [d.strip().upper() for d in feature.qualifiers.get("sequence read archive", []) if d.strip().upper().startswith("DRR")]

                if not drrs:
                    continue

                # この DBLINK が参照する SRA experiment の platform 集合と instrument 文字列
                sra_platforms = set()
                sra_instruments = []
                for drr_upper in drrs:
                    if drr_upper in dra_lib_meta:
                        instrument = dra_lib_meta[drr_upper].get("instrument_model", "")
                        if instrument:
                            sra_instruments.append(instrument)
                            sp = self._determine_platform(instrument)
                            if sp != "UNKNOWN":
                                sra_platforms.add(sp)

                if not sra_instruments:
                    continue

                sra_str = "; ".join(sra_instruments)

                # forward: SRA experiment の platform が ann の Sequencing Technology に無い
                #   （experiment で使った技術が ann に申告漏れ）
                for sp in sorted(sra_platforms):
                    if sp not in ann_platforms:
                        msg = f"{self.description} (ST_COMMENT: '{tech_str}', SRA: '{sra_str}')"
                        results.append(self.feature_result(record, feature, msg, level="warning", qualifier="sequence read archive"))
                        break

                # reverse: ann の platform が SRA experiment に無い
                #   （対応する experiment が無い余計な technology を ann に記載）
                for sp in sorted(ann_platforms):
                    if sp not in sra_platforms:
                        msg = f"{self.description} (ST_COMMENT: '{tech_str}', SRA: '{sra_str}')"
                        results.append(self.feature_result(record, feature, msg, level="warning", qualifier="sequence read archive"))
                        break
        return results
        
    def _determine_platform(self, model: str) -> str:
        if not model:
            return "UNKNOWN"

        if model in _PLATFORM_EXACT_MAP:
            return _PLATFORM_EXACT_MAP[model]

        for pattern, flags, platform in _PLATFORM_REGEX_RULES:
            if re.search(pattern, model, flags):
                return platform

        return "UNKNOWN"
                
class CDS_TRANSLATION_VALIDATOR(BaseRule):
    rule_id = "CDS_TRANSLATION_MASTER"
    target = "CDS"
    description = "Validate translation of CDS features including start/stop/internal codons."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        if record.id == "COMMON":
            return results

        default_table_id = get_expected_transl_table(record, context.tax_data)

        for feature in self.get_features(record, "CDS"):
            if is_pseudogene(feature):
                continue

            # ヘルパー関数で table_id と codon_start を一括取得
            table_id, codon_start = get_cds_translation_params(feature, default_table_id)

            loc = feature.location
            if not loc:
                continue

            # parts の配列に依存せず、フィーチャー全体の最小(start)・最大(end)座標を使う
            if loc.strand == -1:
                is_5_complete = not isinstance(loc.end, AfterPosition)
                is_3_complete = not isinstance(loc.start, BeforePosition)
            else:
                is_5_complete = not isinstance(loc.start, BeforePosition)
                is_3_complete = not isinstance(loc.end, AfterPosition)

            try:
                # ここで str() に変換し、純粋な文字列として保持
                seq_str = str(feature.extract(record.seq))
            except Exception as e:
                logger.debug(f"Failed to extract feature sequence: {e}", exc_info=True)
                continue
                
            cds_seq = seq_str[codon_start - 1:].upper()
            
            codons = []
            for i in range(0, len(cds_seq), 3):
                codon = cds_seq[i:i+3]
                
                if len(codon) == 3:
                    codons.append(codon)
                else:
                    if not is_3_complete:
                        padded_codon = codon.ljust(3, 'N')
                        try:
                            # 翻訳は Seq オブジェクトが必要なので一時的に作成
                            aa = str(Seq(padded_codon).translate(table=table_id))
                            if aa != "X":
                                codons.append(padded_codon)
                        except Exception as e:
                            logger.debug(f"Failed to translate codon for stop-codon check: {e}", exc_info=True)
                                                        
            if not codons:
                continue

            try:
                codon_table = CodonTable.unambiguous_dna_by_id[table_id]
                start_codons = codon_table.start_codons
            except KeyError:
                continue

            location_str = getattr(feature, 'original_location', "")

            # -------------------------------------------------------------
            # CDS全体を「一括」で翻訳する (ループ内でのtranslate排除)
            # -------------------------------------------------------------
            valid_seq_str = "".join(codons)
            try:
                full_aa = translate_codons(valid_seq_str, table_id)
            except Exception:
                full_aa = "X" * len(codons) # 万が一エラーになった場合のフォールバック

            # 開始コドンのチェック
            if is_5_complete and codon_start == 1:
                first_codon = codons[0]
                if first_codon not in start_codons:
                    msg = f'"{first_codon}" is not a valid start codon for the 5\' complete CDS. (Found: {first_codon} at {location_str})'
                    res = self.feature_result(record, feature, msg, level="error", rule="AXS6040", target="CDS")
                    results.append(res)

            # 終止コドンのチェック (一括翻訳の結果を再利用)
            if is_3_complete:
                last_codon = codons[-1]
                is_stop = (full_aa[-1] == "*") if full_aa else False

                if not is_stop:
                    # transl_except で aa:TERM が指定されている場合はエラーを回避
                    has_term_except = False
                    for te in feature.qualifiers.get("transl_except", []):
                        if re.search(r'aa:TERM\b', te, re.IGNORECASE):
                            has_term_except = True
                            break
                    
                    if not has_term_except:
                        msg = f'"{last_codon}" is not a valid stop codon for the 3\' complete CDS. (Found: {last_codon} at {location_str})'
                        res = self.feature_result(record, feature, msg, level="error", rule="AXS6050", target="CDS")
                        results.append(res)
                        
            # 訳せないコドンも途中の終止コドンも無ければ、コドンごとに見るまでもない
            if "X" not in full_aa and "*" not in full_aa[:-1]:
                continue

            has_transl_except = "transl_except" in feature.qualifiers
            
            # 内部コドンのチェック (一括翻訳した full_aa を zip で回すだけ)
            for i, (codon, aa) in enumerate(zip(codons, full_aa)):
                codon_pos = i + 1
                
                if aa == "X":
                    msg = f'Untranslatable codon "{codon}" detected in the sequence. These codons will be translated to \'X\' (unknown amino acids) after loading to the DDBJ database. (Found: {codon} at codon {codon_pos} in {location_str})'
                    res = self.feature_result(record, feature, msg, level="warning", rule="AXS6030", target="CDS")
                    results.append(res)
                    
                elif aa == "*":
                    if i < len(codons) - 1 and not has_transl_except:
                        msg = f'Internal stop codon within the CDS. (Found: {codon} at codon {codon_pos} in {location_str})'
                        res = self.feature_result(record, feature, msg, level="error", rule="AXS6060", target="CDS")
                        results.append(res)

        return results
                
TRANSL_EXCEPT_PATTERN = re.compile(r"^\(pos:(?P<pos>.+?),aa:(?P<aa>[a-zA-Z]+)\)$")

def find_sublist(parent, child):
    if not child: return -1
    try:
        first_idx = parent.index(child[0])
        for i, p in enumerate(child):
            if parent[first_idx + i] != p:
                return -1
        return first_idx
    except (ValueError, IndexError):
        return -1

def is_5prime_complete(loc):
    """CDS の 5' 端が complete か（`<`/`>` が 5' 側に無いか）。

    フィーチャー全体の座標（loc.start / loc.end）で見る。minus 鎖は `>` 側（loc.end）が 5'。
    ANN6090 と ANN6465 で同じ判定を使う。
    """
    if loc.strand == -1:
        return not isinstance(loc.end, AfterPosition)
    return not isinstance(loc.start, BeforePosition)


class ANN6465(BaseRule):
    """codon_start が無い CDS を error にする（2026-12-18、codon_start の必須化）。

    - pseudo の CDS（is_pseudogene）は翻訳しないので対象外。
    - 5' complete の CDS は読み枠が 1 に決まる（ANN6090 と同じ判定）ので、codon_start 1 を足す autofix を付ける。
    - 5' partial の CDS は読み枠を推定せず、error だけ出す（登録者に確認する）。
    """
    rule_id = "ANN6465"
    target = "CDS"
    description = "A codon_start qualifier is required for a CDS feature."
    requires_rdb = False

    def validate(self, record, context):
        results = []
        if record.id == "COMMON":
            return results
        for feature in self.get_features(record, "CDS"):
            if "codon_start" in feature.qualifiers or is_pseudogene(feature):
                continue
            loc = feature.location
            if loc is not None and is_5prime_complete(loc):
                line = getattr(feature, "line_number", None)
                updates = [{
                    "action": "add_qualifier", "entry": record.id,
                    "feature_type": feature.type, "feature_id": line, "feature_line": line,
                    "qualifier": "codon_start", "new_value": "1",
                }]
                results.append(self.feature_result(
                    record, feature, f"{self.description} (5' complete CDS: codon_start 1 will be added)",
                    level="error", qualifier="codon_start",
                    autofix=True, old_value="none", new_value="1", updates=updates))
            else:
                results.append(self.feature_result(
                    record, feature, f"{self.description} (5' partial CDS: please specify the reading frame, 1, 2 or 3)",
                    level="error", qualifier="codon_start"))
        return results


class CDS_TRANSL_EXCEPT_VALIDATOR(BaseRule):
    rule_id = "CDS_TRANSL_EXCEPT_MASTER"
    non_ignorable_ids = frozenset({"ANN6090"})  # 表の Internal ignore: false（公開を止める error）
    target = "CDS"
    description = "Validate transl_except and codon_start in CDS features."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        if record.id == "COMMON":
            return results

        amino_acids_def = context.cv_terms.get("amino_acids", {}) if context.cv_terms else {}
        aa_lower_map = {k.lower(): k for k in amino_acids_def.keys()}

        default_table_id = get_expected_transl_table(record, context.tax_data)

        for feature in self.get_features(record, "CDS"):
            loc = feature.location
            if not loc:
                continue

            # 5' complete 判定はフィーチャー全体の座標（loc.end/loc.start）で行う。
            # minus 鎖の compound location は BioPython が parts を 5'→3' 順に並べるため、
            # parts[-1].end を見ると 3' 側 part の内部境界を掴んで誤判定する（多エクソン minus で顕在化）。
            # 同ファイル CDS_TRANSLATION_VALIDATOR と同方式に揃える（ANN6090 誤検出の修正）。
            is_5_complete = is_5prime_complete(loc)

            codon_start = 1
            if "codon_start" in feature.qualifiers:
                cs_val = feature.qualifiers["codon_start"][0].strip()
                if cs_val not in ["1", "2", "3"]:
                    res = self.feature_result(record, feature, f'Invalid value "{cs_val}" for the codon_start qualifier.', level="error", qualifier="codon_start", rule="AXS6420", target="codon_start")
                    results.append(res)
                else:
                    codon_start = int(cs_val)

            if is_5_complete and codon_start != 1:
                res = self.feature_result(record, feature, 'The codon_start qualifier value must be "1" for the 5\' complete CDS.', level="error", qualifier="codon_start", rule="ANN6090", target="codon_start")
                results.append(res)

            transl_excepts = feature.qualifiers.get("transl_except", [])
            if not transl_excepts:
                continue

            table_id = default_table_id
            if "transl_table" in feature.qualifiers:
                try:
                    table_id = int(feature.qualifiers["transl_table"][0])
                except ValueError:
                    pass
            if table_id == 0: table_id = 1

            cds_positions = get_feature_positions(feature.location)
            used_positions = set()
            cds_seq_extracted = None

            for te_val in transl_excepts:
                m = TRANSL_EXCEPT_PATTERN.match(te_val.strip())
                if not m:
                    res = self.feature_result(record, feature, f'Invalid value "{te_val}" for the transl_except and codon_start qualifiers.', level="error", qualifier="transl_except", rule="AXS6420", target="transl_except")
                    results.append(res)
                    continue

                pos_str = m.group("pos")
                aa_str = m.group("aa")

                # アミノ酸略号を CV と照合する。完全一致なら OK。
                # 大文字小文字のみ異なる場合は誤記として error を出し、正しい case へ autofix で正す
                # （翻訳モジュールの case-insensitive 解釈と整合させるため）。
                # どちらにも一致しなければ無効としてエラー（autofix なし）。
                if aa_str in amino_acids_def:
                    aa_normalized = aa_str
                else:
                    correct_aa = aa_lower_map.get(aa_str.lower())
                    if correct_aa is None:
                        res = self.feature_result(record, feature, 'Invalid amino acid abbreviation code in the transl_except qualifier.', level="error", qualifier="transl_except", rule="AXS6410", target="transl_except")
                        results.append(res)
                        continue
                    new_val = te_val.strip().replace(f"aa:{aa_str}", f"aa:{correct_aa}", 1)
                    res = self.feature_result(record, feature, f"Invalid amino acid abbreviation code in the transl_except qualifier. Check character case (Expected: '{correct_aa}', Found: '{aa_str}').", level="error", qualifier="transl_except", rule="AXS6410", target="transl_except")
                    res["autofix"] = True
                    res["fix_target"] = "qualifier"
                    res["old_value"] = te_val.strip()
                    res["new_value"] = new_val
                    results.append(res)
                    aa_normalized = correct_aa
                
                try:
                    te_loc = _parse_location_string(pos_str, seq_length=len(record.seq))
                except Exception:
                    msg = f"Invalid base range in the transl_except qualifier. (Found: '{te_val.strip()}')"
                    res = self.feature_result(record, feature, msg, level="error", qualifier="transl_except", rule="AXS6440", target="transl_except")
                    results.append(res)
                    continue

                te_positions = get_feature_positions(te_loc)
                rel_start_idx = find_sublist(cds_positions, te_positions)
                
                if rel_start_idx == -1:
                    msg = f"Invalid base range in the transl_except qualifier. (Found: '{te_val.strip()}')"
                    res = self.feature_result(record, feature, msg, level="error", qualifier="transl_except", rule="AXS6440", target="transl_except")
                    results.append(res)
                    continue
                    
                te_pos_set = set(te_positions)
                if not te_pos_set.isdisjoint(used_positions):
                    res = self.feature_result(record, feature, 'Overlapping base ranges in multiple transl_except qualifiers.', level="error", qualifier="transl_except", rule="AXS6430", target="transl_except")
                    results.append(res)
                used_positions.update(te_pos_set)

                if (rel_start_idx - (codon_start - 1)) % 3 != 0:
                    res = self.feature_result(record, feature, 'The transl_except qualifier base range mismatches with the reading frame of the CDS feature.', level="error", qualifier="transl_except", rule="AXS6470", target="transl_except")
                    results.append(res)

                if cds_seq_extracted is None:
                    try:
                        cds_seq_extracted = feature.extract(record.seq)
                    except Exception:
                        cds_seq_extracted = Seq("")

                if len(te_positions) == 3 and len(cds_seq_extracted) > 0:
                    codon_seq = cds_seq_extracted[rel_start_idx : rel_start_idx + 3]
                    try:
                        actual_aa = str(codon_seq.translate(table=table_id))
                        target_aa_1 = amino_acids_def.get(aa_normalized, {}).get("code", "?")
                        
                        if actual_aa == target_aa_1:
                            res = self.feature_result(record, feature, 'Unnecessary transl_except: Specified amino acids are identical with the conceptual translation of the CDS feature.', level="error", qualifier="transl_except", rule="AXS6480", target="transl_except")
                            results.append(res)
                    except Exception as e:
                        logger.debug(f"Failed to check unnecessary transl_except: {e}", exc_info=True)

                codon_idx = (rel_start_idx - (codon_start - 1)) // 3
                num_codons = (len(cds_positions) - (codon_start - 1)) // 3

                if codon_idx == 0:
                    if aa_normalized != "Met":
                        res = self.feature_result(record, feature, 'Invalid start amino acid: [transl_except] at the 5\' end must be "Met".', level="warning", qualifier="transl_except", rule="AXS6490", target="transl_except")
                        results.append(res)

                if codon_idx == num_codons - 1:
                    if aa_normalized != "TERM":
                        res = self.feature_result(record, feature, 'Invalid stop amino acid: [transl_except] at the 3\' end must be "TERM".', level="error", qualifier="transl_except", rule="AXS6500", target="transl_except")
                        results.append(res)

                if codon_idx > 0 and codon_idx < num_codons - 1:
                    if aa_normalized == "TERM":
                        res = self.feature_result(record, feature, 'Unexpected internal stop: [transl_except] specifies "TERM" internally.', level="error", qualifier="transl_except", rule="AXS6510", target="transl_except")
                        results.append(res)

        return results      


class AXS6085(BaseRule):
    rule_id = "AXS6085"
    target = "CDS"
    description = "The length of the complete CDS is not a multiple of 3. Verify the location or add a 'ribosomal_slippage' or 'transl_except' qualifier if appropriate."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        if record.id == "COMMON":
            return results

        for feature in self.get_features(record, "CDS"):
            loc = feature.location
            if not loc:
                continue

            is_partial = False
            for part in loc.parts:
                if isinstance(part.start, BeforePosition) or isinstance(part.end, AfterPosition):
                    is_partial = True
                    break
            
            if is_partial:
                continue

            # exception, transl_except, ribosomal_slippage のいずれかがあれば適用除外
            if any(q in feature.qualifiers for q in ["transl_except", "ribosomal_slippage", "exception"]):
                continue

            # ヘルパー関数を利用して codon_start のみを抽出 (transl_tableは不要なので '_' で受ける)
            _, codon_start = get_cds_translation_params(feature, 1)

            translated_len = max(0, len(loc) - (codon_start - 1))

            if translated_len % 3 != 0:
                loc_str = getattr(feature, 'original_location', str(loc))
                
                msg = f"{self.description} (Length: {len(loc)} bp, codon_start: {codon_start}, Found at {loc_str})"
                results.append(self.feature_result(record, feature, msg, level="warning"))

        return results
        

class AXS6087(BaseRule):
    rule_id = "AXS6087"
    target = "CDS"
    description = "Unnecessary exception: The conceptual translation perfectly matches the annotated translation."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        if record.id == "COMMON":
            return results

        default_table_id = get_expected_transl_table(record, context.tax_data)

        for feature in self.get_features(record, "CDS"):
            if "exception" not in feature.qualifiers or "translation" not in feature.qualifiers:
                continue

            annotated_raw = feature.qualifiers["translation"][0]
            annotated_clean = re.sub(r'\s+', '', annotated_raw).upper()
            if annotated_clean.endswith("*"):
                annotated_clean = annotated_clean[:-1]
            
            table_id, codon_start = get_cds_translation_params(feature, default_table_id)
            conceptual_translation = get_insdc_translation(
                feature, record, table_id, codon_start, cv_terms=context.cv_terms
            )
            
            if conceptual_translation == annotated_clean:
                exception_val = feature.qualifiers["exception"][0].strip()
                msg = f"{self.description} (Found: '{exception_val}')"
                res = self.feature_result(record, feature, msg, level="error", qualifier="exception")
                results.append(res)

        return results


# ---- peptide 系（親 CDS との整合）共通 ----
_PEPTIDE_TYPES = ("mat_peptide", "sig_peptide", "propeptide", "transit_peptide")

def _peptide_parent_cds(feature, cdss):
    """peptide feature の親 CDS を /locus_tag → /gene で一意に特定する。
    一意に決まらない（複数一致 or 手掛かり無し）場合は None（位置包含フォールバックはしない）。"""
    for key in ("locus_tag", "gene"):
        vals = feature.qualifiers.get(key, [])
        if not vals:
            continue
        v = vals[0]
        matches = [c for c in cdss if v in c.qualifiers.get(key, [])]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            return None  # 曖昧 → 推測しない
    return None

def _exon_intervals(location):
    """location の (start, end) 半開区間を昇順で返す。"""
    parts = getattr(location, "parts", [location])
    return sorted((int(p.start), int(p.end)) for p in parts)


class AXS4150(BaseRule):
    rule_id = "AXS4150"
    target = "mat_peptide, sig_peptide, propeptide, transit_peptide"
    # peptide feature は親 CDS 内・同一リーディングフレーム・内部終止コドン無しであること（配列にまたがる整合チェック）。
    description = "Peptide feature must be consistent with the parent CDS."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        if record.id == "COMMON":
            return results
        cdss = [c for c in self.get_features(record, "CDS") if c.location]
        if not cdss:
            return results
        default_table = get_expected_transl_table(record, context.tax_data)

        for ptype in _PEPTIDE_TYPES:
            for pep in self.get_features(record, ptype):
                if not pep.location:
                    continue
                cds = _peptide_parent_cds(pep, cdss)
                if cds is None:
                    continue
                pep_ex = _exon_intervals(pep.location)
                cds_ex = _exon_intervals(cds.location)
                pep_loc = getattr(pep, 'original_location', str(pep.location))
                cds_loc = getattr(cds, 'original_location', str(cds.location))

                # (a) 親 CDS 内に収まるか（peptide の各区間が CDS の exon いずれかに包含）
                def _within(iv):
                    s, e = iv
                    return any(cs <= s and e <= ce for cs, ce in cds_ex)
                if not all(_within(iv) for iv in pep_ex):
                    results.append(self.feature_result(
                        record, pep,
                        f"The {ptype} feature must be located within the parent CDS. (Found: {ptype} at {pep_loc}, CDS at {cds_loc})",
                        level="warning", qualifier=ptype))
                    continue  # 座標が親と噛み合わないため以降の frame/stop 判定はスキップ

                # 端の完全/部分（< >）判定
                strand = getattr(pep.location, "strand", 1)
                first, last = pep.location.parts[0], pep.location.parts[-1]
                if strand == -1:
                    p5_complete = not isinstance(first.end, AfterPosition)
                    p3_complete = not isinstance(last.start, BeforePosition)
                else:
                    p5_complete = not isinstance(first.start, BeforePosition)
                    p3_complete = not isinstance(last.end, AfterPosition)

                pep_len = sum(e - s for s, e in pep_ex)

                # (b) 同一リーディングフレーム：完全長 peptide は長さが 3 の倍数
                if p5_complete and p3_complete and pep_len % 3 != 0:
                    results.append(self.feature_result(
                        record, pep,
                        f"The {ptype} feature must share the same reading frame as the parent CDS (a complete peptide length must be a multiple of 3). (Found: {ptype} at {pep_loc}, length {pep_len})",
                        level="warning", qualifier=ptype))

                # (c) 内部終止コドン無し（5' 完全時のみ判定。親 CDS の transl_table を使用）
                if p5_complete:
                    table_id, _cs = get_cds_translation_params(cds, default_table)
                    try:
                        pep_seq = str(pep.extract(record.seq))
                    except Exception:
                        pep_seq = ""
                    main = pep_seq[:len(pep_seq) - (len(pep_seq) % 3)]
                    if main:
                        try:
                            aa = translate_codons(main, table_id)
                            internal = aa[:-1] if aa.endswith("*") else aa
                            if "*" in internal:
                                results.append(self.feature_result(
                                    record, pep,
                                    f"The {ptype} feature must not contain an internal stop codon. (Found: {ptype} at {pep_loc})",
                                    level="warning", qualifier=ptype))
                        except Exception as e:
                            logger.debug(f"AXS4150 translate failed: {e}", exc_info=True)
        return results


class ANN4160(BaseRule):
    rule_id = "ANN4160"
    target = "mat_peptide"
    description = "The 3' end of the mat_peptide must not be the same as the 3' end of the CDS, because the mat_peptide must not include the stop codon."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        if record.id == "COMMON":
            return results
        cdss = [c for c in self.get_features(record, "CDS") if c.location]
        if not cdss:
            return results
        for pep in self.get_features(record, "mat_peptide"):
            if not pep.location:
                continue
            cds = _peptide_parent_cds(pep, cdss)
            if cds is None:
                continue
            strand = getattr(pep.location, "strand", 1)
            # 3' 末端座標（+鎖=location.end / −鎖=location.start）と、親 CDS の 3' が完全長か
            if strand == -1:
                pep3, cds3 = int(pep.location.start), int(cds.location.start)
                cds3_complete = not isinstance(cds.location.parts[0].start, BeforePosition)
            else:
                pep3, cds3 = int(pep.location.end), int(cds.location.end)
                cds3_complete = not isinstance(cds.location.parts[-1].end, AfterPosition)
            if cds3_complete and pep3 == cds3:
                results.append(self.feature_result(record, pep, self.description, level="warning", qualifier="mat_peptide"))
        return results


# rpt_unit_seq の展開（フォーマットは ANN3345 が検証済み。ここでは実塩基列へ展開するのみ）。
_RPT_UNIT_TOKEN = re.compile(r'([atgc]+)\((\d+)\)|\(([atgc]+)\)(\d+)|([atgc]+)')

def _expand_rpt_unit_seq(value):
    """rpt_unit_seq を実塩基列へ展開する。ag(5)→agの5回、(aaaga)6→aaagaの6回、
    リテラルはそのまま。解析不能（構文不正）なら None を返す。"""
    s = str(value).lower()
    out = []
    pos = 0
    for m in _RPT_UNIT_TOKEN.finditer(s):
        if m.start() != pos:
            return None  # トークン間に解析できない文字がある
        if m.group(1):
            out.append(m.group(1) * int(m.group(2)))
        elif m.group(3):
            out.append(m.group(3) * int(m.group(4)))
        else:
            out.append(m.group(5))
        pos = m.end()
    if pos != len(s) or not out:
        return None
    return "".join(out)


class AXS3346(BaseRule):
    rule_id = "AXS3346"
    target = "rpt_unit_seq"
    description = "The 'rpt_unit_seq' value is not found in the sequence at the feature location."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        if record.id == "COMMON":
            return results
        for feature in record.features:
            if feature.type == "source" or not feature.location:
                continue
            for val in feature.qualifiers.get("rpt_unit_seq", []):
                expanded = _expand_rpt_unit_seq(val)
                if not expanded:
                    continue  # 形式不正は ANN3345 が担当（ここでは判定しない）
                try:
                    target = str(feature.extract(record.seq)).lower()
                except Exception:
                    continue
                if not target:
                    continue
                # タイル完全一致は要求しない（CRISPR 等は unit 間に spacer が挟まる）。
                # 展開した unit が領域配列に 1 回も出現しない場合のみ WAR。
                if expanded not in target:
                    loc_str = getattr(feature, 'original_location', str(feature.location))
                    results.append(self.feature_result(
                        record, feature,
                        f"{self.description} (rpt_unit_seq: '{val}', location: {loc_str})",
                        level="warning", qualifier="rpt_unit_seq"))
        return results


class ANN2596(BaseRule):
    rule_id = "ANN2596"
    target = "feature"
    # source/assembly_gap/gap/unsure を除いて feature が 1 個だけで、その location が
    # complement の場合、5'->3' の向きルールに反するため登録不可（error）。
    description = ("The only annotated feature has a 'complement' location. A single-feature entry "
                  "must be submitted in the 5'->3' orientation (reverse-complement the sequence and "
                  "annotate the feature on the plus strand).")
    requires_rdb = False
    is_file_level = False

    _IGNORE = {"source", "assembly_gap", "gap", "unsure"}

    def validate(self, record, context):
        results = []
        if record.id == "COMMON":
            return results
        # WGS / GNM（ゲノムアセンブリの contig/scaffold）は 5'->3' 単一断片の前提が当てはまらず
        # 単一 CDS が complement でも正当なため適用除外（GNM は将来利用予定）。
        if {"WGS", "GNM"}.intersection(context.active_datatypes):
            return results
        feats = [f for f in record.features if f.type not in self._IGNORE]
        if len(feats) != 1:
            return results
        feat = feats[0]
        if not feat.location:
            return results
        if getattr(feat.location, "strand", None) == -1:
            loc_str = getattr(feat, 'original_location', str(feat.location))
            results.append(self.feature_result(
                record, feat,
                f"{self.description} (Found: {feat.type} at {loc_str})",
                level="error", qualifier=feat.type))
        return results


class ANN2598(BaseRule):
    rule_id = "ANN2598"
    target = "CDS"
    # source 1 個＋CDS 1 個のみのエントリで、CDS が両端 partial（<..>）なのに
    # location が配列全長（1..seqlen）を覆っていない場合に warning。
    description = "A single partial CDS is expected to span the entire sequence."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        if record.id == "COMMON":
            return results
        sources = [f for f in record.features if f.type == "source"]
        others = [f for f in record.features if f.type != "source"]
        # 「source 1 個 ＋ CDS 1 個のみ」で構成されるエントリが対象
        if len(sources) != 1 or len(others) != 1 or others[0].type != "CDS":
            return results
        cds = others[0]
        if not cds.location:
            return results
        loc = cds.location
        both_partial = isinstance(loc.start, BeforePosition) and isinstance(loc.end, AfterPosition)
        if not both_partial:
            return results
        seq_len = len(record.seq) if record.seq else 0
        if int(loc.start) != 0 or int(loc.end) != seq_len:
            loc_str = getattr(cds, 'original_location', str(loc))
            results.append(self.feature_result(
                record, cds,
                f"{self.description} The both-end partial CDS location does not cover the full length "
                f"(1..{seq_len}). (Found: {loc_str})",
                level="warning", qualifier="CDS"))
        return results