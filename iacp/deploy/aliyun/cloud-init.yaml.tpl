#cloud-config
# ECS 首启初始化：只做「装运行环境 + 挂 NAS」，不写入任何密钥。
# 代码与 .env.production 由部署者自行 rsync/git 拉取（见 README 第三步）。

package_update: true

packages:
  - ca-certificates
  - curl
  - nfs-common

write_files:
  - path: /etc/systemd/system/iacp-nas.mount
    permissions: "0644"
    content: |
      [Unit]
      Description=IACP NAS mount
      After=network-online.target
      Wants=network-online.target

      [Mount]
      What=${nas_domain}:/${nas_fs_id}
      Where=/mnt/iacp
      Type=nfs
      Options=_netdev,vers=4,minorversion=0,rsize=1048576,wsize=1048576,hard,timeo=600,retrans=2,noresvport

      [Install]
      WantedBy=multi-user.target

runcmd:
  - mkdir -p /mnt/iacp
  - systemctl daemon-reload
  - systemctl enable --now iacp-nas.mount || true
  - mkdir -p /mnt/iacp/projects /mnt/iacp/chroma /mnt/iacp/logs
  - chmod 755 /mnt/iacp
  # Docker + compose 插件（官方脚本）
  - curl -fsSL https://get.docker.com | sh
  - systemctl enable --now docker
  - usermod -aG docker ubuntu || true
  - mkdir -p /opt/iacp
  - |
    cat > /opt/iacp/README-FIRST.txt <<'EOF'
    1) 把仓库 rsync 到 /opt/iacp
    2) 从 OSS/本地拷贝 .env.production（含 DATABASE_URL / REDIS_URL / OSS_* / JWT_SECRET_KEY）
    3) cd /opt/iacp && docker compose -f deploy/aliyun/docker-compose.prod.yml --env-file deploy/aliyun/.env.production up -d --build
    4) curl http://127.0.0.1/health 期望 status=ok 且 storage.writable=true
    EOF
