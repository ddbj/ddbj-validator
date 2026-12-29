import functools
import re
import os
import json
import datetime
from common.rules.base import BaseRule
from apps.ddbj.rules.division_datatype import get_active_divisions
from apps.ddbj.autofix.format import _VALID_METHOD_PATTERN, _FIX_METHOD_PATTERN
from collections import defaultdict
from apps.ddbj.utils.location import get_introns_from_join, crosses_origin, is_origin_junction, remote_accessions
from apps.ddbj.utils.features import is_pseudogene
from common.features import get_main_source, is_explicit_main_source
from apps.ddbj.utils.locus_tag import locus_tag_prefix, split_locus_tag
from common.jst import today as jst_today
from common.db_taxonomy import get_expected_transl_table, tax_rank_invalid
from common.geo import GeoChecker
from datetime import date
from dateutil import parser
from Bio.Seq import Seq
from Bio.SeqFeature import CompoundLocation, BeforePosition, AfterPosition, ExactPosition, FeatureLocation
from apps.ddbj.parser import _parse_location_string, LocationParseError, LocationRangeError
from collections import defaultdict
from common.ncbi_api import check_ncbi_public_status
from intervaltree import IntervalTree
import logging

logger = logging.getLogger(__name__)

POS_PATTERN = re.compile(r"pos:(.+?),aa:")

# マジックナンバーの名前付き定数
ENTRY_NAME_MAX_LENGTH = 32   # エントリ名・一部 qualifier 値の最大文字数
DEGREES_TO_KM = 111.13       # 緯度経度1度あたりの概算距離(km)

# DB ステータスID → 文言マッピング（複数ルールで共用）
# BioProject / BioSample 用（DDBJ 提出ステータス）
BP_BS_STATUS_MAP = {
    5600: "withdrawn",
    5700: "cancelled",
    5800: "permanently suppressed"
}
# DRA (DRR) 用。数値・文字列の両キーに対応
DRA_STATUS_MAP = {
    1000: "cancelled", "1000": "cancelled",
    1100: "permanently suppressed", "1100": "permanently suppressed",
    1200: "withdrawn", "1200": "withdrawn"
}

def normalize_name(s):
    if not s: return ""
    return re.sub(r'[^a-z]', '', s.lower())


# 二名法（属名＋種小名）の先頭を拾う。属名略記 "B. subtilis" を作るのに使う。
_GENUS_SPECIES_RE = re.compile(r"^([A-Z][a-z]+)\s+([a-z][a-z-]+)")
# 種小名ではない略号。"Bacillus sp." から "B. sp" を作らないよう除外する。
_SP_TOKENS = {"sp", "spp", "cf", "aff", "nr"}


def _organism_name_candidates(org_clean, tax_info):
    """organism とその別名一式から、照合用の名前候補集合（小文字）を作る。

    二名法の名前には属名略記 "g. species" / "g.species" も加える（実データで頻出するため）。
    """
    raw = set()
    if org_clean:
        raw.add(org_clean)
    if tax_info:
        sci = tax_info.get("scientific_name")
        if sci:
            raw.add(sci)
        raw.update(tax_info.get("name_variants") or set())
    cands = set()
    for name in raw:
        n = " ".join(str(name).split()).strip()
        if not n:
            continue
        cands.add(n.lower())
        m = _GENUS_SPECIES_RE.match(n)
        if m and m.group(2).lower() not in _SP_TOKENS:
            g, sp = m.group(1)[0].lower(), m.group(2).lower()
            cands.add(f"{g}. {sp}")
            cands.add(f"{g}.{sp}")
    return cands


def _find_organism_name_in(text, candidates, min_len=4):
    """text に candidates のいずれかが語境界で含まれれば、その候補文字列を返す。

    "subtilisin" のような部分一致を避けるため前後を語境界で挟む。
    min_len 未満の短い候補は誤検出のもとなので見ない。長い候補を優先して返す。
    """
    if not text:
        return None
    hay = " ".join(str(text).split()).lower()
    for cand in sorted(candidates, key=len, reverse=True):
        if len(cand) < min_len:
            continue
        body = r"\s+".join(re.escape(t) for t in cand.split())
        if re.search(r"(?<![a-z0-9])" + body + r"(?![a-z0-9])", hay):
            return cand
    return None


def _source_organism(rule, record):
    """source feature の organism を 1 つ返す（無ければ空文字）。"""
    for feature in rule.get_features(record, "source"):
        for o in feature.qualifiers.get("organism", []):
            org = (o or "").strip()
            if org:
                return org
    return ""


def _organism_candidates_for(rule, record, context):
    """record の organism から照合候補を作る。organism 未記載・DB 未解決なら空集合。"""
    org = _source_organism(rule, record)
    if not org:
        return set()
    tax_info = (context.tax_data or {}).get(org, {}) if getattr(context, "tax_data", None) else {}
    return _organism_name_candidates(org, tax_info)


class ANN0160(BaseRule):
    rule_id = "ANN0160"
    internal_ignore = False  # 表の Internal ignore: false（公開を止める error）
    alternate_id = "JP0022"
    target = "file"
    description = "Invalid entry name."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        entry_name = record.id

        if entry_name == "COMMON" or not entry_name:
            return results

        invalid_pattern = re.compile(r'[ ="|>\[\]\\]')
        is_valid = True
        
        if len(entry_name) > ENTRY_NAME_MAX_LENGTH:
            is_valid = False
        elif not re.match(r'^[A-Za-z0-9]', entry_name):
            is_valid = False
        elif invalid_pattern.search(entry_name):
            is_valid = False
        elif not entry_name.isascii():
            is_valid = False

        if not is_valid:
            msg = f"{self.description} (Found: '{entry_name}')"
            res = self.format_result(entry_id=entry_name, message=msg, level="fatal", feature_type="entry", rule=self.rule_id, target="file")
            results.append(res)

        return results        


class ANN0230(BaseRule):
    rule_id = "ANN0230"
    alternate_id = "JP0035"
    target = "SUBMITTER"
    description = "At least one submitter's 'ab_name' must match the contact person."
    requires_rdb = False
    is_file_level = True

    def _get_valid_names(self, contact_str):
        """
        contact文字列からアルファベットを抽出し、First/Lastの逆転を考慮した
        ab_name (Last + Initials または Initials + Last) の検証用パターンを生成する
        """
        words = re.findall(r'[a-zA-Z]+', str(contact_str).lower())
        valid = set()
        if not words:
            return valid

        # どの単語がLast Nameになるか分からないため、すべての単語をLast Nameとして試行
        for i, last_word in enumerate(words):
            other_words = words[:i] + words[i+1:]
            if not other_words:
                valid.add(last_word)
                continue

            # 他の単語の頭文字（イニシャル）を取得 (例: "george", "robert" -> "gr")
            initials_fw = "".join(w[0] for w in other_words)
            valid.add(last_word + initials_fw)
            valid.add(initials_fw + last_word)

            # イニシャルの順序が逆転しているケースも考慮
            initials_rev = "".join(w[0] for w in reversed(other_words))
            valid.add(last_word + initials_rev)
            valid.add(initials_rev + last_word)
            
            # ab_name がフルネームで記載されているケースのためのフォールバック
            full_others = "".join(other_words)
            valid.add(last_word + full_others)
            valid.add(full_others + last_word)

        return valid

    def validate_file(self, records, context):
        results = []

        for record in records.values():
            for feature in self.get_features(record, "SUBMITTER"):
                # contact が存在する場合のみチェックを実行
                if "contact" in feature.qualifiers:
                    contacts = feature.qualifiers["contact"]
                    # ab_name が存在しない場合は空リストとして扱う
                    ab_names = feature.qualifiers.get("ab_name", [])
                    # 著者を consrtm だけで書く SUBMITTER も認める（GitHub issue #12）。
                    # ab_name が無ければ照合相手が無いので本ルールは適用しない。
                    # ab_name も consrtm も無い場合は ANN0340 が error にする。
                    if not ab_names and "consrtm" in feature.qualifiers:
                        continue

                    for contact in contacts:
                        valid_names = self._get_valid_names(contact)
                        match_found = False

                        for ab in ab_names:
                            # 比較対象の ab_name を正規化（アルファベットのみ小文字）
                            # "Fuji,S." -> "fujis", "Robertson,G.R." -> "robertsongr"
                            ab_norm = re.sub(r'[^a-zA-Z]', '', str(ab)).lower()
                            
                            # 部分一致も含めて寛容にチェック
                            if any((ab_norm in vn or vn in ab_norm) for vn in valid_names):
                                match_found = True
                                break

                        if not match_found:
                            msg = f"{self.description} ('{contact}')"                            
                            results.append(self.feature_result(
                                record, 
                                feature, 
                                msg, 
                                level="error", 
                                qualifier="contact"
                            ))

        return results
        

class ANN0240(BaseRule):
    """country が Japan の SUBMITTER に city / zip が無い（2026-11-10）。

    シンガポール・香港のように city / zip が無い国があるので、必須にするのは Japan だけ。
    autofix はしない（street からの切り出しなどは行わない）。
    """
    rule_id = "ANN0240"
    alternate_id = "JP0074"
    target = "SUBMITTER"
    description = "'city' and 'zip' are required for 'SUBMITTER' when 'country' is Japan."
    requires_rdb = False
    is_file_level = True
    internal_ignore = True

    @staticmethod
    def _first(feature, qualifier):
        vals = feature.qualifiers.get(qualifier, [])
        return str(vals[0]).strip() if vals else ""

    def validate_file(self, records, context):
        results = []
        for record in records.values():
            for feature in self.get_features(record, "SUBMITTER"):
                if self._first(feature, "country").lower() != "japan":
                    continue
                for qualifier in ("city", "zip"):
                    if not self._first(feature, qualifier):
                        msg = f"'{qualifier}' is required for 'SUBMITTER' when 'country' is Japan."
                        results.append(self.feature_result(record, feature, msg, level="error", qualifier=qualifier))
        return results


class ANN0250(BaseRule):
    rule_id = "ANN0250"
    alternate_id = "CMC0020"
    target = "SUBMITTER"
    description = "Contact person not included in the associated BioSample."
    requires_rdb = True
    requires_auth = True
    is_file_level = True

    def validate_file(self, records, context):
        results = []
        
        # 1. データベースの情報がセットされていない場合は早期リターン
        if not context.bs_submitters: 
            return results

        file_samds = set()
        for record in records.values():
            for f in self.get_features(record, "DBLINK"):
                if "biosample" in f.qualifiers:
                    for bs in f.qualifiers["biosample"]:
                        file_samds.add(bs)
        # このファイルが BioSample を参照していなければ比べる相手が無い（他ファイルの BioSample とは比べない）
        if not file_samds:
            return results

        valid_names = set()
        for samd in file_samds:
            for sub in context.bs_submitters.get(samd, []):
                # 2. 空対策: None やキーが存在しない場合に備え、空文字でフォールバック
                first_raw = sub.get("first") or ""
                last_raw = sub.get("last") or ""
                
                first = re.sub(r'[\W_]+', '', str(first_raw)).lower()
                last = re.sub(r'[\W_]+', '', str(last_raw)).lower()
                
                # 3. 空対策: データベース側が First も Last も空欄の場合は登録しない
                if not first and not last:
                    continue

                valid_names.add(first + last)
                valid_names.add(last + first)

        for record in records.values():
            for feature in self.get_features(record, "SUBMITTER"):
                if "contact" in feature.qualifiers:
                    for contact in feature.qualifiers["contact"]:
                        c_norm = re.sub(r'[\W_]+', '', str(contact)).lower()
                        
                        # 4. 完全一致で厳密に比較
                        match = any(c_norm == vn for vn in valid_names)
                        
                        if not match:
                            msg = f"{self.description} ('{contact}')"
                            results.append(self.feature_result(record, feature, msg, level="warning", qualifier="contact"))
                            
        return results
        
                
class ANN0260(BaseRule):
    rule_id = "ANN0260"
    alternate_id = "CMC0021"
    target = "SUBMITTER"
    description = "Contact person email not included in the associated BioSample."
    requires_rdb = True
    requires_auth = True
    is_file_level = True

    def validate_file(self, records, context):
        results = []
        if not context.bs_submitters: return results

        file_samds = set()
        for record in records.values():
            for f in self.get_features(record, "DBLINK"):
                if "biosample" in f.qualifiers:
                    file_samds.update(f.qualifiers["biosample"])
        if not file_samds:
            return results

        valid_emails = set()
        for samd in file_samds:
            for sub in context.bs_submitters.get(samd, []):
                if sub["email"]:
                    valid_emails.add(sub["email"].lower())

        for record in records.values():
            for feature in self.get_features(record, "SUBMITTER"):
                if "email" in feature.qualifiers:
                    for email in feature.qualifiers["email"]:
                        if email.lower() not in valid_emails:
                            msg = f"{self.description} ('{email}')"
                            results.append(self.feature_result(record, feature, msg, level="warning", qualifier="email"))
        return results


class ANN0270(BaseRule):
    rule_id = "ANN0270"
    alternate_id = "CMC0022"
    target = "SUBMITTER"
    description = "No submitter ab_name shared with the associated BioSample."
    requires_rdb = True
    requires_auth = True
    is_file_level = True

    def validate_file(self, records, context):
        results = []
        if not context.bs_submitters: return results

        file_samds = set()
        for record in records.values():
            for f in self.get_features(record, "DBLINK"):
                if "biosample" in f.qualifiers:
                    file_samds.update(f.qualifiers["biosample"])
        if not file_samds:
            return results

        valid_abnames = set()
        for samd in file_samds:
            for sub in context.bs_submitters.get(samd, []):
                first_full = normalize_name(sub["first"])
                last_full = normalize_name(sub["last"])
                f_ini = first_full[0] if first_full else ""
                l_ini = last_full[0] if last_full else ""
                
                valid_abnames.update([
                    last_full + f_ini, f_ini + last_full,
                    first_full + l_ini, l_ini + first_full,
                    first_full + last_full, last_full + first_full
                ])

        for record in records.values():
            for feature in self.get_features(record, "SUBMITTER"):
                if "ab_name" in feature.qualifiers:
                    ann_ab_names = feature.qualifiers["ab_name"]
                    if not ann_ab_names:
                        continue
                        
                    overlap_found = False
                    for ab_name in ann_ab_names:
                        ab_norm = normalize_name(ab_name)
                        for va in valid_abnames:
                            if va and (ab_norm in va or va in ab_norm):
                                overlap_found = True
                                break
                        if overlap_found:
                            break
                    
                    if not overlap_found:
                        results.append(self.feature_result(record, feature, self.description, level="warning", qualifier="ab_name"))
        return results


class ANN0300(BaseRule):
    rule_id = "ANN0300"
    target = "REFERENCE"
    description = "Invalid reference information:"
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        
        for feature in self.get_features(record, "REFERENCE"):
            qualifiers = feature.qualifiers
            status = qualifiers.get("status", [""])[0] if qualifiers.get("status") else None
            
            if status != "Unpublished" and "year" not in qualifiers:
                msg = f"{self.description} Missing publication 'year'."
                results.append(self.feature_result(record, feature, msg, level="warning"))

            if status == "In Press":
                if "journal" not in qualifiers:
                    msg = f"{self.description} 'journal' is required when status is 'In Press'."
                    results.append(self.feature_result(record, feature, msg, level="error"))
                    
            elif status == "Published":
                required = ["journal", "volume", "start_page", "end_page"]
                missing = [f for f in required if f not in qualifiers]
                if missing:
                    missing_str = ", ".join(missing)
                    msg = f"{self.description} {missing_str} required when status is 'Published'."
                    results.append(self.feature_result(record, feature, msg, level="error"))
                    
        return results


class ANN0310(BaseRule):
    rule_id = "ANN0310"
    target = "REFERENCE"
    description = "Invalid reference title."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        
        for feature in self.get_features(record, "REFERENCE"):
            if "title" in feature.qualifiers:
                for title_val in feature.qualifiers["title"]:
                    # 大文字小文字を無視して 'Direct Submission' と一致するかチェック
                    if title_val.strip().lower() == "direct submission":
                        msg = f"{self.description} (Found: '{title_val}')"
                        res = self.feature_result(record, feature, msg, level="warning", qualifier="title")
                        
                        # Autofix の提案を追加
                        res["autofix"] = True
                        res["fix_target"] = "qualifier"
                        res["old_value"] = title_val
                        res["new_value"] = "No primary citation"
                        
                        results.append(res)
                        
        return results


class ANN0342(BaseRule):
    rule_id = "ANN0342"
    alternate_id = "JP0033"
    target = "REFERENCE"
    description = "The 'Published Only in Database' must be the first REFERENCE."
    requires_rdb = False
    is_file_level = True

    def validate_file(self, records, context, ann_path=None, seq_path=None):
        results = []
        
        # ファイル全体を通した REFERENCE の登場順を管理するカウンター
        global_ref_index = 0
        
        for record in records.values():
            for feature in self.get_features(record, "REFERENCE"):
                # status 修飾子が存在するかチェック
                if "status" in feature.qualifiers:
                    for status in feature.qualifiers["status"]:
                        if status == "Published Only in Database":
                            # 最初の REFERENCE (インデックス0) でない場合にエラーとする
                            if global_ref_index > 0:
                                results.append(self.feature_result(
                                    record, 
                                    feature, 
                                    self.description, 
                                    level="error", 
                                    qualifier="status"
                                ))
                
                # 次の REFERENCE フィーチャーへ進むためカウンターを増やす
                global_ref_index += 1

        return results

class ANN0343(BaseRule):
    rule_id = "ANN0343"
    alternate_id = "JP0034"
    target = "REFERENCE"
    description = "More than one 'Published Only in Database' REFERENCE. Please provide only one."
    requires_rdb = False
    is_file_level = True

    def validate_file(self, records, context, ann_path=None, seq_path=None):
        results = []

        for record in records.values():
            db_only_features = []
            
            for feature in self.get_features(record, "REFERENCE"):
                if "status" in feature.qualifiers:
                    for status in feature.qualifiers["status"]:
                        if status == "Published Only in Database":
                            db_only_features.append(feature)
                            # 同じREFERENCE内に複数statusが記述されていた場合の重複カウントを防ぐ
                            break 
            
            # 複数存在する場合は、2つ目以降のREFERENCEをエラーとして報告
            if len(db_only_features) > 1:
                for feature in db_only_features[1:]:
                    results.append(self.feature_result(
                        record, 
                        feature, 
                        self.description, 
                        level="error", 
                        qualifier="status"
                    ))

        return results
        
        
class ANN0345(BaseRule):
    rule_id = "ANN0345"
    alternate_id = "V200"
    target = "REFERENCE"
    description = "Invalid journal name. Not in the controlled values."
    requires_rdb = True
    is_file_level = True

    def validate_file(self, records, context):
        results = []
        
        # 比較およびAutofix提案用に、「小文字化された名前」と「DB上の正しい名前」のマッピングを作成
        # 例: {"nature": "Nature", "cell": "Cell"}
        valid_lower_map = {j.lower(): j for j in context.valid_journals}
        
        for record in records.values():
            for feature in self.get_features(record, "REFERENCE"):
                journals = feature.qualifiers.get("journal", [])
                
                for journal in journals:
                    if not journal:
                        continue
                        
                    # 1. 完全に一致する場合はOK (そのままの表記でDBに存在)
                    if journal in context.valid_journals:
                        continue
                        
                    # 2. 小文字化して一致するか（大文字小文字の違いだけか）チェック
                    journal_lower = journal.lower()
                    if journal_lower in valid_lower_map:
                        # 大文字小文字の違いで一致する場合 -> Autofix を提案
                        expected_journal = valid_lower_map[journal_lower]
                        msg = f"Journal name formatting differs from the controlled values. (Expected: '{expected_journal}', Found: '{journal}')"
                        res = self.feature_result(record, feature, msg, level="warning", qualifier="journal")
                        
                        res["autofix"] = True
                        res["old_value"] = journal
                        res["new_value"] = expected_journal
                        results.append(res)
                    else:
                        # 3. まったく一致しない場合 -> 単なるWarning
                        msg = f"{self.description} (Found: '{journal}')"
                        results.append(self.feature_result(record, feature, msg, level="warning", qualifier="journal"))
                        
        return results
        
                                
class ANN0347(BaseRule):
    rule_id = "ANN0347"
    target = "SUBMITTER, REFERENCE"
    description = "The metadata value should start with an upper-case letter."
    requires_rdb = False
    is_file_level = False

    # 対象 (feature_type, qualifiers)。SUBMITTER: ab_name/contact、REFERENCE: ab_name/title。
    _TARGETS = (("SUBMITTER", ("ab_name", "contact")), ("REFERENCE", ("ab_name", "title")))

    @staticmethod
    def _cap_first(w):
        # 先頭が英字なら一文字だけ大文字化（語中は触らない）
        return (w[0].upper() + w[1:]) if (w and w[0].isalpha()) else w

    def _fixed_value(self, qual, s):
        # contact が空白区切りで2語なら middle name 無しと判断し両語を capitalize（DDBJ は日本人登録者が多い）。
        # 例: 'kensuke igarashi' -> 'Kensuke Igarashi' / 'Hanako mishima' -> 'Hanako Mishima'
        if qual == "contact":
            words = s.split()
            if len(words) == 2 and s == " ".join(words):
                return " ".join(self._cap_first(w) for w in words)
        # それ以外（ab_name/title、contact の1語・3語以上）は先頭一文字のみ大文字化。
        return self._cap_first(s)

    def validate(self, record, context):
        results = []
        for feat_type, quals in self._TARGETS:
            for feature in self.get_features(record, feat_type):
                for qual in quals:
                    for val in feature.qualifiers.get(qual, []):
                        s = str(val)
                        if not s:
                            continue
                        fixed = self._fixed_value(qual, s)
                        if fixed != s:
                            msg = f"The '{qual}' value should start with an upper-case letter. (Found: '{s}')"
                            res = self.feature_result(record, feature, msg, level="warning", qualifier=qual)
                            res["autofix"] = True
                            res["fix_target"] = "qualifier"
                            res["old_value"] = s
                            res["new_value"] = fixed
                            results.append(res)
        return results


class ANN0350(BaseRule):
    rule_id = "ANN0350"
    target = "qualifier"
    description = "Trailing comma is detected in qualifier value."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        
        for feature in self.get_features(record):
            for q_name, q_values in feature.qualifiers.items():
                values_to_check = q_values if isinstance(q_values, list) else [q_values]

                for val in values_to_check:
                    val_str = str(val)
                    
                    if val_str.endswith(','):
                        fixed_val = val_str.rstrip(',')
                        
                        msg = f"Trailing comma is detected. (Found: '{val_str}')"
                        res = self.feature_result(record, feature, msg, level="warning", qualifier=q_name)
                        
                        res["autofix"] = True
                        res["old_value"] = val_str
                        res["new_value"] = fixed_val
                        
                        results.append(res)
                        
        return results


class ANN0410(BaseRule):
    rule_id = "ANN0410"
    alternate_id = "BLP0001"
    target = "DBLINK"
    description = "Missing BioProject accession."
    requires_rdb = False
    is_file_level = True
    # ファイル内のどこか（エントリ側でもよい）にあるかを見るので、COMMON だけでは判定できない
    requires_entries = True

    def validate_file(self, records, context):
        if not self.has_qualifier_anywhere(records, "DBLINK", "project"):
            return [self.format_result(entry_id="ALL", message=self.description, level="warning")]
        return []


class ANN0420(BaseRule):
    rule_id = "ANN0420"
    internal_ignore = False  # 表の Internal ignore: false（公開を止める error）
    alternate_id = "BLP0002"
    target = "DBLINK"
    description = "BioProject accession is not found in the BioProject database."
    requires_rdb = True
    is_file_level = True

    def validate_file(self, records, context):
        results = []
        for record, feature, prj in self.iter_unique_qualifier_values(records, "DBLINK", "project"):
            if not prj.startswith("PRJD"):
                continue
            # context.bp_psubs のキーに存在するかどうかで判定
            if prj.startswith("PRJDB") and prj not in context.bp_psubs:
                msg = f"{self.description} ('{prj}')"
                results.append(self.feature_result(record, feature, msg, level="error", qualifier="project"))
        return results


class ANN0425(BaseRule):
    rule_id = "ANN0425"
    internal_ignore = False  # 表の Internal ignore: false（公開を止める error）
    alternate_id = "BLP0002_STATUS"
    target = "DBLINK"
    description = "BioProject accession is cancelled/permanently suppressed/withdrawn in the BioProject database."
    requires_rdb = True
    requires_auth = True
    is_file_level = True

    def validate_file(self, records, context):
        results = []
        for record, feature, prj in self.iter_unique_qualifier_values(records, "DBLINK", "project"):
            if not prj.startswith("PRJD"):
                continue
            if prj.startswith("PRJDB") and prj in context.bp_psubs:
                bp_info = context.bp_psubs[prj]
                status_id = bp_info.get("status_id")

                if status_id in BP_BS_STATUS_MAP:
                    status_str = BP_BS_STATUS_MAP[status_id]
                    # 実際のステータスに合わせてメッセージを動的に生成
                    msg = f"BioProject accession is {status_str} in the BioProject database. ('{prj}')"
                    results.append(self.feature_result(record, feature, msg, level="error", qualifier="project"))
        return results
        
        
class ANN0430(BaseRule):
    rule_id = "ANN0430"
    alternate_id = "BLP0003"
    target = "DBLINK"
    description = "BioProject accession mismatches with the BioProject associated with the linked DRR accessions."
    requires_rdb = True
    requires_auth = True
    is_file_level = True

    def validate_file(self, records, context):
        results = []
        for record in records.values():
            for feature in self.get_features(record, "DBLINK"):
                prjs = self.extract_accessions(feature, "project", "PRJDB")
                drrs = self.extract_accessions(feature, "sequence read archive", "DRR")
                
                if not prjs or not drrs:
                    continue
                    
                prjs_set = set(prjs)
                drr_prjs_set = set()
                
                for drr in drrs:
                    refs = context.dra_refs.get(drr, set())
                    for r in refs:
                        if r.startswith("PSUB") and r in context.psub_to_prjdb:
                            # 辞書から "accession" を取得する
                            prj_data = context.psub_to_prjdb[r]
                            accession = prj_data.get("accession") if isinstance(prj_data, dict) else prj_data
                            if accession:
                                drr_prjs_set.add(accession)
                            
                if prjs_set and drr_prjs_set and prjs_set != drr_prjs_set:
                    msg = f"{self.description} (DBLINK {', '.join(sorted(prjs_set))}, DRRs reference {', '.join(sorted(drr_prjs_set))})"
                    results.append(self.feature_result(record, feature, msg, level="warning", qualifier="project"))
        return results


class ANN0440(BaseRule):
    rule_id = "ANN0440"
    alternate_id = "BLP0004"
    target = "DBLINK"
    description = "BioProject accession mismatches with the BioProject associated with the linked BioSample accessions."
    requires_rdb = True
    requires_auth = True
    is_file_level = True

    def validate_file(self, records, context):
        results = []
        for record in records.values():
            for feature in self.get_features(record, "DBLINK"):
                prjs = self.extract_accessions(feature, "project", "PRJDB")
                samds = self.extract_accessions(feature, "biosample", "SAMD")
                
                if not prjs or not samds:
                    continue
                                            
                for samd in samds:
                    samd_attrs = context.bs_data.get(samd, {})
                    samd_prj = samd_attrs.get("bioproject_id") or samd_attrs.get("project")
                    if samd_prj:
                        for prj in prjs:
                            if prj != samd_prj:
                                msg = f"{self.description} ({prj} vs {samd_prj} in {samd})"
                                results.append(self.feature_result(record, feature, msg, level="warning", qualifier="project"))
        return results


class ANN0445(BaseRule):
    rule_id = "ANN0445"
    internal_ignore = False  # 表の Internal ignore: false（公開を止める error）
    alternate_id = "BS_R0070"
    target = "DBLINK"
    description = "BioProject is an Umbrella project, not a primary data type of BioProject. Please provide the accession of the correct primary data BioProject or create a new BioProject, if necessary."
    requires_rdb = True
    requires_auth = True
    is_file_level = True

    def validate_file(self, records, context):
        results = []
        for record, feature, prj in self.iter_unique_qualifier_values(records, "DBLINK", "project"):
            if not prj.startswith("PRJD"):
                continue
            if prj.startswith("PRJDB") and prj in context.bp_psubs:
                project_info = context.bp_psubs[prj]
                # 辞書型であることを前提に get を使用
                project_type = project_info.get("project_type") if isinstance(project_info, dict) else None

                if project_type and project_type == "umbrella":
                    msg = f"{self.description} ('{prj}')"
                    results.append(self.feature_result(record, feature, msg, level="error", qualifier="project"))
        return results
        
class ANN0450(BaseRule):
    rule_id = "ANN0450"
    alternate_id = "BLP0005"
    target = "DBLINK"
    description = "Missing BioSample accession."
    requires_rdb = False
    is_file_level = True
    # ファイル内のどこか（エントリ側でもよい）にあるかを見るので、COMMON だけでは判定できない
    requires_entries = True

    def validate_file(self, records, context):
        if not self.has_qualifier_anywhere(records, "DBLINK", "biosample"):
            return [self.format_result(entry_id="ALL", message=self.description, level="warning")]
        return []


class ANN0460(BaseRule):
    rule_id = "ANN0460"
    internal_ignore = False  # 表の Internal ignore: false（公開を止める error）
    alternate_id = "BLP0006"
    target = "DBLINK"
    description = "BioSample accession not found in the BioSample database."
    requires_rdb = True
    is_file_level = True

    def validate_file(self, records, context):
        results = []
        for record, feature, samd in self.iter_unique_qualifier_values(records, "DBLINK", "biosample"):
            if not samd.startswith("SAMD"):
                continue
            # context.bs_smp_ids と照合
            if samd not in context.bs_smp_ids:
                msg = f"{self.description} ('{samd}')"
                results.append(self.feature_result(record, feature, msg, level="error", qualifier="biosample"))
        return results


class ANN0461(BaseRule):
    rule_id = "ANN0461"
    target = "DBLINK"
    description = "Accession is not publicly available in NCBI."
    requires_rdb = False
    requires_network = True
    is_file_level = True

    def validate_file(self, records, context):
        if not context.ncbi_private_accs:
            return []
            
        results = []
        private_by_group = {}

        for entry_id, record in records.items():
            for feature in self.get_features(record, "DBLINK"):
                for db_type in ["project", "biosample", "sequence read archive"]:
                    for acc in feature.qualifiers.get(db_type, []):
                        acc_clean = acc
                        
                        if acc_clean in context.ncbi_private_accs:
                            key = (id(feature), db_type)
                            if key not in private_by_group:
                                private_by_group[key] = {
                                    "record": record,
                                    "feature": feature,
                                    "type": db_type,
                                    "accs": []
                                }
                            private_by_group[key]["accs"].append(acc_clean)

        for info in private_by_group.values():
            accs_str = ", ".join(info["accs"])
            msg = f"{self.description} ('{accs_str}')"
            results.append(self.feature_result(
                info["record"], 
                info["feature"], 
                msg, 
                level="warning", 
                qualifier=info["type"]
            ))
                
        return results


class ANN0462(BaseRule):
    rule_id = "ANN0462"
    internal_ignore = False  # 表の Internal ignore: false（公開を止める error）
    alternate_id = "V200"
    target = "DBLINK"
    description = "Multiple BioSample accessions are permitted only for TSA/TLS/EST entries."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        
        is_tsa_or_tls_or_est = context.is_tsa or context.is_tls or ("TSA" in context.active_divisions) or ("TLS" in context.active_divisions) or ("EST" in context.active_divisions)
        
        if is_tsa_or_tls_or_est:
            return results

        biosamples = []
        first_dblink_feature = None

        for feature in self.get_features(record, "DBLINK"):
            if "biosample" in feature.qualifiers:
                if not first_dblink_feature:
                    first_dblink_feature = feature
                biosamples.extend(feature.qualifiers["biosample"])

        unique_biosamples = set(bs.strip() for bs in biosamples if bs.strip())

        if len(unique_biosamples) > 1:
            msg = f"{self.description} (Found: {', '.join(sorted(unique_biosamples))})"
            if first_dblink_feature:
                results.append(self.feature_result(record, first_dblink_feature, msg, level="error", qualifier="biosample"))

        return results


class ANN0464(BaseRule):
    rule_id = "ANN0464"
    internal_ignore = False  # 表の Internal ignore: false（公開を止める error）
    alternate_id = ""
    target = "DBLINK"
    description = "BioSample accession is cancelled/permanently suppressed/withdrawn in the BioSample database."
    requires_rdb = True
    requires_auth = True
    is_file_level = True

    def validate_file(self, records, context):
        results = []
        for record, feature, samd in self.iter_unique_qualifier_values(records, "DBLINK", "biosample"):
            if not samd.startswith("SAMD"):
                continue
            # DBLINKに記載されたSAMD番号を使って直接 bs_data を参照
            if hasattr(context, "bs_data") and context.bs_data:
                samd_info = context.bs_data.get(samd, {})
                status_id = samd_info.get("status_id")

                if status_id in BP_BS_STATUS_MAP:
                    status_str = BP_BS_STATUS_MAP[status_id]
                    msg = f"BioSample accession is {status_str} in the BioSample database. ('{samd}')"
                    results.append(self.feature_result(record, feature, msg, level="error", qualifier="biosample"))
        return results
        
                                
class ANN0470(BaseRule):
    rule_id = "ANN0470"
    alternate_id = "BLP0007"
    target = "DBLINK"
    description = "Missing SRA Run accession."
    requires_rdb = False
    is_file_level = True
    # ファイル内のどこか（エントリ側でもよい）にあるかを見るので、COMMON だけでは判定できない
    requires_entries = True

    def validate_file(self, records, context):
        if not self.has_qualifier_anywhere(records, "DBLINK", "sequence read archive"):
            return [self.format_result(entry_id="ALL", message=self.description, level="warning")]
        return []

class ANN0480(BaseRule):
    rule_id = "ANN0480"
    internal_ignore = False  # 表の Internal ignore: false（公開を止める error）
    alternate_id = "CMC0200"
    target = "DBLINK"
    description = "DRR accession not found in the DRA database."
    requires_rdb = True
    is_file_level = True

    def validate_file(self, records, context):
        results = []
        for record, feature, drr in self.iter_unique_qualifier_values(records, "DBLINK", "sequence read archive"):
            if not drr.startswith("DRR"):
                continue
            if drr.startswith("DRR") and drr not in context.dra_refs:
                msg = f"{self.description} ('{drr}')"
                results.append(self.feature_result(record, feature, msg, level="error", qualifier="sequence read archive"))
        return results


class ANN0485(BaseRule):
    rule_id = "ANN0485"
    internal_ignore = False  # 表の Internal ignore: false（公開を止める error）
    alternate_id = ""
    target = "DBLINK"
    description = "DRR accession is cancelled/permanently suppressed/withdrawn in the DRA database."
    requires_rdb = True
    requires_auth = True
    is_file_level = True

    def validate_file(self, records: dict, context):
        results = []

        # ユーザー指定のステータス定義（数値・文字列の両方に対応）
        invalid_statuses = {1000, 1100, 1200, "1000", "1100", "1200"}

        for record, feature, drr in self.iter_unique_qualifier_values(records, "DBLINK", "sequence read archive"):
            if not drr.startswith("DRR"):
                continue
            # コンテキストからステータスを取得
            if hasattr(context, "drr_status") and context.drr_status:
                status = context.drr_status.get(drr)

                if status in invalid_statuses:
                    status_str = DRA_STATUS_MAP[status]
                    msg = f"DRR accession is {status_str} in the DRA database. ('{drr}')"
                    results.append(self.feature_result(record, feature, msg, level="error", qualifier="sequence read archive"))
        return results
        
                
class ANN0490(BaseRule):
    rule_id = "ANN0490"
    alternate_id = None
    target = "DBLINK"
    description = "BioSample accession mismatches with the BioSample associated with the linked DRR accessions."
    requires_rdb = True
    requires_auth = True
    is_file_level = True

    def validate_file(self, records, context):
        results = []
        for entry_id, record in records.items():
            for feature in self.get_features(record, "DBLINK"):
                samds = self.extract_accessions(feature, "biosample", "SAMD")
                drrs = self.extract_accessions(feature, "sequence read archive", "DRR")                    

                if not samds or not drrs:
                    continue
                    
                samds_set = set(samds)
                drr_samds_set = set()
                
                for drr in drrs:
                    refs = context.dra_refs.get(drr, set())
                    for r in refs:
                        if r.isdigit() and r in context.smp_id_to_samd:
                            samd_info = context.smp_id_to_samd[r]
                            samd_acc = samd_info.get("accession") if isinstance(samd_info, dict) else samd_info
                            if samd_acc:
                                drr_samds_set.add(samd_acc)
                            
                if samds_set and drr_samds_set and samds_set != drr_samds_set:
                    msg = f"{self.description} (DBLINK {', '.join(sorted(samds_set))}, DRRs reference {', '.join(sorted(drr_samds_set))})"
                    results.append(self.feature_result(record, feature, msg, level="warning", qualifier="biosample"))
        return results
        

class ANN0800(BaseRule):
    rule_id = "ANN0800"
    alternate_id = "CMC0050"
    target = "ST_COMMENT"
    description = "Invalid Assembly Method version format."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        for feat in self.get_features(record, "ST_COMMENT"):
            q_name = "Assembly Method"
            if q_name in feat.qualifiers:
                for i, val in enumerate(feat.qualifiers[q_name]):
                    val_str = str(val).strip()
                    
                    parts = [p.strip() for p in val_str.split(";") if p.strip()]
                    is_valid = True
                    
                    # 各ツールごとにフォーマットをチェック
                    for part in parts:
                        if not _VALID_METHOD_PATTERN.match(part):
                            is_valid = False
                            break
                    
                    # 1つでも不正なフォーマットがあれば警告を出す（Autofixはここで行わない）
                    if not is_valid:
                        msg = f"Invalid Assembly Method version format. (Found: '{val_str}')"
                        res = self.feature_result(record, feat, msg, level="warning", qualifier=q_name)
                        results.append(res)
                        
        return results
        
        
class ANN0810(BaseRule):
    rule_id = "ANN0810"
    target = "ST_COMMENT"
    description = "Invalid Genome Coverage/Coverage format."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        for feat in self.get_features(record, "ST_COMMENT"):
            for q_name in ["Genome Coverage", "Coverage"]:
                if q_name in feat.qualifiers:
                    for i, val in enumerate(feat.qualifiers[q_name]):
                        val_str = str(val)
                        
                        if re.fullmatch(r'^\d+(\.\d+)?$', val_str):
                            fixed_val = f"{val_str}x"
                            
                            msg = f"Invalid {q_name} format."
                            res = self.feature_result(record, feat, msg, level="warning", qualifier=q_name)
                            
                            res["autofix"] = True
                            res["old_value"] = val_str
                            res["new_value"] = fixed_val
                            results.append(res)
        return results
        
    
class ANN0820(BaseRule):
    rule_id = "ANN0820"
    alternate_id = None
    target = "ST_COMMENT"
    description = "Assembly Name required for eukaryotes."
    requires_rdb = True
    is_file_level = True
    # エントリ側の organism と、ファイル内のどこか（エントリ側でもよい）の ST_COMMENT を見るので、COMMON だけでは判定できない
    requires_entries = True

    def validate_file(self, records, context, ann_path=None, seq_path=None):
        results = []

        if not context.is_wgs:
            return results

        # 真核生物の名前を取得しつつ、真核生物が存在するか判定
        eukaryote_org_name = ""
        for record in records.values():
            for feature in self.get_features(record, "source"):
                for org in feature.qualifiers.get("organism", []):
                    org_clean = org.strip()
                    # db_taxonomy で判定済みの tax_group を使用
                    if context.tax_data.get(org_clean, {}).get("tax_group") == "eukaryote":
                        eukaryote_org_name = org_clean
                        break
                if eukaryote_org_name: break
            if eukaryote_org_name: break

        # 真核生物でなければ即終了
        if not eukaryote_org_name:
            return results

        # ST_COMMENT に Assembly Name が存在するかチェック
        if not self.has_qualifier_anywhere(records, "ST_COMMENT", "Assembly Name"):
            msg = f"{self.description} (Organism: '{eukaryote_org_name}')"
            results.append(self.format_result(
                entry_id="ALL",
                message=msg,
                level="warning",
                feature_type="ST_COMMENT"
            ))

        return results


class ANN0830(BaseRule):
    rule_id = "ANN0830"
    non_ignorable_ids = frozenset({"ANN0830", "ANN0870", "ANN0880"})  # 表の Internal ignore: false（公開を止める error）
    alternate_id = "JP0154, JP0156, JP0157, JP0158, JP0159, JP0161"
    target = "ST_COMMENT"
    description = "Invalid ST_COMMENT qualifier value."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        
        for feature in self.get_features(record, "ST_COMMENT"):
            qual_keys = list(feature.qualifiers.keys())
            
            if qual_keys and qual_keys[0] != "tagset_id":
                msg = "The tagset_id must be the first qualifier in ST_COMMENT."
                res = self.feature_result(record, feature, msg, level="error", qualifier=qual_keys[0], rule="ANN0870")
                results.append(res)

            for q_name, q_values in feature.qualifiers.items():
                
                if len(q_values) > 1:
                    if q_name == "tagset_id":
                        msg = "Duplicate tagset_id value."
                        res = self.feature_result(record, feature, msg, level="error", qualifier=q_name, rule="ANN0880")
                        results.append(res)
                    else:
                        msg = "Duplicate ST_COMMENT qualifier."
                        res = self.feature_result(record, feature, msg, level="error", qualifier=q_name, rule="ANN0900")
                        results.append(res)
                
                if len(q_name) > 64:
                    msg = "Qualifier name length exceeds 64 characters."
                    results.append(self.feature_result(record, feature, msg, level="error", qualifier=q_name))
                    
                for val in q_values:
                    val_str = str(val)
                    
                    if not val_str:
                        msg = "Missing value for ST_COMMENT qualifier."
                        res = self.feature_result(record, feature, msg, level="error", qualifier=q_name, rule="ANN0860")
                        results.append(res)
                        continue  
                    
                    max_len = 64 if q_name == "tagset_id" else 255
                    if len(val_str) > max_len:
                        msg = f"{self.description} (Length exceeds {max_len} characters)"
                        results.append(self.feature_result(record, feature, msg, level="error", qualifier=q_name))
                        
                    for forbidden in ["@@", "&&", "::"]:
                        if forbidden in val_str:
                            msg = f"{self.description} (Contains prohibited string '{forbidden}')"
                            results.append(self.feature_result(record, feature, msg, level="error", qualifier=q_name))
                            break

        return results


def _st_comment_blocks(ann_lines):
    """.ann の行から ST_COMMENT の feature を取り出す。

    戻り値: [(entry, feature_line, tagset_id, [(line_no, 項目名, 値, 継続行か), ...]), ...]
    行番号は 1 始まりで、autofix の書き出し（writer）と同じ数え方。tagset_id の行は items に入れない。
    継続行 = entry・feature・location の列が空で、項目名と値だけの行（並べ替えてよい行）。
    """
    blocks = []
    entry = ""
    cur = None
    for line_no, line in enumerate(ann_lines or [], 1):
        text = line.rstrip("\r\n")
        if not text.strip():
            continue
        cols = text.split("\t")
        if cols[0].strip():
            entry = cols[0].strip()
        feat = cols[1].strip() if len(cols) > 1 else ""
        if feat:
            cur = None
            if feat == "ST_COMMENT":
                cur = [entry, line_no, "", []]
                blocks.append(cur)
        if cur is None or len(cols) < 4:
            continue
        name = cols[3].strip()
        value = cols[4].strip() if len(cols) > 4 else ""
        if name == "tagset_id" and not cur[2]:
            cur[2] = value
            continue
        is_cont = not any(c.strip() for c in cols[:3]) and len(cols) in (4, 5)
        cur[3].append((line_no, name, value, is_cont))
    return [tuple(b) for b in blocks]


class ANN0875(BaseRule):
    """ST_COMMENT の項目が決まった順序で並んでいるか（issue #25、2026-12-25）。

    順序は definitions.json の tagset_id の item_order（tagset_id ごと）。決まった項目どうしの
    相対順だけを見る（無い項目は飛ばす、Diploid などそれ以外の項目は順序を問わない）。
    GenBank 側の validator が順序を検査するので error。autofix で決まった項目の行だけを並べ替える
    （tagset_id の行は動かさない）。行を入れ替えるので、.ann の行を直接読む file 単位のルールにしてある。
    """
    rule_id = "ANN0875"
    alternate_id = None
    target = "ST_COMMENT"
    description = "ST_COMMENT items are not in the required order."
    requires_rdb = False
    is_file_level = True

    def validate_file(self, records, context, ann_lines=None):
        results = []
        tagset_def = (context.ddbj_dict.get("qualifiers", {}) or {}).get("tagset_id", {}) or {}
        orders = tagset_def.get("item_order", {}) or {}
        rule_def = tagset_def.get("item_order_rule", {}) or {}
        level = rule_def.get("level", "error").lower()
        base_msg = rule_def.get("message", self.description)

        for entry, feat_line, tagset, items in _st_comment_blocks(ann_lines):
            order = orders.get(tagset)
            if not order:
                continue
            known = [it for it in items if it[1] in order]
            names = [it[1] for it in known]
            pos = [order.index(n) for n in names]
            if pos == sorted(pos):
                continue
            expected = sorted(known, key=lambda it: order.index(it[1]))
            old_s = " > ".join(names)
            new_s = " > ".join(it[1] for it in expected)
            msg = (f"{base_msg} Expected order: {' > '.join(order)}. "
                   f"(tagset_id: '{tagset}', Found: '{old_s}')")
            res = self.format_result(entry_id=entry, message=msg, level=level,
                                     feature_type="ST_COMMENT", qualifier="tagset_id",
                                     line_number=feat_line)
            # 同じ項目が 2 つある（ANN0900 / ANN3191）、または項目が継続行でない場合は並べ替えない
            if len(set(names)) == len(names) and all(it[3] for it in known):
                slots = [it[0] for it in known]          # 並べ替える行の位置（元の順）
                srcs = [it[0] for it in expected]        # その位置に書く元の行
                res["autofix"] = True
                res["fix_target"] = "ST_COMMENT order"
                res["old_value"] = old_s
                res["new_value"] = new_s
                res["updates"] = [{
                    "action": "reorder_lines", "entry": entry, "feature_type": "ST_COMMENT",
                    "feature_line": feat_line,
                    # [書く位置の行番号, 元の行番号]。JSONL を通るので dict でなく list にする
                    "line_map": [[t, s] for t, s in zip(slots, srcs) if t != s],
                }]
            results.append(res)
        return results


class ANN0877(BaseRule):
    """Sequencing Technology の区切りはセミコロン + 空白（issue #25、2026-12-25）。

    カンマ区切り（`Illumina NovaSeq, Oxford Nanopore PromethION`）を warning にし、`; ` に autofix する。
    機種名そのものにカンマが入ることはまず無い。
    """
    rule_id = "ANN0877"
    alternate_id = None
    target = "ST_COMMENT"
    description = "Multiple Sequencing Technology values should be separated by '; ' (semicolon and space), not by commas."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        for feat in self.get_features(record, "ST_COMMENT"):
            for val in feat.qualifiers.get("Sequencing Technology", []):
                val_str = str(val)
                if "," not in val_str:
                    continue
                parts = [p.strip() for p in re.split(r"[,;]", val_str) if p.strip()]
                fixed = "; ".join(parts)
                res = self.feature_result(record, feat, f"{self.description} (Found: '{val_str}')",
                                          level="warning", qualifier="Sequencing Technology")
                if fixed and fixed != val_str:
                    res["autofix"] = True
                    res["old_value"] = val_str
                    res["new_value"] = fixed
                results.append(res)
        return results


class ANN0878(BaseRule):
    """Finishing Goal / Current Finishing Status は今は記載しない（issue #25、2026-12-25）。

    DDBJ の手引きで記載しないことになっている。既存エントリ（TSM）には有るので warning（ignore 可）。
    """
    rule_id = "ANN0878"
    alternate_id = None
    target = "ST_COMMENT"
    description = "'Finishing Goal' and 'Current Finishing Status' are no longer used in ST_COMMENT. Remove them."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        for feat in self.get_features(record, "ST_COMMENT"):
            for q in ("Finishing Goal", "Current Finishing Status"):
                for val in feat.qualifiers.get(q, []):
                    results.append(self.feature_result(
                        record, feat, f"{self.description} (Found: '{q}: {val}')",
                        level="warning", qualifier=q))
        return results


class ANN0940(BaseRule):
    rule_id = "ANN0940"
    internal_ignore = False  # 表の Internal ignore: false（公開を止める error）
    alternate_id = "JP1029, ANN4029"
    target = "REFERENCE"
    description = 'The REFERENCE status "Published Only in Database" is not allowed for TPA.'
    requires_rdb = False
    is_file_level = True

    def validate_file(self, records, context, ann_path=None, seq_path=None):
        results = []
        if not context.is_tpa:
            return results

        for record in records.values():
            for feature in self.get_features(record, "REFERENCE"):
                if "status" in feature.qualifiers:
                    for status in feature.qualifiers["status"]:
                        if status == "Published Only in Database":
                            results.append(self.feature_result(record, feature, self.description, level="error", qualifier="status"))

        return results

def _common_source_has_organism(ann_lines):
    """ann 行の COMMON に source feature があり、その中に organism があれば True。"""
    entry = feature = None
    for line in ann_lines or ():
        cols = line.split("\t")
        if len(cols) < 3:
            continue
        if cols[0].strip():
            entry, feature = cols[0].strip(), None
        if cols[1].strip():
            feature = cols[1].strip()
        if entry != "COMMON":
            if entry is not None:
                return False
            continue
        if feature == "source" and len(cols) >= 4 and cols[3].strip() == "organism":
            return True
    return False


class ANN1010(BaseRule):
    rule_id = "ANN1010"
    internal_ignore = False  # 表の Internal ignore: false（公開を止める error）
    alternate_id = "BLP0009"
    target = "source"
    description = "Missing organism."
    requires_rdb = False
    is_file_level = True
    # ファイル内のどこか（エントリ側でもよい）にあるかを見るので、COMMON だけでは判定できない
    requires_entries = True

    def validate_file(self, records, context, ann_lines=None):
        if not self.has_qualifier_anywhere(records, "source", "organism"):
            # --scope source は FASTA を読まないので、COMMON テンプレートの source（1..E）を展開する先の
            # エントリが無い（パーサーはテンプレートを COMMON から外して各エントリへ複製する）。
            # COMMON の source に organism があれば、通常実行と同じく「ある」とみなす
            if getattr(context, "source_only", False) and _common_source_has_organism(ann_lines):
                return []
            return [self.format_result(entry_id="ALL", message=self.description, level="error")]
        return []

class ANN1020(BaseRule):
    rule_id = "ANN1020"
    alternate_id = "CMC0100"
    target = "source"
    description = "The organism name is not found in the Taxonomy database."
    requires_rdb = True
    is_file_level = True

    def validate_file(self, records, context):
        results = []
        for record, feature, org_clean in self.iter_unique_qualifier_values(records, "source", "organism", strip=True):
            t_data = context.tax_data.get(org_clean, {"status": "not_found"})
            if t_data["status"] != "not_found":
                continue
            # taxonomy の取得自体に失敗した場合は「Taxonomy に無い」と言い切らない（2026-09-26）。
            # -n（NCBI API モード）で API が一時的に落ちていると、実在する organism まで
            # 「見つからない」と報告してしまうため、検査できなかったことを伝える文言に変える。
            if t_data.get("lookup_failed"):
                msg = (f"Taxonomy lookup failed, so the organism name could not be checked. "
                       f"('{org_clean}')")
            else:
                msg = f"{self.description} ('{org_clean}')"
            results.append(self.feature_result(record, feature, msg, level="warning", qualifier="organism"))
        return results

class ANN1040(BaseRule):
    rule_id = "ANN1040"
    alternate_id = None
    target = "source"
    description = "Invalid taxonomic rank: The organism name must be at the species or infraspecific level."
    requires_rdb = True
    is_file_level = True

    def validate_file(self, records, context, ann_path=None, seq_path=None):
        results = []
        for record, feature, org_clean in self.iter_unique_qualifier_values(records, "source", "organism", strip=True):
            t_data = context.tax_data.get(org_clean, {})

            if tax_rank_invalid(t_data):
                msg = f"{self.description} (Found: '{org_clean}', Rank: '{t_data.get('rank', 'unknown')}')"
                results.append(self.feature_result(record, feature, msg, level="error", qualifier="organism"))
        return results
        
class ANN1050(BaseRule):
    rule_id = "ANN1050"
    alternate_id = "ANN0323"
    target = "CDS"
    description = "The transl_table qualifier value (genetic code) mismatches with the Taxonomy database."
    requires_rdb = True

    def validate(self, record, context):
        results = []
        table_id = get_expected_transl_table(record, context.tax_data)

        warned_skip = False
        org_name = ""
        organelle = ""

        if table_id == 0:
            # 期待値は main source（/focus・/transgenic → 全長 → 最初）から決まる
            main_src, _how = get_main_source(record)
            if main_src is not None:
                org_name = main_src.qualifiers.get("organism", [""])[0]
                organelle = main_src.qualifiers.get("organelle", [""])[0]

        for feature in self.get_features(record, "CDS"):
            if table_id == 0:
                if not warned_skip:
                    if organelle:
                        msg = f"transl_table code was not found for the organism '{org_name}' and organelle '{organelle}' combination. Validations and autofix using transl_table were skipped."
                    else:
                        msg = f"transl_table code was not found for the organism '{org_name}'. Validations and autofix using transl_table were skipped."
                    
                    results.append(self.feature_result(record, feature, msg, level="warning", qualifier="transl_table"))
                    warned_skip = True
                continue 

            if "transl_table" in feature.qualifiers:
                try:
                    ann_table = int(feature.qualifiers["transl_table"][0])
                except ValueError:
                    continue
                
                if ann_table != table_id:
                    msg = f"{self.description} (Found: {ann_table}, Expected: {table_id})"
                    results.append(self.feature_result(record, feature, msg, level="error", qualifier="transl_table"))
        return results

class ANN1060(BaseRule):
    rule_id = "ANN1060"
    alternate_id = "JK"
    target = "metagenome_source"
    description = 'The metagenome_source qualifier value must be a valid scientific name ending with "metagenome" in the Taxonomy database.'
    requires_rdb = True
    is_file_level = False

    def validate(self, record, context):
        results = []
        for feature in self.get_features(record, "source"):
            if "metagenome_source" in feature.qualifiers:
                for val in feature.qualifiers["metagenome_source"]:
                    val_clean = val.strip()
                    t_data = context.tax_data.get(val_clean, {})
                    
                    is_scientific_name = t_data.get("status") == "valid" or (t_data.get("status") == "fixable" and t_data.get("type") == "case correction")
                    is_metagenome = t_data.get("scientific_name", "").lower().endswith("metagenome")
                    
                    if not (is_scientific_name and is_metagenome):
                        msg = f"{self.description} (Found: '{val_clean}')"
                        results.append(self.feature_result(record, feature, msg, level="error", qualifier="metagenome_source"))
        return results


class ANN1150(BaseRule):
    rule_id = "ANN1150"
    target = "source"
    description = "The 'host/lab_host' qualifier value is not a scientific name in the NCBI Taxonomy database."
    requires_rdb = True
    is_file_level = False

    def validate(self, record, context):
        results = []
        for feature in self.get_features(record, "source"):
            for qual in ("host", "lab_host"):
                for val in feature.qualifiers.get(qual, []):
                    val_clean = str(val).strip()
                    # 空・missing 系は対象外
                    if not val_clean or val_clean.lower().startswith("missing"):
                        continue
                    t_data = context.tax_data.get(val_clean, {})
                    # scientific name とみなす: status=valid、または case correction のみで直る fixable
                    is_scientific_name = (
                        t_data.get("status") == "valid"
                        or (t_data.get("status") == "fixable" and t_data.get("type") == "case correction")
                    )
                    if not is_scientific_name:
                        msg = f"The '{qual}' qualifier value is not a scientific name in the NCBI Taxonomy database. (Found: '{val_clean}')"
                        results.append(self.feature_result(record, feature, msg, level="warning", qualifier=qual))
        return results


class ANN1070(BaseRule):
    rule_id = "ANN1070"
    target = "organism"
    description = "This organism is Cyanobacteria (Cyanobacteriota phylum). The strain must be included in the organism name."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []

        # Taxonomy(lineage)が必要なルール。DB も NCBI API も使えない Local モードではスキップする
        if context.skip_db and context.skip_ncbi:
            return results

        for feature in self.get_features(record, "source"):
            for org in feature.qualifiers.get("organism", []):
                org_clean = org.strip()
                lineage = context.tax_data.get(org_clean, {}).get("lineage", "")
                if not lineage:
                    continue

                # lineage を ';' で分割し、各階層名を完全一致で判定する。
                # 単なる部分一致だと上位の "Cyanobacteriota/Melainabacteria group" まで
                # 拾ってしまい系統が広すぎる誤判定になるため、階層名そのものが
                # "Cyanobacteriota" と一致するときだけシアノバクテリアと判定する。
                # strain が生物名に含まれるかの判定は困難なため、シアノバクテリアであれば
                # 一律でこの INFO メッセージを表示する。
                taxa = [t.strip().rstrip('.') for t in lineage.split(';')]
                if "Cyanobacteriota" in taxa:
                    msg = f"{self.description} (organism: '{org_clean}')"
                    results.append(self.feature_result(record, feature, msg, level="info", qualifier="organism"))
                    break

        return results


class ANN1100(BaseRule):
    rule_id = "ANN1100"
    alternate_id = "JK"
    target = "strain"
    description = "The strain qualifier is not permitted for environmental samples. Use isolate instead."
    requires_rdb = True
    is_file_level = False

    def validate(self, record, context):
        results = []
        
        # ファイルレベルでの ENV 指定を確認
        is_global_env = "ENV" in context.active_datatypes or "ENV" in context.active_divisions

        for feature in self.get_features(record, "source"):
            if "strain" in feature.qualifiers:
                organisms = feature.qualifiers.get("organism", [])
                
                for org in organisms:
                    org_clean = org.strip()
                    t_data = context.tax_data.get(org_clean, {})
                    
                    # DATATYPE/DIVISION または tax_group のいずれかで environmental と判定
                    is_env = is_global_env or t_data.get("tax_group") == "environmental"
                    
                    if is_env:
                        for strain_val in feature.qualifiers["strain"]:
                            msg = f"{self.description} (Organism: '{org_clean}', Strain: '{strain_val}')"
                            results.append(self.feature_result(record, feature, msg, level="error", qualifier="strain"))
                        # エラーを出したらこのfeatureの判定は終了してOK
                        break
                        
        return results
        
                        
class ANN1110(BaseRule):
    # **deprecated**（2026-12-17。validator に登録しない）。クラスは rule 表・参照のために残す。
    deprecated = True
    rule_id = "ANN1110"
    alternate_id = "JK"
    target = "strain, isolate"
    # strain / isolate の値が機関コードに一致し、かつ由来 voucher（culture_collection /
    # specimen_voucher）が未記載のとき、voucher 追加を提案（warning）。
    # コード種別（culture/specimen）は coll_dump の情報が不正確なため使わず、
    # 提案は常に culture_collection / specimen_voucher の両方を併記する（キャッチオール）。
    description = ("The strain or isolate matches an institution code. Please add a "
                   "culture_collection/specimen_voucher if the sample was obtained from the "
                   "culture collection/specimen voucher.")
    requires_rdb = False
    is_file_level = True

    def validate_file(self, records, context):
        results = []
        if not context.institution_codes:
            return results

        # 機関コードを小文字でセット化
        inst_codes_lower = {str(code).lower() for code in context.institution_codes}

        def _matches(feature, q_name):
            # 値の先頭アルファベット部分（NBRC100 -> nbrc, JCM 1234 -> jcm）が機関コードに一致するか
            for val in feature.qualifiers.get(q_name, []):
                val_str = str(val).strip()
                if not val_str:
                    continue
                m = re.match(r'^([a-zA-Z]+)', val_str)
                if m and m.group(1).lower() in inst_codes_lower:
                    return True
            return False

        for entry_id, record in records.items():
            for feature in self.get_features(record):
                # 既に voucher（culture_collection / specimen_voucher）があれば由来記録済み → skip
                if "culture_collection" in feature.qualifiers or "specimen_voucher" in feature.qualifiers:
                    continue

                strain_hit = _matches(feature, "strain")
                isolate_hit = _matches(feature, "isolate")

                # マッチした qualifier をメッセージ先頭に反映（strain / isolate / strain and isolate）
                if strain_hit and isolate_hit:
                    matched, verb, q = "strain and isolate", "match", "strain, isolate"
                elif strain_hit:
                    matched, verb, q = "strain", "matches", "strain"
                elif isolate_hit:
                    matched, verb, q = "isolate", "matches", "isolate"
                else:
                    continue

                msg = (f"The {matched} {verb} an institution code. Please add a "
                       f"culture_collection/specimen_voucher if the sample was obtained from the "
                       f"culture collection/specimen voucher.")
                results.append(self.feature_result(record, feature, msg, level="warning",
                               qualifier=q, entry=getattr(feature, 'original_entry_id', entry_id)))

        return results
        

class ANN1140(BaseRule):
    rule_id = "ANN1140"
    alternate_id = "V200"
    target = "source"
    description = "Source qualifiers (organism, strain, isolation_source, etc.) must be identical across all WGS entries."
    requires_rdb = False
    is_file_level = True

    def validate_file(self, records, context):
        results = []
        if not context.is_wgs:
            return results

        source_def = context.ddbj_dict.get("features", {}).get("source", {})
        target_qualifiers = set(source_def.get("sample_qualifiers", []))

        if not target_qualifiers:
            return results

        source_signatures = {}
        first_mismatch_feature = None

        for entry_id, record in records.items():
            if entry_id == "COMMON":
                continue
            
            for feature in self.get_features(record, "source"):
                extracted_qs = {}
                for q_key, q_vals in feature.qualifiers.items():
                    if q_key in target_qualifiers:
                        extracted_qs[q_key] = tuple(sorted([str(v).strip() for v in q_vals]))
                
                signature = tuple(sorted(extracted_qs.items()))
                
                if signature not in source_signatures:
                    source_signatures[signature] = []
                    if len(source_signatures) == 2:
                        first_mismatch_feature = feature
                        
                source_signatures[signature].append(entry_id)

        if len(source_signatures) > 1:
            sig_dicts = [dict(sig) for sig in source_signatures.keys()]
            differing_quals = []
            
            for q_key in target_qualifiers:
                vals = set(sig_dict.get(q_key, ()) for sig_dict in sig_dicts)
                if len(vals) > 1:
                    differing_quals.append(q_key)
            
            diff_str = ", ".join(sorted(differing_quals))
            msg = f"{self.description} (Found {len(source_signatures)} different qualifier sets. Differing qualifiers: {diff_str})"
            
            results.append(self.format_result(
                entry_id="ALL", message=msg, level="warning",
                feature_type="source", qualifier="ALL",
                line_number=getattr(first_mismatch_feature, 'line_number', None) if first_mismatch_feature else None,
                location=getattr(first_mismatch_feature, 'original_location', "") if first_mismatch_feature else ""
            ))

        return results


@functools.lru_cache(maxsize=65536)
def _parse_date_cached(clean_part, today):
    """ANN1240 用。dateutil で日付を解釈し、解釈できなければ None を返す。

    数十万エントリの登録では同じ collection_date が繰り返し現れ、dateutil の解釈が
    1 件ずつ走って遅かったので、同じ値は結果を使い回す（2026-10-31）。
    dateutil は欠けた月・日を当日で補うので、当日（today）もキーに含める。
    """
    try:
        return parser.parse(clean_part)
    except Exception as e:
        logger.debug(f"Failed to check future collection_date: {e}", exc_info=True)
        return None


class ANN1240(BaseRule):
    rule_id = "ANN1240"
    alternate_id = "BS_R0040"
    target = "collection_date"
    description = "Future collection date is not allowed."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        # 投稿日付は JST。コンテナが UTC だと JST 00:00〜09:00 の間だけ当日が未来日になる
        today = jst_today()

        # collection_date は source 以外にも付く可能性があるため、全走査(get_features)
        for feature in self.get_features(record):
            if "collection_date" in feature.qualifiers:
                for val in feature.qualifiers["collection_date"]:
                    val_str = str(val)
                    
                    if not val_str or val_str.startswith("missing:") or "/" in val_str:
                        continue
                        
                    try:
                        clean_part = re.sub(r'[\s.,]+', '-', val_str)
                        dt = _parse_date_cached(clean_part, today)
                        if dt is None:
                            continue
                        
                        has_time = 'T' in val_str.upper() or ':' in val_str
                        has_month_word = bool(re.search(r'[A-Za-z]{3,}', val_str))
                        digits = re.findall(r'\d+', val_str)
                        
                        comp_count = len(digits) + (1 if has_month_word else 0)
                        if has_time:
                            comp_count = 3 

                        is_future = False
                        
                        if comp_count == 1:
                            if dt.year > today.year:
                                is_future = True
                                
                        elif comp_count == 2:
                            if (dt.year, dt.month) > (today.year, today.month):
                                is_future = True
                                
                        elif comp_count >= 3:
                            if (dt.year, dt.month, dt.day) > (today.year, today.month, today.day):
                                is_future = True

                        if is_future:
                            msg = f"{self.description} (Found: '{val_str}')"
                            results.append(self.feature_result(record, feature, msg, level="error", qualifier="collection_date"))

                    except Exception as e:
                        logger.debug(f"Failed to check future collection_date: {e}", exc_info=True)
                        
        return results


class ANN1250(BaseRule):
    rule_id = "ANN1250"
    alternate_id = "BS_R0008"
    target = "geo_loc_name"
    description = "Invalid country. Not in the country list."
    requires_rdb = False
    is_file_level = False

    def _country_tables(self, cv_terms):
        """(missing_reporting_terms, 有効な国名, 小文字 → 正しい国名)。エントリごとに作り直さないよう cv_terms ごとに 1 つ持つ。"""
        if getattr(self, "_tables_of", None) is not cv_terms:
            # missing_reporting_terms は厳密一致
            missing_reporting_terms = set(cv_terms.get("missing_reporting_terms", []))

            # 妥当性判定は countries + historical_countries の和集合に対して行う
            # （historical 国名も有効な国名として扱う）。
            exact_countries = cv_terms.get("countries", [])
            historical_countries = cv_terms.get("historical_countries", [])
            valid_set = set(exact_countries) | set(historical_countries)
            # case 補正の autofix は countries / historical_countries の両方を ANN1250 でまとめて担当する。
            # （historical 国名の case 補正もここで autofix する。ANN3260 は warning のみで autofix しない。）
            countries_lower_map = {c.lower(): c for c in exact_countries}
            # 通常国名と重複する場合は通常国名を優先するため setdefault で追加する。
            for c in historical_countries:
                countries_lower_map.setdefault(c.lower(), c)

            self._tables = (missing_reporting_terms, valid_set, countries_lower_map)
            self._tables_of = cv_terms
        return self._tables

    def validate(self, record, context):
        results = []
        missing_reporting_terms, valid_set, countries_lower_map = self._country_tables(context.cv_terms)

        for feature in self.get_features(record):
            if "geo_loc_name" in feature.qualifiers:
                for val in feature.qualifiers["geo_loc_name"]:
                    val_str = str(val)
                    if not val_str:
                        continue
                        
                    # missing_reporting_terms との照合
                    if val_str in missing_reporting_terms:
                        continue

                    # 国名部分の抽出（コロン以降も保持するために2分割）
                    parts = val_str.split(":", 1)
                    country_part = parts[0].strip()

                    # 1. まず完全一致（Case-sensitive）をチェック。countries/historical のいずれかに
                    #    一致すれば有効な国名なので何もしない。
                    if country_part in valid_set:
                        # Japan に限り、':' の右の最初の地名（',' か行末まで）が国名と完全一致
                        # （case-sensitive）なら warning（例: 'Japan:Indonesia'）。
                        # 他国は Jordan や USA のように国名と同じ地名が多いので対象にしない。
                        # case-sensitive にするのは宇佐（Usa）や東郷（Togo）などを拾わないため。
                        if country_part == "Japan" and len(parts) > 1:
                            place = parts[1].split(",", 1)[0].strip()
                            if place in valid_set:
                                msg = f"The location name after 'Japan' includes a country name. (Found: '{val_str}')"
                                results.append(self.feature_result(record, feature, msg, level="warning", qualifier="geo_loc_name"))
                        continue

                    # 2. 完全一致しなかった場合、Case-insensitiveで照合する
                    #    （countries / historical_countries のいずれでも case 補正の autofix を行う）
                    country_lower = country_part.lower()
                    if country_lower in countries_lower_map:
                        # 国名の大文字小文字の間違い（Autofix対象）
                        correct_country = countries_lower_map[country_lower]
                        msg = f"{self.description} (Found: '{country_part}', Expected: '{correct_country}')"
                        res = self.feature_result(record, feature, msg, level="error", qualifier="geo_loc_name")

                        # Autofix: 正しい国名に、もしコロン以降があればそれも結合して新しい値を生成
                        if len(parts) > 1:
                            new_val = f"{correct_country}:{parts[1]}"
                        else:
                            new_val = correct_country

                        res["autofix"] = True
                        res["fix_target"] = "qualifier"
                        res["old_value"] = val_str
                        res["new_value"] = new_val
                        results.append(res)

                    # 3. 全くマッチしない不正な国名の場合
                    else:
                        msg = f"{self.description} (Found: '{country_part}')"
                        results.append(self.feature_result(record, feature, msg, level="error", qualifier="geo_loc_name"))

        return results
                
        
class ANN1275(BaseRule):
    rule_id = "ANN1275"
    alternate_id = "BS_R0041"
    target = "source"
    description = "Values provided for 'lat_lon' and 'geo_loc_name' contradict each other."
    requires_rdb = False
    is_file_level = False

    def __init__(self):
        # lat_lon↔country（国名部）の判定は common.geo.GeoChecker に集約（biosample R0041 と共通ロジック）。
        # geopandas/shapely・geo parquet の遅延ロードやバッファ判定・距離計算は GeoChecker が担う。
        self._geo = GeoChecker()

    def validate(self, record, context):
        results = []
        if record.id == "COMMON":
            return results
        # source feature の (lat_lon, geo_loc_name) ペアごとに GeoChecker で矛盾判定
        for feat in self.get_features(record, "source"):
            lat_lon_list = feat.qualifiers.get("lat_lon", [])
            geo_loc_list = feat.qualifiers.get("geo_loc_name", [])
            if not (lat_lon_list and geo_loc_list):
                continue
            for lat_lon_str, geo_loc_str in zip(lat_lon_list, geo_loc_list):
                country_name = geo_loc_str.split(":")[0].strip()
                verdict = self._geo.check(lat_lon_str, country_name)
                if verdict is None:
                    continue  # geo 未導入 / lat_lon 形式不正 / 未知の国名 → スキップ
                self._report_result(record, feat, lat_lon_str, country_name,
                                    verdict["is_valid"], verdict["hit_names"], verdict["dist_km"], results)
        return results

    def _report_result(self, record, feat, lat_lon_str, country_name, is_valid, hit_names, dist_km, results):
        if not is_valid:
            unique_hits = sorted(list(set(hit_names)))
            actual_loc = ", ".join(unique_hits) if unique_hits else "Ocean/Unmapped area"
            msg = f"Values provided for 'lat_lon' ({lat_lon_str}) and 'geo_loc_name' ({country_name}) contradict each other. Coordinates point to: {actual_loc}"
            results.append(self.feature_result(record, feat, msg, level="warning"))
            
        elif dist_km >= 1.0:
            msg = f"Coordinates ({lat_lon_str}) match '{country_name}' and located approximately {dist_km} km away from the nearest coastline."            
            results.append(self.feature_result(record, feat, msg, level="info"))

            
class ANN1280(BaseRule):
    rule_id = "ANN1280"
    alternate_id = "BS_R0059"
    target = "sex"
    description = "Sex qualifier is not valid for prokaryotes."
    requires_rdb = True
    is_file_level = False

    def validate(self, record, context):
        results = []
        for feature in self.get_features(record, "source"):
            if "sex" in feature.qualifiers:
                organisms = feature.qualifiers.get("organism", [])
                
                for org in organisms:
                    org_clean = org.strip()
                    t_data = context.tax_data.get(org_clean, {})
                    
                    # db_taxonomy で判定済みの tax_group を使用
                    if t_data.get("tax_group") == "prokaryote":
                        for sex_val in feature.qualifiers["sex"]:
                            msg = f"{self.description} (Organism: '{org_clean}', Sex: '{sex_val}')"
                            results.append(self.feature_result(record, feature, msg, level="warning", qualifier="sex"))
                        break
                        
        return results        

        
class ANN1290(BaseRule):
    rule_id = "ANN1290"
    alternate_id = "BS_R0107"
    target = "culture_collection"
    description = "Invalid institution code. Not in the institution code list."
    requires_rdb = False

    def validate(self, record, context):
        results = []
        
        # 小文字をキーとした正規コードのマッピングを作成
        if isinstance(context.institution_codes, dict):
            exact_map = context.institution_codes
        else:
            exact_map = {code.lower(): code for code in context.institution_codes}

        for feature in self.get_features(record):
            if "culture_collection" in feature.qualifiers:
                for val in feature.qualifiers["culture_collection"]:
                    inst_code = val.split(':')[0].strip()
                    inst_code_lower = inst_code.lower()
                    
                    if inst_code_lower not in exact_map:
                        # 完全にリストに存在しない場合は ERROR
                        msg = f"{self.description} ('{inst_code}' in '{val}')"
                        results.append(self.feature_result(record, feature, msg, level="error", qualifier="culture_collection"))
                        
                    elif inst_code != exact_map[inst_code_lower]:
                        # 大文字小文字の不一致がある場合は WARNING (Autofix対象)
                        expected_code = exact_map[inst_code_lower]
                        msg = f"Institution code case mismatch. Expected '{expected_code}' ('{inst_code}' in '{val}')"
                        results.append(self.feature_result(record, feature, msg, level="warning", qualifier="culture_collection"))
                        
        return results


class ANN1320(BaseRule):
    rule_id = "ANN1320"
    alternate_id = "BS_R0115"
    target = "specimen_voucher"
    description = "Specimen voucher cannot be used for prokaryotes and environmental sequences."
    requires_rdb = True
    is_file_level = False

    def validate(self, record, context):
        results = []
        
        # ファイルレベルでの ENV 指定を確認
        is_global_env = "ENV" in context.active_datatypes or "ENV" in context.active_divisions

        for feature in self.get_features(record, "source"):
            if "specimen_voucher" in feature.qualifiers:
                organisms = feature.qualifiers.get("organism", [])
                
                for org in organisms:
                    org_clean = org.strip()
                    t_data = context.tax_data.get(org_clean, {})
                    tax_group = t_data.get("tax_group")
                    
                    is_env = is_global_env or tax_group == "environmental"
                    is_prokaryote = tax_group == "prokaryote"
                    
                    if is_prokaryote or is_env:
                        for val in feature.qualifiers["specimen_voucher"]:
                            msg = f"{self.description} (Organism: '{org_clean}', Specimen voucher: '{val}')"
                            results.append(self.feature_result(record, feature, msg, level="error", qualifier="specimen_voucher"))
                        break
                        
        return results
        
                
class ANN1330(BaseRule):
    rule_id = "ANN1330"
    alternate_id = "BS_R0116"
    target = "specimen_voucher"
    description = "Invalid specimen_voucher format."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        for feature in self.get_features(record):
            if "specimen_voucher" in feature.qualifiers:
                for val in feature.qualifiers["specimen_voucher"]:
                    val_str = str(val)
                    if not val_str:
                        continue
                        
                    parts = val_str.split(":")
                    is_invalid = False
                    
                    if parts[0].strip() == "personal":
                        if len(parts) != 3 or not parts[1].strip() or not parts[2].strip():
                            is_invalid = True
                    else:
                        if len(parts) > 3:
                            is_invalid = True
                            
                    if is_invalid:
                        msg = f"{self.description} (Found: '{val_str}')"
                        results.append(self.feature_result(record, feature, msg, level="error", qualifier="specimen_voucher"))
        return results        
        
class ANN1350(BaseRule):
    rule_id = "ANN1350"
    alternate_id = "BS_R0118"
    target = "bio_material"
    description = "Invalid bio_material format."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        for feature in self.get_features(record):
            if "bio_material" in feature.qualifiers:
                for val in feature.qualifiers["bio_material"]:
                    val_str = str(val)
                    if not val_str:
                        continue
                        
                    parts = val_str.split(":")
                    if len(parts) > 3:
                        msg = f"{self.description} (Found: '{val_str}')"
                        results.append(self.feature_result(record, feature, msg, level="error", qualifier="bio_material"))
        return results        
        
class ANN1365(BaseRule):
    rule_id = "ANN1365"
    alternate_id = "BS_R0062"
    target = "source"
    description = "Multiple voucher qualifiers (specimen_voucher, culture_collection or bio_material) detected with the same institution code. Only one value is allowed."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        target_quals = ["specimen_voucher", "culture_collection", "bio_material"]
        
        for feature in self.get_features(record):
            seen_inst_codes = set()
            duplicate_inst_codes = set()
            
            for qual_name in target_quals:
                if qual_name in feature.qualifiers:
                    for val in feature.qualifiers[qual_name]:
                        val_str = str(val)
                        if not val_str:
                            continue
                        
                        inst_code = val_str.split(":")[0].strip()
                        inst_code_lower = inst_code.lower()
                        
                        if inst_code_lower in seen_inst_codes:
                            duplicate_inst_codes.add(inst_code)
                        else:
                            seen_inst_codes.add(inst_code_lower)
            
            if duplicate_inst_codes:
                for dup_code in duplicate_inst_codes:
                    msg = f"{self.description} (Institution code: '{dup_code}')"
                    results.append(self.feature_result(record, feature, msg, level="warning"))
                    
        return results        
        
class ANN1410(BaseRule):
    rule_id = "ANN1410"
    alternate_id = "JK"
    target = "source"
    description = "Inconsistent sample qualifiers: The collection_date, geo_loc_name, and lat_lon values differ among entries with the same organism and strain/isolate."
    requires_rdb = False
    is_file_level = True

    def validate_file(self, records, context, ann_path=None, seq_path=None):
        results = []        
        groups = defaultdict(list)
        
        for entry_id, record in records.items():
            for feature in self.get_features(record, "source"):
                orgs = feature.qualifiers.get("organism", [])
                strains = feature.qualifiers.get("strain", [])
                isolates = feature.qualifiers.get("isolate", [])
                
                cd = tuple(feature.qualifiers.get("collection_date", []))
                gln = tuple(feature.qualifiers.get("geo_loc_name", []))
                ll = tuple(feature.qualifiers.get("lat_lon", []))
                
                for org in orgs:
                    for strain in strains:
                        groups[("strain", org, strain)].append((cd, gln, ll))
                    for isolate in isolates:
                        groups[("isolate", org, isolate)].append((cd, gln, ll))
                            
        for key, items in groups.items():
            type_name, org, val = key
            cds = set(item[0] for item in items)
            glns = set(item[1] for item in items)
            lls = set(item[2] for item in items)
            
            if len(cds) > 1 or len(glns) > 1 or len(lls) > 1:
                msg = f"{self.description} (organism: '{org}', {type_name}: '{val}')"
                results.append(self.format_result(
                    entry_id="ALL", message=msg, level="warning", feature_type="source"
                ))
        return results

class ANN1420(BaseRule):
    rule_id = "ANN1420"
    alternate_id = "JK"
    target = "source"
    description = "Inconsistent sample qualifiers: The collection_date, geo_loc_name, and lat_lon values differ among entries with the same organism and voucher."
    requires_rdb = False
    is_file_level = True

    def validate_file(self, records, context, ann_path=None, seq_path=None):
        results = []        
        groups = defaultdict(list)
        voucher_keys = ["culture_collection", "specimen_voucher", "bio_material"]
        
        for entry_id, record in records.items():
            for feature in self.get_features(record, "source"):
                orgs = feature.qualifiers.get("organism", [])
                
                cd = tuple(feature.qualifiers.get("collection_date", []))
                gln = tuple(feature.qualifiers.get("geo_loc_name", []))
                ll = tuple(feature.qualifiers.get("lat_lon", []))
                
                for org in orgs:
                    for v_key in voucher_keys:
                        for voucher in feature.qualifiers.get(v_key, []):
                            groups[(v_key, org, voucher)].append((cd, gln, ll))
                            
        for key, items in groups.items():
            v_key, org, voucher = key
            cds = set(item[0] for item in items)
            glns = set(item[1] for item in items)
            lls = set(item[2] for item in items)
            
            if len(cds) > 1 or len(glns) > 1 or len(lls) > 1:
                msg = f"{self.description} (organism: '{org}', {v_key}: '{voucher}')"
                results.append(self.format_result(
                    entry_id="ALL", message=msg, level="warning", feature_type="source"
                ))
        return results        
        
class ANN1580(BaseRule):
    rule_id = "ANN1580"
    alternate_id = "JP0041"
    target = "source"
    description = "A main source feature must cover the entire sequence without any partial descriptor."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        if record.id == "COMMON":
            return results

        seq_length = len(record.seq)
        if seq_length == 0:
            return results

        # main source = /focus・/transgenic → 全長と一致 → 最初（common.features.get_main_source）
        main_source, how = get_main_source(record)
        if main_source is None or main_source.location is None:
            return results
        # 全長と一致する source が無く最初の source を main にした場合は ANN1600 が出す
        if how == "first":
            return results

        start = int(main_source.location.start)
        end = int(main_source.location.end)

        orig_loc = getattr(main_source, 'original_location', "")
        loc_str = str(main_source.location)
        is_partial = "<" in orig_loc or ">" in orig_loc or "<" in loc_str or ">" in loc_str

        if start != 0 or end != seq_length or is_partial:
            msg = f"{self.description} (Sequence length: {seq_length}, Main source location: {start+1}..{end}"
            if is_partial:
                msg += ", contains partial operator"
            msg += ")"

            results.append(self.feature_result(record, main_source, msg, level="error"))

        return results


class ANN1600(BaseRule):
    """/focus・/transgenic が無く、全長と一致する source も無い（現行 FFmaker:
    "no source has full length location. use first source."）。最初の source を main にする。
    level は error（internal ignore 可。2026-12-15 決定）。"""
    rule_id = "ANN1600"
    alternate_id = "FFmaker"
    target = "source"
    description = "No source feature covers the entire sequence; the first source feature is used as the main source."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        if record.id == "COMMON" or len(record.seq) == 0:
            return []
        main_source, how = get_main_source(record)
        if main_source is None or how != "first":
            return []
        loc = getattr(main_source, "original_location", "") or str(main_source.location)
        msg = f"{self.description} (Sequence length: {len(record.seq)}, First source location: {loc})"
        return [self.feature_result(record, main_source, msg, level="error")]


class ANN1620(BaseRule):
    rule_id = "ANN1620"
    internal_ignore = False  # 表の Internal ignore: false（公開を止める error）
    alternate_id = "JP0053"
    target = "mol_type"
    description = "All source features must have the same 'mol_type' value."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        
        # エントリ内の全 source フィーチャーを取得
        source_features = self.get_features(record, "source")
        
        # source フィーチャーが2つ未満の場合はチェック不要
        if len(source_features) < 2:
            return results
            
        # 存在する mol_type の値を収集
        mol_types = set()
        for feat in source_features:
            if "mol_type" in feat.qualifiers:
                for val in feat.qualifiers["mol_type"]:
                    mol_types.add(val)
                    
        # 複数種類の mol_type が混在している場合はエラー
        if len(mol_types) > 1:
            found_str = "', '".join(sorted(mol_types))
            msg = f"{self.description} (Found: '{found_str}')"
            
            # 該当するすべての source フィーチャーのエラーとして報告
            for feat in source_features:
                if "mol_type" in feat.qualifiers:
                    results.append(self.feature_result(
                        record,
                        feat,
                        msg,
                        level="error",
                        qualifier="mol_type"
                    ))
                    
        return results
        
                        

# =====================================================================
# 複数 source（main source）の検査（現行 TSUNAMI / FFmaker / jParser JP0054-JP0060 に合わせる。2026-12-15）
# main source の決め方は common.features.get_main_source。/organism の比較は ann に書いた値（前後空白除く）。
# =====================================================================
def _source_organisms(sources):
    """source に書いてある /organism の値の集合（空は除く）。"""
    return {v.strip() for f in sources for v in f.qualifiers.get("organism", []) if v.strip()}


class ANN1725(BaseRule):
    rule_id = "ANN1725"
    alternate_id = "JP0056"
    target = "source"
    description = "The focus and transgenic qualifiers are not allowed when the entry has only one source feature."
    requires_rdb = False

    def validate(self, record, context):
        if record.id == "COMMON":
            return []
        sources = self.get_features(record, "source")
        if len(sources) != 1:
            return []
        f = sources[0]
        return [self.feature_result(record, f, f"{self.description} (Found: /{q})", level="error", qualifier=q)
                for q in ("focus", "transgenic") if q in f.qualifiers]


class ANN1730(BaseRule):
    rule_id = "ANN1730"
    alternate_id = "JP0054"
    target = "source"
    description = "A focus or transgenic qualifier is required when the source features have different organism names."
    requires_rdb = False

    def validate(self, record, context):
        if record.id == "COMMON":
            return []
        sources = self.get_features(record, "source")
        if len(sources) < 2 or any(is_explicit_main_source(f) for f in sources):
            return []
        orgs = _source_organisms(sources)
        if len(orgs) < 2:
            return []
        found = "', '".join(sorted(orgs))
        return [self.feature_result(record, sources[0], f"{self.description} (Found: '{found}')", level="error", qualifier="organism")]


class ANN1735(BaseRule):
    rule_id = "ANN1735"
    alternate_id = "JP0054"
    target = "source"
    description = "More than one source feature has the focus qualifier."
    requires_rdb = False
    # 1 つの source の中の重複は ANN3190（definitions.json）

    def validate(self, record, context):
        if record.id == "COMMON":
            return []
        focus_sources = [f for f in self.get_features(record, "source") if "focus" in f.qualifiers]
        if len(focus_sources) < 2:
            return []
        msg = f"{self.description} (Found: {len(focus_sources)} source features)"
        return [self.feature_result(record, f, msg, level="error", qualifier="focus") for f in focus_sources[1:]]


class ANN1740(BaseRule):
    rule_id = "ANN1740"
    alternate_id = "JP0058"
    target = "source"
    description = "The focus qualifier is not allowed when all source features have the same organism name."
    requires_rdb = False

    def validate(self, record, context):
        if record.id == "COMMON":
            return []
        sources = self.get_features(record, "source")
        if len(sources) < 2:
            return []
        orgs = _source_organisms(sources)
        if len(orgs) != 1:
            return []
        org = next(iter(orgs))
        return [self.feature_result(record, f, f"{self.description} (Found: '{org}')", level="error", qualifier="focus")
                for f in sources if "focus" in f.qualifiers]


class ANN1745(BaseRule):
    rule_id = "ANN1745"
    alternate_id = "FFmaker"
    target = "source"
    description = "The focus and transgenic qualifiers cannot be used together in the same entry."
    requires_rdb = False
    # 同じ source の中の併用は ANN3150（definitions.json）。ここは別々の source にある場合だけ

    def validate(self, record, context):
        if record.id == "COMMON":
            return []
        sources = self.get_features(record, "source")
        focus = [f for f in sources if "focus" in f.qualifiers]
        transgenic = [f for f in sources if "transgenic" in f.qualifiers]
        if not focus or not transgenic:
            return []
        if all(f is t for f in focus for t in transgenic):
            return []
        return [self.feature_result(record, f, self.description, level="error", qualifier="transgenic")
                for f in transgenic if any(f is not g for g in focus)]


class ANN1750(BaseRule):
    rule_id = "ANN1750"
    alternate_id = "JP0059"
    target = "source"
    description = "More than one source feature has the transgenic qualifier."
    requires_rdb = False
    # 1 つの source の中の重複は ANN3190（definitions.json）

    def validate(self, record, context):
        if record.id == "COMMON":
            return []
        tg_sources = [f for f in self.get_features(record, "source") if "transgenic" in f.qualifiers]
        if len(tg_sources) < 2:
            return []
        msg = f"{self.description} (Found: {len(tg_sources)} source features)"
        return [self.feature_result(record, f, msg, level="error", qualifier="transgenic") for f in tg_sources[1:]]


class ANN1760(BaseRule):
    rule_id = "ANN1760"
    alternate_id = "JP0060"
    target = "source"
    description = "The transgenic qualifier is restricted to SYN division entries."
    requires_rdb = False

    def validate(self, record, context):
        if record.id == "COMMON":
            return []
        tg_sources = [f for f in self.get_features(record, "source") if "transgenic" in f.qualifiers]
        if not tg_sources:
            return []
        # division は ann の DIVISION か、main source の organism の Taxonomy division
        ann_divs = set(getattr(context, "active_divisions", set()) or set())
        tax_div = ""
        main_src, _how = get_main_source(record)
        if main_src is not None:
            org = main_src.qualifiers.get("organism", [""])[0].strip()
            tax_div = str((context.tax_data or {}).get(org, {}).get("division", "") or "").strip().upper()
        if "SYN" in ann_divs or tax_div == "SYN":
            return []
        divs = sorted(ann_divs | ({tax_div} if tax_div else set()))
        if not divs:
            # division が分からない（ann に DIVISION が無く、Taxonomy も引けない）ときは判定しない
            return []
        msg = f"{self.description} (Found: division {', '.join(divs)})"
        return [self.feature_result(record, f, msg, level="error", qualifier="transgenic") for f in tg_sources]


class ANN1765(BaseRule):
    rule_id = "ANN1765"
    alternate_id = ""
    target = "source"
    description = "More than one source feature is not allowed in CON entries."
    requires_rdb = False
    # validator は CONTIG から配列を組まないため CON の main source（全長）を決められない。CON の複数 source は禁止（2026-12-15）

    def validate(self, record, context):
        if record.id == "COMMON" or not getattr(context, "is_con", False):
            return []
        sources = self.get_features(record, "source")
        if len(sources) < 2:
            return []
        msg = f"{self.description} (Found: {len(sources)} source features)"
        return [self.feature_result(record, f, msg, level="error") for f in sources[1:]]

class ANN1625(BaseRule):
    rule_id = "ANN1625"
    alternate_id = None
    target = "mol_type"
    description = "The rRNA or tRNA features are not permitted when mol_type is 'mRNA'."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        if record.id == "COMMON":
            return results

        # mol_type が mRNA かどうかを判定
        is_mrna = False
        for feature in self.get_features(record, "source"):
            mol_types = feature.qualifiers.get("mol_type", [])
            if any(m == "mRNA" for m in mol_types):
                is_mrna = True
                break

        if not is_mrna:
            return results

        # mol_type が mRNA の場合、rRNA または tRNA が存在するかチェック
        for f_type in ["rRNA", "tRNA"]:
            for feature in self.get_features(record, f_type):
                loc_str = getattr(feature, 'original_location', str(feature.location))
                msg = f"{self.description} (Found: {feature.type} at {loc_str})"
                
                results.append(self.feature_result(record, feature, msg, level="error"))

        return results
        
        
class ANN1626(BaseRule):
    rule_id = "ANN1626"
    alternate_id = None
    target = "mol_type"
    description = "The tRNA and CDS features are not permitted when the mol_type is 'rRNA'."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        if record.id == "COMMON":
            return results

        # mol_type が rRNA かどうかを判定
        is_rrna = False
        for feature in self.get_features(record, "source"):
            mol_types = feature.qualifiers.get("mol_type", [])
            if any(m == "rRNA" for m in mol_types):
                is_rrna = True
                break

        if not is_rrna:
            return results

        # mol_type が rRNA の場合、tRNA または CDS が存在するかチェック
        for f_type in ["tRNA", "CDS"]:
            for feature in self.get_features(record, f_type):
                msg = f"{self.description} (Found: {feature.type})"
                results.append(self.feature_result(record, feature, msg, level="error"))

        return results


class ANN1628(BaseRule):
    rule_id = "ANN1628"
    alternate_id = None
    target = "mol_type"
    # rRNA/tRNA feature が配列全長を指し、かつ source の mol_type が 'rRNA' の場合、
    # ゲノム断片上の遺伝子注釈と考えられるため mol_type を 'genomic DNA' へ autofix。
    description = ("An rRNA/tRNA feature spans the full-length sequence while the source mol_type is "
                  "'rRNA'; the mol_type is likely 'genomic DNA'.")
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        if record.id == "COMMON":
            return results
        seq_len = len(record.seq) if record.seq else 0
        if seq_len == 0:
            return results

        # source の mol_type == 'rRNA' を確認
        rrna_sources = [
            f for f in self.get_features(record, "source")
            if any(m == "rRNA" for m in f.qualifiers.get("mol_type", []))
        ]
        if not rrna_sources:
            return results

        # rRNA/tRNA feature が全長 location（1..seqlen）を持つか
        has_full = False
        for f_type in ("rRNA", "tRNA"):
            for feature in self.get_features(record, f_type):
                loc = feature.location
                if loc and int(loc.start) == 0 and int(loc.end) == seq_len:
                    has_full = True
                    break
            if has_full:
                break
        if not has_full:
            return results

        # source の mol_type を 'genomic DNA' へ autofix
        for src in rrna_sources:
            res = self.feature_result(
                record, src,
                f"{self.description} (mol_type auto-corrected to 'genomic DNA')",
                level="warning", qualifier="mol_type")
            res["autofix"] = True
            res["fix_target"] = "qualifier"
            res["old_value"] = "rRNA"
            res["new_value"] = "genomic DNA"
            results.append(res)
        return results


class ANN1810(BaseRule):
    rule_id = "ANN1810"
    alternate_id = "JK"
    target = "clone"
    description = "The clone qualifier value is not unique within the environmental sample entries."
    requires_rdb = False # ENV or tax_group is environmental
    is_file_level = True

    def validate_file(self, records, context, ann_path=None, seq_path=None):
        results = []
        
        # ファイルレベルでの ENV 指定を確認
        is_global_env = "ENV" in context.active_datatypes or "ENV" in context.active_divisions
        
        # 環境サンプルと判定されたエントリの clone とその出現箇所を記録
        clone_to_entries = {}

        for entry_id, record in records.items():
            if entry_id == "COMMON": continue
            
            for feature in self.get_features(record, "source"):
                is_env = is_global_env
                
                # グローバルがENVでなければ、このレコードのorganismから判定
                if not is_env:
                    for org in feature.qualifiers.get("organism", []):
                        tax_info = context.tax_data.get(org.strip(), {})
                        if tax_info.get("tax_group") == "environmental":
                            is_env = True
                            break
                
                # 環境サンプルであれば、cloneの値を収集
                if is_env:
                    for clone in feature.qualifiers.get("clone", []):
                        clone_val = str(clone).strip()
                        if clone_val:
                            if clone_val not in clone_to_entries:
                                clone_to_entries[clone_val] = []
                            clone_to_entries[clone_val].append((entry_id, record, feature))

        # 重複している clone をエラーとして各エントリに紐付けて報告
        for clone_val, occurrences in clone_to_entries.items():
            if len(occurrences) > 1:
                for entry_id, record_obj, feature in occurrences:
                    msg = f"{self.description} (Duplicate clone: '{clone_val}')"
                    res = self.feature_result(record_obj, feature, msg, level="error", qualifier="clone", entry=entry_id)
                    results.append(res)
                    
        return results
                
        
def _is_submitter_seqid_type(context):
    """submitter_seqid を使うデータか（WGS / TSA / TLS の DATATYPE（TPA-* を含む）、または CON / TSA の DIVISION）。

    ANN1820（重複）と ANN1840（対象外での使用）で同じ条件を使う。
    """
    return bool(
        context.is_wgs or
        context.is_tsa or
        getattr(context, "is_tls", False) or
        ("TLS" in context.active_datatypes) or
        ("CON" in context.active_divisions)
    )


class ANN1820(BaseRule):
    rule_id = "ANN1820"
    alternate_id = "JK"
    target = "submitter_seqid"
    description = "The submitter_seqid qualifier value must be unique within a set of WGS/TSA/TLS assembled sequences or CON records."
    requires_rdb = False
    is_file_level = True

    def validate_file(self, records, context, ann_path=None, seq_path=None):
        results = []
        
        if not _is_submitter_seqid_type(context):
            return results

        seen_ids = set()
        duplicate_ids = set()

        for entry_id, record in records.items():
            if entry_id == "COMMON": continue
            for feature in self.get_features(record):
                for seqid in feature.qualifiers.get("submitter_seqid", []):
                    val = str(seqid)
                    if not val: continue
                    
                    if "@@[entry]@@" in val:
                        continue
                        
                    if val in seen_ids:
                        duplicate_ids.add(val)
                    else:
                        seen_ids.add(val)

        if duplicate_ids:
            msg = f"{self.description} (Duplicates: {', '.join(sorted(duplicate_ids))})"
            results.append(self.format_result(
                entry_id="ALL", message=msg, level="error",
                feature_type="ALL", qualifier="submitter_seqid"
            ))
            
        return results

class ANN1840(BaseRule):
    """WGS / TSA / TLS / CON 以外で submitter_seqid を使っていたら error（issue #24、2026-12-25）。

    例: WGS を complete genome に切り替えたとき、DATATYPE / KEYWORD の WGS は消したが source の
    submitter_seqid が残っている。逆に DATATYPE WGS の書き忘れのこともあるので autofix はしない。
    全 source に出すと数千件になるので、file ごとに 1 件にまとめる。
    """
    rule_id = "ANN1840"
    internal_ignore = False  # submitter_seqid が付いたまま公開されるのを止める
    alternate_id = None
    target = "submitter_seqid"
    description = ("The submitter_seqid qualifier can only be used for WGS, TSA, TLS or CON. "
                   "Add the DATATYPE/DIVISION, or remove submitter_seqid.")
    requires_rdb = False
    is_file_level = True

    def validate_file(self, records, context, ann_path=None, seq_path=None):
        if _is_submitter_seqid_type(context):
            return []
        found = []
        first_line = None
        for entry_id, record in records.items():
            for feature in self.get_features(record):
                if "submitter_seqid" in feature.qualifiers:
                    found.append(entry_id)
                    if first_line is None:
                        first_line = getattr(feature, "line_number", None)
                    break
        if not found:
            return []
        if len(found) == 1:
            where = f"entry '{found[0]}'"
        else:
            where = f"{len(found)} entries, e.g. '{found[0]}'"
        return [self.format_result(
            entry_id="ALL", message=f"{self.description} (Found in {where})",
            level="error", feature_type="source", qualifier="submitter_seqid",
            line_number=first_line)]


class ANN1830(BaseRule):
    rule_id = "ANN1830"
    alternate_id = None
    target = "submitter_seqid"
    description = "Invalid submitter_seqid qualifier value format"
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        
        if record.id == "COMMON":
            return results

        invalid_chars = set(' >[]|"')

        for feature in self.get_features(record):
            for seqid in feature.qualifiers.get("submitter_seqid", []):
                val = str(seqid)
                
                if "@@[entry]@@" in val:
                    val = val.replace("@@[entry]@@", record.id)
                
                errors = []
                
                if len(val) >= 51:
                    errors.append(f"length {len(val)} must be < 51 characters")
                    
                found_invalid = [c for c in val if c in invalid_chars]
                if found_invalid:
                    bad_chars_str = "".join(sorted(set(found_invalid)))
                    errors.append(f"contains invalid characters: '{bad_chars_str}'")
                    
                if errors:
                    msg = f"{self.description} - '{val}' ({', '.join(errors)})"
                    results.append(self.feature_result(record, feature, msg, level="error", qualifier="submitter_seqid"))
                    
        return results

        
class ANN2010(BaseRule):
    rule_id = "ANN2010"
    internal_ignore = False  # 表の Internal ignore: false（公開を止める error）
    alternate_id = "JP0025"
    target = "file"
    description = "Location is missing."
    requires_rdb = False
    is_file_level = True

    NO_LOCATION_FEATURES = {
        "SUBMITTER", "REFERENCE", "COMMENT", "ST_COMMENT", 
        "DATATYPE", "KEYWORD", "DBLINK", "DIVISION", 
        "DATE", "TOPOLOGY", "PRIMARY_CONTIG", "SUBCONTACT", 
        "CONTIG", "ACCESSION", "ORGANISM", "VERSION", "ENTRY_STATUS"
    }

    # 引数に ann_lines=None を追加
    def validate_file(self, records, context, ann_path=None, seq_path=None, ann_lines=None):
        results = []
        if not ann_path and ann_lines is None:
            return results

        current_entry = None

        try:
            # メモリ上のデータ(ann_lines)があればそれを使い、なければファイルを読む (errors='replace' を指定)
            lines_to_process = ann_lines
            if lines_to_process is None:
                with open(ann_path, "r", encoding="utf-8", errors="replace") as f:
                    lines_to_process = f.readlines()

            for line_num_0, line in enumerate(lines_to_process):
                line_num = line_num_0 + 1
                clean_line = line.rstrip("\r\n")
                
                if not clean_line or clean_line.isspace() or clean_line.startswith("#"):
                    continue

                cols = clean_line.split("\t")
                if len(cols) < 3:
                    continue 

                entry_col = cols[0].strip()
                feature_col = cols[1].strip()
                location_col = cols[2].strip()

                if entry_col:
                    current_entry = entry_col

                if feature_col:
                    if feature_col not in self.NO_LOCATION_FEATURES:
                        if not location_col:
                            msg = f"{self.description} (for feature '{feature_col}')"
                            res = self.format_result(
                                entry_id=current_entry or "UNKNOWN", 
                                message=msg, 
                                level="fatal", 
                                feature_type=feature_col, 
                                line_number=line_num
                            )
                            res["rule"] = self.rule_id
                            res["target"] = "file"
                            results.append(res)
                            
        except Exception as e:
            logger.warning(f"Failed to read ANN for {self.rule_id} check: {e}")

        return results


class ANN2030(BaseRule):
    rule_id = "ANN2030"
    internal_ignore = False  # 表の Internal ignore: false（公開を止める error）
    alternate_id = "JP0123"
    target = "location"
    description = "Invalid character(s) in the location value."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        if record.id == "COMMON": return results
        
        for feature in self.get_features(record):
            loc_str = getattr(feature, 'original_location', "")
            if not loc_str: continue
            
            if loc_str in ("1..E", "<1..>E", "<1..E", "1..>E"):
                continue
            
            clean_loc = re.sub(r'\b(complement|join|order)\b', '', loc_str)
            clean_loc = re.sub(r'[A-Z0-9_.]+:', '', clean_loc)
            invalid_chars = re.findall(r'[^0-9.,<>^():]', clean_loc)
            
            if invalid_chars:
                bad_chars = "".join(sorted(set(invalid_chars)))
                msg = f"{self.description} (Found: '{bad_chars}' in '{loc_str}')"
                results.append(self.feature_result(record, feature, msg, level="error"))
                
        return results

class ANN2100(BaseRule):
    rule_id = "ANN2100"
    alternate_id = "JP0081"
    target = "location"
    description = "Adjacent locations should be merged."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        if record.id == "COMMON": return results
        
        for feature in self.get_features(record):
            if feature.location and hasattr(feature.location, 'parts') and len(feature.location.parts) > 1:
                parts = feature.location.parts
                # 終わりと始まりが一致するところが無ければ、組み合わせを調べない（exon が多いと遅い）
                starts = {int(p.start) for p in parts}
                if not any(int(p.end) in starts for p in parts):
                    continue
                found_adjacent = False
                
                for i in range(len(parts)):
                    for j in range(i + 1, len(parts)):
                        p1, p2 = parts[i], parts[j]
                        if p1.strand == p2.strand and getattr(p1, 'ref', None) == getattr(p2, 'ref', None):
                            if int(p1.end) == int(p2.start) or int(p2.end) == int(p1.start):
                                found_adjacent = True
                                break
                    if found_adjacent: break
                    
                if found_adjacent:
                    msg = f"{self.description} (Found in: '{getattr(feature, 'original_location', '')}')"
                    results.append(self.feature_result(record, feature, msg, level="warning"))
        return results

        
class ANN2130(BaseRule):
    rule_id = "ANN2130"
    alternate_id = "JP0179"
    target = "location"
    description = "The unsure feature location exceeds 10 bases."
    requires_rdb = False

    def validate(self, record, context):
        results = []
        for feature in self.get_features(record, "unsure"):
            if feature.location and len(feature.location) > 10:
                length = len(feature.location)
                msg = f"{self.description} (Length: {length} bp)"
                results.append(self.feature_result(record, feature, msg, level="warning"))
        return results


class ANN2140(BaseRule):
    rule_id = "ANN2140"
    alternate_id = ""
    target = "location"
    # location が他の entry の accession.version を指している（remote location）ことを知らせる。
    # validator は形（ANN2020: accession.version が必要）だけを見て、引用先の有無・範囲・翻訳は見ない。
    # 2017 年以降新規では来ておらず年に 0〜1 件なので、自動で検査せずキュレータが手で確かめる。
    # 件数が少ないぶん見落としやすいので、印として WARNING を出す（2026-12-18）。
    # operon の引用は ANN4010（ERROR）が出すので対象外（二重にしない）。
    description = ("The location refers to another entry. The validator does not check the "
                   "referred entry; please check that it exists and that the range and the "
                   "translation are correct.")
    requires_rdb = False

    def validate(self, record, context):
        results = []
        if record.id == "COMMON":
            return results
        for feature in self.get_features(record):
            if feature.type == "operon":
                continue
            accessions = remote_accessions(feature.location)
            if not accessions:
                continue
            msg = (f"The location refers to another entry ({', '.join(accessions)}). "
                   "The validator does not check the referred entry; please check that it "
                   "exists and that the range and the translation are correct.")
            results.append(self.feature_result(record, feature, msg, level="warning",
                           entry=getattr(feature, 'original_entry_id', record.id)))
        return results

        
class ANN2510(BaseRule):
    rule_id = "ANN2510"
    alternate_id = "SUBC0002, BLP0100"
    target = "feature"
    description = "Multiple locus tag prefixes."
    requires_rdb = False
    is_file_level = True

    def validate_file(self, records, context, ann_path=None, seq_path=None):
        prefixes = set()
        for entry_id, record in records.items():
            if entry_id == "COMMON": continue
            for feature in self.get_features(record):
                for tag in feature.qualifiers.get("locus_tag", []):
                    # `_` の無い tag は prefix の切れ目が分からないので数えない（ANN2540 が error にする）。
                    # tag 全体を prefix にすると、tag の数だけ別の prefix が並んでいた（2026-12-03）
                    prefix = locus_tag_prefix(tag)
                    if prefix is not None:
                        prefixes.add(prefix)
                    
        if len(prefixes) > 1:
            msg = f"{self.description}: {', '.join(prefixes)}"
            return [self.format_result(entry_id="ALL", message=msg, level="warning")]
        return []


class ANN2520(BaseRule):
    rule_id = "ANN2520"
    alternate_id = "SUBC0003, SVP0150"
    target = "feature"
    description = "Duplicate locus tag."
    requires_rdb = False
    is_file_level = True 

    def validate_file(self, records, context):
        results = []
        
        # locus_tag と feature.type を組み合わせて記録する辞書
        # 形式: {"LTP_0001": {"CDS": [(rec, feat), (rec, feat)], "gene": [(rec, feat)]}}
        tag_registry = {}

        # ファイル内の全レコードを走査
        for record_id, record in records.items():
            if record_id == "COMMON": 
                continue
                
            # 各レコードの features_by_locus_tag から収集
            index = getattr(record, 'features_by_locus_tag', {})
            for tag, features in index.items():
                if tag not in tag_registry:
                    tag_registry[tag] = {}
                
                # そのタグを持つ feature を "featureの型ごと" に記録
                for f in features:
                    feat_type = f.type
                    if feat_type not in tag_registry[tag]:
                        tag_registry[tag][feat_type] = []
                    
                    tag_registry[tag][feat_type].append((record, f))

        # 収集した結果、"同じ feature type 内で" 複数回出現した tag をエラーとする
        for tag, types_dict in tag_registry.items():
            for feat_type, occurrences in types_dict.items():
                if len(occurrences) > 1:
                    # 同一 feature での重複が見つかった場合、それぞれに対して警告を出す
                    for rec, feat in occurrences:
                        # どの feature で重複しているか分かりやすいようにメッセージを少し調整
                        msg = f"{self.description} ('{tag}' in {feat_type})"
                        results.append(self.feature_result(rec, feat, msg, level="warning", qualifier="locus_tag"))
                    
        return results
        

class ANN2530(BaseRule):
    rule_id = "ANN2530"
    alternate_id = "BLP0021"
    target = "feature"
    description = "Missing locus_tag."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        # WGS または GNM に限定
        target_datatypes = {"WGS", "GNM"}
        if not target_datatypes.intersection(context.active_datatypes):
            return []

        if record.id == "COMMON": 
            return []

        results = []
        target_types = ["CDS", "mRNA", "tRNA", "rRNA"]
        
        for f_type in target_types:
            for feature in self.get_features(record, f_type):
                if "locus_tag" not in feature.qualifiers:
                    # locus_tag がないフィーチャーを見つけたら個別にエラーを出す
                    results.append(self.feature_result(
                        record, feature, self.description, level="warning"
                    ))
                    
        return results
                

class ANN2540(BaseRule):
    rule_id = "ANN2540"
    alternate_id = "BS_R0099"
    target = "locus_tag"
    description = "Invalid locus tag prefix format."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        if record.id == "COMMON": return results

        for feature in self.get_features(record):
            for tag in feature.qualifiers.get("locus_tag", []):
                tag_str = str(tag)

                prefix, suffix = split_locus_tag(tag_str)

                errors = []

                if '.' in tag_str:
                    errors.append(f"Version-like decimal notation is not allowed. (Found: '{tag_str}')")

                # accession-like（<2 letters><6 digits>）のチェックは廃止。
                # locus_tag prefix 本来のフォーマットのみを検証する（acc に似ているかは見ない）。

                if prefix is None:
                    # `_` が無い。以前は tag 全体を prefix とみなし、12 文字を超えるときだけ
                    # prefix の長さの error になっていた（短い tag は素通り。2026-12-03）。
                    # `_` を補う autofix は BioSample の prefix が分かるとき ANN1130 が出す
                    errors.append(f"The locus_tag must be in the form PREFIX_ID. '_' is missing. (Found: '{tag_str}')")
                else:
                    is_valid_prefix = (
                        3 <= len(prefix) <= 12 and
                        prefix.isalnum() and
                        prefix[0].isalpha()
                    )
                    if not is_valid_prefix:
                        errors.append(f"Prefix must be 3-12 alphanumeric characters starting with a letter. (Prefix: '{prefix}')")

                # 最初の _ 以降（suffix）は英数字（大文字小文字可）のみ。2つ目以降の _ 等が含まれるとエラー。
                if prefix is not None and suffix and not suffix.isalnum():
                    errors.append(f"The tag part after the prefix must be alphanumeric. (Found: '{tag_str}')")

                for err_reason in errors:
                    msg = f"{self.description} {err_reason}"
                    results.append(self.feature_result(record, feature, msg, level="error", qualifier="locus_tag"))
                    
        return results               


class ANN2542(BaseRule):
    rule_id = "ANN2542"
    alternate_id = "V200"
    target = "locus_tag"
    description = "Duplicate locus_tag across features without common gene qualifiers."
    requires_rdb = False
    is_file_level = True

    TARGET_FEATURES = {
        "CDS", "3'UTR", "5'UTR", "exon", "intron", "mRNA", "ncRNA", 
        "precursor_RNA", "rRNA", "tmRNA", "tRNA", "misc_RNA", "misc_feature"
    }

    def validate_file(self, records, context, ann_path=None, seq_path=None):
        results = []
        locus_tag_map = {}

        for entry_id, record in records.items():
            if entry_id == "COMMON": continue
            
            index = getattr(record, 'features_by_locus_tag', {})
            for tag_str, features in index.items():
                if tag_str not in locus_tag_map:
                    locus_tag_map[tag_str] = []
                    
                for feature in features:
                    if feature.type in self.TARGET_FEATURES:
                        genes = frozenset(feature.qualifiers.get("gene", []))
                        locus_tag_map[tag_str].append({
                            "entry": entry_id,
                            "feature_type": feature.type,
                            "genes": genes
                        })
        
        for tag, occurrences in locus_tag_map.items():
            if len(occurrences) > 1:
                # すべての occurrences の gene を取得（空の gene も含める）
                gene_sets = {occ["genes"] for occ in occurrences}
                
                # 以下のいずれかの場合にエラーとする：
                # 1. gene が無い (frozenset()) ものが含まれている
                # 2. 複数の異なる gene の値が存在する
                if frozenset() in gene_sets or len(gene_sets) > 1:
                    
                    # 存在する gene の値を文字列に整形
                    found_values = [f"'{','.join(g)}'" for g in gene_sets if g]
                    
                    # 空の gene (frozenset) が含まれている場合は 'none' を追加
                    if frozenset() in gene_sets:
                        found_values.append("none")
                        
                    # 余計な括弧や説明を省き、シンプルに連結
                    msg = f"{self.description} (locus_tag: '{tag}', genes: {', '.join(found_values)})"
                                        
                    results.append(self.format_result(
                        entry_id="ALL", 
                        message=msg, 
                        level="warning",
                        feature_type="ALL", 
                        qualifier="locus_tag"
                    ))
                                        
        return results
        
                
class ANN2544(BaseRule):
    rule_id = "ANN2544"
    alternate_id = "V200"
    target = "locus_tag"
    description = "Different locus tag digit."
    requires_rdb = False
    is_file_level = True

    def validate_file(self, records, context, ann_path=None, seq_path=None):
        results = []
        prefix_digits = {}

        for entry_id, record in records.items():
            if entry_id == "COMMON": continue
            for feature in self.get_features(record):
                for tag in feature.qualifiers.get("locus_tag", []):
                    tag_str = str(tag)
                    
                    if '_' in tag_str:
                        prefix, suffix = tag_str.split('_', 1)
                        
                        match = re.search(r'(\d+)', suffix)
                        if match:
                            digit_part = match.group(1)
                            digit_len = len(digit_part)
                            
                            if prefix not in prefix_digits:
                                prefix_digits[prefix] = set()
                            
                            prefix_digits[prefix].add(digit_len)
        
        for prefix, lengths in prefix_digits.items():
            if len(lengths) > 1:
                sorted_lengths = sorted(list(lengths))
                msg = f"{self.description} (Prefix: '{prefix}', Found digits: {sorted_lengths})"
                
                results.append(self.format_result(
                    entry_id="ALL", 
                    message=msg, 
                    level="warning",
                    feature_type="ALL", 
                    qualifier="locus_tag"
                ))
                
        return results

class ANN2545(BaseRule):
    """DFAST の既定の locus_tag prefix 'LOCUS' が残っている（2026-12-22 に出し分けを追加）。

    DFAST は --locus_tag_prefix を指定しないと 'LOCUS' を使い、LOCUS_00010 のような locus_tag を付ける。
    BioSample の locus_tag_prefix を見て level とメッセージを変える。

    - 参照する BioSample（entry の DBLINK、無ければ COMMON の DBLINK）に prefix が 1 つだけある
      → WARNING。置き換えは ANN1130 の autofix（biosample/sync.py）に任せ、ここは案内だけ。
    - prefix が無い、BioSample が DBLINK に無い・DB に無い・権限が無い（fetch が bs_data から外す）、
      BioSample ごとに prefix が違う → ERROR（ANN1130 も autofix しないので登録者が直す）。
    - DB を使わないモード（skip_db: -l / -n）は BioSample を確認できないので WARNING（従来の文）。

    LOCUS_ が数百行ある entry でレポートが埋まらないよう、entry ごとに 1 件にまとめて
    最初の feature の行に出す。
    """
    rule_id = "ANN2545"
    alternate_id = "V200"
    target = "locus_tag"
    description = "DFAST-generated default 'LOCUS' detected. Please review and correct the tags."
    requires_rdb = False
    is_file_level = True

    DFAST_DEFAULT_PREFIX = "LOCUS"

    def _samds(self, record):
        samds = []
        for f in self.get_features(record, "DBLINK"):
            samds.extend(self.extract_accessions(f, "biosample", "SAMD"))
        return samds

    def _bs_prefixes(self, samds, context):
        """参照する BioSample の locus_tag_prefix（空でないもの）の集合。DB に無い・権限の無いものは含まれない。"""
        out = set()
        for s in samds:
            val = (context.bs_data.get(s) or {}).get("locus_tag_prefix")
            if val is not None and str(val).strip():
                out.add(str(val).strip())
        return out

    def validate_file(self, records, context):
        results = []
        common = records.get("COMMON")
        common_samds = self._samds(common) if common is not None else []
        for entry_id, record in records.items():
            if entry_id == "COMMON":
                continue
            hits = []  # (feature, tag)
            for feature in self.get_features(record):
                for tag in feature.qualifiers.get("locus_tag", []):
                    tag = str(tag)
                    prefix = tag.split('_')[0] if '_' in tag else tag
                    if prefix == self.DFAST_DEFAULT_PREFIX:
                        hits.append((feature, tag))
            if not hits:
                continue
            feature, first_tag = hits[0]
            found = f"'{first_tag}'" + (f" and {len(hits) - 1} others" if len(hits) > 1 else "")

            if context.skip_db:
                level, msg = "warning", f"{self.description} (Found: {found})"
            else:
                prefixes = self._bs_prefixes(self._samds(record) or common_samds, context)
                if len(prefixes) == 1:
                    bs_prefix = next(iter(prefixes))
                    level = "warning"
                    msg = (f"DFAST default locus_tag prefix 'LOCUS' is used. It will be replaced by the "
                           f"BioSample locus_tag_prefix '{bs_prefix}'. (Found: {found})")
                else:
                    level = "error"
                    msg = ("DFAST default locus_tag prefix 'LOCUS' is used. Register a locus_tag_prefix in "
                           f"BioSample and replace 'LOCUS' with it. (Found: {found})")
            results.append(self.feature_result(record, feature, msg, level=level, qualifier="locus_tag"))
        return results

class ANN2546(BaseRule):
    """ann に locus_tag があるのに、参照する BioSample のどれにも locus_tag_prefix が登録されていない（2026-12-25）。

    NSUB004238 で、BioSample に prefix が無く ann が独自の prefix（EPS_00001）を使っていても何も出なかった。
    ANN1130（biosample/sync.py）は BioSample の prefix が 1 つあるときの不一致しか見ず、
    ANN2545 は DFAST 既定の 'LOCUS' しか見ないため。

    - 参照する BioSample は entry の DBLINK、無ければ COMMON の DBLINK（ANN2545 と同じ）。
    - bs_data に 1 つも無い（DBLINK に無い・DB に無い・権限が無い）entry は対象外（BioSample が確かめられない）。
    - 'LOCUS' は ANN2545 が error を出すので数えない。
    - ファイルごとに 1 件にまとめ、最初の locus_tag の行に出す。autofix はしない（-b で BioSample への追加候補が出る）。
    """
    rule_id = "ANN2546"
    alternate_id = ""
    target = "locus_tag"
    description = "No locus_tag_prefix is registered in BioSample. Register the locus_tag prefix used in the annotation file in BioSample."
    requires_rdb = True
    is_file_level = True

    def validate_file(self, records, context):
        bs_data = getattr(context, "bs_data", None) or {}
        common = records.get("COMMON")
        helper = ANN2545()
        common_samds = helper._samds(common) if common is not None else []

        first = None          # (record, feature, tag)
        count = 0
        prefixes = []         # ann の prefix（出てきた順、重複なし）
        samds_out = []        # prefix の無い BioSample（出てきた順、重複なし）
        for entry_id, record in records.items():
            if entry_id == "COMMON":
                continue
            samds = [s for s in (helper._samds(record) or common_samds) if s in bs_data]
            if not samds or helper._bs_prefixes(samds, context):
                continue
            hit = False
            for feature in self.get_features(record):
                for tag in feature.qualifiers.get("locus_tag", []):
                    tag = str(tag).strip()
                    if not tag:
                        continue
                    prefix = tag.split('_')[0] if '_' in tag else ""
                    if prefix == ANN2545.DFAST_DEFAULT_PREFIX:
                        continue
                    hit = True
                    count += 1
                    if first is None:
                        first = (record, feature, tag)
                    if prefix and prefix not in prefixes:
                        prefixes.append(prefix)
            if hit:
                for s in samds:
                    if s not in samds_out:
                        samds_out.append(s)

        if first is None:
            return []
        record, feature, tag = first
        found = f"'{tag}'" + (f" and {count - 1} others" if count > 1 else "")
        bs = ", ".join(f"'{s}'" for s in samds_out)
        pre = (", prefix: " + ", ".join(f"'{p}'" for p in prefixes)) if prefixes else ""
        msg = f"{self.description} (BioSample: {bs}{pre}, Found: {found})"
        return [self.feature_result(record, feature, msg, level="error", qualifier="locus_tag")]

class ANN2552(BaseRule):
    """locus_tag が同じ CDS と mRNA の location の整合（2026-10-23）。

    - 向き: 同じ locus_tag の CDS と mRNA は全部同じ strand であること。1 組でも違えば、その CDS の行に出す。
      strand が混在する location（Biopython の strand が None）は向きを比べない。
    - 範囲: 各 CDS の両端が、同じ locus_tag の mRNA のどれか 1 本の両端の内側にあること。
      選択的スプライシングで mRNA が複数あっても、どれとペアかは推測しない（1 本に収まればよい）。
    - 内部の境界（エクソン構造）は比べない（ANN2556 の範囲）。ribosomal_slippage は対象。
    - 対象外: mRNA が無い locus_tag。CDS か、同じ locus_tag の mRNA のどれかに trans_splicing がある場合
      （別の転写産物をつなぐので、向きも範囲も 1 本の mRNA と揃わないことがある。2026-10-23）。
    - circular 配列で origin を跨ぐ join(n..L,1..m) は、origin より後ろの部分に L を足して直線化して比べる。
    """
    rule_id = "ANN2552"
    alternate_id = ""
    target = "feature"
    description = ("CDS and mRNA features with the same locus_tag must be on the same strand, "
                   "and each CDS must lie within the span of an mRNA with that locus_tag.")
    requires_rdb = False
    is_file_level = False

    @staticmethod
    def _span(location, seq_len, circular):
        """location の範囲を 0-based 半開区間 (start, end) で返す。

        circular で origin を跨ぐ join は、origin より後ろ（1 塩基目側）の parts に seq_len を足して
        直線化する（end が seq_len を超える）。parser は minus 鎖の parts を逆順に並べるので、
        plus は継ぎ目より後ろ、minus は継ぎ目より前の parts が 1 塩基目側になる。
        """
        parts = getattr(location, "parts", [location])
        ivs = [(int(p.start), int(p.end)) for p in parts]
        if circular and seq_len:
            for i in range(len(parts) - 1):
                if is_origin_junction(parts[i], parts[i + 1], seq_len):
                    shifted = range(i + 1, len(parts)) if parts[i].strand != -1 else range(0, i + 1)
                    for k in shifted:
                        ivs[k] = (ivs[k][0] + seq_len, ivs[k][1] + seq_len)
                    break
        return min(s for s, _ in ivs), max(e for _, e in ivs)

    @staticmethod
    def _within(cds_span, mrna_span, seq_len, circular):
        """CDS の範囲が mRNA の範囲に収まるか。circular では origin を跨ぐ mRNA の 1 塩基目側も見る。"""
        cs, ce = cds_span
        ms, me = mrna_span
        if ms <= cs and ce <= me:
            return True
        return bool(circular and seq_len) and ms <= cs + seq_len and ce + seq_len <= me

    @staticmethod
    def _strand_name(strand):
        return {1: "plus", -1: "minus"}.get(strand, "mixed")

    def validate(self, record, context):
        results = []
        if record.id == "COMMON":
            return results
        circular = record.id in context.circular_ids
        seq_len = len(record.seq) if record.seq else 0

        mrna_by_lt = defaultdict(list)
        for feature in self.get_features(record, "mRNA"):
            if feature.location is None:
                continue
            for lt in feature.qualifiers.get("locus_tag", []):
                mrna_by_lt[lt].append(feature)

        for cds in self.get_features(record, "CDS"):
            if cds.location is None:
                continue
            for lt in cds.qualifiers.get("locus_tag", []):
                mrnas = mrna_by_lt.get(lt)
                if not mrnas:
                    continue  # mRNA が無い locus_tag は対象外
                if "trans_splicing" in cds.qualifiers or any("trans_splicing" in m.qualifiers for m in mrnas):
                    continue  # trans_splicing は対象外

                # 向き: strand が混在する location（None）は比べない
                c_strand = cds.location.strand
                diff = sorted({m.location.strand for m in mrnas
                               if c_strand is not None and m.location.strand is not None
                               and m.location.strand != c_strand})
                if diff:
                    results.append(self.feature_result(
                        record, cds,
                        f"CDS and mRNA features with the same locus_tag are on different strands: locus_tag:{lt} "
                        f"(CDS: {self._strand_name(c_strand)}, mRNA: {self._strand_name(diff[0])})",
                        level="warning"))

                # 範囲: どれか 1 本の mRNA に収まればよい
                c_span = self._span(cds.location, seq_len, circular)
                m_spans = [self._span(m.location, seq_len, circular) for m in mrnas]
                if not any(self._within(c_span, ms, seq_len, circular) for ms in m_spans):
                    shown = ", ".join(f"{s + 1}..{e}" for s, e in m_spans)
                    results.append(self.feature_result(
                        record, cds,
                        f"CDS is not within the span of any mRNA with the same locus_tag: locus_tag:{lt} "
                        f"(CDS: {c_span[0] + 1}..{c_span[1]}, mRNA: {shown})",
                        level="warning"))
        return results


class ANN2553(BaseRule):
    """完全に同じ exon を持つ CDS / mRNA の locus_tag が違えば warning（2026-11-05）。

    - exon は location の各区間（join の各区間。join でなければ location 全体）。start・end・strand が
      全部同じなら同じ exon とみなす（< / > は無視）。逆鎖で座標が同じものは別の遺伝子なので一致としない。
    - exon を共有する feature を推移的につないでセットにし（A-B、B-C なら A・B・C）、セットの中に
      locus_tag の値が 2 種類以上あれば、同じ遺伝子に別の locus_tag を付けた可能性があるとして 1 件出す。
      行はセットの中で最初の feature。本番では 1 ファイルで 1,000 セットを超える例があるので feature ごとには出さない。
    - CDS 同士・mRNA 同士の共有も含む。どちらが正しいかは決められないので autofix はしない。
    - 対象外: locus_tag の無い feature、trans_splicing を持つ feature（別の転写産物の exon をつなぐため）。
    - readthrough や融合遺伝子のように別の遺伝子が正当に exon を共有することもあるので warning。
    """
    rule_id = "ANN2553"
    alternate_id = ""
    target = "feature"
    description = "CDS and mRNA features sharing an identical exon have different locus_tag values."
    requires_rdb = False
    is_file_level = False

    # メッセージに並べる feature の上限
    MAX_LISTED = 5

    @staticmethod
    def _exon_keys(location):
        return {(int(p.start), int(p.end), p.strand) for p in getattr(location, "parts", [location])}

    @staticmethod
    def _exon_str(key):
        start, end, strand = key
        loc = f"{start + 1}..{end}"
        return f"complement({loc})" if strand == -1 else loc

    def validate(self, record, context):
        results = []
        if record.id == "COMMON":
            return results

        feats = []
        for f_type in ("CDS", "mRNA"):
            for feature in self.get_features(record, f_type):
                lts = feature.qualifiers.get("locus_tag", [])
                if feature.location is None or not lts or "trans_splicing" in feature.qualifiers:
                    continue
                feats.append((feature, lts[0].strip()))
        if len(feats) < 2:
            return results

        # exon → それを持つ feature の番号。同じ exon を持つ feature を union-find でつなぐ
        owners = defaultdict(list)
        for i, (feature, _) in enumerate(feats):
            for key in self._exon_keys(feature.location):
                owners[key].append(i)
        parent = list(range(len(feats)))

        def find(x):
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        for idx in owners.values():
            for j in idx[1:]:
                parent[find(j)] = find(idx[0])

        groups = defaultdict(list)
        for i in range(len(feats)):
            groups[find(i)].append(i)
        # 異なる locus_tag の間で共有している exon（メッセージに 1 つ示す）。座標順で最初のもの
        shared_by_group = {}
        for key in sorted(owners, key=lambda k: (k[0], k[1])):
            idx = owners[key]
            if len({feats[i][1] for i in idx}) > 1:
                shared_by_group.setdefault(find(idx[0]), key)

        for root, members in groups.items():
            lts = sorted({feats[i][1] for i in members})
            if len(lts) < 2:
                continue
            members.sort(key=lambda i: (getattr(feats[i][0], "line_number", None) or 0, i))
            listed = [f"{feats[i][0].type} line {getattr(feats[i][0], 'line_number', '?')}: {feats[i][1]}"
                      for i in members[:self.MAX_LISTED]]
            if len(members) > self.MAX_LISTED:
                listed.append(f"and {len(members) - self.MAX_LISTED} more")
            # 異なる locus_tag どうしが直接共有していなくても（A-B と B-C で A≠C など）セットはできるので、
            # その場合は同じ locus_tag 内の共有 exon は示さず、feature の一覧だけにする
            shared = shared_by_group.get(root)
            shared_part = f"shared exon: {self._exon_str(shared)}, " if shared else ""
            first = feats[members[0]][0]
            results.append(self.feature_result(
                record, first,
                f"CDS and mRNA features sharing an identical exon have different locus_tag values; "
                f"they may belong to the same gene: locus_tag:{', '.join(lts)} "
                f"({shared_part}{', '.join(listed)})",
                level="warning", qualifier="locus_tag"))
        return results


class ANN2555(BaseRule):
    rule_id = "ANN2555"
    alternate_id = "SVP0200"
    target = "feature"
    description = "The number of CDS (or misc_feature) features and mRNA features with the same locus_tag should be the same."
    requires_rdb = False

    def validate(self, record, context):
        results = []
        counts_by_locus = defaultdict(lambda: {"CDS": 0, "mRNA": 0})
        
        for feature in self.get_features(record, "mRNA"):
            for locus_tag in feature.qualifiers.get("locus_tag", []):
                counts_by_locus[locus_tag]["mRNA"] += 1
                
        for feature in self.get_features(record, "CDS"):
            for locus_tag in feature.qualifiers.get("locus_tag", []):
                counts_by_locus[locus_tag]["CDS"] += 1
                
        for feature in self.get_features(record, "misc_feature"):
            for locus_tag in feature.qualifiers.get("locus_tag", []):
                counts_by_locus[locus_tag]["CDS"] += 1
                    
        for locus_tag, counts in counts_by_locus.items():
            if counts["CDS"] > 0 and counts["mRNA"] > 0 and counts["CDS"] != counts["mRNA"]:
                msg = f"{self.description} (locus_tag: '{locus_tag}', CDS/misc_feature count: {counts['CDS']}, mRNA count: {counts['mRNA']})"
                
                results.append(self.format_result(
                    entry_id=record.id, message=msg, level="warning", qualifier="locus_tag"
                ))
        return results


class ANN2556(BaseRule):
    rule_id = "ANN2556"
    alternate_id = ""
    target = "feature"
    # 双方向: mRNA/CDS のどちらか一方だけに存在するエクソン（＝他方が intron として読み飛ばす領域）を検出。
    description = "An exon of the mRNA or CDS is not present in the paired feature."
    requires_rdb = False
    is_file_level = False

    @staticmethod
    def _exons(location):
        """location（join なら CompoundLocation）から (start, end) 半開区間のリストを昇順・マージして返す。
        座標は絶対値（complement でも part.start < part.end）。<`/`>` の部分長は int() で座標のみ取得。"""
        if not location:
            return []
        parts = getattr(location, "parts", [location])
        ivs = sorted((int(p.start), int(p.end)) for p in parts)
        merged = []
        for s, e in ivs:
            if merged and s <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], e))
            else:
                merged.append((s, e))
        return merged

    @staticmethod
    def _clip(intervals, lo, hi):
        """各区間を [lo, hi) で切り取る（範囲外は捨てる）。"""
        out = []
        for s, e in intervals:
            ns, ne = max(s, lo), min(e, hi)
            if ns < ne:
                out.append((ns, ne))
        return out

    @staticmethod
    def _subtract(a, b):
        """a - b（いずれも昇順・マージ済み半開区間）。a から b に覆われた部分を除いた区間を返す。"""
        out = []
        for s, e in a:
            cur = s
            for bs, be in b:
                if be <= cur or bs >= e:
                    continue
                if bs > cur:
                    out.append((cur, min(bs, e)))
                cur = max(cur, be)
                if cur >= e:
                    break
            if cur < e:
                out.append((cur, e))
        return out

    @staticmethod
    def _introns(exs):
        """エクソン（昇順・マージ済み半開区間）列から intron（隣接エクソン間の junction）を返す。
        intron = (上流エクソンの end, 下流エクソンの start)。末端エクソンの外側境界（UTR/部分長）は
        intron を作らないため、intron 集合の比較は末端差を自動的に無視する。"""
        return [(exs[i][1], exs[i + 1][0]) for i in range(len(exs) - 1)]

    _TID_RE = re.compile(r"(?:submitter_)?transcript_id\s*[:=]\s*([^\s,;]+)")

    # ribosomal_slippage / trans_splicing を持つ feature は本チェックの対象外。
    # これらの生物学的イベントでは mRNA と CDS で exon が一致しないことがあるため。
    _SKIP_QUALIFIERS = ("ribosomal_slippage", "trans_splicing")

    def _has_splice_exception(self, feature):
        """ribosomal_slippage / trans_splicing を持つなら True（ANN2556 の対象外）。"""
        return any(q in feature.qualifiers for q in self._SKIP_QUALIFIERS)

    def _transcript_id(self, feature):
        """feature の transcript_id を返す（無ければ None）。
        - qualifier `transcript_id` があればそれを優先。
        - 無ければ note の `submitter_transcript_id: X` / `transcript_id: X` を拾う
          （note は "submitter_gene_id: g1, submitter_transcript_id: g1.t1" のように複合のこともある）。"""
        tids = feature.qualifiers.get("transcript_id", [])
        if tids:
            return tids[0].strip()
        for note in feature.qualifiers.get("note", []):
            m = self._TID_RE.search(note)
            if m:
                return m.group(1)
        return None

    def _pair_diff(self, cds_ex, mrna_ex):
        """mRNA と CDS を intron で突き合わせ、(mRNA-only 領域, CDS-only 領域) を返す。
        - 共通 intron が無ければ ([], []) を返す（window を張れないため判定不能）。
        - 比較 window = 「最初の共通 intron 〜 最後の共通 intron」の座標範囲 [lo, hi]。
          範囲外（末端側）は無視（末端エクソンの外側境界差を誤検出しない）。
        - window 内の exon coverage 差分を exon 領域として返す（判定は intron ベース／表示は exon ベース）:
            mRNA-only = mRNA が覆い CDS が覆わない領域（CDS が intron として読み飛ばす mRNA エクソン）
            CDS-only  = CDS が覆い mRNA が覆わない領域（mRNA が intron として読み飛ばす CDS エクソン）"""
        ci = set(self._introns(cds_ex))
        mi = set(self._introns(mrna_ex))
        common = ci & mi
        if not common:
            return [], []
        lo = min(d for d, a in common)   # 最初の共通 intron の donor
        hi = max(a for d, a in common)   # 最後の共通 intron の acceptor
        m_clip = self._clip(mrna_ex, lo, hi)
        c_clip = self._clip(cds_ex, lo, hi)
        mrna_only = self._subtract(m_clip, c_clip)
        cds_only = self._subtract(c_clip, m_clip)
        return mrna_only, cds_only

    def _pick_mrna(self, cds, mrnas):
        """CDS に対応する mRNA を1本返す（決まらなければ None）。
        - mRNA が1本だけなら 1:1 とみなしそれを使う。
        - 複数なら transcript_id（submitter_transcript_id/transcript_id）で一意に一致する mRNA のみ採用。
          transcript_id が無い／一意に決まらない場合はスキップ（intron 一致度での推測はしない）。"""
        if len(mrnas) == 1:
            return mrnas[0]
        tid = self._transcript_id(cds)
        if not tid:
            return None
        matches = [m for m in mrnas if self._transcript_id(m) == tid]
        return matches[0] if len(matches) == 1 else None

    def validate(self, record, context):
        results = []
        if record.id == "COMMON":
            return results

        # locus_tag ごとに mRNA / CDS を集める
        mrna_by_lt = defaultdict(list)
        cds_by_lt = defaultdict(list)
        for feature in self.get_features(record, "mRNA"):
            for lt in feature.qualifiers.get("locus_tag", []):
                mrna_by_lt[lt].append(feature)
        for feature in self.get_features(record, "CDS"):
            for lt in feature.qualifiers.get("locus_tag", []):
                cds_by_lt[lt].append(feature)

        # CDS ごとに対応 mRNA を決めてペア判定する。
        # 1:1 はそのまま。複数（選択的スプライシング）は transcript_id で一意に一致する mRNA のみ対象。
        for lt, cdss in cds_by_lt.items():
            mrnas = [m for m in mrna_by_lt.get(lt, []) if m.location]
            if not mrnas:
                continue  # 片側（CDS のみ）はスキップ
            for cds in cdss:
                if not cds.location:
                    continue
                cds_ex = self._exons(cds.location)
                if len(cds_ex) < 2:
                    continue  # intron が無い（単一エクソン）CDS は対象外

                if self._has_splice_exception(cds):
                    continue  # CDS が ribosomal_slippage/trans_splicing → 対象外

                mrna = self._pick_mrna(cds, mrnas)
                if mrna is None:
                    continue
                if self._has_splice_exception(mrna):
                    continue  # ペア mRNA が ribosomal_slippage/trans_splicing → 対象外
                mrna_ex = self._exons(mrna.location)
                if len(mrna_ex) < 2:
                    continue
                mrna_only, cds_only = self._pair_diff(cds_ex, mrna_ex)

                # 表示は exon ベース。1-based 閉区間表記（例 29985799..29986026）で昇順列挙。
                if mrna_only:
                    regions = ", ".join(f"{s + 1}..{e}" for s, e in mrna_only)
                    results.append(self.feature_result(
                        record, mrna,
                        f"mRNA exon is not present in the paired CDS: locus_tag:{lt} (Found: {regions})",
                        level="warning"))
                if cds_only:
                    regions = ", ".join(f"{s + 1}..{e}" for s, e in cds_only)
                    results.append(self.feature_result(
                        record, cds,
                        f"CDS exon is not present in the paired mRNA: locus_tag:{lt} (Found: {regions})",
                        level="warning"))

        return results


class ANN2560(BaseRule):
    rule_id = "ANN2560"
    alternate_id = "BLP0102"
    target = "feature"
    description = "Invalid chromosome name."
    requires_rdb = False
    is_file_level = True
    
    _valid_start_pattern = re.compile(r'^[A-Za-z0-9]')
    _zero_only_pattern = re.compile(r'^0+$')

    def validate_file(self, records, context, ann_path=None, seq_path=None):
        results = []
        ng_tax_strings = set()
        
        for record in records.values():
            for feature in self.get_features(record, "source"):
                for org in feature.qualifiers.get("organism", []):
                    org_clean = org.strip().lower()
                    if not org_clean: continue
                    ng_tax_strings.add(org_clean)
                    parts = org_clean.split()
                    if len(parts) >= 1: ng_tax_strings.add(parts[0])
                    if len(parts) >= 2: ng_tax_strings.add(parts[1])

        ng_contains = ["plasmid", "chromosome", "linkage group", "chr", "chrm", "chrom", "linkage-group", "linkage_group"]
        ng_exacts = {"un", "unk", "unknown", "na"}

        for entry_id, record in records.items():
            for feature in self.get_features(record):
                for val in feature.qualifiers.get("chromosome", []):
                    errors = []
                    v_lower = val.lower()
                    if not val: errors.append("must not be empty")
                    else:
                        if not self._valid_start_pattern.match(val): errors.append("must begin with a letter or number")
                        if len(val) > ENTRY_NAME_MAX_LENGTH: errors.append("must not be longer than 32 characters")
                        if '\t' in val: errors.append("must not contain <tab>")
                        for ng_c in ng_contains:
                            if ng_c in v_lower:
                                errors.append(f"must not contain '{ng_c}'")
                                break
                        if v_lower in ng_exacts: errors.append(f"'{val}' is not allowed")
                        if self._zero_only_pattern.match(val): errors.append("characters consisting only of 0 are not allowed")
                        for tax_str in ng_tax_strings:
                            if tax_str in v_lower:
                                errors.append(f"must not contain taxname/genus/species '{tax_str}'")
                                break

                    if errors:
                        msg = f"{self.description} '{val}' ({', '.join(errors)})"
                        res = self.feature_result(record, feature, msg, level="warning", qualifier="chromosome", entry=entry_id)
                        results.append(res)
                        
        return results
        
class ANN2570(BaseRule):
    rule_id = "ANN2570"
    alternate_id = "BLP0103"
    target = "feature"
    description = "Invalid plasmid name."
    requires_rdb = False
    is_file_level = True

    def validate_file(self, records, context, ann_path=None, seq_path=None):
        results = []
        for entry_id, record in records.items():
            for feature in self.get_features(record):
                for val in feature.qualifiers.get("plasmid", []):
                    warnings = []
                    v_lower = val.lower()
                    if not val: warnings.append("must not be empty")
                    else:
                        if v_lower == "plasmid": warnings.append("'plasmid' is not allowed")
                        # "plasmid pEC332_01" のような接頭辞付きも検出する（CONST-1142）。大文字小文字は区別しない。
                        # 値そのものが "megaplasmid" の場合は下の 'p' 始まり検査と同様に許容する。
                        elif "plasmid" in v_lower and v_lower != "megaplasmid":
                            warnings.append("must not contain 'plasmid'")
                        if "/" in val: warnings.append("must not contain a slash ('/')")
                        if not val.startswith("p") and v_lower != "megaplasmid":
                            warnings.append("should start with lowercase 'p'")

                    if warnings:
                        msg = f"{self.description} '{val}' ({', '.join(warnings)})"
                        res = self.feature_result(record, feature, msg, level="warning", qualifier="plasmid", entry=entry_id)
                        results.append(res)
        return results

class ANN2575(BaseRule):
    """ファイル内で /chromosome・/plasmid の名前が重複していないかを調べる（CONST-1142）。

    アセンブリ登録の chromosome.txt では chromosome 名と plasmid 名が同じ列
    （CHROMOSOME_NAME）に並び、名前が重複すると登録エラーになる。そのため
    chromosome と plasmid を 1 つの名前空間として扱い、どちらの qualifier 同士でも
    （chromosome "1" と plasmid "1" のように種類をまたいでも）重複とみなす。
    - 比較は前後の空白を除いた値の完全一致（大文字小文字は区別する）。
    - 判定単位は 1 つの ann ファイル。COMMON テンプレート（source 1..E）から全 entry へ
      複製された source（from_common）は、ファイル上の記載が 1 か所なので数えない。
    - 同じ entry 内で同じ値が複数回出ても 1 回と数える（1 source 内の複数記載は ANN3190 の対象）。
    - 重複した値を持つ source それぞれに warning を出し、相手の entry をメッセージに示す。
    """
    rule_id = "ANN2575"
    alternate_id = "V200"
    target = "feature"
    description = "Duplicate chromosome or plasmid names within the submission."
    requires_rdb = False
    is_file_level = True

    _target_qualifiers = ("chromosome", "plasmid")

    def validate_file(self, records, context, ann_path=None, seq_path=None):
        results = []
        # 名前 -> [(record, feature, qualifier名), ...]（出現順）
        name_registry = {}

        for entry_id, record in records.items():
            if entry_id == "COMMON":
                continue
            seen_in_entry = set()
            for feature in self.get_features(record, "source"):
                if getattr(feature, "from_common", False):
                    continue
                for q_name in self._target_qualifiers:
                    for raw_value in feature.qualifiers.get(q_name, []):
                        name = (raw_value or "").strip()
                        if not name or name in seen_in_entry:
                            continue
                        seen_in_entry.add(name)
                        name_registry.setdefault(name, []).append((record, feature, q_name))

        for name, occurrences in name_registry.items():
            if len(occurrences) < 2:
                continue
            for record, feature, q_name in occurrences:
                others = [r.id for r, _f, _q in occurrences if r is not record]
                msg = f"{self.description} ('{name}' is also used in {', '.join(others)})"
                results.append(self.feature_result(record, feature, msg, level="warning", qualifier=q_name))

        return results


class ANN2580(BaseRule):
    rule_id = "ANN2580"
    alternate_id = "SVP0100"
    target = "feature"
    description = "Partial rRNA feature annotated by DFAST."
    requires_rdb = False

    def validate(self, record, context):
        results = []
        for feature in self.get_features(record, "rRNA"):
            aligned_qualifier = None
            for qual_name, values in feature.qualifiers.items():
                for val in values:
                    if "aligned only" in val:
                        aligned_qualifier = qual_name
                        break
                if aligned_qualifier: break
            
            if aligned_qualifier:
                loc_str = str(feature.location)
                if "<" not in loc_str and ">" not in loc_str:
                    results.append(self.feature_result(
                        record, feature, self.description, level="warning", qualifier=aligned_qualifier
                    ))
        return results

class ANN2590(BaseRule):
    rule_id = "ANN2590"
    alternate_id = "CMC0300"
    target = "feature"
    description = "Complement CDS/mRNA/tRNA/rRNA features in TSA."
    requires_rdb = False

    def validate(self, record, context):
        results = []
        
        if not context.is_tsa and "TSA" not in context.active_divisions:
            return results

        target_types = ["CDS", "mRNA", "tRNA", "rRNA"]
        for f_type in target_types:
            for feature in self.get_features(record, f_type):
                loc_str = getattr(feature, "original_location", "")
                if "complement" in loc_str:
                    results.append(self.feature_result(record, feature, self.description, level="warning"))
        return results

class ANN2594(BaseRule):
    rule_id = "ANN2594"
    alternate_id = "V200"
    target = "feature"
    description = "Multiple CDS features are not permitted in TSA entries."
    requires_rdb = False
    is_file_level = True

    def validate_file(self, records, context, ann_path=None, seq_path=None):
        results = []
        
        if not context.is_tsa:
            return results
            
        for entry_id, record in records.items():
            if entry_id == "COMMON":
                continue
                
            cds_features = self.get_features(record, "CDS")
            
            if len(cds_features) > 1:
                results.append(self.format_result(
                    entry_id=entry_id, 
                    message=self.description, 
                    level="error",
                    feature_type="CDS"
                ))
                
        return results
        
        
class ANN2600(BaseRule):
    rule_id = "ANN2600"
    alternate_id = "SEQ0160"
    target = "feature"
    description = "Unexpected rRNA length."
    requires_rdb = False

    def validate(self, record, context):
        results = []
        # JSONから rRNA の長さルールのリストを取得
        rules = context.ddbj_dict.get("features", {}).get("rRNA", {}).get("expected_sequence_lengths", [])
        
        if not rules:
            return results

        for feature in self.get_features(record, "rRNA"):
            # location を読めなかった feature（ANN2020 で報告済み、location=None）は長さを測れないので飛ばす
            if feature.location is None:
                continue
            loc_str = getattr(feature, 'original_location', str(feature.location))
            # 不完全なLocationは長さチェックをスキップ
            if "<" in loc_str or ">" in loc_str:
                continue

            products = feature.qualifiers.get("product", [])
            product_str = " ".join(products)

            for rule in rules:
                target_product = rule.get("product")
                if not target_product:
                    continue
                # サブタイプ名は単語境界で照合する（部分文字列一致だと "25S" が "5S" に誤マッチするため）。
                # 直前が数字・小数点でなく、直後が数字でないことを要求する（例: "25S"/"5.8S" は "5S" に一致しない）。
                pattern = rf"(?<![0-9.]){re.escape(target_product)}(?![0-9])"
                # product に "16S" などが含まれているか判定
                if re.search(pattern, product_str):
                    bounds = rule.get("bounds", {})
                    min_len = bounds.get("min")
                    max_len = bounds.get("max")
                    length = len(feature.location)

                    if (min_len is not None and length < min_len) or \
                       (max_len is not None and length > max_len):
                        msg = f"{self.description} ({target_product}: {length} bp, expected: {min_len}-{max_len} bp)"
                        results.append(self.feature_result(record, feature, msg, level="warning"))
                    
                    # 一致するサブタイプが見つかったら、他のルールはチェックせずに抜ける
                    break 

        return results


class ANN2610(BaseRule):
    rule_id = "ANN2610"
    alternate_id = "SEQ0161"
    target = "feature"
    description = "Unexpected tRNA length."
    requires_rdb = False

    def validate(self, record, context):
        results = []
        rules = context.ddbj_dict.get("features", {}).get("tRNA", {}).get("expected_sequence_lengths", [])
        if not rules:
            return results
        
        # tRNA は条件なしで全体適用のため、リストの最初の要素を取得
        bounds = rules[0].get("bounds", {})
        min_len = bounds.get("min")
        max_len = bounds.get("max")

        for feature in self.get_features(record, "tRNA"):
            # location を読めなかった feature（ANN2020 で報告済み、location=None）は長さを測れないので飛ばす
            if feature.location is None:
                continue
            length = len(feature.location)
            if (min_len is not None and length < min_len) or (max_len is not None and length > max_len):
                msg = f"{self.description} ({length} bp, expected: {min_len}-{max_len} bp)"
                results.append(self.feature_result(record, feature, msg, level="warning"))
        
        return results


class ANN2620(BaseRule):
    rule_id = "ANN2620"
    alternate_id = "SEQ0162"
    target = "feature"
    description = "Unexpected tmRNA length."
    requires_rdb = False

    def validate(self, record, context):
        results = []
        rules = context.ddbj_dict.get("features", {}).get("tmRNA", {}).get("expected_sequence_lengths", [])
        if not rules:
            return results
            
        bounds = rules[0].get("bounds", {})
        min_len = bounds.get("min")
        max_len = bounds.get("max")

        for feature in self.get_features(record, "tmRNA"):
            # location を読めなかった feature（ANN2020 で報告済み、location=None）は長さを測れないので飛ばす
            if feature.location is None:
                continue
            length = len(feature.location)
            if (min_len is not None and length < min_len) or (max_len is not None and length > max_len):
                msg = f"{self.description} ({length} bp, expected: {min_len}-{max_len} bp)"
                results.append(self.feature_result(record, feature, msg, level="warning"))
        
        return results


class ANN2625(BaseRule):
    rule_id = "ANN2625"
    alternate_id = "GENBANK_SHORT_LNCRNA"
    target = "ncRNA"
    description = "Unexpected lncRNA length."
    requires_rdb = False

    def validate(self, record, context):
        results = []
        rules = context.ddbj_dict.get("features", {}).get("ncRNA", {}).get("expected_sequence_lengths", [])
        
        # lncRNA 向けのルールを JSON から特定する
        lncrna_rule = next((r for r in rules if r.get("if_qualifier") == "ncRNA_class" and r.get("has_value") == "lncRNA"), None)
        if not lncrna_rule:
            return results

        bounds = lncrna_rule.get("bounds", {})
        min_len = bounds.get("min")

        for feature in self.get_features(record, "ncRNA"):
            ncrna_classes = feature.qualifiers.get("ncRNA_class", [])
            
            if "lncRNA" in ncrna_classes:
                if not feature.location:
                    continue
                    
                length = len(feature.location)
                
                # min_len を下回る場合に警告
                if min_len is not None and length < min_len:
                    # JSONの min_len から -1 して、メッセージ用の ">200" を動的に生成
                    msg = f"{self.description} ({length} bp, expected: >{min_len - 1} bp)"
                    results.append(self.feature_result(record, feature, msg, level="warning"))
                    
        return results
        
        
class ANN2660(BaseRule):
    rule_id = "ANN2660"
    # 新規では止める（キュレータが確認する）が、古いエントリ（TSM の更新）には有るので ignore できる（2026-12-22）
    alternate_id = "JP0026"
    target = "feature"
    description = "[#FEATURE NAME] feature cannot be used."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        prohibited = set(context.ddbj_dict.get("prohibited_features", []))
        
        for feature in self.get_features(record):
            if feature.type in prohibited:
                msg = f"'{feature.type}' feature cannot be used."
                results.append(self.feature_result(record, feature, msg, level="error"))
        return results

class ANN2661(BaseRule):
    rule_id = "ANN2661"
    internal_ignore = False  # 表の Internal ignore: false（公開を止める error）
    alternate_id = "JP0026"
    target = "feature"
    description = "[#FEATURE NAME] feature is not defined."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []        
        defined_features = set(context.ddbj_dict.get("features", {}).keys())
        
        for feature in self.get_features(record):
            # 未定義のフィーチャー名が使われている場合
            if feature.type not in defined_features:
                msg = f"'{feature.type}' feature is not defined."
                results.append(self.feature_result(record, feature, msg, level="error"))
        return results
        
class ANN2670(BaseRule):
    rule_id = "ANN2670"
    alternate_id = "JP0167"
    target = "feature"
    description = "The [{name}] {type} exists."
    requires_rdb = False

    def validate(self, record, context):
        results = []
        discouraged_features = set(context.ddbj_dict.get("discouraged_features", []))
        discouraged_qualifiers = set(context.ddbj_dict.get("discouraged_qualifiers", []))
        
        for feature in self.get_features(record):
            f_type = feature.type
            
            if f_type in discouraged_features:
                msg = f"The '{f_type}' feature exists."
                res = self.feature_result(record, feature, msg, level="info", target="feature", rule=self.rule_id)
                results.append(res)
                
            for q_name in feature.qualifiers:
                if q_name in discouraged_qualifiers:
                    msg = f"The '{q_name}' qualifier exists."
                    res = self.feature_result(record, feature, msg, level="info", qualifier=q_name, target="qualifier", rule=self.rule_id)
                    results.append(res)
                    
        return results
        
        
class ANN2680(BaseRule):
    rule_id = "ANN2680"
    alternate_id = "JP0080"
    target = "feature"
    description = "Identical {f_type} feature and location."
    requires_rdb = False

    # 同じ遺伝子の isoform（複数の mRNA）で共有されうる feature。
    # locus_tag（無ければ /gene）が同じものどうしの重複は当然なので出さない（2026-11-10）。
    # それ以外（mRNA, gene, rRNA 等）は同じ遺伝子でも重複はありえないので常に出す。
    ISOFORM_SHARED_TYPES = {"5'UTR", "3'UTR", "CDS", "exon", "intron"}

    @staticmethod
    def _gene_ids(feature):
        """(locus_tag, gene) を返す。無い方は None。"""
        q = feature.qualifiers
        lt = q.get("locus_tag", [""])[0].strip() or None
        gene = q.get("gene", [""])[0].strip() or None
        return lt, gene

    @classmethod
    def _same_gene(cls, a, b):
        """a と b が同じ遺伝子に属すると言えるなら True。

        両方に locus_tag があれば locus_tag で決める（違えば別遺伝子＝本当の重複の可能性があるので対象）。
        locus_tag で決められないときは、両方にある /gene で決める。どちらも無ければ判定できない（False）。
        """
        lt_a, gene_a = cls._gene_ids(a)
        lt_b, gene_b = cls._gene_ids(b)
        if lt_a and lt_b:
            return lt_a == lt_b
        if gene_a and gene_b:
            return gene_a == gene_b
        return False

    @classmethod
    def _id_note(cls, a, b):
        """メッセージに添える locus_tag / gene（両方にあって値が違うときだけ）。"""
        lt_a, gene_a = cls._gene_ids(a)
        lt_b, gene_b = cls._gene_ids(b)
        if lt_a and lt_b:
            return f", locus_tag: '{lt_a}' and '{lt_b}'" if lt_a != lt_b else ""
        if gene_a and gene_b and gene_a != gene_b:
            return f", gene: '{gene_a}' and '{gene_b}'"
        return ""

    def validate(self, record, context):
        results = []
        if record.id == "COMMON":
            return results

        # (type, location) -> それまでに出た feature（行順）
        seen_features = defaultdict(list)

        for feature in self.get_features(record):
            f_type = feature.type
            loc_str = getattr(feature, 'original_location', "")

            if not loc_str:
                continue

            earlier = seen_features[(f_type, loc_str)]
            if earlier:
                if f_type in self.ISOFORM_SHARED_TYPES:
                    # 同じ遺伝子の feature と重なっているだけなら isoform の共有。異なる（または判定できない）相手を探す
                    others = [e for e in earlier if not self._same_gene(e, feature)]
                else:
                    others = earlier
                if others:
                    first = others[0]
                    first_line = getattr(first, 'line_number', None)
                    msg = (f"Identical {f_type} feature and location: same as the {f_type} at line {first_line}. "
                           f"(location: {loc_str}{self._id_note(first, feature)})")
                    results.append(self.feature_result(record, feature, msg, level="warning"))
            earlier.append(feature)

        return results


class ANTICODON_VALIDATOR(BaseRule):
    rule_id = "ANTICODON_MASTER"
    target = "anticodon"
    description = "Validate anticodon qualifier values (aa, seq, pos, range, translation)."
    requires_rdb = False
    is_file_level = False

    def __init__(self, cv_terms=None, tax_data=None):
        self.extract_pattern = re.compile(
            r'^\(\s*pos:(.+?)\s*,\s*aa:([a-zA-Z]+)(?:\s*,\s*seq:([a-zA-Z]+))?\s*\)$'
        )
        # 下の ANN2720 で使われている seq_pattern もここで定義しておく
        self.seq_pattern = re.compile(r'^[acgt]{3}$')
        
    def validate(self, record, context):
        results = []
        # tRNA が無ければ、下の表をエントリごとに作らない
        if not self.get_features(record, "tRNA"):
            return results

        transl_table_id = get_expected_transl_table(record, context.tax_data) or 1
        
        amino_acids = context.cv_terms.get("amino_acids", {}) if context.cv_terms else {}
        aa_lower_map = {k.lower(): k for k in amino_acids.keys()}
        code_to_aa = {v.get("code"): k for k, v in amino_acids.items() if v.get("code")}
        code_to_aa["*"] = "Ter"
        code_to_aa["X"] = "Xaa"

        for feature in self.get_features(record, "tRNA"):
            # location を読めなかった feature（ANN2020 で報告済み、location=None）は配列を取り出せないので飛ばす
            if "anticodon" in feature.qualifiers and feature.location is not None:
                trna_seq = feature.extract(record.seq)
                trna_len = len(trna_seq)

                for val in feature.qualifiers["anticodon"]:
                    val_str = str(val)

                    match = self.extract_pattern.match(val_str)
                    if not match:
                        continue

                    # seq_str は None になる可能性がある
                    pos_str, aa_str, seq_str = match.groups()

                    # --- ANN2710: アミノ酸の検証 ---
                    # CV と照合。完全一致なら OK。大文字小文字のみ異なる場合は誤記として error を出し、
                    # 正しい case へ autofix で正す（翻訳モジュールの case-insensitive 解釈と整合させるため）。
                    # どちらにも一致しなければ無効としてエラー（autofix なし）。
                    is_aa_valid = True
                    if aa_str not in amino_acids:
                        correct_aa = aa_lower_map.get(aa_str.lower())
                        if correct_aa:
                            new_val = val_str.replace(f"aa:{aa_str}", f"aa:{correct_aa}", 1)
                            msg = f"Invalid 'aa' value in the anticodon qualifier. Check character case (Expected: '{correct_aa}', Found: '{aa_str}')."
                            res = self.feature_result(record, feature, msg, level="error", qualifier="anticodon", rule="ANN2710")
                            res["autofix"] = True
                            res["fix_target"] = "qualifier"
                            res["old_value"] = val_str
                            res["new_value"] = new_val
                            results.append(res)
                            aa_str = correct_aa  # 下流の翻訳チェック (ANN2715) は正しい case で行う
                        else:
                            msg = f"Invalid 'aa' value in the anticodon qualifier. It must be a valid amino acid abbreviation. (Found: '{aa_str}')"
                            res = self.feature_result(record, feature, msg, level="error", qualifier="anticodon", rule="ANN2710")
                            results.append(res)
                            is_aa_valid = False

                    # --- ANN2730, ANN2740: pos のパースと範囲検証 ---
                    anticodon_loc = None
                    try:
                        # seq_length は元のゲノム長を渡す
                        anticodon_loc = _parse_location_string(pos_str, seq_length=len(record.seq))
                        
                        if anticodon_loc:
                            def get_bounds(loc):
                                if hasattr(loc, 'parts'):
                                    starts = [int(p.start) for p in loc.parts]
                                    ends = [int(p.end) for p in loc.parts]
                                    return min(starts), max(ends)
                                return int(loc.start), int(loc.end)

                            a_min, a_max = get_bounds(anticodon_loc)

                            # 絶対座標同士で比較する (0 や trna_len との比較はNG)
                            parent_start = int(feature.location.start)
                            parent_end = int(feature.location.end)
                            
                            if a_min < parent_start or a_max > parent_end:
                                msg = "The anticodon location is out of the parent tRNA feature range."
                                res = self.feature_result(record, feature, msg, level="error", qualifier="anticodon", rule="ANN2740")
                                results.append(res)
                                anticodon_loc = None 
                                
                    except (Exception):
                        msg = "Invalid 'pos' value in the anticodon qualifier. Could not parse as a valid location."
                        res = self.feature_result(record, feature, msg, level="error", qualifier="anticodon", rule="ANN2730")
                        results.append(res)

                    # --- posから実際の配列を切り出す ---
                    is_seq_valid = True
                    actual_seq_str = None
                    
                    if anticodon_loc:
                        # 切り出し済みの trna_seq ではなく、大元のゲノム record.seq から切り出す
                        actual_ac_seq = anticodon_loc.extract(record.seq)
                        actual_seq_str = str(actual_ac_seq).lower()
                        
                    # --- ANN2720: seq が明記されている場合のみ検証 ---
                    if seq_str is not None:
                        if not self.seq_pattern.match(seq_str):
                            msg = "Invalid 'seq' value in the anticodon qualifier. It must be exactly 3 lowercase nucleotides (a, c, g, t)."
                            res = self.feature_result(record, feature, msg, level="error", qualifier="anticodon", rule="ANN2720")
                            results.append(res)
                            is_seq_valid = False
                            
                        elif actual_seq_str and actual_seq_str != seq_str:
                            msg = f"Invalid 'seq' value in the anticodon qualifier. It must be 3 nucleotides and match the corresponding tRNA bases. (Expected bases at pos: '{actual_seq_str}', Found: '{seq_str}')"
                            res = self.feature_result(record, feature, msg, level="error", qualifier="anticodon", rule="ANN2720")
                            results.append(res)
                            is_seq_valid = False

                    # --- ANN2715: アミノ酸翻訳チェック ---
                    if is_seq_valid and is_aa_valid:
                        # seq があればそれを、無ければ pos から切り出した配列を使う
                        target_seq = seq_str if seq_str else actual_seq_str
                        
                        if target_seq and len(target_seq) == 3:
                            try:
                                codon_seq = Seq(target_seq).reverse_complement()
                                translated_aa_code = str(codon_seq.translate(table=transl_table_id))
                                expected_aa_code = amino_acids[aa_str].get('code')
                                
                                if translated_aa_code != expected_aa_code:
                                    translated_aa_3letter = code_to_aa.get(translated_aa_code, translated_aa_code)
                                    
                                    msg = f"The translated amino acid from the anticodon sequence does not match the 'aa' value. (Value: '{aa_str}', Translated: '{translated_aa_3letter}')"
                                    res = self.feature_result(record, feature, msg, level="warning", qualifier="anticodon", rule="ANN2715")
                                    results.append(res)
                            except Exception as e:
                                logger.debug(f"Failed to check anticodon translation: {e}", exc_info=True)

        return results


class ANN2750(BaseRule):
    rule_id = "ANN2750"
    target = "tRNA"
    description = "The strand of the 'anticodon' base position (pos) mismatch with the tRNA feature. Both must be on the same strand."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        if record.id == "COMMON":
            return results

        seq_len = len(record.seq)

        for feature in self.get_features(record, "tRNA"):
            loc = feature.location
            if not loc:
                continue

            anticodons = feature.qualifiers.get("anticodon", [])
            if not anticodons:
                continue

            parent_strand = loc.strand if loc.strand is not None else 1
            loc_str = getattr(feature, 'original_location', str(loc))

            for ac_val in anticodons:
                m = POS_PATTERN.search(ac_val)
                if not m:
                    continue
                
                pos_str = m.group(1).strip()
                try:
                    pos_loc = _parse_location_string(pos_str, seq_length=seq_len)
                    if not pos_loc:
                        continue
                    
                    pos_strand = pos_loc.strand if pos_loc.strand is not None else 1
                    
                    if parent_strand != pos_strand:
                        msg = f"{self.description} (tRNA location: '{loc_str}', anticodon pos: '{pos_str}')"
                        res = self.feature_result(record, feature, msg, level="error", qualifier="anticodon", target=self.target)
                        results.append(res)
                except Exception as e:
                    logger.debug(f"Failed to check anticodon strand consistency: {e}", exc_info=True)

        return results


class ANN3020(BaseRule):
    rule_id = "ANN3020"
    alternate_id = "JP0027"
    target = "qualifier"
    description = "[#QUALIFIER NAME] qualifier cannot be used."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        prohibited = set(context.ddbj_dict.get("prohibited_qualifiers", []))
        
        for feature in self.get_features(record):
            for q_name in feature.qualifiers:
                if q_name in prohibited:
                    msg = f"'{q_name}' qualifier cannot be used."
                    res = self.feature_result(record, feature, msg, level="error", qualifier=q_name, target=feature.type)
                    results.append(res)
        return results

class ANN3021(BaseRule):
    rule_id = "ANN3021"
    internal_ignore = False  # 表の Internal ignore: false（公開を止める error）
    alternate_id = "JP0167"
    target = "qualifier"
    description = "[#QUALIFIER NAME] qualifier is not defined."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []        
        defined_qualifiers = set(context.ddbj_dict.get("qualifiers", {}).keys())
        
        for feature in self.get_features(record):
            for q_name in feature.qualifiers:
                # 未定義のQualifier名が使われている場合
                if q_name not in defined_qualifiers:
                    msg = f"'{q_name}' qualifier is not defined."
                    res = self.feature_result(record, feature, msg, level="error", qualifier=q_name, target=feature.type)
                    # target を feature.type に上書き
                    results.append(res)
        return results

class ANN3170(BaseRule):
    rule_id = "ANN3170"
    alternate_id = "JP0085"
    target = "qualifier"
    description = "No qualifier found after the location column."
    requires_rdb = False

    def validate(self, record, context):
        results = []
        if record.id == "COMMON":
            return results

        for feature in self.get_features(record):
            if not getattr(feature, 'has_qualifier_on_first_line', True):
                msg = "No qualifier found after the location column."
                results.append(self.feature_result(record, feature, msg, level="warning"))
        return results

class ANN3240(BaseRule):
    rule_id = "ANN3240"
    alternate_id = "JP0164"
    target = "qualifier"
    description = "The artificial_location qualifier is restricted to genome-scale annotations."
    requires_rdb = False
    is_file_level = True

    def validate_file(self, records, context, ann_path=None, seq_path=None):
        results = []
        
        is_genome_scale = (
            context.is_wgs or 
            context.is_tsa or 
            ("WGS" in context.active_divisions) or 
            ("TSA" in context.active_divisions) or
            # GNM（完全長ゲノム）もゲノムスケールのアノテーション（#13）
            ("GNM" in context.active_datatypes)
        )

        if is_genome_scale:
            return results

        for entry_id, record in records.items():
            for feature in self.get_features(record):
                if "artificial_location" in feature.qualifiers:
                    res = self.feature_result(record, feature, self.description, level="error", qualifier="artificial_location", entry=entry_id)
                    results.append(res)

        return results
                
class ANN3260(BaseRule):
    rule_id = "ANN3260"
    alternate_id = "JP0169"
    target = "geo_loc_name"
    description = "Historical country name is used."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        # historical 国名は case-insensitive に検出して warning を出す。
        # case 補正の autofix は ANN1250 がまとめて担当するため、ここでは autofix しない。
        historical_lower = {c.lower() for c in context.cv_terms.get("historical_countries", [])}

        for feature in self.get_features(record):
            if "geo_loc_name" in feature.qualifiers:
                for val in feature.qualifiers["geo_loc_name"]:
                    val_str = str(val)
                    if not val_str:
                        continue

                    parts = val_str.split(":", 1)
                    country_part = parts[0].strip()

                    if country_part.lower() in historical_lower:
                        msg = f"{self.description} (Found: '{country_part}')"
                        results.append(self.feature_result(record, feature, msg, level="warning", qualifier="geo_loc_name"))
        return results
                
class ANN3350(BaseRule):
    rule_id = "ANN3350"
    alternate_id = "JP0149"
    target = "qualifier"
    description = "Set hold date at least 10 days from today."
    requires_rdb = False

    def validate(self, record, context):
        results = []
        today = jst_today()   # 締切日の起点も JST（コンテナ TZ に依存させない）

        for feature in self.get_features(record, "DATE"):
            hold_dates = feature.qualifiers.get("hold_date", [])
            
            for val in hold_dates:
                val_str = str(val)
                if not val_str:
                    continue
                
                try:
                    try:
                        if "-" in val_str:
                            parsed_date = datetime.datetime.strptime(val_str, "%Y-%m-%d").date()
                        else:
                            parsed_date = datetime.datetime.strptime(val_str, "%Y%m%d").date()
                    except ValueError:
                        continue
                    
                    diff_days = (parsed_date - today).days
                    
                    if diff_days <= 10:
                        msg = f"{self.description} (Found: {val_str})"
                        results.append(self.feature_result(record, feature, msg, level="warning", qualifier="hold_date"))
                        
                except ValueError:
                    continue

        return results
        
                
class ANN4100(BaseRule):
    rule_id = "ANN4100"
    alternate_id = "JK"
    target = "inference"
    description = "DDBJ, GenBank or ENA detected in the inference qualifier. Use INSD instead."
    requires_rdb = False

    def validate(self, record, context):
        results = []
        if record.id == "COMMON":
            return results

        pattern = re.compile(r'\b(DDBJ|GenBank|ENA)\b', re.IGNORECASE)

        for feature in self.get_features(record):
            inferences = feature.qualifiers.get("inference", [])
            if not inferences:
                continue

            for i, val in enumerate(inferences):
                val_str = str(val)
                if pattern.search(val_str):
                    original_val = val_str
                    fixed_val = pattern.sub("INSD", val_str)
                    
                    msg = f"{self.description} (Found: '{original_val}')"
                    
                    res = self.feature_result(record, feature, msg, level="warning", qualifier="inference", target=self.target)
                    res["autofix"] = True
                    res["old_value"] = original_val
                    res["new_value"] = fixed_val
                    
                    results.append(res)

        return results
        
class ANN4200(BaseRule):
    rule_id = "ANN4200"
    alternate_id = "GENBANK_ALL_SEQS_CIRCULAR"
    target = "topology"
    description = "All WGS entries are annotated as 'circular'. Unless these represent complete circular genomes or plasmids, please update the topology to 'linear' by removing the 'TOPOLOGY' line from the annotation file."
    requires_rdb = False
    is_file_level = True

    def validate_file(self, records, context, ann_path=None, seq_path=None):
        results = []
        
        if not context.is_wgs:
            return results

        def get_topology(record):
            for feat in self.get_features(record, "TOPOLOGY"):
                for k, vals in feat.qualifiers.items():
                    if k == "circular": return "circular", feat
                    if k == "linear": return "linear", feat
                    for v in vals:
                        if str(v) == "circular": return "circular", feat
                        if str(v) == "linear": return "linear", feat
            return None, None

        common_rec = records.get("COMMON")
        common_topo, common_topo_feat = None, None
        if common_rec:
            common_topo, common_topo_feat = get_topology(common_rec)
        
        seq_count = 0
        all_circular = True
        circular_feats_set = set()
        circular_feats_list = []
        
        for entry_id, record in records.items():
            if entry_id == "COMMON": continue
            seq_count += 1
            
            entry_topo, entry_topo_feat = get_topology(record)
            final_topo = entry_topo if entry_topo else (common_topo or "linear")
            
            if final_topo != "circular":
                all_circular = False
                break 
            else:
                f_target = entry_topo_feat if entry_topo_feat else common_topo_feat
                if f_target and id(f_target) not in circular_feats_set:
                    circular_feats_set.add(id(f_target))
                    circular_feats_list.append((entry_id if entry_topo_feat else "COMMON", f_target))

        if seq_count > 0 and all_circular:
            if common_topo == "circular" and len(circular_feats_list) == 1:
                target_entry, target_feat = circular_feats_list[0]
                res = self.feature_result(records[target_entry], target_feat, self.description, level="error", target="topology")
                results.append(res)
            else:
                res = self.format_result(
                    entry_id="ALL_ENTRIES", 
                    message=self.description, 
                    level="error", 
                    feature_type="TOPOLOGY"
                )
                res["rule"] = self.rule_id
                res["target"] = "topology"
                results.append(res)
                
        return results        


class ANN4210(BaseRule):
    rule_id = "ANN4210"
    alternate_id = "GENBANK_BACTERIAL_JOINED_FEATURES_NO_EXCEPTION"
    target = "location"
    
    description = (
        "Joined locations in bacterial sequences. "
        "Ignore if these cross the sequence origin. Add a 'ribosomal_slippage' qualifier if it is translated by ribosomal slippage. "
    )
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        if record.id == "COMMON":
            return results

        # シーケンス長を取得 (fastaが無い場合はsourceフィーチャーの終端から推測)
        seq_len = len(record.seq) if record.seq else 0
        if seq_len == 0:
            for feat in self.get_features(record, "source"):
                if feat.location:
                    seq_len = int(feat.location.end)
                    break

        # エントリーごとに tax_group を使用して原核生物か判定
        is_prokaryote = False
        for feat in self.get_features(record, "source"):
            for org in feat.qualifiers.get("organism", []):
                org_clean = org.strip()
                if context.tax_data.get(org_clean, {}).get("tax_group") == "prokaryote":
                    is_prokaryote = True
                    break
            if is_prokaryote:
                break

        if not is_prokaryote:
            return results  

        for feature in self.get_features(record):
            if not feature.location:
                continue

            # 結合されたLocation (CompoundLocation等) かどうかを判定
            # 修正: parts が存在し、かつ複数のパート(長さ2以上)を持つ場合のみ対象とする
            if not hasattr(feature.location, "parts") or len(feature.location.parts) <= 1:
                continue

            # 許容される Qualifier がある場合は結合エラーをスキップ
            if "ribosomal_slippage" in feature.qualifiers or "trans_splicing" in feature.qualifiers:
                continue

            # circular 配列で origin（起点）を跨ぐ結合は対象外。minus 鎖（complement(join(n..L,1..m))）は
            # parts が逆順に並ぶので、鎖を考慮する crosses_origin で判定する（2026-10-20 修正）。
            # linear の origin 跨ぎは parser 側の ANN2020 が error にする。
            if record.id in context.circular_ids and crosses_origin(feature.location, seq_len):
                continue

            results.append(self.feature_result(record, feature, self.description, level="warning"))

        return results
        
                
class ANN4220(BaseRule):
    rule_id = "ANN4220"
    alternate_id = "GENBANK_DUP_GENES_OPPOSITE_STRANDS"
    target = "CDS, mRNA"
    description = "Two genes match other genes in the same location on the opposite strand. If this is an annotation error, remove one of the genes."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        if record.id == "COMMON":
            return results

        span_groups = {}
        target_types = ["CDS", "mRNA", "rRNA"]
        
        for f_type in target_types:
            for feature in self.get_features(record, f_type):
                if not feature.location:
                    continue
                
                loc = feature.location
                
                # 位置情報の文字列（元の記載文字列、またはBiopythonの文字列表現）を取得
                location_str = getattr(feature, 'original_location', str(loc))
                
                # 文字列の中に '<' や '>' が含まれている場合は Partial とみなしてチェックから除外
                if "<" in location_str or ">" in location_str:
                    continue
                    
                start = int(loc.start)
                end = int(loc.end)
                
                key = (feature.type, start, end)
                if key not in span_groups:
                    span_groups[key] = []
                span_groups[key].append(feature)

        for key, feats in span_groups.items():
            if len(feats) < 2:
                continue
                
            strands = set(f.location.strand for f in feats if f.location.strand is not None)
            
            if 1 in strands and -1 in strands:
                for f in feats:
                    results.append(self.feature_result(record, f, self.description, level="warning"))

        return results


class ANN4240(BaseRule):
    rule_id = "ANN4240"
    alternate_id = ""
    target = "CDS"
    description = "For prokaryote genomes, CDS features can be partial if the feature abut a gap or the end of the sequence (within 2 bases to allow for non-complete codons; however, it is preferred to extend the feature and include the non-complete codon)."
    requires_rdb = True
    is_file_level = False

    def validate(self, record, context):
        results = []
        if record.id == "COMMON":
            return results

        # =========================================================
        # 1. tax_group を使用して原核生物判定を行う
        # =========================================================
        is_prokaryote = False
        tax_data = getattr(context, "tax_data", {}) 

        for feature in self.get_features(record, "source"):
            for org in feature.qualifiers.get("organism", []):
                # db_taxonomy で判定済みの tax_group を使用
                if tax_data.get(org.strip(), {}).get("tax_group") == "prokaryote":
                    is_prokaryote = True
                    break
            if is_prokaryote:
                break
                
        if not is_prokaryote:
            return results

        # =========================================================
        # 2. gap および assembly_gap のゲノム座標を収集
        # =========================================================
        gaps = []
        for gap_type in ("gap", "assembly_gap"):
            for feature in self.get_features(record, gap_type):
                if feature.location:
                    gaps.append((int(feature.location.start), int(feature.location.end)))

        seq_len = len(record.seq)

        # =========================================================
        # 3. CDSフィーチャーの partial 状態と検証
        # =========================================================
        for feature in self.get_features(record, "CDS"):
            if not feature.location:
                continue

            # CompoundLocation対応
            first_part = feature.location.parts[0]
            last_part = feature.location.parts[-1]

            is_left_partial = type(first_part.start).__name__ == "BeforePosition"
            is_right_partial = type(last_part.end).__name__ == "AfterPosition"

            if not (is_left_partial or is_right_partial):
                continue

            start_val = int(first_part.start)
            end_val = int(last_part.end)
            
            reasons = []

            if is_left_partial:
                if 0 < start_val <= 2:
                    reasons.append("sequence end")
                else:
                    for g_start, g_end in gaps:
                        if 0 < (start_val - g_end) <= 2:
                            reasons.append("gap")
                            break

            if is_right_partial:
                if 0 < (seq_len - end_val) <= 2:
                    reasons.append("sequence end")
                else:
                    for g_start, g_end in gaps:
                        if 0 < (g_start - end_val) <= 2:
                            reasons.append("gap")
                            break

            if reasons:
                loc_str = getattr(feature, 'original_location', str(feature.location))
                reason_str = " and ".join(sorted(set(reasons)))
                msg = f"{self.description} (Found partial location close to {reason_str}: {loc_str})"
                results.append(self.feature_result(record, feature, msg, level="error"))

        return results
        
                                                        
class ANN4300(BaseRule):
    rule_id = "ANN4300"
    alternate_id = "V200"
    target = "CDS"
    description = "Complete CDS must be at least 90 bases (30 aa) long unless supported by experiment or inference."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        if record.id == "COMMON":
            return results

        for feature in self.get_features(record, "CDS"):
            if "experiment" in feature.qualifiers or "inference" in feature.qualifiers:
                continue

            loc_str = getattr(feature, 'original_location', "")
            
            if "<" in loc_str or ">" in loc_str:
                continue

            if feature.location is not None:
                try:
                    seq_len = len(feature.location)
                    if seq_len < 90:
                        msg = f"{self.description} (Length: {seq_len} bases)"
                        results.append(self.feature_result(record, feature, msg, level="warning"))
                except Exception as e:
                    logger.debug(f"Failed to check feature length: {e}", exc_info=True)

        return results

class ANN4400(BaseRule):
    rule_id = "ANN4400"
    target = "allele"
    description = "The 'allele' qualifier value must be different from the 'gene' qualifier value."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        if record.id == "COMMON":
            pass 

        for feature in self.get_features(record):
            if "allele" in feature.qualifiers and "gene" in feature.qualifiers:
                alleles = feature.qualifiers["allele"]
                genes = feature.qualifiers["gene"]
                
                for allele_val in alleles:
                    if allele_val in genes:
                        msg = f"{self.description} (Found identical value: '{allele_val}')"
                        results.append(self.feature_result(record, feature, msg, level="warning", qualifier="allele"))
                        
        return results

class ANN4410(BaseRule):
    rule_id = "ANN4410"
    target = "altitude"
    description = "The 'altitude' qualifier value should end with ' m' to indicate metres."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        
        for feature in self.get_features(record):
            if "altitude" in feature.qualifiers:
                altitudes = feature.qualifiers["altitude"]
                
                for val in altitudes:
                    val_str = str(val)
                    
                    if not val_str.endswith(" m"):
                        msg = f"{self.description} (Found: '{val_str}')"
                        results.append(self.feature_result(record, feature, msg, level="error", qualifier="altitude"))
                        
        return results
                        
        
class ANN5045(BaseRule):
    rule_id = "ANN5045"
    alternate_id = "-"
    target = "source"
    description = "Minimal size for sequences in a eukaryote or prokaryotic genome (WGS) is 1,000 nucleotides."
    requires_rdb = True  
    is_file_level = True 

    def validate_file(self, records, context, ann_path=None, seq_path=None):
        results = []

        if not context.is_wgs:
            return results

        for entry_id, record in records.items():
            if entry_id == "COMMON":
                continue
            
            for feature in self.get_features(record, "source"):
                # エントリーごとに tax_group を使用して生物群を判定
                is_target_group = False
                for org in feature.qualifiers.get("organism", []):
                    tax_group = context.tax_data.get(org.strip(), {}).get("tax_group")
                    if tax_group in ["eukaryote", "prokaryote"]:
                        is_target_group = True
                        break
                        
                # 真核・原核生物以外（ウイルスや環境サンプル等）ならサイズチェックをスキップ
                if not is_target_group:
                    continue

                if not feature.location:
                    continue

                seq_len = len(feature.location)
                
                if seq_len < 1000:
                    msg = f"{self.description} (Length: {seq_len} bp)"
                    res = self.feature_result(record, feature, msg, level="error", entry=entry_id)
                    results.append(res)
                
                break # source は1つチェックすれば十分
        
        return results
        

class ANN5220(BaseRule):
    rule_id = "ANN5220"
    alternate_id = "SVP0040, ANN0401"
    target = "gap"
    description = "Unknown gap length exceeds 1,000 bases."
    requires_rdb = False

    def validate(self, record, context):
        results = []
        for feature in self.get_features(record, "assembly_gap"):
            
            est_len = feature.qualifiers.get("estimated_length", [])
            
            # リストが空でなく、値が "unknown" であるかチェック
            # location を読めなかった feature（ANN2020 で報告済み、location=None）は長さを測れないので飛ばす
            if est_len and est_len[0] == "unknown" and feature.location is not None:
                length = len(feature.location)
                if length > 1000:
                    start, end = feature.location.start + 1, feature.location.end
                    msg = f"{self.description}: {length}-bp at {start}..{end}"
                    # qualifierの指定も実態に合わせて "estimated_length" に修正
                    results.append(self.feature_result(record, feature, msg, level="warning", qualifier="estimated_length"))
        return results


class ANN5230(BaseRule):
    rule_id = "ANN5230"
    alternate_id = "SVP0050, ANN0402"
    target = "gap"
    description = "All unknown assembly_gap features must have a uniform length."
    requires_rdb = False

    def validate(self, record, context):
        results = []
        unknown_gap_lengths = set()
        
        for feature in self.get_features(record, "assembly_gap"):
            est_len = feature.qualifiers.get("estimated_length", [])
            # location を読めなかった feature（ANN2020 で報告済み、location=None）は長さを測れないので飛ばす
            if est_len and est_len[0] == "unknown" and feature.location is not None:
                unknown_gap_lengths.add(len(feature.location))
        
        if len(unknown_gap_lengths) > 1:
            # どんな長さが混在しているかメッセージに出す
            lengths_str = ", ".join(f"{l}-bp" for l in sorted(unknown_gap_lengths))
            msg = f"{self.description} (Found lengths: {lengths_str})"
            results.append(self.format_result(
                entry_id=record.id, message=msg, level="warning",
                feature_type="assembly_gap", qualifier="estimated_length"
            ))
        return results

        
class ANN5240(BaseRule):
    rule_id = "ANN5240"
    alternate_id = "SVP0060, ANN0403"
    target = "gap"
    description = "All known assembly_gap features have a uniform length."
    requires_rdb = False

    def validate(self, record, context):
        results = []
        known_gap_lengths = set()
        known_gap_count = 0
        
        for feature in self.get_features(record, "assembly_gap"):
            est_len = feature.qualifiers.get("estimated_length", [])
            # location を読めなかった feature（ANN2020 で報告済み、location=None）は長さを測れないので飛ばす
            if est_len and est_len[0] != "unknown" and feature.location is not None:
                known_gap_lengths.add(len(feature.location))
                known_gap_count += 1
                    
        if known_gap_count > 1 and len(known_gap_lengths) == 1:
            msg = f"{self.description} ({known_gap_lengths.pop()}-bp)"
            results.append(self.format_result(
                entry_id=record.id, message=msg, level="warning",
                feature_type="assembly_gap", qualifier="estimated_length"
            ))
        return results
        
class ANN5242(BaseRule):
    rule_id = "ANN5242"
    alternate_id = ""
    target = "gap, assembly_gap"
    description = "Location operators 'join', 'order', and 'complement' cannot be used in 'gap' or 'assembly_gap'."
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
                
                orig_loc = getattr(feature, 'original_location', str(feature.location))
                
                if any(op in orig_loc for op in ["join", "order", "complement"]):
                    msg = f"Location operators 'join', 'order', and 'complement' cannot be used in '{feature.type}'."
                    res = self.feature_result(record, feature, msg, level="warning", target="location")
                    results.append(res)
                    
        return results
        
        
class ANN5244(BaseRule):
    rule_id = "ANN5244"
    alternate_id = ""
    target = "gap, assembly_gap"
    description = "Qualifier 'estimated_length=unknown' cannot be used in transcriptome entries."
    requires_rdb = False
    is_file_level = True 

    def validate_file(self, records, context, ann_path=None, seq_path=None):
        results = []

        is_transcriptome = (
            context.is_tsa or context.is_est or 
            ("HTC" in context.active_datatypes) or
            ("TSA" in context.active_divisions) or
            ("EST" in context.active_divisions) or
            ("HTC" in context.active_divisions)
        )
        
        if not is_transcriptome:
            return results

        for entry_id, record in records.items():
            if entry_id == "COMMON":
                continue

            for f_type in ("gap", "assembly_gap"):
                for feature in self.get_features(record, f_type):
                    if "estimated_length" in feature.qualifiers:
                        est_length = feature.qualifiers["estimated_length"][0]
                        
                        if est_length == "unknown":
                            msg = "Qualifier 'estimated_length=unknown' cannot be used in transcriptome entries (TSA, EST, or HTC divisions)."
                            res = self.feature_result(record, feature, msg, level="warning", qualifier="estimated_length")
                            results.append(res)
                            
        return results


class ANN5250(BaseRule):
    rule_id = "ANN5250"
    alternate_id = "SVP0080, SVP0081, ANN0404"
    target = "gap"
    description = "Inconsistent gap_type and linkage_evidence"
    requires_rdb = False

    def validate(self, record, context):
        results = []
        
        # パターン1: linkage_evidence を書いてはいけないリスト
        no_evidence_types = [
            "between scaffolds", "telomere", "centromere", 
            "short arm", "heterochromatin", "repeat between scaffolds", 
            "unknown"
        ]
        
        for feature in self.get_features(record, "assembly_gap"):
            gap_types = feature.qualifiers.get("gap_type", [])
            linkage_evidences = feature.qualifiers.get("linkage_evidence", [])
            
            if not gap_types:
                continue
                
            gap_type = gap_types[0]
            
            # --- パターン1: linkage_evidence を書いてはいけない gap_type ---
            if gap_type in no_evidence_types:
                if linkage_evidences:
                    ev_str = ", ".join(linkage_evidences)
                    msg = f"[{record.id}] Inconsistent gap_type and linkage_evidence. The '{gap_type}' gap_type does not require linkage_evidence ({ev_str})."
                    results.append(self.feature_result(record, feature, msg, level="warning", qualifier="gap_type"))
                    
            # --- パターン2: contamination (必須かつ "unspecified" 固定) ---
            elif gap_type == "contamination":
                if not linkage_evidences:
                    # 記載がない場合
                    msg = f"[{record.id}] Inconsistent gap_type and linkage_evidence (contamination). - actual value is: missing"
                    results.append(self.feature_result(record, feature, msg, level="warning", qualifier="gap_type"))
                
                elif linkage_evidences[0] != "unspecified":
                    # "unspecified" 以外の値が書かれている場合
                    ev_str = linkage_evidences[0]
                    msg = f"[{record.id}] Inconsistent gap_type and linkage_evidence (contamination). - actual value is: {ev_str}"
                    # 値が間違っている場合は qualifier="linkage_evidence" をターゲットにする
                    results.append(self.feature_result(record, feature, msg, level="warning", qualifier="linkage_evidence"))
                    
        return results

                        
class ANN5270(BaseRule):
    rule_id = "ANN5270"
    alternate_id = "BLP0026, ANN0406, SVP0300, ANN0407"
    target = "All features (except source), assembly_gap, gap"
    
    # 1. ひな形としてプレースホルダー（{}）を設定しておく
    description = "{overlap_type} between {target_type} and {gap_type} features."
    
    requires_rdb = False
    is_file_level = False

    @staticmethod
    def _trimmed_location(target, gap_tree):
        """gap に端が重なった区間を gap の手前まで縮めた location 文字列を返す。直せなければ None。

        `<` / `>` は feature 全体の左端・右端の区間にだけ付ける。内部の区間の端が gap に
        重なるとき（エキソンの途中が切れる）と、鎖の混ざった join は自動修正しない。
        区間が座標の順に並んでいない join（環状配列の origin をまたぐ `join(2900..3000,1..100)` など）も
        自動修正しない。下で座標順に並べ替えるので、順が入れ替わった location になるため。
        """
        loc = target.location
        parts = list(getattr(loc, "parts", [loc]))
        strands = {getattr(p, "strand", None) for p in parts}
        if len(strands) != 1:
            return None
        complement = strands.pop() == -1
        # parser は minus 鎖の parts を逆順に並べる（complement(join(a,b)) → [b, a]）
        starts = [int(p.start) for p in parts]
        if starts != sorted(starts, reverse=complement) or len(set(starts)) != len(starts):
            return None
        parts.sort(key=lambda p: int(p.start))
        out = []
        changed = False
        for idx, part in enumerate(parts):
            s, e = int(part.start), int(part.end)
            lt = isinstance(part.start, BeforePosition)
            gt = isinstance(part.end, AfterPosition)
            ns, ne = s, e
            for interval in gap_tree.overlap(s, e):
                g_start_0 = int(interval.data["part"].start)
                g_end_0 = int(interval.data["part"].end)
                if g_start_0 <= ns < g_end_0 and ne > g_end_0:
                    ns = g_end_0
                if ns < g_start_0 and g_start_0 < ne <= g_end_0:
                    ne = g_start_0
            if ns != s:
                if idx != 0:
                    return None
                lt = True
            if ne != e:
                if idx != len(parts) - 1:
                    return None
                gt = True
            changed = changed or (ns, ne) != (s, e)
            out.append(f"{'<' if lt else ''}{ns + 1}..{'>' if gt else ''}{ne}")
        if not changed:
            return None
        loc_str = ",".join(out)
        if len(out) > 1:
            loc_str = f"{getattr(loc, 'operator', None) or 'join'}({loc_str})"
        return f"complement({loc_str})" if complement else loc_str

    def validate(self, record, context):
        results = []
        if record.id == "COMMON":
            return results

        gaps = self.get_features(record, "gap") + self.get_features(record, "assembly_gap")
        if not gaps:
            return results

        exclude_types = {"source", "gap", "assembly_gap"}
        targets = [f for f in record.features if f.type not in exclude_types]
        if not targets:
            return results
        
        gap_tree = IntervalTree()
        for gap in gaps:
            if gap.location:
                g_parts = getattr(gap.location, "parts", [gap.location])
                for g_part in g_parts:
                    gap_tree.addi(int(g_part.start), int(g_part.end), {"gap": gap, "part": g_part})

        for target in targets:
            if not target.location:
                continue
            
            is_autofix_target = target.type in ("CDS", "mRNA")

            # 自動修正は feature 全体で 1 つ作る。重なった区間だけを縮め、ほかの区間と
            # join / complement は残す（以前は重なった 1 区間だけの location になっていた。#14）
            new_loc_str = self._trimmed_location(target, gap_tree) if is_autofix_target else None
            autofix_possible = new_loc_str is not None
            autofix_attached = False
            old_loc_str = getattr(target, 'original_location', "")
            if autofix_possible and not old_loc_str:
                old_loc_str = str(target.location)

            t_parts = getattr(target.location, "parts", [target.location])

            for t_part in t_parts:
                t_start_0 = int(t_part.start)
                t_end_0 = int(t_part.end)

                overlapping_gaps = gap_tree.overlap(t_start_0, t_end_0)

                if not overlapping_gaps:
                    continue

                # =======================================================
                # 3. 警告と Auto-fix の登録
                # =======================================================
                for i, interval in enumerate(overlapping_gaps):
                    gap_data = interval.data
                    gap = gap_data["gap"]
                    g_part = gap_data["part"]
                    g_start_0 = int(g_part.start)
                    g_end_0 = int(g_part.end)
                    
                    # 完全に内包されているか判定
                    is_complete_overlap = (t_start_0 <= g_start_0 and g_end_0 <= t_end_0) or \
                                          (g_start_0 <= t_start_0 and t_end_0 <= g_end_0)
                    
                    # 先頭の単語を決定
                    overlap_type = "Complete overlap" if is_complete_overlap else "Overlap"                    
                    dynamic_desc = f"{overlap_type} between {target.type} and {gap.type} features."
                    
                    msg = f"{dynamic_desc} (at {t_start_0+1}..{t_end_0})"
                    res = self.feature_result(record, target, msg, level="warning", target="location")
                    res["description"] = dynamic_desc
                    
                    # autofix対象であり、かつ最初の警告(i == 0)の場合のみ情報を紐付ける
                    if autofix_possible and not autofix_attached:
                        autofix_attached = True
                        res["autofix"] = True
                        res["fix_target"] = "location"
                        res["old_value"] = old_loc_str
                        res["new_value"] = new_loc_str
                        res["qualifier"] = f"{target.type} location"
                        
                        res["updates"] = [{
                            "action": "update_location",
                            "entry": record.id,
                            "feature_type": target.type,
                            "feature_id": getattr(target, 'line_number', id(target)),
                            "old_value": old_loc_str,
                            "new_value": new_loc_str
                        }]
                    
                    results.append(res)
                                                                        
        return results
    
            
class ANN3360(BaseRule):
    rule_id = "ANN3360"
    target = "feature"
    description = "The 'replace' qualifier value is identical to the sequence at the feature location; the replacement has no effect."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        if record.id == "COMMON":
            return results
        for feature in self.get_features(record):
            if "replace" not in feature.qualifiers or not feature.location:
                continue
            try:
                loc_seq = str(feature.extract(record.seq)).lower()
            except Exception:
                continue
            for val in feature.qualifiers.get("replace", []):
                v = str(val).strip().lower()
                if v == "":
                    continue  # 空値（deletion）は対象外。コード妥当性は ANN0185 が担当。
                if v == loc_seq:
                    msg = f"{self.description} (replace: '{val}')"
                    results.append(self.feature_result(record, feature, msg, level="warning", qualifier="replace"))
        return results


class ANN5275(BaseRule):
    rule_id = "ANN5275"
    target = "CDS"
    # CDS 塩基長のうち gap/assembly_gap と重複する割合が 50% 以上なら error。
    # 重複長は「CDS location と gap location の交差長」（gap 全長ではない）。複数 gap は union してから測る。
    description = "The CDS overlaps assembly_gap features by 50% or more of its length."
    requires_rdb = False
    is_file_level = False

    @staticmethod
    def _merge(intervals):
        """(start, end) 半開区間のリストを昇順マージし、重なりを潰した区間リストを返す。"""
        if not intervals:
            return []
        ivs = sorted(intervals)
        merged = [list(ivs[0])]
        for s, e in ivs[1:]:
            if s <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], e)
            else:
                merged.append([s, e])
        return merged

    @staticmethod
    def _overlap_len(a, b):
        """マージ済み区間リスト a, b の重複塩基長の合計を返す。"""
        i = j = 0
        total = 0
        while i < len(a) and j < len(b):
            lo = max(a[i][0], b[j][0])
            hi = min(a[i][1], b[j][1])
            if lo < hi:
                total += hi - lo
            if a[i][1] < b[j][1]:
                i += 1
            else:
                j += 1
        return total

    def validate(self, record, context):
        results = []
        if record.id == "COMMON":
            return results

        # gap と assembly_gap の両方を対象に座標を集める
        gap_parts = []
        for g_type in ("gap", "assembly_gap"):
            for gap in self.get_features(record, g_type):
                if not gap.location:
                    continue
                for p in getattr(gap.location, "parts", [gap.location]):
                    gap_parts.append((int(p.start), int(p.end)))
        if not gap_parts:
            return results
        gap_merged = self._merge(gap_parts)   # 複数 gap の二重計上を防ぐため union

        for cds in self.get_features(record, "CDS"):
            if not cds.location:
                continue
            cds_parts = [(int(p.start), int(p.end)) for p in getattr(cds.location, "parts", [cds.location])]
            # 分母 = CDS 塩基長 = Σ(exon 長)（codon_start 補正はしない）
            cds_len = sum(e - s for s, e in cds_parts)
            if cds_len <= 0:
                continue
            # 分子 = CDS ∩ gap(union) の重複長
            overlap_bp = self._overlap_len(self._merge(cds_parts), gap_merged)
            if overlap_bp <= 0:
                continue
            if overlap_bp / cds_len >= 0.5:
                pct = overlap_bp / cds_len * 100
                msg = f"{self.description} (gap overlap: {overlap_bp}/{cds_len} bp = {pct:.1f}%)"
                results.append(self.feature_result(record, cds, msg, level="error"))
        return results


class ANN5310(BaseRule):
    rule_id = "ANN5310"
    target = "feature"
    description = "The rRNA feature must not overlap CDS or other rRNA features."
    requires_rdb = False

    def validate(self, record, context):
        results = []
        rrnas = self.get_features(record, "rRNA")
        if not rrnas:
            return results
            
        cdss = self.get_features(record, "CDS")

        # rRNA の空間インデックス構築
        rrna_tree = IntervalTree()
        for i, rrna in enumerate(rrnas):
            if rrna.location:
                parts = getattr(rrna.location, "parts", [rrna.location])
                for part in parts:
                    rrna_tree.addi(int(part.start), int(part.end), {"feat": rrna, "index": i})

        # CDS の空間インデックス構築
        cds_tree = IntervalTree()
        for cds in cdss:
            if cds.location:
                parts = getattr(cds.location, "parts", [cds.location])
                for part in parts:
                    cds_tree.addi(int(part.start), int(part.end), cds)

        for i, rrna in enumerate(rrnas):
            if not rrna.location:
                continue
            
            rrna_loc = getattr(rrna, 'original_location', str(rrna.location))
            parts = getattr(rrna.location, "parts", [rrna.location])
            
            # 1. rRNA 同士の重複チェック
            overlap_found = False
            for part in parts:
                overlaps = rrna_tree.overlap(int(part.start), int(part.end))
                for interval in overlaps:
                    other_data = interval.data
                    if other_data["index"] > i: # j > i の条件を再現
                        other_rrna = other_data["feat"]
                        if rrna.location.strand == other_rrna.location.strand:
                            other_loc = getattr(other_rrna, 'original_location', str(other_rrna.location))
                            msg = f"The rRNA feature must not overlap other rRNA features. If this is an annotation error, remove one of them. (Found: rRNA at {rrna_loc} overlaps with rRNA at {other_loc})"
                            results.append(self.feature_result(record, rrna, msg, level="error"))
                            overlap_found = True
                            break
                if overlap_found: break

            # 2. CDS との重複チェック
            overlap_found = False
            for part in parts:
                overlaps = cds_tree.overlap(int(part.start), int(part.end))
                for interval in overlaps:
                    cds = interval.data
                    if rrna.location.strand == cds.location.strand:
                        cds_loc = getattr(cds, 'original_location', str(cds.location))
                        msg = f"The rRNA feature must not overlap CDS features. If this is an annotation error, remove one of them. (Found: rRNA at {rrna_loc} overlaps with CDS at {cds_loc})"
                        results.append(self.feature_result(record, rrna, msg, level="error"))
                        overlap_found = True
                        break
                if overlap_found: break

        return results

class ANN5320(BaseRule):
    rule_id = "ANN5320"
    target = "feature"
    description = "The tRNA feature must not be completely contained within a CDS exon. If this is an annotation error, remove one of them."
    requires_rdb = False

    def validate(self, record, context):
        results = []
        trnas = self.get_features(record, "tRNA")
        if not trnas: return results
        
        cdss = self.get_features(record, "CDS")
        if not cdss: return results

        # CDSの空間インデックスを構築
        cds_tree = IntervalTree()
        for cds in cdss:
            if cds.location:
                parts = getattr(cds.location, "parts", [cds.location])
                for part in parts:
                    cds_tree.addi(int(part.start), int(part.end), cds)

        for trna in trnas:
            if not trna.location:
                continue

            t_parts = getattr(trna.location, "parts", [trna.location])
            
            for t_part in t_parts:
                t_start = int(t_part.start)
                t_end = int(t_part.end)
                
                # tRNAのパーツを完全に包含しているか？(overlapで候補を出し、厳密に包含かチェック)
                overlaps = cds_tree.overlap(t_start, t_end)
                for interval in overlaps:
                    cds = interval.data
                    if trna.location.strand == cds.location.strand:
                        c_start = interval.begin
                        c_end = interval.end
                        
                        # 完全に包含されている場合 (t_start >= c_start AND t_end <= c_end)
                        if t_start >= c_start and t_end <= c_end:
                            trna_loc = getattr(trna, 'original_location', str(trna.location))
                            cds_loc = getattr(cds, 'original_location', str(cds.location))
                            
                            msg = f"{self.description} (Found: tRNA {trna_loc} in CDS {cds_loc})"
                            results.append(self.feature_result(record, trna, msg, level="error"))
                            break # tRNAの1つのパーツが見つかれば十分

        return results

class ANN5330(BaseRule):
    rule_id = "ANN5330"
    target = "CDS"
    description = "For entries with mol_type mRNA, CDS features must not be located on the minus strand."
    requires_rdb = False

    def validate(self, record, context):
        results = []
        
        is_mrna = False
        for feature in self.get_features(record, "source"):
            mol_types = feature.qualifiers.get("mol_type", [])
            if any(m == "mRNA" for m in mol_types):
                is_mrna = True
            break 
        
        if not is_mrna:
            return results

        for feature in self.get_features(record, "CDS"):
            if feature.location:
                parts = getattr(feature.location, "parts", [feature.location])
                
                if any(part.strand == -1 for part in parts):
                    loc_str = getattr(feature, 'original_location', str(feature.location))
                    msg = f"{self.description} (Found: CDS on minus strand at {loc_str})"
                    results.append(self.feature_result(record, feature, msg, level="error"))

        return results
                        
class ANN5340(BaseRule):
    rule_id = "ANN5340"
    alternate_id = ""
    target = "CDS"
    description = "For entries with mol_type mRNA or transcribed RNA, CDS regions must not span multiple joined locations."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        if record.id == "COMMON":
            return results

        is_target_mol_type = False
        for feature in self.get_features(record, "source"):
            for mt in feature.qualifiers.get("mol_type", []):
                if mt in ("mRNA", "transcribed RNA"):
                    is_target_mol_type = True
                    break
            if is_target_mol_type:
                break
        
        if not is_target_mol_type:
            return results

        for feature in self.get_features(record, "CDS"):
            if feature.location:
                parts = getattr(feature.location, "parts", [feature.location])
                
                if len(parts) > 1:
                    if "artificial_location" not in feature.qualifiers:
                        loc_str = getattr(feature, 'original_location', str(feature.location))
                        msg = f"{self.description} (Found: joined CDS at {loc_str})"
                        results.append(self.feature_result(record, feature, msg, level="error"))

        return results

class ANN6520(BaseRule):
    rule_id = "ANN6520"
    alternate_id = "ANN0324"
    target = "CDS"
    description = "A transl_table qualifier is required for a CDS feature."
    requires_rdb = True


    def validate(self, record, context):
        results = []
        table_id = get_expected_transl_table(record, context.tax_data)

        # 期待値が分からない（0）ときだけ対象外（ANN1050 が skip の warning を出す）。
        # 期待値 1 も必須（2026-12-18）。以前は登録システム側で 1 が自動で付くため対象外にしていた。
        if table_id == 0:
            return results

        for feature in self.get_features(record, "CDS"):
            # pseudogene は翻訳されないため transl_table は不要
            if is_pseudogene(feature):
                continue

            if "transl_table" not in feature.qualifiers:
                msg = f"{self.description} (Expected: {table_id})"
                results.append(self.feature_result(record, feature, msg, level="error", qualifier="transl_table"))
                
        return results
                        
class ANN6840(BaseRule):
    rule_id = "ANN6840"
    alternate_id = "SVP0140, ANN0321"
    target = "CDS, mRNA, intron"
    description = "CDS/mRNA intron or intron feature is less than 10 bp and artificial_location or ribosomal_slippage qualifier is missing."
    requires_rdb = False

    def validate(self, record, context):
        results = []
        
        targets = self.get_features(record, "CDS") + self.get_features(record, "mRNA") + self.get_features(record, "intron")
        
        for feature in targets:
            has_artificial = "artificial_location" in feature.qualifiers
            has_slippage = "ribosomal_slippage" in feature.qualifiers
            
            if has_artificial or has_slippage:
                continue

            if feature.type in ("CDS", "mRNA"):
                # get_introns_from_join はそのままインポート元から利用                
                for intron in get_introns_from_join(feature, len(record.seq)):
                    if intron["length"] < 10:
                        msg = f"{self.description} (length = {intron['length']} bases)"
                        results.append(self.feature_result(record, feature, msg, level="warning"))
                        
            elif feature.type == "intron":
                if feature.location:
                    intron_length = len(feature.location)
                    if intron_length < 10:
                        msg = f"{self.description} (length = {intron_length} bases)"
                        results.append(self.feature_result(record, feature, msg, level="warning"))

        return results

class FF_DEFINITION_VALIDATOR(BaseRule):
    rule_id = "FF_DEFINITION_MASTER"
    target = "ff_definition"
    description = "Validate ff_definition meta-descriptions"
    requires_rdb = False

    def __init__(self, ddbj_dict=None):
        pass

    def validate(self, record, context):
        results = []
        allowed_quals = set()
        source_def = context.ddbj_dict.get("features", {}).get("source", {})
        allowed_quals.update(source_def.get("mandatory_qualifiers", {}).keys())
        allowed_quals.update(source_def.get("optional_qualifiers", []))
        allowed_quals.add("entry")

        sources = self.get_features(record, "source")
        # main source（common.features.get_main_source: /focus・/transgenic → 全長 → 最初）。
        # /focus・/transgenic が複数の source にある場合はどれも main 扱い（重複は ANN1735/ANN1745/ANN1750 が出す）
        main_source_ids = {id(s) for s in sources if is_explicit_main_source(s)}
        if not main_source_ids:
            main_src, _how = get_main_source(record)
            if main_src is not None:
                main_source_ids.add(id(main_src))

        for feature in self.get_features(record, "source"):
            if "ff_definition" in feature.qualifiers:
                is_main_source = id(feature) in main_source_ids
                ff_vals = feature.qualifiers["ff_definition"]
                
                if not is_main_source:
                    msg = "Non-main source feature has the ff_definition qualifier."
                    res = self.feature_result(record, feature, msg, level="error", qualifier="ff_definition", rule="ANN4730", target="ff_definition")
                    results.append(res)

                for val in ff_vals:
                    val_str = str(val)

                    cleaned_val = re.sub(r'@@\[[a-zA-Z0-9_]+\]@@', '', val_str)
                    if '@' in cleaned_val:
                        msg = "Qualifier includes '@' not used as meta-description."
                        res = self.feature_result(record, feature, msg, level="warning", qualifier="ff_definition", rule="ANN4620", target="ff_definition")
                        results.append(res)

                    if "@@[organism]@@" in val_str and not val_str.startswith("@@[organism]@@"):
                        msg = "@@[organism]@@ must be at the start of the ff_definition value."
                        res = self.feature_result(record, feature, msg, level="error", qualifier="ff_definition", rule="ANN4690", target="ff_definition")
                        results.append(res)

                    seen_tags = set()
                    
                    for match in re.finditer(r'@@\[(.*?)\]@@', val_str):
                        ref_qual = match.group(1)
                        start_idx = match.start()
                        end_idx = match.end()

                        prev_valid = (start_idx == 0) or (val_str[start_idx - 1] in (' ', '('))
                        
                        next_valid = False
                        if end_idx == len(val_str):
                            next_valid = True
                        elif val_str[end_idx] in (' ', ')'):
                            next_valid = True
                        elif val_str[end_idx] == ',':
                            if end_idx + 1 == len(val_str) or val_str[end_idx + 1] == ' ':
                                next_valid = True

                        if not (prev_valid and next_valid):
                            msg = "Meta-description must be delimited by space, comma-space, or ()."
                            res = self.feature_result(record, feature, msg, level="warning", qualifier="ff_definition", rule="ANN4710", target="ff_definition")
                            results.append(res)

                        if ref_qual in seen_tags:
                            msg = f"Duplicate meta-description @@[{ref_qual}]@@."
                            res = self.feature_result(record, feature, msg, level="error", qualifier="ff_definition", rule="ANN4660", target="ff_definition")
                            results.append(res)
                        else:
                            seen_tags.add(ref_qual)

                            if not re.match(r'^[a-zA-Z0-9_]+$', ref_qual) or ref_qual not in allowed_quals:
                                msg = "Invalid meta-description format."
                                res = self.feature_result(record, feature, msg, level="error", qualifier="ff_definition", rule="ANN4630", target="ff_definition")
                                results.append(res)
                                
                            elif ref_qual != "entry": 
                                if ref_qual not in feature.qualifiers:
                                    msg = "The qualifier referenced by the ff_definition does not exist."
                                    res = self.feature_result(record, feature, msg, level="error", qualifier="ff_definition", rule="ANN4640", target="ff_definition")
                                    results.append(res)
                                    
                                elif len(feature.qualifiers[ref_qual]) > 1:
                                    msg = f"The qualifier '{ref_qual}' referenced by ff_definition appears multiple times."
                                    res = self.feature_result(record, feature, msg, level="error", qualifier="ff_definition", rule="ANN4650", target="ff_definition")
                                    results.append(res)

        return results


class OPERON_MASTER_VALIDATOR(BaseRule):
    """
    operon フィーチャーおよび /operon qualifier に関する統合バリデーター
    対象ルール: ANN4010, ANN4020, ANN4030, ANN4040, ANN4050, ANN4060
    """
    rule_id = "ANN40X0"
    non_ignorable_ids = frozenset({"ANN4010"})  # 表の Internal ignore: false（公開を止める error）
    alternate_id = "OPERON_MASTER"
    target = "operon"
    description = "Master validation for operon features and qualifiers."
    requires_rdb = False
    is_file_level = True 

    def validate_file(self, records, context, ann_path=None, seq_path=None):
        results = []
        
        # 1. COMMONエントリからベースとなる mol_type を取得
        common_mol_type = None
        if "COMMON" in records:
            for feat in self.get_features(records["COMMON"], "source"):
                mts = feat.qualifiers.get("mol_type", [])
                if mts:
                    common_mol_type = mts[0]

        # 2. 各エントリを検証
        for entry_id, record in records.items():
            if entry_id == "COMMON": 
                continue
            
            entry_mol_type = common_mol_type
            
            for feat in self.get_features(record, "source"):
                mts = feat.qualifiers.get("mol_type", [])
                if mts:
                    entry_mol_type = mts[0]
                    
            operon_feats = self.get_features(record, "operon")
            
            # =========================================================
            # ANN4010 (JP0064): operon が外部エントリを参照しているかチェック
            # =========================================================
            for op_feat in operon_feats:
                if op_feat.location:
                    for part in op_feat.location.parts:
                        if getattr(part, 'ref', None) is not None:
                            msg = "The operon feature cannot refer to another entry."
                            res = self.feature_result(record, op_feat, msg, level="error", entry=getattr(op_feat, 'original_entry_id', entry_id), rule="ANN4010", target="operon")
                            results.append(res)
                            break  # 1つのフィーチャーにつきエラーは1回で十分なため抜ける
            
            # sourceとoperon以外の全てのフィーチャーを「子フィーチャー候補」とする
            other_feats = [f for f in record.features if f.type not in ("source", "operon")]
                        
            # =========================================================
            # ANN4060 (JP0165): operon があるのに genomic DNA ではない場合
            # =========================================================
            if operon_feats and entry_mol_type != "genomic DNA":
                for op_feat in operon_feats:
                    msg = "The operon features require a mol_type of 'genomic DNA'."
                    res = self.feature_result(record, op_feat, msg, level="warning", entry=getattr(op_feat, 'original_entry_id', entry_id), rule="ANN4060", target="mol_type")
                    results.append(res)
                    
            op_children_count = {id(op): 0 for op in operon_feats}
            
            # =========================================================
            # 子フィーチャー候補との整合性チェック
            # =========================================================
            for other_feat in other_feats:
                o_loc = other_feat.location
                if not o_loc: continue
                
                other_operon_quals = other_feat.qualifiers.get("operon", [])
                
                # パターンA: 子フィーチャー候補が /operon qualifier を持っている場合
                if other_operon_quals:
                    for op_val in other_operon_quals:
                        
                        # 1. 同名の /operon を持つ親 operon フィーチャーを探す
                        matching_parent = None
                        for op_feat in operon_feats:
                            if op_val in op_feat.qualifiers.get("operon", []):
                                matching_parent = op_feat
                                break
                                
                        if matching_parent:
                            p_loc = matching_parent.location
                            # 子供が親の location の範囲内に完全に包含されているかチェック
                            if p_loc and o_loc.start >= p_loc.start and o_loc.end <= p_loc.end:
                                op_children_count[id(matching_parent)] += 1 
                            else:
                                # 同名の親はいるが、locationがはみ出している (ANN4050)
                                msg = f"Feature with operon qualifier does not overlap with the associated operon '{op_val}'."
                                res = self.feature_result(record, other_feat, msg, level="error", qualifier="operon", entry=getattr(other_feat, 'original_entry_id', entry_id), rule="ANN4050")
                                results.append(res)
                        else:
                            # 2. 同名の親 operon が存在しない場合
                            overlapping_parent = None
                            for op_feat in operon_feats:
                                p_loc = op_feat.location
                                if p_loc and max(o_loc.start, p_loc.start) < min(o_loc.end, p_loc.end):
                                    overlapping_parent = op_feat
                                    break
                                    
                            if overlapping_parent:
                                # 重なる親はいるが、/operon の名前が一致していない (ANN4030)
                                msg = "Feature must have the same operon qualifier as the associated operon."
                                res = self.feature_result(record, other_feat, msg, level="error", qualifier="operon", entry=getattr(other_feat, 'original_entry_id', entry_id), rule="ANN4030")
                                results.append(res)
                            else:
                                # 重なる親も、同名の親も存在しない (ANN4050)
                                msg = "Feature with operon qualifier does not overlap with any associated operon."
                                res = self.feature_result(record, other_feat, msg, level="error", qualifier="operon", entry=getattr(other_feat, 'original_entry_id', entry_id), rule="ANN4050")
                                results.append(res)
                                
                # パターンB: 子フィーチャー候補が /operon を持っていない場合
                else:
                    # /operon を持たないのに、任意の operon_feature と重なっていたら警告 (ANN4020)
                    for op_feat in operon_feats:
                        p_loc = op_feat.location
                        if p_loc and max(o_loc.start, p_loc.start) < min(o_loc.end, p_loc.end):
                            msg = "Overlapped with the operon feature."
                            res = self.feature_result(record, other_feat, msg, level="warning", entry=getattr(other_feat, 'original_entry_id', entry_id), rule="ANN4020")
                            results.append(res)
                            break 
                            
            # =========================================================
            # ANN4040 (JP0067): 関連する子フィーチャーを1つも持たない operon
            # =========================================================
            for op_feat in operon_feats:
                if op_children_count[id(op_feat)] == 0:
                    op_vals = op_feat.qualifiers.get("operon", [])
                    op_name = op_vals[0] if op_vals else "UNKNOWN"
                    
                    msg = f"An operon feature '{op_name}' must be associated with at least one related feature."
                    res = self.feature_result(record, op_feat, msg, level="error", entry=getattr(op_feat, 'original_entry_id', entry_id), rule="ANN4040")
                    results.append(res)
                                        
        return results

class ANN6400(BaseRule):
    rule_id = "ANN6400"
    target = "CDS"
    description = "The strand of the 'transl_except' location mismatch with the CDS feature. Both must be on the same strand."
    requires_rdb = False
    is_file_level = False

    def validate(self, record, context):
        results = []
        if record.id == "COMMON":
            return results

        seq_len = len(record.seq)

        # ターゲットである CDS だけを取得
        for feature in self.get_features(record, "CDS"):
            loc = feature.location
            if not loc:
                continue

            transl_excepts = feature.qualifiers.get("transl_except", [])
            if not transl_excepts:
                continue

            # 親フィーチャーのストランドを取得
            parent_strand = loc.strand if loc.strand is not None else 1
            loc_str = getattr(feature, 'original_location', str(loc))

            for te_val in transl_excepts:
                m = POS_PATTERN.search(te_val)
                if not m:
                    continue
                
                pos_str = m.group(1).strip()
                try:
                    pos_loc = _parse_location_string(pos_str, seq_length=seq_len)
                    if not pos_loc:
                        continue
                    
                    pos_strand = pos_loc.strand if pos_loc.strand is not None else 1
                    
                    # ストランドが一致しない場合はエラー
                    if parent_strand != pos_strand:
                        msg = f"{self.description} (CDS location: '{loc_str}', transl_except pos: '{pos_str}')"
                        
                        # feature_result で簡潔にエラーを生成
                        res = self.feature_result(record, feature, msg, level="error", qualifier="transl_except", target=self.target)
                        results.append(res)

                except Exception as e:
                    logger.debug(f"Failed to validate transl_except: {e}", exc_info=True)

        return results


class ANN0832(BaseRule):
    """/product に生物名が入っていれば warning。

    INSDC では product に生物名を書かないのが原則だが、歴史的に入っている登録があるため
    error にはせず warning に留める。生物名の照合は内部 taxonomy DB の別名一式
    （学名・synonym・common name 等）で行うので requires_rdb。
    """
    rule_id = "ANN0832"
    alternate_id = None
    target = "FEATURE"
    description = "Organism name should not appear in /product."
    requires_rdb = True
    is_file_level = False

    def validate(self, record, context):
        results = []
        cands = _organism_candidates_for(self, record, context)
        if not cands:
            return results   # organism 未記載 or DB 未解決。誤検出を避けて何もしない
        for feature in record.features:
            for pv in feature.qualifiers.get("product", []):
                hit = _find_organism_name_in(pv, cands)
                if hit:
                    results.append(self.feature_result(
                        record, feature,
                        f"{self.description} (product: '{pv}', organism name: '{hit}')",
                        level="warning", qualifier="product"))
        return results


class ANN0834(BaseRule):
    """/strain・/isolate に生物名が入っていれば warning。

    strain は "not recommended"、isolate は "discouraged" と文言を分ける（禁止まではしない）。
    """
    rule_id = "ANN0834"
    alternate_id = None
    target = "source"
    description = "Organism name should not appear in /strain or /isolate."
    requires_rdb = True
    is_file_level = False

    def validate(self, record, context):
        results = []
        cands = _organism_candidates_for(self, record, context)
        if not cands:
            return results
        for feature in self.get_features(record, "source"):
            for qual in ("strain", "isolate"):
                for v in feature.qualifiers.get(qual, []):
                    hit = _find_organism_name_in(v, cands)
                    if hit:
                        note = "discouraged" if qual == "isolate" else "not recommended"
                        results.append(self.feature_result(
                            record, feature,
                            f"Organism name should not appear in /{qual} ({note}). "
                            f"(value: '{v}', organism name: '{hit}')",
                            level="warning", qualifier=qual))
        return results
