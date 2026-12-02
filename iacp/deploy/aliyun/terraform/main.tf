# ── 网络 ─────────────────────────────────────────────────────────────
resource "alicloud_vpc" "iacp" {
  vpc_name   = "iacp-vpc"
  cidr_block = var.vpc_cidr
}

resource "alicloud_vswitch" "iacp" {
  vpc_id     = alicloud_vpc.iacp.id
  cidr_block = var.vswitch_cidr
  zone_id    = var.zone_id
}

resource "alicloud_security_group" "iacp" {
  name   = "iacp-sg"
  vpc_id = alicloud_vpc.iacp.id
}

# 只开 80/443（SSH 按需放开；生产建议用跳板机或云助手，不直接暴露 22）
resource "alicloud_security_group_rule" "http" {
  type              = "ingress"
  ip_protocol       = "tcp"
  port_range        = "80/80"
  security_group_id = alicloud_security_group.iacp.id
  cidr_ip           = "0.0.0.0/0"
}

resource "alicloud_security_group_rule" "https" {
  type              = "ingress"
  ip_protocol       = "tcp"
  port_range        = "443/443"
  security_group_id = alicloud_security_group.iacp.id
  cidr_ip           = "0.0.0.0/0"
}

# ── 计算：ECS ────────────────────────────────────────────────────────
data "alicloud_images" "ubuntu" {
  owners      = "system"
  name_regex  = "^ubuntu_22.*x64"
  most_recent = true
}

resource "alicloud_instance" "iacp" {
  instance_name              = var.instance_name
  image_id                   = data.alicloud_images.ubuntu.images[0].id
  instance_type              = var.instance_type
  security_groups            = [alicloud_security_group.iacp.id]
  vswitch_id                 = alicloud_vswitch.iacp.id
  internet_max_bandwidth_out = 10
  system_disk_category       = "cloud_essd"
  system_disk_size           = 60
  key_name                   = var.ssh_key_name
  instance_charge_type       = "PostPaid"
  tags = {
    project = "iacp"
  }

  # 首次开机：装 Docker、挂 NAS、建目录（不含任何密钥）
  user_data = templatefile("${path.module}/../cloud-init.yaml.tpl", {
    nas_domain = alicloud_nas_mount_target.iacp.mount_target_domain
    nas_fs_id  = alicloud_nas_file_system.iacp.id
  })
}

# ── 数据库：RDS for PostgreSQL ──────────────────────────────────────
resource "random_password" "rds" {
  length  = 24
  special = false
}

resource "alicloud_db_instance" "iacp" {
  engine                  = "PostgreSQL"
  engine_version          = "16.0"
  instance_type           = var.rds_instance_type
  instance_storage        = var.rds_storage_gb
  instance_charge_type    = "Postpaid"
  db_instance_storage_type = "cloud_essd"
  category                = "HighAvailability"
  zone_id                 = var.zone_id
  vswitch_id              = alicloud_vswitch.iacp.id
  # 只允许 ECS 私网 IP 直连，公网一律拒绝
  security_ips = [alicloud_instance.iacp.private_ip]
}

resource "alicloud_db_database" "iacp" {
  instance_id   = alicloud_db_instance.iacp.id
  name          = var.rds_database
  character_set = "UTF8"
  description   = "IACP 业务库"
}

resource "alicloud_db_account" "iacp" {
  instance_id = alicloud_db_instance.iacp.id
  name        = var.rds_account
  password    = random_password.rds.result
  description = "IACP 应用账号"
}

resource "alicloud_db_account_privilege" "iacp" {
  instance_id  = alicloud_db_instance.iacp.id
  account_name = alicloud_db_account.iacp.name
  privilege    = "ReadWrite"
  db_names     = [alicloud_db_database.iacp.name]
}

# ── 缓存：Tair（Redis 兼容）──────────────────────────────────────────
resource "random_password" "tair" {
  length  = 24
  special = false
}

resource "alicloud_kvstore_instance" "iacp" {
  instance_name    = "iacp-tair"
  instance_type    = var.redis_instance_type
  engine_version   = "5.0"
  vswitch_id       = alicloud_vswitch.iacp.id
  security_ip_list = [alicloud_instance.iacp.private_ip]
  payment_type     = "PayAsYouGo"
  password         = random_password.tair.result
}

# ── 对象存储：OSS ────────────────────────────────────────────────────
resource "alicloud_oss_bucket" "artifacts" {
  bucket = var.oss_bucket_name
  acl    = "private"

  server_side_encryption_rule {
    sse_algorithm = "AES256"
  }

  versioning {
    status = "Enabled"
  }
}

# ── 文件存储：NAS ────────────────────────────────────────────────────
resource "alicloud_nas_file_system" "iacp" {
  protocol_type = "NFS"
  storage_type  = "Performance"
  description   = "IACP 项目产物与向量库"
  capacity      = var.nas_storage_gb
}

resource "alicloud_nas_access_group" "iacp" {
  name        = "iacp-nas-group"
  type        = "Vpc"
  description = "IACP ECS 挂载权限组"
}

resource "alicloud_nas_access_rule" "iacp" {
  access_group_id = alicloud_nas_access_group.iacp.id
  rw_access_type  = "RDWR"
  user_access_type = "no_squash"
  priority        = 1
}

resource "alicloud_nas_mount_target" "iacp" {
  file_system_id  = alicloud_nas_file_system.iacp.id
  vswitch_id      = alicloud_vswitch.iacp.id
  access_group_id = alicloud_nas_access_group.iacp.id
  network_type    = "Vpc"
  description     = "IACP NAS 挂载点"
}
