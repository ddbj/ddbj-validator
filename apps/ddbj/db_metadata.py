"""フェーズ 1 の前段: .ann をテキストのまま走査して、外部参照の問い合わせに使うキーを集める（`fast_extract_db_keys`）。

集めるのは BioProject / BioSample / DRR / organism（metagenome_source・host・lab_host を含む）/ journal。
フィーチャー走査は common/features.py、journal の DB 取得は apps/ddbj/db_meta_journal.py にある。
"""
import re
import logging

logger = logging.getLogger(__name__)

# INSDC (DDBJ/ENA/GenBank) アクセッションを捕捉
_PRJ_PATTERN = re.compile(r'\tproject\t(PRJ[DE][AB]\d+|PRJN[A]\d+)')
_SAM_PATTERN = re.compile(r'\tbiosample\t(SAM[DN]\d+|SAME[AG]?\d+)')
_SRA_PATTERN = re.compile(r'\tsequence read archive\t([SDE]RR\d+)')

# 値にスペースが含まれる可能性がある項目は、行末または次のタブまでを取得
_ORG_PATTERN = re.compile(r'\torganism\t([^\t\r\n]+)', re.IGNORECASE)
_META_PATTERN = re.compile(r'\tmetagenome_source\t([^\t\r\n]+)')
# host / lab_host も tax 照合（ANN1150）用に organism と同じバッチ取得へ載せる
_HOST_PATTERN = re.compile(r'\t(?:host|lab_host)\t([^\t\r\n]+)', re.IGNORECASE)
_JRN_PATTERN = re.compile(r'\tjournal\t([^\t\r\n]+)', re.IGNORECASE)

def fast_extract_db_keys(ann_path, seq_path, common_only=False):
    """
    BioPythonのパースを待たずに、ANNファイルをテキストとして1行ずつ走査し、
    DB検索用のキーを高速に抽出する。
    common_only=True（--common-only）のときは COMMON 部分だけを走査し、organism（Taxonomy 用）は集めない。
    """
    from apps.ddbj.preprocessor import starts_non_common_entry
    samds, projects, drrs, organisms, journals = set(), set(), set(), set(), set()
    
    try:
        with open(ann_path, 'r', encoding='utf-8', errors='replace') as f:
            for line in f:
                if common_only and starts_non_common_entry(line):
                    break
                # 処理の高速化のため、まずは対象Qualifierの文字列が含まれるかin句で足切り
                if '\tproject\t' in line:
                    if m := _PRJ_PATTERN.search(line):
                        projects.add(m.group(1).strip())
                        
                elif '\tbiosample\t' in line:
                    if m := _SAM_PATTERN.search(line):
                        samds.add(m.group(1).strip())
                        
                elif '\tsequence read archive\t' in line:
                    if m := _SRA_PATTERN.search(line):
                        drrs.add(m.group(1).strip())

                elif '\tjournal\t' in line:
                    if m := _JRN_PATTERN.search(line):
                        journals.add(m.group(1).strip())
                        
                elif '\torganism\t' in line:
                    if m := _ORG_PATTERN.search(line):
                        organisms.add(m.group(1).strip())
                elif '\tmetagenome_source\t' in line:
                    if m := _META_PATTERN.search(line):
                        organisms.add(m.group(1).strip())
                elif '\thost\t' in line or '\tlab_host\t' in line:
                    if m := _HOST_PATTERN.search(line):
                        organisms.add(m.group(1).strip())
                        
    except Exception as e:
        logger.warning(f"Failed to fast-scan {ann_path}: {e}")

    if common_only:
        organisms = set()

    # NCBI APIとDDBJローカルDBで問い合わせを振り分けるためのセットもここで作ってしまう
    from common.ncbi_api import filter_target_accessions
    ncbi_check_prjs = set(filter_target_accessions("bioproject", projects))
    ncbi_check_sams = set(filter_target_accessions("biosample", samds))
    ncbi_check_sras = set(filter_target_accessions("sra", drrs))

    return {
        "ann_path": ann_path,
        "seq_path": seq_path,
        "samds": samds, 
        "projects": projects, 
        "drrs": drrs, 
        "organisms": organisms, 
        "journals": journals,
        "ncbi_check_prjs": ncbi_check_prjs,
        "ncbi_check_sams": ncbi_check_sams,
        "ncbi_check_sras": ncbi_check_sras
    }
