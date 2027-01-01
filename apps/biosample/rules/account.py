"""BioProject / account / locus_tag 関連ルール（フェーズ D の実装可能分）。

DB/account 依存ルールは context に事前取得した以下を参照:
  - authorized_projects / authorized_samds（account 所属。record API の citable/check）
  - bp_meta（BioProject の project_type/status。record_api.bp_psubs）
  - psub_to_prjd（PSUB→PRJDB。record_api.prjdb_by_psub）
取得は cli 側（apps/biosample/cli._fetch_account）で行う。

- BS_R0006: BioProject が account に無い（warning）
- BS_R0129: derived_from(BioSample) が account に無い（warning）
- BS_R0070: BioProject が umbrella type（error）
- BS_R0095: bioproject_id が PSUB で、対応する PRJDB がある（置換提案・warning）
- BS_R0128: locus_tag_prefix があるのに bioproject_id が無い（error。DB 非依存）

新規 DB クエリが要る R0028(account 内 sample_name 重複)/R0103(取得済み prefix)/R0108 は本バッチ対象外。
"""
import re
from apps.biosample.rules.base import BsRule
from apps.biosample.rules._util import is_empty

_SAMD_RE = re.compile(r"SAMD\d+", re.IGNORECASE)


class BS_R0006(BsRule):
    rule_id = "BS_R0006"
    level = "warning"
    target = "bioproject_id"
    description = "BioProject accession is not registered in your account."
    requires_auth = True

    def validate(self, submission, context):
        if not context.account:
            return []
        out = []
        for rec in submission.records:
            v = rec.attr("bioproject_id")
            if is_empty(v):
                continue
            if v.strip().upper() not in {p.upper() for p in context.authorized_projects}:
                out.append(self.result(sample=rec.sample_id,
                                       anno_cols=[{"key": "Submitter ID", "value": context.account or ""},
                                                  {"key": "bioproject_id", "value": v}],
                                       message=f"BioProject accession not registered in your account. (Found: '{v}')"))
        return out


class BS_R0129(BsRule):
    rule_id = "BS_R0129"
    level = "warning"
    target = "derived_from"
    description = "BioSample accession(s) is not registered in your account."
    requires_auth = True

    def validate(self, submission, context):
        if not context.account:
            return []
        out = []
        authorized = {s.upper() for s in context.authorized_samds}
        for rec in submission.records:
            v = rec.attr("derived_from")
            if is_empty(v):
                continue
            for samd in _SAMD_RE.findall(v):
                if samd.upper() not in authorized:
                    # レポートの message は公式文言で上書きされる（reporter._error_obj）ので、
                    # どの accession が問題なのかは annotation に載せないと登録者に届かない。
                    # 列は D-way 本番 ruby の実測に合わせる（docs/biosample/rule_pattern.md の
                    # R0129 = A1 変種。3 列目の見出しは "Invalid Accession IDs"）。
                    out.append(self.result(
                        sample=rec.sample_id,
                        anno_cols=[{"key": "Attribute", "value": "derived_from"},
                                   {"key": "Invalid Accession IDs", "value": samd}],
                        message=f"derived_from BioSample not registered in your account. (Found: '{samd}')"))
        return out


class BS_R0070(BsRule):
    rule_id = "BS_R0070"
    level = "error"
    target = "bioproject_id"
    description = "BioProject is an Umbrella project, not a primary data type of BioProject."
    requires_auth = True

    def validate(self, submission, context):
        out = []
        for rec in submission.records:
            v = rec.attr("bioproject_id")
            if is_empty(v):
                continue
            meta = context.bp_meta.get(v.strip())
            if meta and str(meta.get("project_type", "")).lower() == "umbrella":
                out.append(self.result(sample=rec.sample_id,
                                       message=f"BioProject is an Umbrella project. (Found: '{v}')"))
        return out


class BS_R0095(BsRule):
    rule_id = "BS_R0095"
    level = "warning"
    target = "bioproject_id"
    description = "BioProject submission id (PSUBxxxxxx) is replaced to the PRJD accession number if available."
    requires_auth = True

    def validate(self, submission, context):
        # bioproject_id が PSUB のとき、対応 PRJDB へ autofix する。
        # ただし **account 認可済み（R0006 が通る）PSUB のみ** 補正（未認可なら R0006 に委ね autofix しない）。
        out = []
        authorized = {p.upper() for p in context.authorized_projects}
        for rec in submission.records:
            v = rec.attr("bioproject_id")
            if is_empty(v) or not v.strip().upper().startswith("PSUB"):
                continue
            info = context.psub_to_prjd.get(v.strip())
            prjdb = info.get("accession") if info else None
            if not prjdb:
                continue
            # PSUB もしくは対応 PRJDB が account 認可済みのときのみ autofix
            if v.strip().upper() in authorized or prjdb.upper() in authorized:
                out.append(self.autofix_result(
                    sample=rec.sample_id,
                    message=f"PSUB is replaced to {prjdb}. (Found: '{v}')",
                    attribute="bioproject_id", old_value=v, new_value=prjdb))
        return out


class BS_R0128(BsRule):
    rule_id = "BS_R0128"
    level = "error"
    target = "bioproject_id, locus_tag_prefix"
    description = "Provide a BioProject ID for a locus tag prefix."

    def validate(self, submission, context):
        out = []
        for rec in submission.records:
            # locus_tag_prefix は profile=next で多値可。どれか 1 つでも値があれば対象、表示は全値
            ltps = [v for v in rec.attr_values("locus_tag_prefix") if not is_empty(v)]
            if ltps and is_empty(rec.attr("bioproject_id")):
                out.append(self.result(sample=rec.sample_id,
                                       anno_cols=[{"key": "Attribute", "value": "locus_tag_prefix, bioproject_id"},
                                                  {"key": "Attribute value(locus_tag_prefix)", "value": ", ".join(ltps)},
                                                  {"key": "Attribute value(bioproject_id)", "value": rec.attr("bioproject_id") or ""}],
                                       message="Provide a BioProject ID for a locus tag prefix."))
        return out
