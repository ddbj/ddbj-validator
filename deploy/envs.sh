# validation API の環境一覧（update.sh / monitor-probe.sh が source する。単体では実行しない）。
#
# 2026-12-29 に 2 環境（production / staging）から 5 環境に増やした。呼ぶ側（ddbj-apps）と
# record API の 1 対 1 に合わせるため:
#
#   DDBJ_ENV         ホスト  ユーザ    port   呼ぶ側                       record API
#   production       a011    w3const   13101  現行 Dway 本番               prod（a011:10801）
#   new-production   a011    w3const   13105  新 portal 本番（1 月末〜）   prod（a011:10801）
#   staging          a012    w3const   13102  現行 Dway stg                stg（a012:10801）
#   new-staging      a012    w3const   13104  新 portal stg（w3sub）       stg（a012:10801）
#   for-apps-dev     a012    ykodama   13103  ddbj-apps dev                for-apps-dev（a012:10805）
#
# 運用ディレクトリは ~<ユーザ>/ddbj-validator-api-<DDBJ_ENV>、コンテナ名は
# ddbj-validator-<DDBJ_ENV>（web は ddbj-validator-<DDBJ_ENV>_web_1）。
# 環境を足すときはここの 3 つの関数を直す。

# ホストで動かしてよい環境（空白区切り）。未知のホストは空。
host_envs() {
    case "$1" in
        a011) echo "production new-production" ;;
        a012) echo "staging new-staging for-apps-dev" ;;
        *)    echo "" ;;
    esac
}

# 環境を動かすユーザ。w3const 以外で動かす環境だけ書く。
env_user() {
    case "$1" in
        for-apps-dev) echo "ykodama" ;;
        *)            echo "w3const" ;;
    esac
}

# 環境の validator コンテナ名（.env の DDBJ_VALIDATOR_NAME の正しい値）
env_validator_name() { echo "ddbj-validator-$1"; }

# ホストで正規に動いている validator コンテナ名（迷子判定で除外する。空白区切り）
host_validator_names() {
    local e out=""
    for e in $(host_envs "$1"); do out="$out $(env_validator_name "$e")"; done
    echo "$out"
}
