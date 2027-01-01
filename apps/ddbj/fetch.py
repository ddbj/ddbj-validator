"""フェーズ 1: 外部参照（内部 DB / NCBI API）の一括取得。

`ValidatorPipeline` に mixin として混ぜる。`_fetch_external()` は全 .ann を並列スキャンして
organism / BioProject / BioSample / DRR / journal を集め、ソースごとに 1 回だけ問い合わせて
`ValidationContext` を組む。アカウント権限の事前チェック（gatekeeper）もここ。
状態は self（pairs / jobs / skip_* / account_id / emit_biosample_tsv など）を読み書きする。
2026-09-15 に apps/ddbj/orchestrator.py から移動（中身は不変）。
"""
import logging
from concurrent.futures import ProcessPoolExecutor

from common.db_manager import DatabaseManager
from apps.ddbj.db_metadata import (
    fetch_biosample_data, fetch_biosample_submitters, fetch_biosample_smp_ids,
    fetch_bp_psubs, fetch_dra_refs, fetch_prjdb_by_psub, fetch_samd_by_smp_id,
    fetch_dra_library_metadata, fetch_drr_status, fast_extract_db_keys
)
from common import record_api
from common.db_taxonomy import fetch_taxonomy_data, fetch_taxonomy_name_variants
from common.ncbi_api import check_ncbi_public_status
from apps.ddbj.context import ValidationContext

logger = logging.getLogger(__name__)


def _via_record_api(fn, *args):
    """record API があれば fn(*args) を返す。未設定・失敗なら None（呼び出し側は直接 SQL に戻す）。"""
    if not record_api.enabled():
        return None
    return fn(*args)


def _authorized_by_record_api(account, projects, samds, drrs):
    """参照 BioProject / BioSample / DRR のうち account が登録した・外部参照を許可されたもの。

    record API（`DDBJ_RECORD_API_URL`）の `citable/check` で、参照している ID だけを引く
    （直接 SQL の `fetch_authorized_accessions` はアカウントの全件を引いていた）。所有と
    ext_permit の解決（acc_type ごとに ref_name の意味が違う等）は record API 側が持つので、
    validator が DB の内部規約を知らずに済む。umbrella や引用できない status は権限の問題ではない
    ので「権限あり」に数える（`record_api.RefCheck.authorized`）。

    API が未設定・失敗なら None（呼び出し側は直接 SQL に戻す）。
    """
    if not record_api.enabled():
        return None
    refs = set(projects) | set(samds) | set(drrs)
    if not refs:
        return set(), set(), set()
    print(f"[record-api] Checking {len(refs)} references...")
    chk = record_api.check_refs(account, refs)
    if chk is None or chk.authorized is None:
        print("[record-api] failed, falling back to the internal DB")
        return None
    up = lambda xs: {str(x).strip().upper() for x in xs}
    a = chk.authorized
    return a & up(projects), a & up(samds), a & up(drrs)


def _dra_from_record_api(api_runs):
    """`record_api.dra_runs` の結果 → (dra_refs, dra_lib_meta)。直接 SQL と同じ形。

    dra_refs の値は参照先の **PRJDB / SAMD**（SQL は PSUB / smp_id で、ルール側で引き直していた）。
    実在するが表に載らない run（削除済み・引用できない status）は参照を空にして実在だけ残す。
    """
    dra_refs, lib = {}, {}
    for drr, x in api_runs.items():
        refs = {v for v in (x.get("bioproject"), x.get("biosample")) if v}
        dra_refs[drr] = refs
        if x.get("in_table"):
            lib[drr] = {
                "source": (x.get("library_source") or "").strip(),
                "selection": (x.get("library_selection") or "").strip(),
                "strategy": (x.get("library_strategy") or "").strip(),
                "instrument_model": (x.get("instrument_model") or "").strip(),
                "drx": x.get("experiment") or "UNKNOWN",
            }
    return dra_refs, lib


def drop_unauthorized_ssubs(ssub_map, unauthorized_samds):
    """権限外サンプルを含む SSUB を `ssub_map` から丸ごと落とし、落とした SSUB ID を返す。

    SSUB は 1 登録単位＝1 アカウントなので、権限外サンプルを 1 つでも含む SSUB は
    残りのサンプルも同じ他人の登録内容になる。部分的に残さず丸ごと落とす。
    """
    if not ssub_map or not unauthorized_samds:
        return []
    dropped = sorted(
        sid for sid, info in ssub_map.items()
        if any(smp.get("accession_id") in unauthorized_samds
               for smp in info.get("samples", []))
    )
    for sid in dropped:
        ssub_map.pop(sid, None)
    return dropped


class ExternalFetchMixin:
    """`ValidatorPipeline` のフェーズ 1 部分。"""

    def _fetch_external(self):
        """フェーズ1: 外部参照（内部DB / NCBI API）を一括取得し ValidationContext を構築して返す。"""
        all_samds, all_projects, all_drrs, all_organisms, all_journals = set(), set(), set(), set(), set()
        ncbi_check_prjs, ncbi_check_sams, ncbi_check_sras = set(), set() , set()
        
        bp_psubs, dra_refs, tax_data, bs_data = {}, {}, {}, {}
        bs_submitters, bs_smp_ids, psub_to_prjdb, smp_id_to_samd = {}, {}, {}, {}
        dra_lib_meta = {}
        drr_status = {}
        ncbi_private_accs = set() 
        
        # 1. 高速並列スキャン
        if not self.skip_db or not self.skip_ncbi:
            if self.skip_db and not self.skip_ncbi:
                print("\nScanning annotation files for NCBI API queries...")
            else:
                print("\nScanning annotation files for DB/API queries...")
                
            with ProcessPoolExecutor(max_workers=self.jobs) as executor:
                futures = [executor.submit(fast_extract_db_keys, ann, seq, self.common_only) for ann, seq in self.pairs]
                for (ann, seq), future in zip(self.pairs, futures):
                    res = future.result()
                    # -b 用: ann ファイル単位の参照 BioSample 集合（ann↔bs マッピングの曖昧性判定に使う）
                    if self.emit_biosample_tsv:
                        self.ann_to_samds[ann] = set(res["samds"])
                    all_samds.update(res["samds"])
                    all_projects.update(res["projects"])
                    all_drrs.update(res["drrs"])
                    all_organisms.update(res["organisms"])
                    all_journals.update(res["journals"])
                    ncbi_check_prjs.update(res["ncbi_check_prjs"])
                    ncbi_check_sams.update(res["ncbi_check_sams"])
                    ncbi_check_sras.update(res["ncbi_check_sras"])

            # --- 2. データベース情報の取得 (内部DBへのアクセス) ---
            if not self.skip_db:
                db_manager = DatabaseManager()
                try:
                    # =========================================================
                    # ★ ゲートキーパー: アカウント権限の事前チェック
                    # =========================================================
                    auth_prjs = auth_sams = auth_drrs = None
                    if not self.is_curator_mode and self.account_id:
                        print(f"\n[Auth Check] Verifying access rights for account: '{self.account_id}'...")
                        auth = _authorized_by_record_api(self.account_id, all_projects, all_samds, all_drrs)
                        if auth is not None:
                            auth_prjs, auth_sams, auth_drrs = auth
                        else:
                            from apps.ddbj.db_auth import fetch_authorized_accessions
                            auth_prjs, auth_sams, auth_drrs = fetch_authorized_accessions(
                                db_manager.get_bp_conn(),
                                db_manager.get_bs_conn(),
                                db_manager.get_dra_conn(),
                                self.account_id
                            )
                        # unauthorized の確定は DB メタ取得の後（下の「アカウント権限の確定」）。
                        # 実在しない accession を権限エラーに混ぜないため、実在集合が要る。

                    if all_organisms or all_samds or all_projects or all_drrs:
                        print("\nChecking Internal DB...")

                    if all_organisms:
                        lbl = "organism" if len(all_organisms) == 1 else "organisms"
                        print(f"[Taxonomy DB] Checking {len(all_organisms)} {lbl}...")
                        tax_data = fetch_taxonomy_data(db_manager.get_tax_conn(), list(all_organisms))
                        # ANN0832 / ANN0834 用: 各 organism の別名一式（synonym / common name 等）を
                        # ut_id からまとめて引き、tax_data[org]["name_variants"] に載せる。
                        ut_ids = {info.get("tax_id") for info in tax_data.values()
                                  if info.get("tax_id") not in (None, "", "unknown")}
                        if ut_ids:
                            variants = fetch_taxonomy_name_variants(db_manager.get_tax_conn(), ut_ids)
                            for info in tax_data.values():
                                info["name_variants"] = variants.get(str(info.get("tax_id")), set())
                        
                    if all_projects:
                        lbl = "project" if len(all_projects) == 1 else "projects"
                        print(f"[BioProject DB] Checking {len(all_projects)} {lbl}...")
                        bp_psubs = _via_record_api(record_api.bp_psubs, list(all_projects))
                        if bp_psubs is None:
                            bp_psubs = fetch_bp_psubs(db_manager.get_bp_conn(), list(all_projects))

                    if all_samds:
                        samd_list = list(all_samds)
                        lbl = "sample" if len(samd_list) == 1 else "samples"
                        print(f"[BioSample DB] Checking {len(samd_list)} {lbl}...")
                        api_bs = _via_record_api(record_api.biosample_samples, samd_list)
                        api_subs = _via_record_api(record_api.biosample_submitters, samd_list) \
                            if api_bs is not None else None
                        if api_bs is not None and api_subs is not None:
                            # record API（2026-12-30）。smp_id は返らないので、実在の印（ANN0450 等）
                            # として SAMD を値に入れる。DRA → BioSample は下の DRR 照会が SAMD で返す
                            bs_data, bs_submitters = api_bs, api_subs
                            bs_smp_ids = {s: s for s in api_bs}
                        else:
                            bs_data = fetch_biosample_data(db_manager.get_bs_conn(), samd_list)
                            bs_submitters = fetch_biosample_submitters(db_manager.get_bs_conn(), samd_list)
                            bs_smp_ids = fetch_biosample_smp_ids(db_manager.get_bs_conn(), samd_list)

                        # -b/--biosample: SSUB 単位の全サンプル＋属性を取得（更新用 TSV 生成のため）
                        if self.emit_biosample_tsv:
                            # record API を既定にする（段 2-5）。取れなければ直接 SQL（only モードでは戻さない）
                            got = _via_record_api(record_api.biosample_ssub, samd_list)
                            if got is None and record_api.only():
                                got = ({}, set())
                            if got is None:
                                from apps.ddbj.db_meta_biosample import fetch_biosample_ssub
                                got = fetch_biosample_ssub(db_manager.get_bs_conn(), samd_list)
                            self.biosample_ssub, found = got
                            self._biosample_found_samds = found
                            self._biosample_input_samds = set(samd_list)

                    if all_drrs:
                        lbl = "DRA Run" if len(all_drrs) == 1 else "DRA Runs"
                        print(f"[DRA DB] Checking {len(all_drrs)} {lbl}...")
                        api_runs = _via_record_api(record_api.dra_runs, list(all_drrs))
                        api_status = _via_record_api(record_api.drr_statuses, list(all_drrs)) \
                            if api_runs is not None else None
                        dra_via_api = api_runs is not None and api_status is not None
                        if dra_via_api:
                            # record API（2026-12-30。`/api/dra/run`）。参照は PRJDB / SAMD で返るので、
                            # ANN0481 / ANN0491 はそれを直接読む（PSUB → PRJDB、smp_id → SAMD の引き直しは要らない）
                            dra_refs, dra_lib_meta = _dra_from_record_api(api_runs)
                            drr_status = api_status
                        else:
                            dra_refs = fetch_dra_refs(db_manager.get_dra_conn(), list(all_drrs))
                            dra_lib_meta = fetch_dra_library_metadata(db_manager.get_dra_conn(), list(all_drrs))
                            drr_status = fetch_drr_status(db_manager.get_dra_conn(), list(all_drrs))

                        if dra_refs and not dra_via_api:
                            dra_psubs, dra_smps = set(), set()
                            for refs in dra_refs.values():
                                for r in refs:
                                    if r.startswith("PSUB"): dra_psubs.add(r)
                                    elif r.isdigit(): dra_smps.add(int(r))
                            
                            if dra_psubs:
                                psub_to_prjdb = _via_record_api(record_api.prjdb_by_psub, list(dra_psubs))
                                if psub_to_prjdb is None:
                                    psub_to_prjdb = fetch_prjdb_by_psub(db_manager.get_bp_conn(), list(dra_psubs))
                            if dra_smps:
                                smp_id_to_samd = fetch_samd_by_smp_id(db_manager.get_bs_conn(), list(dra_smps))

                    # =========================================================
                    # アカウント権限の確定（実在しない accession は除く）
                    # =========================================================
                    # 単純な集合差にすると、**打ち間違いで存在しない accession も「権限が無い」に落ちる**。
                    # 存在しないことは ANN0420 / ANN0460 / ANN0480 が別に報告しているので、
                    # ここで混ぜると (1) 同じ番号が 2 つのルールから出る
                    # (2) 打ち間違い 1 件で skip_auth が立ち認証必須ルールが全部止まる、の 2 つが起きる。
                    # 除外条件は上記 3 ルールの判定式と同じにしてある（PSUB / SSUB のように
                    # 実在判定できないものは除外せず、従来どおり権限エラーとして扱う）。
                    if auth_prjs is not None:
                        missing_prjs = {p for p in all_projects if p.startswith("PRJDB") and p not in bp_psubs}
                        missing_sams = {s for s in all_samds if s.startswith("SAMD") and s not in bs_smp_ids}
                        missing_drrs = {d for d in all_drrs if d.startswith("DRR") and d not in dra_refs}
                        self.unauthorized_accs["bioproject"] = (all_projects - auth_prjs) - missing_prjs
                        self.unauthorized_accs["biosample"] = (all_samds - auth_sams) - missing_sams
                        self.unauthorized_accs["sra"] = (all_drrs - auth_drrs) - missing_drrs

                        # =================================================
                        # 権限の無い BioSample の中身は取得済みでも捨てる
                        # =================================================
                        # BioSample の取得は権限確定より前に走るので、この時点の bs_data /
                        # bs_submitters にはアカウントがアクセスできないサンプルの属性値も
                        # 入っている。残したままだと ANN1130（BioSample 属性との突合）が
                        # 非公開サンプルの値をメッセージに出し、さらに autofix で登録者の
                        # ann に書き込もうとする。ANN0463 で「権限が無い」と報告する相手の
                        # 中身は一切使わない、を守るためここで落とす。
                        # 認証必須ルール側は skip_auth で止まるが、autofix の提案生成は
                        # ルールではなく worker が直接呼ぶので skip_auth では止まらない。
                        for samd in self.unauthorized_accs["biosample"]:
                            bs_data.pop(samd, None)
                            bs_submitters.pop(samd, None)

                        # -b の SSUB TSV も同じ扱いにする。
                        # -b 自体はキュレータ専用なので --account 無しなら従来どおり全部出すが、
                        # --account を付けた実行では権限外サンプルを TSV に出さない（安全側）。
                        # SSUB は 1 登録単位＝1 アカウントなので、権限外サンプルを 1 つでも含む
                        # SSUB は丸ごと落とす（同じ SSUB の残りを出しても同じ他人の登録内容になる）。
                        if self.emit_biosample_tsv and self.biosample_ssub:
                            unauth_bs = self.unauthorized_accs["biosample"]
                            if unauth_bs:
                                self._biosample_unauth_ssubs = drop_unauthorized_ssubs(
                                    self.biosample_ssub, unauth_bs)
                                # 権限外の SAMD は「DB に無い」ではないので not found の集計からも外す
                                # （権限が無いことは ANN0463 が別に報告している）
                                self._biosample_input_samds -= unauth_bs
                                self._biosample_found_samds -= unauth_bs
                                self._biosample_unauth_samds = sorted(unauth_bs)

                        # 権限がないアクセッションが含まれていれば、以後の認証必須ルールをスキップする。
                        # 粒度は accession 単位ではなく「1 件でもあれば全部止める」で**意図的**（2026-09-24 判断）。
                        # 所有している他の accession の ANN0440 / ANN0464 まで止まるが、安全側に倒す。
                        if any(self.unauthorized_accs.values()):
                            logger.warning("Unauthorized accession numbers referenced. Disable rules requiring account authorization.")
                            self.skip_auth = True
                except Exception as e:
                    logger.error(f"Database connection failed: {e}", exc_info=True)
                finally:
                    db_manager.close_all()
            else:
                print()
                if not self.skip_ncbi:
                    print("[ NCBI API ] Public NCBI API will be used for taxonomy-dependent rules and NCBI/EBI accessions checks.")
                print("[ SKIP ] Internal DB queries skipped. DB-dependent rules will be skipped.")
                
            # --- 3. NCBI APIへのアクセス ---
            if not self.skip_ncbi:
                if ncbi_check_prjs or ncbi_check_sams or ncbi_check_sras or (self.skip_db and all_organisms):
                    print("\nChecking NCBI API...")

                if ncbi_check_prjs:
                    lbl = "BioProject" if len(ncbi_check_prjs) == 1 else "BioProjects"
                    print(f"[NCBI API] Checking {len(ncbi_check_prjs)} {lbl}...")
                    res = check_ncbi_public_status("bioproject", list(ncbi_check_prjs))
                    ncbi_private_accs.update(res.get("private", []))

                if ncbi_check_sams:
                    lbl = "BioSample" if len(ncbi_check_sams) == 1 else "BioSamples"
                    print(f"[NCBI API] Checking {len(ncbi_check_sams)} {lbl}...")
                    res = check_ncbi_public_status("biosample", list(ncbi_check_sams))
                    ncbi_private_accs.update(res.get("private", []))

                if ncbi_check_sras:
                    lbl = "SRA Run" if len(ncbi_check_sras) == 1 else "SRA Runs"
                    print(f"[NCBI API] Checking {len(ncbi_check_sras)} {lbl}...")
                    res = check_ncbi_public_status("sra", list(ncbi_check_sras))
                    ncbi_private_accs.update(res.get("private", []))
                # DBスキップ時のみ NCBI API から Taxonomy を代替取得
                if self.skip_db and all_organisms:
                    lbl = "organism" if len(all_organisms) == 1 else "organisms"
                    print(f"[NCBI Taxonomy API] Checking {len(all_organisms)} {lbl}...")
                    from common.db_taxonomy import fetch_taxonomy_from_ncbi
                    tax_data = fetch_taxonomy_from_ncbi(list(all_organisms))                    
            else:
                print("\n[ SKIP ] NCBI API queries skipped. API- and taxonomy-dependent rules will be skipped.")
                
        else:
            print("\n[ SKIP ] DB and NCBI API queries skipped. DB-, API- and taxonomy-dependent rules will be skipped.")
            print("Tip: Use '-n' to enable taxonomy-dependent checks via NCBI API.")

        # --- Context の初期化 (共通ルート) ---
        context = ValidationContext(
            is_curator_mode=self.is_curator_mode and not self.skip_db,
            is_web_mode=self.is_web_mode,
            skip_db=self.skip_db,
            skip_ncbi=self.skip_ncbi,
            skip_auth=self.skip_auth,
            common_only=self.common_only,
            source_only=self.source_only,
            bp_psubs=bp_psubs,
            dra_refs=dra_refs,
            drr_status=drr_status,
            tax_data=tax_data,
            bs_data=bs_data,
            bs_submitters=bs_submitters,
            bs_smp_ids=bs_smp_ids,
            psub_to_prjdb=psub_to_prjdb,
            smp_id_to_samd=smp_id_to_samd,
            dra_lib_meta=dra_lib_meta,
            ncbi_private_accs=ncbi_private_accs  
        )
        
        # valid_journals の追加取得
        if not self.skip_db and all_journals:
            db_manager = DatabaseManager()
            try:
                context.load_valid_journals(list(all_journals), db_manager.get_tax_conn())
            except Exception as e:
                logger.debug(f"Failed to load valid journals: {e}", exc_info=True)
            finally:
                db_manager.close_all()

        self.tax_data = tax_data
        self.bs_data = bs_data
        return context
