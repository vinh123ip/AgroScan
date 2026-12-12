#!/bin/sh
set -eu

MINIO_ENDPOINT="${MINIO_INTERNAL_URL:-http://minio:9000}"
ROOT_USER="${MINIO_ROOT_USER:-minioadmin}"
ROOT_PASS="${MINIO_ROOT_PASSWORD:-minioadmin123}"
BUCKET="${AGROSCAN_MINIO_BUCKET:-agroscan-evidence}"
APP_USER="${AGROSCAN_MINIO_ACCESS_KEY:-}"
APP_SECRET="${AGROSCAN_MINIO_SECRET_KEY:-}"
OBJECT_LOCK="${AGROSCAN_MINIO_OBJECT_LOCK:-false}"

echo "[minio-init] Configuring alias for ${MINIO_ENDPOINT}..."
mc alias set local "${MINIO_ENDPOINT}" "${ROOT_USER}" "${ROOT_PASS}"

if ! mc ls "local/${BUCKET}" >/dev/null 2>&1; then
  if [ "${OBJECT_LOCK}" = "true" ]; then
    echo "[minio-init] Creating bucket '${BUCKET}' with Object Lock enabled..."
    mc mb --ignore-existing --with-lock "local/${BUCKET}"
  else
    echo "[minio-init] Creating bucket '${BUCKET}'..."
    mc mb --ignore-existing "local/${BUCKET}"
  fi
else
  echo "[minio-init] Bucket '${BUCKET}' already exists."
fi

echo "[minio-init] Enabling bucket versioning on '${BUCKET}'..."
mc version enable "local/${BUCKET}"

if [ -n "${APP_USER}" ] && [ -n "${APP_SECRET}" ] && [ "${APP_USER}" != "${ROOT_USER}" ]; then
  POLICY_FILE="/tmp/agroscan-evidence-rw.json"
  cat > "${POLICY_FILE}" <<EOF
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": [
        "s3:GetBucketLocation",
        "s3:ListBucket",
        "s3:ListBucketVersions"
      ],
      "Resource": ["arn:aws:s3:::${BUCKET}"]
    },
    {
      "Effect": "Allow",
      "Action": [
        "s3:GetObject",
        "s3:GetObjectVersion",
        "s3:PutObject"
      ],
      "Resource": ["arn:aws:s3:::${BUCKET}/*"]
    },
    {
      "Effect": "Deny",
      "Action": [
        "s3:DeleteObject",
        "s3:DeleteObjectVersion"
      ],
      "Resource": ["arn:aws:s3:::${BUCKET}/originals/*"]
    }
  ]
}
EOF

  echo "[minio-init] Ensuring least-privilege application account '${APP_USER}'..."
  mc admin user add local "${APP_USER}" "${APP_SECRET}" || true
  mc admin policy create local agroscan-evidence-policy "${POLICY_FILE}" || true
  mc admin policy attach local agroscan-evidence-policy --user "${APP_USER}"
  rm -f "${POLICY_FILE}"
fi

echo "[minio-init] MinIO initialization completed successfully."
