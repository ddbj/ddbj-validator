#!/usr/bin/env bash
# コンテナ差し替え（更新）ラッパ。手打ちの手順をまとめ、順番間違い・走行中 rm を防ぐ。
#
# やること（対象は引数で選ぶ）:
#   1) git pull --ff-only            … 最新コード＋version を取得（環境の確認より先。update.sh / envs.sh が
#                                       変わっていれば新しい版で実行し直す）
#   2) validator … compose.sh pull validator → rm -f → up -d（版は pyproject に自動追従＝latest v）
#      web       … compose.sh build web       → rm -f → up -d（このリポジトリのコードで rebuild）
#   3) 差し替え後に稼働確認＋/health
#
# 安全策: rm -f の直前に「検証が走っていないか（sleep infinity 以外のプロセス）」を確認し、
#         走行中なら中止する（走行中に落とすとそのジョブが死ぬため）。
#
# 使い方:
#   ./update.sh both        # validator と web の両方（web=rebuild, validator=最新 ghcr）
#   ./update.sh validator   # validator だけ
#   ./update.sh web         # web だけ
#   ./update.sh both --skip-pull   # git pull を省略（既に pull 済みのとき）
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
compose="$here/compose.sh"

mode="${1:-}"
skip_pull=""
for a in "${@:2}"; do
  case "$a" in
    --skip-pull) skip_pull=1 ;;
    *) echo "update.sh: 不明なオプション: $a" >&2; exit 2 ;;
  esac
done

case "$mode" in
  validator|web) ;;
  both|all) mode=both ;;
  *)
    echo "usage: $0 {validator|web|both} [--skip-pull]" >&2
    exit 2
    ;;
esac

# .env から値を1つ取り出す（値の "" は除去）。
env_val() { sed -n "s/^$1=//p" "$here/.env" | tr -d '"' | head -1; }

DATA_DIR_HOST="$(env_val DDBJ_DATA_DIR_HOST)"

# コンテナ名は環境ごとに .env で決まる（compose.sh と同じ既定値にそろえる）。
PROJECT="$(env_val DDBJ_COMPOSE_PROJECT)"; PROJECT="${PROJECT:-deploy}"
VALIDATOR="$(env_val DDBJ_VALIDATOR_NAME)"; VALIDATOR="${VALIDATOR:-ddbj-validator}"
WEB="${PROJECT}_web_1"          # podman-compose は <project>_<service>_<n> で命名する

# 1) git pull（環境の確認より先に行う）
# 確認のほうを先にすると、確認の中身（deploy/envs.sh・このファイル）を変えたリリースで、
# 古い確認が新しい環境を「取り違え」として止める（2026-12-29、new-staging / new-production /
# for-apps-dev の初回で発生）。pull は git の更新だけなので、別環境の clone で走っても害は無い。
# このファイルか envs.sh が更新されたら、新しい版で実行し直す（--skip-pull を付けるのでループしない）。
if [ -z "$skip_pull" ]; then
  echo "==> git pull --ff-only"
  before="$(git -C "$here/.." rev-parse HEAD)"
  git -C "$here/.." pull --ff-only
  after="$(git -C "$here/.." rev-parse HEAD)"
  if [ "$before" != "$after" ] && \
     ! git -C "$here/.." diff --quiet "$before" "$after" -- deploy/update.sh deploy/envs.sh; then
    echo "==> update.sh / envs.sh が更新されたので、新しい版で実行し直します"
    exec bash "$here/update.sh" "$mode" --skip-pull
  fi
else
  echo "==> git pull はスキップ（--skip-pull）"
fi

# --- 実行中のクローンとホストの対応チェック -----------------------------------
# /home/w3const は a011 と a012 で共有（lustre）なので、両ホストから全クローン
# （~/ddbj-validator-api-production / -staging / -new-production / -new-staging）が見える。
# 別環境のクローンで実行すると、そのホストに「別環境名の validator コンテナ」が新しく
# 作られ、web が実際に exec する本来の名前のコンテナは旧版のまま残る。つまり
# 「版を上げたつもりで上がっていない」状態になる（2026-08 に実際に発生）。
# compose.sh のガードは 1 つの .env 内の整合しか見ないためこれを検知できない。ここで止める。
# 2026-12-29 から 1 ホストに複数の環境を置く（deploy/envs.sh）。ホストに許す環境・
# 動かすユーザ・コンテナ名の 3 点を見る。
. "$here/envs.sh"
ENV_NAME="$(env_val DDBJ_ENV)"
HOST="$(hostname -s)"
ALLOWED_ENVS="$(host_envs "$HOST")"
abort_env() {
    echo "" >&2
    echo "!! 環境の取り違えです。中止します。" >&2
    printf '   %s\n' "$@" >&2
    echo "   いま実行しているクローン: $(cd "$here/.." && pwd)（DDBJ_ENV=${ENV_NAME}）" >&2
    echo "" >&2
    exit 1
}
if [ -z "$ENV_NAME" ]; then
    echo "!! deploy/.env の DDBJ_ENV が読めません。環境の取り違えを検査できません。" >&2
elif [ -z "$ALLOWED_ENVS" ]; then
    echo "[WARN] このホスト（${HOST}）に対応する環境が未定義です。DDBJ_ENV=${ENV_NAME} として続行します。" >&2
else
    case " $ALLOWED_ENVS " in
        *" $ENV_NAME "*) ;;
        *) abort_env "ホスト ${HOST} で動かす環境は ${ALLOWED_ENVS} のどれかですが、DDBJ_ENV=${ENV_NAME} です。" \
                     "このまま実行すると ${ENV_NAME} 名のコンテナがこのホストに作られ、本来のホストの" \
                     "validator は旧版のまま残ります（版が上がったつもりで上がらない）。" ;;
    esac
    want_user="$(env_user "$ENV_NAME")"
    if [ "$(id -un)" != "$want_user" ]; then
        abort_env "DDBJ_ENV=${ENV_NAME} はユーザ ${want_user} で動かす環境ですが、いまのユーザは $(id -un) です。" \
                  "正しい実行場所: ~${want_user}/ddbj-validator-api-${ENV_NAME}/deploy"
    fi
    want_name="$(env_validator_name "$ENV_NAME")"
    if [ "$VALIDATOR" != "$want_name" ]; then
        abort_env "DDBJ_ENV=${ENV_NAME} の validator コンテナ名は ${want_name} ですが、" \
                  "deploy/.env の DDBJ_VALIDATOR_NAME は ${VALIDATOR} です。"
    fi
fi

# validator に sleep infinity 以外のプロセスがあれば「検証中」。
validator_busy() {
  podman top "$VALIDATOR" 2>/dev/null | tail -n +2 | grep -vq 'sleep infinity'
}

abort_if_busy() {
  if validator_busy; then
    echo "" >&2
    echo "!! 検証が実行中です（${VALIDATOR} に sleep infinity 以外のプロセス）。中止します。" >&2
    echo "   完了を待って再実行してください。処理中の uuid:" >&2
    grep -rlE '"status": "(running|accepted)"' "$DATA_DIR_HOST"/*/*/status.json 2>/dev/null >&2 || true
    exit 1
  fi
}

ver="$(sed -n 's/^version *= *"\(.*\)".*/\1/p' "$here/../pyproject.toml" | head -1)"
echo "==> 対象 version: ${ver:-（取得失敗）}"
[ -n "$ver" ] || { echo "update.sh: pyproject.toml から version を取得できませんでした。中止します。" >&2; exit 1; }

swap_validator() {
  echo ""
  echo "==> validator を ${ver} に差し替え（ghcr から pull）"
  "$compose" pull validator
  abort_if_busy
  podman rm -f "$VALIDATOR"
  "$compose" up -d validator
}

swap_web() {
  echo ""
  echo "==> web を再ビルドして差し替え"
  "$compose" build web
  abort_if_busy          # web を落とすと処理中の検証（podman exec の親）も死ぬため確認
  podman rm -f "$WEB"
  "$compose" up -d web
}

case "$mode" in
  validator) swap_validator ;;
  web)       swap_web ;;
  both)      swap_validator; swap_web ;;
esac

# 3) 確認
echo ""
echo "==> 稼働確認"
sleep 1
podman ps --format "table {{.Names}}\t{{.Image}}\t{{.Status}}" | grep -E "NAMES|${VALIDATOR}|${WEB}" || true
podman inspect "$VALIDATOR" --format 'validator image={{.ImageName}}' 2>/dev/null || true
podman inspect "$WEB"       --format 'web       image={{.ImageName}}' 2>/dev/null || true

# 別環境名の validator が動いていれば知らせる（過去の誤実行で作られた残骸の可能性）。
# このホストに置く他の環境（deploy/envs.sh）の validator は正規なので数えない。
# STRAY_MIN_AGE 分より新しいものは無視する。release.sh のテストが `podman run --rm`
# （--name 無し＝ランダム名）で使い捨ての validator を秒単位に作るため、これを拾うと
# リリース中は毎回この警告が出る（monitor-probe.sh の stray 判定と同じ理由）。
STRAY_MIN_AGE="${STRAY_MIN_AGE:-5}"
# このホストで正規に動く他の環境（deploy/envs.sh。a012 の staging と new-staging など）も除く。
legit=" ${VALIDATOR} $(host_validator_names "$HOST") "
stray="$(podman ps --format '{{.Names}} {{.Image}} {{.StartedAt}}' 2>/dev/null \
    | grep 'ghcr.io/ddbj/ddbj-validator' \
    | awk -v now="$(date +%s)" -v min="$STRAY_MIN_AGE" -v legit="$legit" \
        'index(legit, " " $1 " ") == 0 && $3+0 > 0 && (now - $3) >= min*60 {$3=""; print}' || true)"
if [ -n "$stray" ]; then
    echo "" >&2
    echo "[WARN] このホストで別名の validator コンテナが動いています（誤実行の残骸の可能性）:" >&2
    printf '       %s\n' "$stray" >&2
    echo "       web が exec するのは ${VALIDATOR} です。不要なら podman rm -f <名前> で削除してください。" >&2
fi

bind="$(env_val DDBJ_BIND_HOST)"
port="$(env_val DDBJ_WEB_PORT)"
if [ -n "$bind" ] && [ -n "$port" ]; then
  echo "==> health http://${bind}:${port}/health"
  curl -s "http://${bind}:${port}/health" || echo "(health 取得失敗)"
  echo ""
fi
echo "==> 完了。動作確認後、不要なら 'podman image prune -f' で dangling を掃除（差し替え直後には実行しない）。"
