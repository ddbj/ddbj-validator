import json
from pathlib import Path
from common.rules.base import BaseRule
from apps.ddbj.parser import fasta_entry_name

# マジックナンバーの名前付き定数
MAX_N_RATIO = 0.5                    # N 塩基の許容割合の上限（超で警告）
MIN_SEQUENCE_LENGTH = 100            # 最小推奨配列長(塩基)
# 1エントリの最大配列長(塩基)。INSDC の上限は int32 の 2,147,483,647 なので、マージンを取って 2G を超えたら
# SEQ5050 を FATAL にする（2026-12-20。それまでは 2.14G 超を error。2026-10-19 に 1G から緩和していた）
MAX_SEQUENCE_LENGTH = 2_000_000_000
LONG_SEQUENCE_LENGTH = 1_000_000_000  # これを超えたら SEQ5052（info）でキュレータへ知らせる

class FASTA_FORMAT_VALIDATOR(BaseRule):
    rule_id = "FASTA_FORMAT_MASTER"
    non_ignorable_ids = frozenset({"SEQ0080", "SEQ0100"})  # 表の Internal ignore: false（公開を止める error）
    target = "file"
    description = "Check FASTA sequence format"
    requires_rdb = False
    # FASTA を読まない --common-only / --scope source では行わない
    requires_entries = True
    requires_features = True
    is_file_level = True

    def validate_file(self, records, context, ann_path=None, seq_path=None, fasta_content=None):
        results = []
        if not seq_path: return results

        if fasta_content is None:
            return results
        if any(c in fasta_content for c in _EXTRA_LINE_BREAKS):
            return self._validate_lines(fasta_content.splitlines())
        return self._validate_scan(fasta_content)

    def _validate_lines(self, lines):
        """行に分けて全行を見る版。\n 以外の改行文字（\v や \x1c など）を含む FASTA だけで使う。"""
        results = []

        # ---------------------------------------------------
        # SEQ0080: 最初の非空行が '>' で始まっているか
        # ---------------------------------------------------
        for line in lines:
            stripped = line.strip()
            if not stripped: continue
            if not stripped.startswith('>'):
                msg = "Missing FASTA definition line (>Entry name)."
                res = self.format_result(entry_id="ALL", message=msg, level="error", feature_type="sequence", rule="SEQ0080", target="sequence")
                # alternate_id = "JP0013"
                results.append(res)
            break

        # ---------------------------------------------------
        # SEQ0080: 定義行はあるがエントリ名が書かれていないケース ('>' だけの行)
        # 名前が無いままだと ANN 側と突き合わせようが無いので同じ ID でエラーにする
        # ---------------------------------------------------
        for line_no, line in enumerate(lines, start=1):
            stripped = line.strip()
            if not stripped.startswith('>'): continue
            if fasta_entry_name(stripped): continue
            msg = "Missing FASTA definition line (>Entry name). (Found a definition line with no entry name)"
            res = self.format_result(entry_id="ALL", message=msg, level="error", feature_type="sequence", rule="SEQ0080", target="sequence", line_number=line_no)
            results.append(res)

        # ---------------------------------------------------
        # SEQ0100: 各エントリが '//' で終わっているか (WARNING)
        # ---------------------------------------------------
        current_entry = None
        has_terminator = False
        
        for line in lines:
            stripped = line.strip()
            if not stripped: continue

            if stripped.startswith('>'):
                if current_entry is not None and not has_terminator:
                    msg = "[Auto-cleanup] Missing sequence terminator (\"//\") was automatically appended."
                    res = self.format_result(entry_id=current_entry, message=msg, level="warning", feature_type="sequence", rule="SEQ0100", target="sequence")
                    # alternate_id = "JP0015"
                    res["autofix"] = True
                    res["is_cleanup"] = True
                    results.append(res)
                
                # 名前が無い定義行でも '//' の有無は見たいので、パーサーと同じ "UNKNOWN" を使う
                current_entry = fasta_entry_name(stripped) or "UNKNOWN"
                has_terminator = False
            elif stripped == '//':
                has_terminator = True
            else:
                has_terminator = False
                
        if current_entry is not None and not has_terminator:
            msg = "[Auto-cleanup] Missing sequence terminator (\"//\") was automatically appended."
            res = self.format_result(entry_id=current_entry, message=msg, level="warning", feature_type="sequence", rule="SEQ0100", target="sequence")
            # alternate_id = "JP0015"
            res["autofix"] = True
            res["is_cleanup"] = True
            results.append(res)

        return results

    def _validate_scan(self, content):
        """_validate_lines と同じ結果を、定義行（'>' の行）とその直前だけを見て出す（2026-11-05）。

        以前は全行（大きいゲノムで数千万行）を strip / startswith で 3 回なめていて、
        1.5 GB の FASTA でこのルールだけで 20 秒かかっていた。改行が \n だけの FASTA で使う
        （テキストモードで読むので \r は \n になっている）。
        """
        results = []

        # SEQ0080: 最初の非空行が '>' で始まっているか（先頭の空白・空行を飛ばした最初の文字）
        i = 0
        n = len(content)
        while i < n and content[i].isspace():
            i += 1
        if i < n and content[i] != '>':
            msg = "Missing FASTA definition line (>Entry name)."
            results.append(self.format_result(entry_id="ALL", message=msg, level="error", feature_type="sequence", rule="SEQ0080", target="sequence"))

        def_lines = _definition_lines(content)

        # SEQ0080: エントリ名の無い定義行
        for line_no, _, _, stripped in def_lines:
            if fasta_entry_name(stripped): continue
            msg = "Missing FASTA definition line (>Entry name). (Found a definition line with no entry name)"
            results.append(self.format_result(entry_id="ALL", message=msg, level="error", feature_type="sequence", rule="SEQ0080", target="sequence", line_number=line_no))

        # SEQ0100: 各エントリの最後の非空行が '//' か
        for k, (_, _, line_end, stripped) in enumerate(def_lines):
            seg_end = def_lines[k + 1][1] if k + 1 < len(def_lines) else n
            if _ends_with_terminator(content, line_end, seg_end): continue
            current_entry = fasta_entry_name(stripped) or "UNKNOWN"
            msg = "[Auto-cleanup] Missing sequence terminator (\"//\") was automatically appended."
            res = self.format_result(entry_id=current_entry, message=msg, level="warning", feature_type="sequence", rule="SEQ0100", target="sequence")
            # alternate_id = "JP0015"
            res["autofix"] = True
            res["is_cleanup"] = True
            results.append(res)

        return results


# splitlines が改行として扱う文字のうち \n 以外。これを含む FASTA は行に分けて見る
_EXTRA_LINE_BREAKS = ('\r', '\v', '\f', '\x1c', '\x1d', '\x1e', '\x85', '\u2028', '\u2029')


def _definition_lines(content):
    """'>' で始まる行（行頭の空白は無視）を (行番号, 行頭の位置, 行末の位置, strip した行) で順に返す。改行は \n だけの前提。"""
    found = []
    pos = 0
    line_no = 1
    counted_to = 0
    while True:
        pos = content.find('>', pos)
        if pos < 0:
            break
        line_start = content.rfind('\n', 0, pos) + 1
        line_end = content.find('\n', pos)
        if line_end < 0:
            line_end = len(content)
        if not content[line_start:pos].strip():
            line_no += content.count('\n', counted_to, line_start)
            counted_to = line_start
            found.append((line_no, line_start, line_end, content[line_start:line_end].strip()))
        # 同じ行の残りに '>' があっても定義行ではないので、次の行から探す
        pos = line_end
    return found


def _ends_with_terminator(content, seg_start, seg_end):
    """content[seg_start:seg_end]（定義行の行末から次の定義行の行頭まで）の最後の非空行が '//' か。"""
    j = seg_end
    while j > seg_start and content[j - 1].isspace():
        j -= 1
    if j - seg_start < 2 or content[j - 2:j] != '//':
        return False
    k = j - 2
    # '//' の前が行頭まで空白だけなら、その行は strip すると '//'
    while k > seg_start and content[k - 1] != '\n' and content[k - 1].isspace():
        k -= 1
    return k == seg_start or content[k - 1] == '\n'


class SEQ0090(BaseRule):
    rule_id = "SEQ0090"
    internal_ignore = False  # 表の Internal ignore: false（公開を止める error）
    alternate_id = "JP0014"
    target = "sequence"
    description = "Check for invalid nucleotide code in sequence"
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        if record.id == "COMMON":
            return results

        seq_str = str(record.seq)
        
        cv_terms = context.cv_terms or {}
        nucleic_acids = cv_terms.get("nucleic_acids", [])
        # 小文字のリストに加えて、大文字に変換したリストも結合してSetにする
        allowed_chars = set(nucleic_acids + [b.upper() for b in nucleic_acids])

        # 使える文字を str.translate で消し、残った文字が不正な文字（2026-11-05）。
        # 以前は set(seq_str) で配列全体の集合を作っていて、1.5 GB の FASTA で十数秒かかっていた
        invalid_chars = set(seq_str.translate(self._delete_table(allowed_chars)))

        if invalid_chars:
            # 不正な文字が含まれている場合のみ、最初に出現する位置を特定する
            i = min(seq_str.find(c) for c in invalid_chars)
            char = seq_str[i]
            msg = f"Invalid nucleotide code '{char}' at {i+1} position."
            # 配列レベルのエラーなので format_result でスッキリ出力
            results.append(self.format_result(
                entry_id=record.id,
                message=msg,
                level="error",
                feature_type="sequence"
            ))

        return results

    def _delete_table(self, allowed_chars):
        # エントリごとに作り直さないよう、使える文字の集合ごとに 1 つ持つ
        key = frozenset(allowed_chars)
        if getattr(self, "_table_key", None) != key:
            self._table_key = key
            self._table = str.maketrans("", "", "".join(key))
        return self._table

        
class SEQ5010(BaseRule):
    """N（曖昧塩基）が配列長の 50% を超えていれば warning。

    entry 単位の指摘で details 行に location が出ないため（AXS5210 と同じ事情）、
    N の実数と比率を message に入れてどれくらい酷いのか分かるようにする。
    """
    rule_id = "SEQ5010"
    alternate_id = "SVP0022, SEQ0001"
    target = "sequence"
    description = "More than 50% ambiguous bases ('N')."
    requires_rdb = False

    def validate(self, record, context):
        results = []
        seq_str = str(record.seq)
        seq_len = len(seq_str)
        
        if seq_len > 0:
            n_count = seq_str.count('n') + seq_str.count('N')
            n_ratio = n_count / seq_len
            
            if n_ratio > MAX_N_RATIO:
                # AXS5210 と同じく `(Found: ...)` 体裁。summary では `(Example: ...)` になる。
                detail = f"(Found: {n_count:,} / {seq_len:,} bases are 'N', {n_ratio:.1%})"
                results.append(self.format_result(
                    entry_id=record.id, message=f"{self.description} {detail}", level="warning",
                    feature_type="sequence"
                ))
                
        return results

class SEQ5020(BaseRule):
    rule_id = "SEQ5020"
    alternate_id = "SVP0070, SVP0071"
    target = "sequence"
    description = "Sequence begins and/or ends with 'N'. Terminal 'N's must be removed unless exempted."
    requires_rdb = False
    is_file_level = True

    def validate_file(self, records, context, ann_path=None, seq_path=None):
        results = []

        # 1. COMMON エントリから TOPOLOGY circular を取得
        common_circular = False
        common_rec = records.get("COMMON")
        if common_rec:
            for feat in self.get_features(common_rec, "TOPOLOGY"):
                if "circular" in feat.qualifiers:
                    common_circular = True
                    break

        # 2. 各エントリのチェック
        for entry_id, record in records.items():
            if entry_id == "COMMON":
                continue

            # 両端の 1 文字だけを見る（配列全体を小文字にしない）
            starts_with_n = str(record.seq[:1]) in ("n", "N")
            ends_with_n = str(record.seq[-1:]) in ("n", "N")

            if not (starts_with_n or ends_with_n):
                continue

            # まずCOMMONでcircularが指定されていれば除外
            is_exempt = common_circular
            
            # まだ除外判定されていなければ、エントリ固有のフィーチャーを確認
            if not is_exempt:
                # 個別エントリに TOPOLOGY circular がある場合
                for feat in self.get_features(record, "TOPOLOGY"):
                    if "circular" in feat.qualifiers:
                        is_exempt = True
                        break
                        
            if not is_exempt:
                # centromere, telomere の確認
                if self.get_features(record, "centromere") or self.get_features(record, "telomere"):
                    is_exempt = True
                    
            if not is_exempt:
                # assembly_gap の gap_type 確認
                for feat in self.get_features(record, "assembly_gap"):
                    gap_types = feat.qualifiers.get("gap_type", [])
                    if any(gt.strip().lower() in ["telomere", "centromere", "heterochromatin", "contamination"] for gt in gap_types):
                        is_exempt = True
                        break

            if not is_exempt:
                # 状態に応じて begins / ends / begins and ends を動的に決定
                if starts_with_n and ends_with_n:
                    state = "begins and ends"
                elif starts_with_n:
                    state = "begins"
                else:
                    state = "ends"

                msg = (f"Sequence {state} with 'N'. "
                       "Please remove terminal 'N's unless the molecule is circular, "
                       "the region is annotated as telomere/centromere/heterochromatin, or represents a contamination gap.")

                results.append(self.format_result(
                    entry_id=record.id, 
                    message=msg, 
                    level="warning",
                    feature_type="sequence"
                ))

        return results
                        
class SEQ5040(BaseRule):
    rule_id = "SEQ5040"
    alternate_id = "SVP0130, SEQ0004"
    target = "sequence"
    description = "Minimal size is 100 nucleotides unless there is a biological reason to accept smaller like complete tRNA or microRNA or the sample is from a patent or an ancient DNA/historical specimen."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        
        if record.id == "COMMON":
            return results
            
        seq_len = len(record.seq)
        
        # 配列長が0の場合、FASTAに実体が存在しない（ANNと名前が不一致等）ためスキップ
        if seq_len == 0:
            return results
            
        if seq_len < MIN_SEQUENCE_LENGTH:
            msg = f"{self.description} (Length: {seq_len} bases)"
            res = self.format_result(
                entry_id=record.id, 
                message=msg, 
                level="warning",  
                feature_type="sequence"
            )
            res["rule"] = self.rule_id
            res["target"] = self.target
            results.append(res)
            
        return results        
        
class SEQ5050(BaseRule):
    rule_id = "SEQ5050"
    internal_ignore = False  # 表の Internal ignore: false（int32 を超えると DB に入らないので公開を止める）
    alternate_id = "SEQ0005"
    target = "sequence"
    description = "Sequence longer than 2Gbases."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        
        if record.id == "COMMON":
            return results
            
        # 2Gbases (2,000,000,000 bases) を超える場合は FATAL（INSDC の int32 上限 2,147,483,647 にマージンを取った値）
        if len(record.seq) > MAX_SEQUENCE_LENGTH:
            msg = (f"{self.description} INSDC limits the sequence length to 2,147,483,647 bases (int32), "
                   f"so split the sequence. (Length: {len(record.seq):,} bases)")
            res = self.format_result(
                entry_id=record.id,
                message=msg,
                level="fatal",
                feature_type="sequence"
            )
            res["rule"] = self.rule_id
            res["target"] = self.target
            results.append(res)
            
        return results


class SEQ5052(BaseRule):
    """1Gbases を超える配列（2G 以下）を info で知らせる（2026-10-19 追加）。

    1G 超の配列も DB 投入できるようになったので SEQ5050 の上限は緩和した（2026-12-20 から 2G 超が fatal）が、
    長大配列は処理・確認に注意が要るためキュレータへのリマインドとして出す。
    2G 超は SEQ5050（fatal）が出るので、ここでは出さない（二重報告を避ける）。
    """
    rule_id = "SEQ5052"
    target = "sequence"
    description = "Sequence longer than 1Gbases."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        if record.id == "COMMON":
            return []
        n = len(record.seq)
        if not (LONG_SEQUENCE_LENGTH < n <= MAX_SEQUENCE_LENGTH):
            return []
        res = self.format_result(
            entry_id=record.id,
            message=f"{self.description} (Length: {n:,} bases)",
            level="info",
            feature_type="sequence"
        )
        res["rule"] = self.rule_id
        res["target"] = self.target
        return [res]
        
