# nginx 部署配置

| 文件 | 用途 |
|---|---|
| `default.conf` | 本地/kind/纯 HTTP 场景，只监听 8080 |
| `default.prod.conf` | 生产 TLS 终结场景，8080→301，8443 提供 HTTPS 服务 |

## 生产启用 TLS

1. 把真实证书放到 `deploy/nginx/certs/fullchain.pem` 与 `privkey.pem`
   （临时测试可执行 `bash deploy/nginx/generate-selfsigned.sh`，浏览器会提示自签告警）。
2. 确认 `deploy/aliyun/docker-compose.prod.yml` 的 web 服务挂载的是
   `default.prod.conf`（已默认配置）。
3. 重启：`docker compose -f deploy/aliyun/docker-compose.prod.yml --env-file deploy/aliyun/.env.production up -d --build`。

`docker-compose.prod.yml` 已映射 `443:8443`，容器以非 root 运行不能绑定特权端口，
所以 TLS 监听 8443，宿主机 443 由端口映射完成。

## 使用 SLB / Ingress 做 TLS 终结时

如果 TLS 在云负载均衡或 Ingress 层终结，把 web 挂载改回 `default.conf`，
并确保用户访问的域名是 HTTPS。此时 Nginx 只听内网 8080，
`--env-file` 里的 `COOKIE_SECURE=true` 依旧必须保留（浏览器侧仍是 HTTPS）。
切勿用 `http://ECS_IP` 直接访问生产——Secure Cookie 会被浏览器丢弃，
表现为登录成功但立刻跳回登录页。
