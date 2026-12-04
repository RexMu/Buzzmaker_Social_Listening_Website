# 於 Windows 建置並匯出 Synology NAS（linux/amd64）專用 Docker 映像檔（.tar）
$ErrorActionPreference = 'Stop'
$ImageTag = 'buzzmaker-social-listening:latest'
$OutputTar = 'buzzmaker-social-listening-amd64.tar'

docker build --platform linux/amd64 -t $ImageTag .
docker save -o $OutputTar $ImageTag
Write-Host "已產生 Synology Docker 映像檔：$OutputTar"
