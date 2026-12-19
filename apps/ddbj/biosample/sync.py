"""BioSample 同期（ann↔BioSample）の autofix 提案を生成する関数群。

`-b/--biosample` 時に propose_qualifiers_updates（external_db.py）から呼ばれる。
- _propose_biosample_qualifier_sync: 同名属性（organism/strain 等）の値不一致を同期
- _propose_locus_tag_prefix_sync:    locus_tag -> locus_tag_prefix（BS に無い時のみ ann->bs 追加）
- _propose_bioproject_sync:          DBLINK project -> bioproject_id

各提案には bs_decision（bs_wins/ann_wins/leave）が後段（manager）で付与される。
"""
from pathlib import Path
from apps.ddbj.autofix.proposal import build_proposal, update_qualifier_action
from apps.ddbj.utils.features import get_features, is_common_template_feature
from apps.ddbj.utils.locus_tag import add_locus_tag_separator, locus_tag_prefix, split_locus_tag
from common.format import fix_insdc_lat_lon
from common.insdc_missing import is_missing_value


def _source_features(record, common_only):
    """突合対象の source feature。common_only=True なら COMMON テンプレート由来だけ、False なら entry 固有だけ。

    突合する属性（collection_date / isolate / strain / host …）はすべて source 専用の qualifier なので
    source 以外は見ない。
    """
    return [f for f in get_features(record, "source") if is_common_template_feature(f) == common_only]


def _is_metagenome_sample_name(organism):
    """メタゲノム試料の organism 名（`... metagenome` / `uncultured ...`）か。"""
    name = organism.strip().lower()
    return name.endswith(" metagenome") or name.startswith("uncultured")


def _propose_biosample_qualifier_sync(record, entry_id, valid_samds, bs_data, ann_path, target_attrs,
                                      emit_additions=False, common_only=False, is_mag=False):
    """source qualifier 群を BioSample 属性値と突合し、不一致なら修正提案を作る。

    emit_additions=True (-b 時) の場合、ann にのみ値があり BioSample 側が空の qualifier を
    「属性追加候補」として bs_addition 付き proposal で emit する（パッケージ定義ゲートは phase-3）。

    common_only は COMMON テンプレート由来 source だけを見るか（_source_features 参照）。

    戻り値: (proposals, validation_warnings, skipped_warnings)
    """
    proposals = []
    validation_warnings = []
    skipped_warnings = []

    for feature in _source_features(record, common_only):
        for attr in target_attrs:
            if attr in feature.qualifiers:
                ann_val_list = feature.qualifiers[attr]
                ann_val = ann_val_list[0] if ann_val_list else ""

                bs_values, bs_samd_map = _bs_values(valid_samds, bs_data, attr)

                if len(bs_values) == 1:
                    bs_val = bs_values.pop()
                    source_samd = bs_samd_map[bs_val]

                    # 基本は完全一致チェック
                    is_mismatch = (ann_val != bs_val)

                    # geo_loc_name の場合は「:」より前の国名部分のみで一致判定を行う
                    if attr == "geo_loc_name" and is_mismatch:
                        ann_country = ann_val.split(":")[0].strip()
                        bs_country = bs_val.split(":")[0].strip()
                        if ann_country == bs_country:
                            is_mismatch = False

                    # MAG（KEYWORD で申告）の DBLINK が元のメタゲノム試料の BioSample のとき、organism を
                    # 試料の名前（`... metagenome` / `uncultured ...`）に書き換えない（#17）。
                    # MAG には MAG 用の BioSample が要る。MAG 以外は従来どおり突合する
                    if (attr == "organism" and is_mismatch and is_mag
                            and _is_metagenome_sample_name(bs_val)
                            and not _is_metagenome_sample_name(ann_val)):
                        validation_warnings.append(_sync_warning(
                            ann_path, entry_id, feature, attr,
                            f"The 'organism' qualifier value does not match the BioSample attribute value. "
                            f"(ann: '{ann_val}', BioSample: '{bs_val}') The MAG entry requires its own BioSample, "
                            f"with the organism name identifying the MAG's organism (e.g., \"Agrobacterium tumefaciens\"), "
                            f"not the metagenome sample's organism name (e.g., \"uncultured ...\" or \"... metagenome\")."))
                        continue

                    if is_mismatch:
                        msg = f"The '{attr}' qualifier value does not match the BioSample attribute value. (ann: '{ann_val}', BioSample: '{bs_val}')"
                        validation_warnings.append({
                            "file": Path(ann_path).name,
                            "full_path": str(ann_path),
                            "entry": entry_id,
                            "rule": "ANN1130",
                            "internal_ignore": True,
                            "target": attr,
                            "level": "warning",
                            "message": msg,
                            "feature_type": feature.type,
                            "qualifier": attr,
                            "line_number": getattr(feature, 'line_number', None),
                            "location": getattr(feature, 'original_location', "")
                        })

                        updates = [update_qualifier_action(entry_id, feature.type, attr, ann_val, bs_val, feature_id=getattr(feature, 'line_number', id(feature)))]

                        prop = build_proposal(
                            ann_path=ann_path, entry=entry_id, feature_type=feature.type,
                            qualifier=attr, target=attr, target_level="qualifier",
                            positions=[{"entry": entry_id, "feature_id": getattr(feature, 'line_number', id(feature))}],
                            old_value=ann_val, new_value=bs_val, rule="ANN1130",
                            updates=updates, source_db=source_samd
                        )
                        prop["bs_attr"] = attr  # 上書き対象の BioSample 属性名（common は同名）
                        proposals.append(prop)

                elif len(bs_values) > 1:
                    skipped_warnings.append({
                        "ann_path": ann_path, "entry": entry_id,
                        "attr": attr, "values": bs_values
                    })

                elif _matches_missing(ann_val, bs_missing := _bs_missing_values(valid_samds, bs_data, attr)):
                    # BioSample 側の missing 値と ann の値が完全一致 → 一致
                    # （missing の理由は term ごとに違うので、別の missing 値や空は不一致として下で warn）
                    continue

                elif (not emit_additions) and bs_missing:
                    # BioSample 側が missing 値で ann の値（空・別の missing 値を含む）と異なる。
                    # missing 値は ann へ書き写さないので autofix は提案せず warning だけ出す。
                    validation_warnings.append(_sync_warning(
                        ann_path, entry_id, feature, attr,
                        f"The '{attr}' qualifier value does not match the BioSample attribute value. "
                        f"(ann: '{ann_val}', BioSample: '{', '.join(sorted(bs_missing))}')"))

                elif emit_additions and ann_val:
                    # ann にのみ値があり BioSample 側が空 → 属性追加候補（bs_addition）。
                    # パッケージ定義に含まれるかの判定は phase-3 で行う。
                    for s in valid_samds:
                        p = build_proposal(
                            ann_path=ann_path, entry=entry_id, feature_type=feature.type,
                            qualifier=attr, target=attr, target_level="qualifier",
                            positions=[{"entry": entry_id, "feature_id": getattr(feature, 'line_number', id(feature))}],
                            old_value=ann_val, new_value="", rule="ANN1130",
                            updates=[], source_db=s,
                        )
                        p["bs_addition"] = True
                        p["bs_attr"] = attr
                        proposals.append(p)

                elif (not emit_additions) and ann_val:
                    # 一般実行で ann にだけ値がある（BioSample 側が空）。ann は正しいかもしれないので
                    # autofix は提案せず、BioSample 側に追加が要ることを warning で知らせる。
                    # （BioSample への反映は -b の TSV か登録者への依頼で行う＝同期指針）
                    validation_warnings.append(_sync_warning(
                        ann_path, entry_id, feature, attr,
                        f"The '{attr}' qualifier has a value but the BioSample attribute is empty. "
                        f"(ann: '{ann_val}', BioSample: '')"))

    # ann に qualifier が無く BioSample 側に値がある → source へ追加する提案（BioSample が情報リッチな側）。
    # -b（emit_additions=True）は ann→BioSample の TSV 生成が目的なのでこの向きは扱わない。
    if not emit_additions:
        proposals.extend(_propose_missing_qualifier_additions(
            record, entry_id, valid_samds, bs_data, ann_path, target_attrs, validation_warnings,
            common_only=common_only))

    return proposals, validation_warnings, skipped_warnings


def _sync_warning(ann_path, entry_id, feature, attr, message):
    """ANN1130 の warning dict（突合結果）を組む。"""
    return {
        "file": Path(ann_path).name,
        "full_path": str(ann_path),
        "entry": entry_id,
        "rule": "ANN1130",
        "internal_ignore": True,
        "target": attr,
        "level": "warning",
        "message": message,
        "feature_type": feature.type,
        "qualifier": attr,
        "line_number": getattr(feature, 'line_number', None),
        "location": getattr(feature, 'original_location', ""),
    }


def _bs_values(valid_samds, bs_data, attr):
    """valid_samds の BioSample 属性 attr の値集合と、値 -> SAMD の対応を返す。

    INSDC の missing 値（"missing" / "not collected" / "missing: xxx" 等）は値が無いのと同じ扱いにする。
    ann へ書き写しても意味が無く、むしろ null 値ルールに引っかかるため。
    """
    values, samd_of = set(), {}
    for s in valid_samds:
        val = bs_data[s].get(attr)
        if val is not None and str(val).strip() != "" and not is_missing_value(str(val)):
            clean = str(val).strip()
            values.add(clean)
            samd_of[clean] = s
    return values, samd_of


def _bs_missing_values(valid_samds, bs_data, attr):
    """valid_samds の BioSample 属性 attr のうち missing 値（"missing: human-identifiable" 等）の集合。"""
    vals = set()
    for s in valid_samds:
        val = bs_data[s].get(attr)
        if val is not None and is_missing_value(str(val)):
            vals.add(str(val).strip())
    return vals


def _matches_missing(ann_val, bs_missing):
    """ann の値が BioSample 側の missing 値と完全一致するなら True。

    missing 値どうしでも term が違えば値が無い理由が違う（"missing: human-identifiable" と
    "missing: control sample"、"missing" と "not collected" など）ので一致にしない。空とも一致しない。
    """
    return bool(ann_val) and ann_val.strip() in bs_missing


def _unique_bs_value(valid_samds, bs_data, attr):
    """attr の値が 1 つに定まるなら (値, その SAMD) を返す。定まらなければ (None, None)。"""
    values, samd_of = _bs_values(valid_samds, bs_data, attr)
    if len(values) != 1:
        return None, None
    v = values.pop()
    return v, samd_of[v]


def _ann_writable_value(attr, bs_val):
    """BioSample の値を ann の qualifier として書ける形にする。書けなければ None。

    lat_lon は BioSample 側が "136.225389 35.262246" のように INSDC 表記でないことがある。
    そのまま書くと不正な lat_lon になるので、INSDC 形式へ直せるときだけ提案する。
    """
    if attr != "lat_lon":
        return bs_val
    return fix_insdc_lat_lon(bs_val) or None


def _propose_missing_qualifier_additions(record, entry_id, valid_samds, bs_data, ann_path,
                                         target_attrs, validation_warnings, common_only=False):
    """ann の source に無い qualifier を BioSample 側の値で追加する提案を作る。

    同期指針の「BioSample が情報リッチ → 不足分をアノテーションファイルに反映（必須）」に当たる。
    2026-09-29 まではこの向きを見ておらず、**両方に値があるときの不一致しか**検知していなかった。
    """
    proposals = []
    for feature in _source_features(record, common_only):
        for attr in target_attrs:
            if attr in feature.qualifiers:
                continue
            bs_val, source_samd = _unique_bs_value(valid_samds, bs_data, attr)
            if not bs_val:
                bs_missing = _bs_missing_values(valid_samds, bs_data, attr)
                if bs_missing and not _bs_values(valid_samds, bs_data, attr)[0]:
                    # BioSample 側が missing 値だけ。missing 値は ann へ書き写さない（null 値ルールに掛かる）ので
                    # 追加提案はせず、空と missing 値は違うことを warning で知らせる。
                    validation_warnings.append(_sync_warning(
                        ann_path, entry_id, feature, attr,
                        f"The '{attr}' qualifier is missing but the BioSample attribute has a value. "
                        f"(ann: '', BioSample: '{', '.join(sorted(bs_missing))}')"))
                continue
            validation_warnings.append(_sync_warning(
                ann_path, entry_id, feature, attr,
                f"The '{attr}' qualifier is missing but the BioSample attribute has a value. "
                f"(ann: '', BioSample: '{bs_val}')"))
            new_val = _ann_writable_value(attr, bs_val)
            if new_val is None:
                continue   # ann に書ける形式へ直せない（警告だけ出す）
            bs_val = new_val
            feature_line = getattr(feature, 'line_number', -1)
            updates = [{
                "action": "add_qualifier",
                "entry": entry_id,
                "feature_type": feature.type,
                "feature_id": getattr(feature, 'line_number', id(feature)),
                "feature_line": feature_line,
                "qualifier": attr,
                "new_value": bs_val,
            }]
            prop = build_proposal(
                ann_path=ann_path, entry=entry_id, feature_type=feature.type,
                qualifier=attr, target=attr, target_level="qualifier",
                positions=[{"entry": entry_id, "feature_id": getattr(feature, 'line_number', id(feature))}],
                old_value="none", new_value=bs_val, rule="ANN1130",
                updates=updates, source_db=source_samd,
            )
            prop["bs_attr"] = attr
            proposals.append(prop)
    return proposals


def _locus_tag_features(record):
    """{locus_tag: [feature, ...]}。パーサーの索引（features_by_locus_tag）が無いときは feature を走査する。"""
    index = getattr(record, "features_by_locus_tag", None)
    if index:
        return index
    out = {}
    for f in record.features:
        tags = f.qualifiers.get("locus_tag") or []
        if tags:
            out.setdefault(tags[0], []).append(f)
    return out


def _propose_locus_tag_prefix_sync(record, entry_id, valid_samds, bs_data, ann_path, emit_additions=False):
    """locus_tag prefix を BioSample の locus_tag_prefix と突合し、一括修正提案を作る。

    emit_additions=True (-b 時) かつ BioSample に locus_tag_prefix が無い場合、ann の locus_tag の
    先頭（最初の '_' より前）を prefix として「属性追加候補」を emit する。

    `_` の無い locus_tag は prefix の切れ目が分からないので **prefix の不一致として扱わない**（2026-12-03）。
    以前は tag 全体を prefix とみなし、ID を捨てて BioSample の prefix だけに書き換えていた
    （NSUB004280: `TAOKI000000100` → `TAOKI`。全 locus_tag が同じ値になった）。
    代わりに tag が BioSample の prefix で始まるときだけ `_` を補う（`TAOKI000000100` → `TAOKI_000000100`）。
    どの書き換えも、結果が entry 内の別の locus_tag と同じになるものは提案しない（重複を作らない）。

    戻り値: (proposals, validation_warnings, skipped_warnings)
    """
    proposals = []
    validation_warnings = []
    skipped_warnings = []

    bs_prefixes = set()
    bs_prefix_samd_map = {}
    for s in valid_samds:
        val = bs_data[s].get("locus_tag_prefix")
        if val is not None and str(val).strip() != "":
            clean_val = str(val).strip()
            bs_prefixes.add(clean_val)
            bs_prefix_samd_map[clean_val] = s

    # -b（emit_additions=True）では locus_tag prefix の不一致 autofix は行わない（addition のみ）。
    # 一般実行（emit_additions=False）は従来どおり ann←bs prefix 修正を提案する。
    if not emit_additions and len(bs_prefixes) == 1:
        bs_prefix = bs_prefixes.pop()
        source_samd = bs_prefix_samd_map[bs_prefix]
        tag_features = _locus_tag_features(record)

        # 書き換え先を先に全部決める: {old_tag: (new_tag, 種別)}。種別は不一致の prefix か None（`_` を補う）
        renames = {}
        for tag_str, features in tag_features.items():
            ann_prefix, ident = split_locus_tag(tag_str)
            if ann_prefix is None:
                new_tag = add_locus_tag_separator(tag_str, bs_prefix)
                if new_tag:
                    renames[tag_str] = (new_tag, None)
                continue
            if ann_prefix and ann_prefix != bs_prefix:
                renames[tag_str] = (f"{bs_prefix}_{ident}", ann_prefix)
                for feature in features:
                    msg = f"The 'locus_tag' prefix does not match the BioSample locus_tag_prefix. (ann: '{ann_prefix}', BioSample: '{bs_prefix}')"
                    validation_warnings.append({
                        "file": ann_path, "entry_id": entry_id, "rule": "ANN1130", "internal_ignore": True,
                        "target": "locus_tag_prefix", "level": "warning", "message": msg,
                        "feature_type": feature.type, "qualifier": "locus_tag",
                        "line_number": getattr(feature, 'line_number', None),
                        "location": getattr(feature, 'original_location', "")
                    })

        # 重複を作る書き換えは捨てる（既存の locus_tag と同じ・書き換え先どうしが同じ）
        new_counts = {}
        for new_tag, _ in renames.values():
            new_counts[new_tag] = new_counts.get(new_tag, 0) + 1
        renames = {old: v for old, v in renames.items()
                   if v[0] not in tag_features and new_counts[v[0]] == 1}

        # 提案は prefix ごと（`_` を補うものは 1 つ）にまとめる
        groups = {}
        for old_tag, (new_tag, wp) in renames.items():
            groups.setdefault(wp, []).append((old_tag, new_tag))
        for wp, pairs in groups.items():
            positions = []
            updates = []
            for old_tag, new_tag in pairs:
                for f in tag_features[old_tag]:
                    fid = getattr(f, 'line_number', id(f))
                    positions.append({"entry": entry_id, "feature_id": fid})
                    updates.append(update_qualifier_action(entry_id, f.type, "locus_tag", old_tag, new_tag, feature_id=fid))
            if wp is None:
                # `_` を補う: 表示は「prefix＋ID → prefix_ID」
                old_value, new_value = f"{bs_prefix}<ID>", f"{bs_prefix}_<ID>"
            else:
                old_value, new_value = wp, bs_prefix
            prop = build_proposal(
                ann_path=ann_path, entry=entry_id, feature_type="",
                qualifier="locus_tag", target="locus_tag_prefix", target_level="qualifier",
                positions=positions,
                old_value=old_value, new_value=new_value, rule="ANN1130",
                updates=updates, source_db=source_samd
            )
            prop["bs_attr"] = "locus_tag_prefix"
            proposals.append(prop)

    elif not emit_additions and len(bs_prefixes) > 1:
        skipped_warnings.append({
            "ann_path": ann_path, "entry": entry_id,
            "attr": "locus_tag_prefix", "values": bs_prefixes
        })

    elif emit_additions and not bs_prefixes:
        # BioSample に locus_tag_prefix が無く ann に locus_tag がある → prefix を追加候補に。
        # `_` の無い tag からは prefix を取らない（tag 全体を prefix として BioSample に足してしまうため）
        ann_prefix = None
        for tag_str in _locus_tag_features(record):
            ann_prefix = locus_tag_prefix(tag_str)
            if ann_prefix:
                break
        if ann_prefix:
            for s in valid_samds:
                p = build_proposal(
                    ann_path=ann_path, entry=entry_id, feature_type="",
                    qualifier="locus_tag", target="locus_tag_prefix", target_level="qualifier",
                    positions=[], old_value=ann_prefix, new_value="", rule="ANN1130",
                    updates=[], source_db=s,
                )
                p["bs_addition"] = True
                p["bs_attr"] = "locus_tag_prefix"
                proposals.append(p)

    return proposals, validation_warnings, skipped_warnings


def _propose_bioproject_sync(records, valid_samds, bs_data, ann_path, emit_additions=False):
    """DBLINK の project(PRJDB) を BioSample の bioproject_id と突合する（mapping エントリ）。

    競合(ann≠BS) は通常 proposal、ann のみ(BS 空) は bs_addition として emit。bs_attr="bioproject_id"。
    """
    proposals = []

    ann_projects = []
    for entry_id, record in records.items():
        for feature in get_features(record, "DBLINK"):
            for v in feature.qualifiers.get("project", []):
                if v and str(v).strip():
                    ann_projects.append(str(v).strip())
    if not ann_projects:
        return proposals, [], []
    # 単一前提（複数 project は対象外）
    if len(set(ann_projects)) != 1:
        return proposals, [], []
    ann_proj = ann_projects[0]

    for samd in valid_samds:
        bs_bp = str(bs_data[samd].get("bioproject_id", "") or "").strip()
        if bs_bp and bs_bp != ann_proj:
            prop = build_proposal(
                ann_path=ann_path, entry="COMMON", feature_type="DBLINK",
                qualifier="project", target="bioproject_id", target_level="qualifier",
                positions=[], old_value=ann_proj, new_value=bs_bp, rule="ANN1130",
                updates=[], source_db=samd,
            )
            prop["bs_attr"] = "bioproject_id"
            proposals.append(prop)
        elif emit_additions and not bs_bp:
            p = build_proposal(
                ann_path=ann_path, entry="COMMON", feature_type="DBLINK",
                qualifier="project", target="bioproject_id", target_level="qualifier",
                positions=[], old_value=ann_proj, new_value="", rule="ANN1130",
                updates=[], source_db=samd,
            )
            p["bs_addition"] = True
            p["bs_attr"] = "bioproject_id"
            proposals.append(p)

    return proposals, [], []


