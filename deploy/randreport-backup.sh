#!/bin/sh
# Ежедневный зашифрованный бэкап с проверкой восстановления и retention.
#
# Запускается из deploy/randreport-backup.timer. Пароль шифрования берётся из
# окружения (EnvironmentFile=/etc/randreport/backup.env, права 0600) и нигде не
# печатается: он попадает только в среду дочернего openssl.
#
# Инварианты:
#   * копия всегда шифруется (*.enc); незашифрованная копия приватной БД на диск
#     не пишется;
#   * восстановление проверяется в приватном временном файле сразу после бэкапа,
#     и временный файл удаляется — «наличие бэкапа не доказывает восстановление»;
#   * retention никогда не удаляет единственную копию (prune-backups это
#     гарантирует и тестируется).
#
# Ничего, кроме вывода manifest/verify (без секретов), в лог не попадает.

set -eu

PYTHON="${RANREPORT_PYTHON:-/opt/randreport/.venv/bin/python}"
DB="${RANREPORT_DB:-/var/lib/randreport/randreport.sqlite}"
DIR="${RANREPORT_BACKUP_DIR:-/var/backups/randreport}"
KEEP_DAILY="${RANREPORT_BACKUP_KEEP_DAILY:-14}"
KEEP_MONTHLY="${RANREPORT_BACKUP_KEEP_MONTHLY:-1}"

if [ -z "${RANREPORT_BACKUP_PASSPHRASE:-}" ]; then
    echo "RANREPORT_BACKUP_PASSPHRASE is not set; refusing to write a plaintext backup" >&2
    exit 2
fi

mkdir -p "$DIR"
STAMP="$(date -u +%Y-%m-%d)"
OUT="$DIR/randreport-$STAMP.sqlite.enc"

if [ -f "$OUT" ]; then
    # Повторный запуск в тот же день: существующая копия БД не пересоздаётся и
    # не уничтожается — она проверяется восстановлением ниже. Ассетная часть
    # ниже всё равно выполняется: при частичном предыдущем прогоне её архива
    # может не быть.
    echo "сегодняшняя копия БД уже существует — проверяется, не пересоздаётся"
else
    "$PYTHON" -m randreport.ops.cli backup --db "$DB" --out "$OUT" --encrypt
fi

# Операторские ассеты (утверждённые фото вне Git) — в тот же ежедневный набор:
# tar + sha256-манифест + шифрование тем же паролем, round trip проверяется.
# Список эталонных сумм берётся из выложенного дерева deploy/operator-assets.sha256.
ASSET_STAMP="$STAMP"
ASSETS_OUT="$DIR/operator-assets-$ASSET_STAMP.tar.gz.enc"
if [ -f "$ASSETS_OUT" ]; then
    # Уже созданный за сегодня ассетный архив проверяется расшифровкой и
    # сверкой манифеста, но не пересоздаётся.
    echo "сегодняшний ассетный архив уже существует — проверяется, не пересоздаётся"
    ASSET_CHECK="$(mktemp -d "${TMPDIR:-/tmp}/randreport-assets-check.XXXXXX")"
    rm -rf "$ASSET_CHECK" 2>/dev/null || true
    "$PYTHON" -m randreport.ops.cli restore-assets --backup "$ASSETS_OUT" --into "$ASSET_CHECK"
    rm -rf "$ASSET_CHECK"
else
    "$PYTHON" -m randreport.ops.cli backup-assets \
        --dir "${RANREPORT_OPERATOR_ASSETS:-/etc/randreport/operator-assets}" \
        --list "${RANREPORT_ASSET_LIST:-/opt/randreport/deploy/operator-assets.sha256}" \
        --out "$ASSETS_OUT"
fi
# retention ассетов синхронизирован с дневным хранением БД
ls -1t "$DIR"/operator-assets-*.tar.gz.enc 2>/dev/null | tail -n +"$((KEEP_DAILY + 1))" | while read -r old; do
    rm -f "$old"
done

# Проверка восстановления на чистой копии (temp удаляется сразу).
RESTORE_CHECK="$(mktemp "${TMPDIR:-/tmp}/randreport-restore-check.XXXXXX")"
trap 'rm -f "$RESTORE_CHECK"' EXIT
rm -f "$RESTORE_CHECK"
"$PYTHON" -m randreport.ops.cli restore --backup "$OUT" --db "$RESTORE_CHECK" --force
rm -f "$RESTORE_CHECK"

"$PYTHON" -m randreport.ops.cli prune-backups --out "$DIR" \
    --keep-daily "$KEEP_DAILY" --keep-monthly "$KEEP_MONTHLY"
