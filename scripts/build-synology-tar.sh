#!/bin/sh
# 於 macOS / Linux 建置並匯出 Synology NAS（linux/amd64）專用 Docker 映像檔（.tar）
set -eu
IMAGE_TAG="buzzmaker-social-listening:latest"
OUTPUT_TAR="buzzmaker-social-listening-amd64.tar"

docker build --platform linux/amd64 -t "$IMAGE_TAG" .
docker save -o "$OUTPUT_TAR" "$IMAGE_TAG"
printf '已產生 Synology Docker 映像檔：%s\n' "$OUTPUT_TAR"
