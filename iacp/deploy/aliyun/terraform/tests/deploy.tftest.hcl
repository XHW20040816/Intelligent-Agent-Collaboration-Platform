# 计划期断言（mock provider）：不需要 AK/SK，也不发任何云端请求。
#
# 与 scripts/validate_iac.py 的分工：那边用正则读文本，只能判断"有没有写"；
# 这里用 provider 的 schema 求值，能判断"计划里实际变成什么"——安全组规则、
# 数据面可达范围、OSS 加密与版本化、NAS 网络类型都能在这里被钉死。
# 它是"配置契约"的证据，不是"部署成功"的证据：真正的权限与配额仍要
# 沙箱子账号 apply 一次才知道。

mock_provider "alicloud" {}

mock_provider "random" {}

variables {
  zone_id              = "cn-beijing-h"
  ssh_key_name         = "iacp-demo-key"
  rds_instance_type    = "pg.n2.2c.2m"
  redis_instance_class = "redis.m-g6.2xlarge"
  oss_bucket_name      = "iacp-artifacts-mock"
  nas_zone_id          = "cn-beijing-h"
  expire_at            = "2026-12-31"
}

# 镜像走 DescribeImages 真实查询，mock 下把返回压成一条假记录，
# 让 data.alicloud_images.ubuntu.images[0].id 在计划期有确定值。
override_data {
  target = data.alicloud_images.ubuntu
  values = {
    images = [{ id = "ubuntu_22_04_x64_20G_alibase_mock.vhd" }]
  }
}

# private_ip 是 apply 后才有值的属性，计划期默认 unknown，
# 断言"RDS 白名单里就是这台 ECS 的私网 IP"必须让它提前可知。
override_resource {
  target          = alicloud_instance.iacp
  override_during = plan
  values = {
    private_ip = "10.0.1.10"
    public_ip  = "203.0.113.10"
  }
}

run "ingress_only_http_https" {
  command = plan

  assert {
    condition     = alicloud_security_group_rule.http.port_range == "80/80"
    error_message = "公网入向必须只放行 HTTP 80"
  }

  assert {
    condition     = alicloud_security_group_rule.https.port_range == "443/443"
    error_message = "公网入向必须只放行 HTTPS 443"
  }

  assert {
    condition     = alicloud_security_group_rule.https.cidr_ip == "0.0.0.0/0"
    error_message = "对公网开放的是 443，而不是整段内网"
  }

  assert {
    condition     = alicloud_instance.iacp.instance_type == var.instance_type
    error_message = "ECS 规格必须来自变量，不能在配置里写死"
  }
}

run "data_plane_is_private" {
  command = plan

  # security_ips 是集合，直接与列表比较会被 Terraform 判为类型不同；
  # 用 contains 才既能判"含 ECS 私网 IP"又能判"没有 0.0.0.0/0"。
  assert {
    condition     = contains(alicloud_db_instance.iacp.security_ips, alicloud_instance.iacp.private_ip) && !contains(alicloud_db_instance.iacp.security_ips, "0.0.0.0/0")
    error_message = "RDS 白名单只能包含 ECS 私网 IP，不能放开公网"
  }

  assert {
    condition     = contains(alicloud_kvstore_instance.iacp.security_ips, alicloud_instance.iacp.private_ip) && !contains(alicloud_kvstore_instance.iacp.security_ips, "0.0.0.0/0")
    error_message = "Tair 白名单只能包含 ECS 私网 IP，不能放开公网"
  }

  assert {
    condition     = alicloud_nas_mount_target.iacp.network_type == "Vpc"
    error_message = "NAS 挂载点必须是 VPC 网络，不能走经典网络"
  }

  assert {
    condition     = alicloud_nas_access_rule.iacp.source_cidr_ip == var.vswitch_cidr
    error_message = "NAS 权限组只允许交换机网段挂载"
  }
}

run "storage_is_encrypted_and_private" {
  command = plan

  assert {
    condition     = alicloud_oss_bucket.artifacts.server_side_encryption_rule[0].sse_algorithm == "AES256"
    error_message = "OSS 必须开启服务端加密"
  }

  assert {
    condition     = alicloud_oss_bucket.artifacts.versioning[0].status == "Enabled"
    error_message = "OSS 必须开启版本化，防误删覆盖"
  }

  assert {
    condition     = alicloud_oss_bucket_acl.artifacts.acl == "private"
    error_message = "OSS Bucket ACL 必须是 private"
  }
}

run "cost_tags_present" {
  command = plan

  assert {
    condition     = alicloud_db_instance.iacp.tags["expire_at"] == var.expire_at
    error_message = "RDS 必须带 expire_at 标签，演练后按标签销毁"
  }

  assert {
    condition     = alicloud_kvstore_instance.iacp.tags["Environment"] == var.environment
    error_message = "Tair 必须带 Environment 标签"
  }

  assert {
    condition     = alicloud_oss_bucket.artifacts.tags["project"] == "iacp"
    error_message = "OSS 必须带 project 标签，便于成本归属"
  }
}
