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
  - mkdir -p /mnt/iacp/projects /mnt/iacp/chroma /mnt/iacp/logs /mnt/iacp/hf
  - chmod 755 /mnt/iacp
  # 属主必须对齐容器内的运行用户：backend/Dockerfile 末尾是 USER 10001，
  # 而 NAS 上看不到这个 uid 时会落到 root 归属，容器内既写不了产物目录，
  # 也写不了 /app/logs（config.py 在 import 阶段就 makedirs + 挂文件日志
  # sink，不可写会直接抛异常导致 uvicorn 起不来）。缺这一步的表现不是
  # "权限报错很明确"，而是后端容器反复重启。
  # 注意：若 NAS 权限组开了 root_squash，root 无法 chown，请在 NAS 控制台
  # 改成 no_root_squash，或先用 uid=10001 的账号建好这三个目录。
  - chown -R 10001:10001 /mnt/iacp/projects /mnt/iacp/chroma /mnt/iacp/logs /mnt/iacp/hf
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
