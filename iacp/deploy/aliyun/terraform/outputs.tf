output "ecs_public_ip" {
  value       = alicloud_instance.iacp.public_ip
  description = "ECS 公网 IP（安全组只开 80/443）"
}

output "ecs_private_ip" {
  value = alicloud_instance.iacp.private_ip
}

output "rds_connection_string" {
  value = format("postgresql+asyncpg://%s:%s@%s:5432/%s",
    alicloud_db_account.iacp.account_name,
    random_password.rds.result,
    alicloud_db_instance.iacp.connection_string,
    alicloud_db_database.iacp.data_base_name
  )
  sensitive   = true
  description = "直接填 .env.production 的 DATABASE_URL（密码为纯字母数字，无需 URL 转义）"
}

output "tair_endpoint" {
  value       = alicloud_kvstore_instance.iacp.connection_domain
  description = "内网 endpoint；密码见 random_password.tair（terraform output -show-sensitive）"
}

output "tair_password" {
  value     = random_password.tair.result
  sensitive = true
}

output "oss_bucket" {
  value = alicloud_oss_bucket.artifacts.bucket
}

output "oss_internal_endpoint" {
  value       = format("https://oss-%s-internal.aliyuncs.com", var.region)
  description = "ECS 走内网 endpoint 不计公网流量"
}

output "nas_mount_domain" {
  value = alicloud_nas_mount_target.iacp.mount_target_domain
}
